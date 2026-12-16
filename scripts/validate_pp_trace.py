#!/usr/bin/env python3
"""Check PP dependencies and payload accounting from actual ns3 event traces."""

import argparse
import csv
import json
import re
from pathlib import Path


def action_order(stage, pp, ga, schedule):
    warmup = ga if schedule == "gpipe" else min(pp - stage - 1, ga)
    expected = [("forward", mb) for mb in range(warmup)]
    for mb in range(ga - warmup):
        expected.extend([("forward", mb + warmup), ("backward", mb)])
    expected.extend(("backward", mb) for mb in range(ga - warmup, ga))
    return expected


def compute_profile(profile, order):
    lines = Path(profile).read_text().splitlines()
    tokens = lines[0].split()
    spans = tokens[tokens.index("pp_microbatch_ranges:") + 1]
    ranges = [tuple(map(int, span.split("-"))) for span in spans.split(",")]
    rows = [row.split() for row in lines[2:]]
    expected = []

    def append(first, last, forward, mb=-1):
        direction = "tail" if mb < 0 else "forward" if forward else "backward"
        layers = range(first, last + 1) if forward else range(last, first - 1, -1)
        for layer in layers:
            for column in (2,) if forward else (5, 8):
                expected.append((layer, mb, direction, int(rows[layer][column])))

    append(0, ranges[0][0] - 1, True)
    for direction, mb in order:
        append(*ranges[mb], direction == "forward", mb)
    append(ranges[-1][1] + 1, len(rows) - 1, True)
    append(ranges[-1][1] + 1, len(rows) - 1, False)
    append(0, ranges[0][0] - 1, False)
    return expected


def validate(run_dir, world, tp, pp, ga, message_bytes, passes=1, schedule="1f1b", profile=None,
             ideal_pp=False):
    if min(world, tp, pp, ga, passes) <= 0 or world % (tp * pp):
        raise ValueError("invalid validation mesh")
    if schedule not in ("1f1b", "gpipe"):
        raise ValueError("unknown pipeline schedule")
    files = sorted(Path(run_dir).glob("pp_trace_rank*.csv"))
    if len(files) != world:
        raise ValueError(f"expected {world} rank traces, found {len(files)}")
    sends, receives, starts, ends = {}, {}, {}, {}
    rank_finishes = {}
    compute_ticks = {}
    compute_sequences = {}
    action_orders = {}
    overlapped_ranks = set()
    traced_ranks = set()
    for path in files:
        with path.open() as stream:
            rows = list(csv.DictReader(stream))
        if not rows:
            raise ValueError(f"empty rank trace: {path}")
        file_rank = int(rows[0]["rank"])
        if file_rank in traced_ranks or not 0 <= file_rank < world:
            raise ValueError("duplicate or invalid rank trace")
        traced_ranks.add(file_rank)
        compute = None
        active_action = None
        pending = set()
        previous_tick = -1
        for row in rows:
            tick, rank, stage, replica, lane, iteration, mb, peer, size = (
                int(row[field]) for field in
                ("tick", "rank", "stage", "replica", "tp_rank", "pass",
                 "microbatch", "peer", "bytes"))
            if tick < previous_tick:
                raise ValueError(f"time reversal in {path}")
            previous_tick = tick
            if rank != file_rank or not 0 <= iteration < passes:
                raise ValueError("rank or iteration outside validation domain")
            if (rank, iteration) in rank_finishes:
                raise ValueError("event after iteration end")
            if (stage, replica, lane) != ((rank // tp) % pp, rank // (tp * pp), rank % tp):
                raise ValueError("PP rank mesh mismatch")
            direction, event = row["direction"], row["event"]
            if direction != "tail" and (direction not in ("forward", "backward") or not 0 <= mb < ga):
                raise ValueError("invalid PP microbatch identity")
            action_key = (rank, iteration, mb, direction)
            if event == "send":
                expected = rank + tp if direction == "forward" else rank - tp
                if peer != expected or size != message_bytes:
                    raise ValueError("wrong PP peer or payload size")
                key = (rank, peer, iteration, mb, direction)
                if key in sends:
                    raise ValueError("duplicate PP send")
                sends[key] = tick
                pending.add(key)
                if ends.get(action_key, tick + 1) > tick:
                    raise ValueError("PP send preceded action completion")
            elif event == "receive":
                key = (peer, rank, iteration, mb, direction)
                if key in receives or size != message_bytes:
                    raise ValueError("duplicate or wrong-size PP receive")
                receives[key] = tick
            elif event == "send_complete":
                key = (rank, peer, iteration, mb, direction)
                pending.remove(key)
                if ideal_pp and tick != sends[key]:
                    raise ValueError("ideal PP sender completion was not instantaneous")
            elif event == "action_start":
                if action_key in starts:
                    raise ValueError("duplicate microbatch action")
                if active_action is not None or compute is not None:
                    raise ValueError("overlapping microbatch actions")
                active_action = action_key
                starts[action_key] = tick
                action_orders.setdefault((rank, iteration), []).append((direction, mb))
                if direction == "forward" and stage > 0:
                    key = (rank - tp, rank, iteration, mb, direction)
                    if receives.get(key, tick + 1) > tick:
                        raise ValueError("forward started before activation receive")
                if direction == "backward":
                    if ends.get((rank, iteration, mb, "forward"), tick + 1) > tick:
                        raise ValueError("backward preceded local forward")
                    if stage + 1 < pp:
                        key = (rank + tp, rank, iteration, mb, direction)
                        if receives.get(key, tick + 1) > tick:
                            raise ValueError("backward started before gradient receive")
            elif event == "action_end":
                if compute is not None:
                    raise ValueError("action ended with unfinished compute")
                if action_key not in starts or action_key in ends or active_action != action_key:
                    raise ValueError("unmatched or duplicate action end")
                ends[action_key] = tick
                active_action = None
            elif event == "compute_start":
                if compute is not None:
                    raise ValueError("overlapping compute on one rank")
                if ((direction == "tail" and active_action is not None) or
                        (direction != "tail" and active_action != action_key)):
                    raise ValueError("compute outside active microbatch action")
                compute = (row["layer"], tick, iteration, mb, direction)
                if pending:
                    overlapped_ranks.add(rank)
            elif event == "compute_end":
                if compute is None or (compute[0], *compute[2:]) != (row["layer"], iteration, mb, direction):
                    raise ValueError("unmatched compute completion")
                compute_ticks[rank] = compute_ticks.get(rank, 0) + tick - compute[1]
                compute_sequences.setdefault((rank, iteration), []).append(
                    (int(row["layer"]), mb, direction, tick - compute[1]))
                compute = None
            elif event == "iteration_end":
                if compute is not None or active_action is not None or pending:
                    raise ValueError("premature or duplicate iteration end")
                if sum(key[0] == rank and key[1] == iteration for key in ends) != 2 * ga:
                    raise ValueError("iteration ended before all microbatch actions")
                rank_finishes[(rank, iteration)] = tick
        if compute is not None or active_action is not None or pending:
            raise ValueError(f"undrained work in {path}")
    expected_messages = 2 * (world // pp) * (pp - 1) * ga * passes
    expected_actions = 2 * world * ga * passes
    if len(sends) != expected_messages or sends.keys() != receives.keys():
        raise ValueError("PP message count or send/receive identities mismatch")
    if len(starts) != expected_actions or starts.keys() != ends.keys():
        raise ValueError("PP action count mismatch")
    if len(rank_finishes) != world * passes:
        raise ValueError("not every rank/iteration completed")
    for (rank, iteration), order in action_orders.items():
        expected = action_order((rank // tp) % pp, pp, ga, schedule)
        if order != expected:
            raise ValueError(f"observed microbatch order does not match {schedule}")
        if profile is not None and compute_sequences[(rank, iteration)] != compute_profile(profile, expected):
            raise ValueError("per-row computation order or duration differs from workload")
    for key, sent_tick in sends.items():
        if receives[key] < sent_tick:
            raise ValueError("receive preceded send")
        if ideal_pp and receives[key] != sent_tick:
            raise ValueError("ideal PP delivery was not instantaneous")
    log = (Path(run_dir) / "run.log").read_text()
    final = re.findall(r"all passes finished at time: (\d+)", log)
    if not final or int(final[-1]) != max(rank_finishes.values()):
        raise ValueError("JCT differs from actual last rank completion")
    account = re.findall(r"\[NS3 flow accounting\] ([^\n]+)", log)
    if not account:
        raise ValueError("missing final network accounting")
    counters = {key: int(value) for key, value in re.findall(r"(\w+)=(\d+)", account[-1])}
    if len({counters[key] for key in ("receiver_notifications", "receiver_callbacks", "sender_callbacks")}) != 1:
        raise ValueError("unmatched physical network callbacks")
    if any(counters[key] for key in ("sender_active", "receiver_active", "receiver_waiting", "recv_pending", "expected_pending")):
        raise ValueError("network has outstanding operations")
    return {"verified": True, "profile_verified": profile is not None,
            "schedule": schedule, "ranks": world, "pp_groups": world // pp,
            "messages": expected_messages, "pp_payload_bytes": expected_messages * message_bytes,
            "actions": expected_actions, "jct_ns": int(final[-1]),
            "min_rank_compute_ticks": min(compute_ticks.values()),
            "max_rank_compute_ticks": max(compute_ticks.values()),
            "ranks_with_compute_send_overlap": len(overlapped_ranks),
            "network_callbacks": counters["receiver_callbacks"]}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("run_dir", type=Path)
    parser.add_argument("--world", type=int, default=256)
    parser.add_argument("--tp", type=int, default=8)
    parser.add_argument("--pp", type=int, default=8)
    parser.add_argument("--ga", type=int, default=3)
    parser.add_argument("--message-bytes", type=int, default=16384)
    parser.add_argument("--passes", type=int, default=1)
    parser.add_argument("--schedule", choices=("1f1b", "gpipe"), default="1f1b")
    parser.add_argument("--profile", type=Path, help="Check every compute phase against the unscaled input profile")
    parser.add_argument("--ideal-pp", action="store_true", help="Require zero-time logical PP messages")
    args = parser.parse_args()
    result = validate(args.run_dir, args.world, args.tp, args.pp, args.ga,
                      args.message_bytes, args.passes, args.schedule, args.profile, args.ideal_pp)
    args.run_dir.joinpath("pp_validation.json").write_text(json.dumps(result, indent=2) + "\n")
    print(json.dumps(result, indent=2))


if __name__ == "__main__":
    main()
