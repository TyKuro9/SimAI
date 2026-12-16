#!/usr/bin/env python3
"""Measure the two Dense DP tail collectives from a completed explicit-PP run."""

import argparse
import csv
import json
from collections import defaultdict
from pathlib import Path


def union(intervals):
    merged = []
    for start, finish in sorted(intervals):
        if merged and start <= merged[-1][1]:
            merged[-1] = (merged[-1][0], max(merged[-1][1], finish))
        else:
            merged.append((start, finish))
    return merged


def overlap(left, right):
    return sum(max(0, min(b, d) - max(a, c)) for a, b in left for c, d in right)


def summarize(run_dir, profile, ideal_dp=False):
    header, _, *rows = profile.read_text().splitlines()
    fields = header.split()
    tp, pp, world = (int(fields[fields.index(key) + 1]) for key in
                     ("model_parallel_NPU_group:", "pp:", "all_gpus:"))
    if min(tp, pp, world) <= 0 or world % (tp * pp):
        raise ValueError("invalid workload mesh")
    layers = {row.split()[0]: (index, row.split()[9:11]) for index, row in enumerate(rows)}
    rs, (rs_type, rs_bytes) = layers["grad_param_comm"]
    ag, (ag_type, ag_bytes) = layers["grad_gather"]
    if (rs_type, ag_type) != ("REDUCESCATTER", "ALLGATHER"):
        raise ValueError("expected a ReduceScatter followed by an AllGather")
    events = [(layer, f"dp_collective_{phase}") for layer in (rs, ag)
              for phase in ("issue", "complete")] + [(-1, "iteration_end")]
    ranks = defaultdict(list)
    for rank in range(world):
        stage, lane = (rank // tp) % pp, rank % tp
        times = {}
        with (run_dir / f"pp_trace_rank{rank}.csv").open() as stream:
            for row in csv.DictReader(stream):
                key = (int(row["layer"]), row["event"])
                if key not in events:
                    continue
                if key in times or (int(row["rank"]), int(row["stage"]), int(row["tp_rank"]),
                                    int(row["pass"])) != (rank, stage, lane, 0):
                    raise ValueError(f"unexpected DP event at rank {rank}: {key}")
                times[key] = int(row["tick"])
        if times.keys() != set(events):
            raise ValueError(f"missing completion or issue at rank {rank}")
        a, b, c, d, end = (times[key] for key in events)
        if not a <= b <= c <= d <= end or (not ideal_dp and (a == b or c == d)):
            raise ValueError(f"invalid DP sequence at rank {rank}")
        ranks[stage, lane].append((a, b, c, d))

    stages, active = {}, {}
    for stage in range(pp):
        groups = []
        for lane in range(tp):
            a, b, c, d = zip(*ranks[stage, lane])
            if ideal_dp and (set(b) != {max(a)} or set(d) != {max(c)}):
                raise ValueError(f"ideal DP completion differs from the last arrival: stage {stage}, lane {lane}")
            groups.append((min(a), max(b), min(c), max(d)))
        a, b, c, d = zip(*groups)
        stages[stage] = {
            "rs_issue_ns": min(a), "rs_complete_ns": max(b),
            "ag_issue_ns": min(c), "ag_complete_ns": max(d),
            "rs_duration_ns": max(b) - min(a), "ag_duration_ns": max(d) - min(c),
            "dp_duration_ns": max(d) - min(a),
        }
        active[stage] = union([(a, b) for a, b, _, _ in groups] +
                              [(c, d) for _, _, c, d in groups])
    adjacent = []
    for stage in range(pp - 1, 0, -1):
        a, b = stages[stage], stages[stage - 1]
        adjacent.append({
            "stages": [stage, stage - 1],
            "dp_entry_delta_ns": b["rs_issue_ns"] - a["rs_issue_ns"],
            "next_entry_minus_previous_finish_ns": b["rs_issue_ns"] - a["ag_complete_ns"],
            "dp_overlap_ns": overlap(active[stage], active[stage - 1]),
        })
    return {"rs_bytes": int(rs_bytes), "ag_bytes": int(ag_bytes),
            "groups_per_stage": tp, "ranks_per_group": world // (tp * pp),
            "stages": stages, "adjacent": adjacent}


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("run_dir", type=Path)
    parser.add_argument("profile", type=Path)
    parser.add_argument("--ideal-dp", action="store_true", help="Require completion at the last group submission")
    args = parser.parse_args()
    print(json.dumps(summarize(args.run_dir, args.profile, args.ideal_dp), indent=2))
