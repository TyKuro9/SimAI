#!/usr/bin/env python3
"""Verify and measure simultaneous launch of selected Dense DP groups."""

import argparse
import csv
import json
import re
from collections import defaultdict
from pathlib import Path
from statistics import median


def summarize(run_dir, profile, stages):
    header, _, *lines = profile.read_text().splitlines()
    fields = header.split()
    tp, pp, world = (int(fields[fields.index(key) + 1]) for key in
                     ("model_parallel_NPU_group:", "pp:", "all_gpus:"))
    if min(tp, pp, world) <= 0 or world % (tp * pp):
        raise ValueError("invalid DP stress rank mesh")
    dp = world // (tp * pp)
    stages = set(stages)
    if not stages or not stages <= set(range(pp)):
        raise ValueError("invalid DP stress stages")
    rows = [line.split() for line in lines]
    rs, ag = (next(i for i, row in enumerate(rows) if row[0] == name)
              for name in ("grad_param_comm", "grad_gather"))
    groups = defaultdict(list)
    finishes = []
    expected = {(layer, f"dp_collective_{phase}") for layer in (rs, ag)
                for phase in ("issue", "complete")}
    for rank in range(world):
        stage, lane = (rank // tp) % pp, rank % tp
        path = run_dir / f"pp_trace_rank{rank}.csv"
        found = {}
        end = None
        with path.open() as stream:
            for row in csv.DictReader(stream):
                event, tick = row["event"], int(row["tick"])
                if int(row["rank"]) != rank or int(row["stage"]) != stage:
                    raise ValueError(f"rank mesh mismatch in {path}")
                if end is not None:
                    raise ValueError(f"activity after rank completion in {path}")
                if event == "iteration_end":
                    end = tick
                elif event.startswith("dp_collective_"):
                    key = (int(row["layer"]), event)
                    if key in found:
                        raise ValueError(f"duplicate collective event in {path}")
                    found[key] = tick
                elif event not in ("iteration_start", "compute_start", "compute_end"):
                    raise ValueError(f"unexpected PP or pipeline event in {path}: {event}")
        if end is None or set(found) != (expected if stage in stages else set()):
            raise ValueError(f"unexpected DP participation or no completion in {path}")
        finishes.append(end)
        if stage in stages:
            a, b, c, d = (found[layer, f"dp_collective_{phase}"] for layer in (rs, ag)
                          for phase in ("issue", "complete"))
            if not a < b <= c < d <= end:
                raise ValueError(f"invalid RS and AG order in {path}")
            groups[stage, lane].append((a, b, c, d))

    first, last_rs, first_ag, last = float("inf"), 0, float("inf"), 0
    records = []
    rs_starts = set()
    for (stage, lane), ranks in sorted(groups.items()):
        if len(ranks) != dp:
            raise ValueError(f"incomplete DP group: stage {stage}, lane {lane}")
        a, b, c, d = zip(*ranks)
        if min(c) != max(c) or not 0 <= min(c) - max(b) <= 1:
            raise ValueError(f"AG did not start just after its own RS: stage {stage}, lane {lane}")
        rs_starts.update(a)
        first, last_rs = min(first, *a), max(last_rs, *b)
        first_ag, last = min(first_ag, *c), max(last, *d)
        records.append({"stage": stage, "tp_lane": lane, "rs_start_ns": min(a),
                        "rs_complete_ns": max(b), "ag_start_ns": min(c), "ag_complete_ns": max(d),
                        "rs_duration_ns": max(b) - min(a), "ag_duration_ns": max(d) - min(c),
                        "dp_duration_ns": max(d) - min(a)})
    if len(records) != len(stages) * tp or len(rs_starts) != 1:
        raise ValueError("selected DP groups did not all submit RS at the same tick")

    log = (run_dir / "run.log").read_text()
    final = re.findall(r"all passes finished at time: (\d+)", log)
    accounting = re.findall(r"\[NS3 flow accounting\] ([^\n]+)", log)
    if not final or int(final[-1]) != max(finishes) or not accounting:
        raise ValueError("simulation did not drain all ranks")
    counts = {k: int(v) for k, v in re.findall(r"(\w+)=(\d+)", accounting[-1])}
    # Each rank in a plain ring sends D-1 subflows for each of the two collectives.
    subflows = len(records) * dp * (dp - 1) * 2
    if any(counts[k] != subflows for k in ("sender_callbacks", "receiver_callbacks", "receiver_notifications")):
        raise ValueError("network accounting differs from the two DP rings alone")
    if any(counts[k] for k in ("sender_active", "receiver_active", "receiver_waiting", "recv_pending", "expected_pending")):
        raise ValueError("the simulator finished with outstanding network operations")
    return {"verified": True, "stages": sorted(stages), "groups": len(records), "ranks_per_group": dp,
            "active_ranks": len(records) * dp, "physical_ranks": world, "network_callbacks": subflows,
            "rs_bytes": int(rows[rs][10]), "ag_bytes": int(rows[ag][10]),
            "rs_launch_ns": first, "rs_batch_ns": last_rs - first,
            "ag_batch_window_ns": last - first_ag, "rs_ag_overlap_ns": max(0, last_rs - first_ag),
            "dp_batch_ns": last - first, "completion_ns": max(finishes),
            "group_median_ns": {phase: median(r[f"{phase}_duration_ns"] for r in records)
                                for phase in ("rs", "ag", "dp")},
            "group_max_ns": {phase: max(r[f"{phase}_duration_ns"] for r in records)
                             for phase in ("rs", "ag", "dp")},
            "tail_group": max(records, key=lambda r: r["ag_complete_ns"]), "per_group": records}


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("run_dir", type=Path)
    parser.add_argument("profile", type=Path)
    parser.add_argument("--stages", nargs="+", type=int, required=True)
    args = parser.parse_args()
    print(json.dumps(summarize(args.run_dir, args.profile, args.stages), indent=2))
