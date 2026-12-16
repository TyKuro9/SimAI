#!/usr/bin/env python3
"""Compare default and DP-local attachment placement on completed ns3 runs."""

import argparse
import csv
import hashlib
import json
from collections import defaultdict
from decimal import Decimal
from pathlib import Path
from statistics import mean, median

from summarize_pp_dp_tail import summarize
from validate_pp_trace import validate


def pp_latencies(run_dir, world, tp, attachment_by_logical_host):
    sends, receives, rs_start, ends = {}, {}, {}, {}
    for rank in range(world):
        with (run_dir / f"pp_trace_rank{rank}.csv").open() as stream:
            for row in csv.DictReader(stream):
                tick, event = int(row["tick"]), row["event"]
                if event in ("send", "receive"):
                    peer, mb = int(row["peer"]), int(row["microbatch"])
                    if event == "send":
                        sends[(rank, peer, mb, row["direction"])] = tick
                    else:
                        receives[(peer, rank, mb, row["direction"])] = tick
                elif event == "dp_collective_issue" and row["layer"] == "1":
                    rs_start[rank] = tick
                elif event == "iteration_end":
                    ends[rank] = (tick, int(row["stage"]))
    delays = defaultdict(list)
    for key, tick in sends.items():
        src, dst, _, _ = key
        inside = attachment_by_logical_host[src // tp] == attachment_by_logical_host[dst // tp]
        value = receives[key] - tick
        delays["inside" if inside else "cross"].append(value)
        delays["all"].append(value)
    stats = {scope: {"messages": len(times), "min_ns": min(times),
                     "median_ns": median(times), "mean_ns": mean(times),
                     "max_ns": max(times)}
             for scope, times in delays.items()}
    rank = max(ends, key=lambda rank: ends[rank][0])
    finish, stage = ends[rank]
    return stats, {"rank": rank, "stage": stage, "rs_issue_ns": rs_start[rank],
                   "rs_to_finish_ns": finish - rs_start[rank]}


def summarize_case(root, profile, name, mode, placement, ga, message_bytes):
    output = root / "full" / f"{name}_{mode}"
    with (output / "summary.csv").open() as stream:
        record = next(csv.DictReader(stream))
    if record["status"] != "success":
        raise ValueError(f"{name} {mode} did not finish: {record['status']}")
    run_dir = Path(record["run_dir"])
    tp, pp, dp = (placement[k] for k in ("tp", "pp", "dp"))
    world = tp * pp * dp
    v = validate(run_dir, world, tp, pp, ga, message_bytes, profile=profile)
    if Decimal(record["jct"]) * 1000 != v["jct_ns"]:
        raise ValueError("runner and trace JCT disagree")
    dp_summary = summarize(run_dir, profile)
    assignment = placement[mode]["logical_to_physical_host"]
    group_of = placement["physical_attachment_by_host"]
    pp_stats, critical = pp_latencies(run_dir, world, tp, [group_of[i] for i in assignment])
    expected_cross = sum(placement[mode]["pp_cross_boundaries_per_replica"]) * tp * ga * 2
    if pp_stats.get("cross", {}).get("messages", 0) != expected_cross:
        raise ValueError(f"{name} {mode}: unexpected number of cross-attachment PP messages")
    metrics = {"run_dir": str(run_dir), "verification": v, "stage_dp": dp_summary["stages"],
               "adjacent_dp": dp_summary["adjacent"], "pp_message_latency": pp_stats,
               "critical_rank": critical, "runtime_seconds": float(record["wall_seconds"])}
    skipped = {"topology_file", "run_dir", "jct", "wall_seconds", "fct_records"}
    return metrics, {k: v for k, v in record.items() if k not in skipped}


def compare(root, profile, topologies):
    header = profile.read_text().splitlines()[0].split()
    ga = int(header[header.index("ga:") + 1])
    message_bytes = int(Decimal(header[header.index("pp_comm:") + 1]))
    results = {}
    common_settings = None
    for name in topologies:
        manifest = json.loads((root / "topology" / f"{name}_dp_local.json").read_text())
        cases = {}
        for mode in ("default", "dp_local"):
            cases[mode], settings = summarize_case(root, profile, name, mode, manifest, ga, message_bytes)
            comparable = {k: v for k, v in settings.items() if k != "topology"}
            if common_settings is None:
                common_settings = comparable
            if comparable != common_settings:
                raise ValueError("simulator settings changed across cases")
        a, b = (cases[k] for k in ("default", "dp_local"))
        if a["verification"]["network_callbacks"] != b["verification"]["network_callbacks"]:
            raise ValueError("placement changed number of physical network completions")
        earlier = a["critical_rank"]["rs_issue_ns"] - b["critical_rank"]["rs_issue_ns"]
        shorter = a["critical_rank"]["rs_to_finish_ns"] - b["critical_rank"]["rs_to_finish_ns"]
        cases["reductions_ns"] = {
            "jct": a["verification"]["jct_ns"] - b["verification"]["jct_ns"],
            "before_critical_rank_dp": earlier, "critical_rank_dp_and_drain": shorter,
            "rs_at_critical_stage": a["stage_dp"][a["critical_rank"]["stage"]]["rs_duration_ns"] -
                                    b["stage_dp"][b["critical_rank"]["stage"]]["rs_duration_ns"],
            "ag_at_critical_stage": a["stage_dp"][a["critical_rank"]["stage"]]["ag_duration_ns"] -
                                    b["stage_dp"][b["critical_rank"]["stage"]]["ag_duration_ns"],
        }
        if cases["reductions_ns"]["jct"] != earlier + shorter:
            raise ValueError("JCT decomposition does not reconcile")
        results[name] = cases
    return {"workload": str(profile.resolve()), "workload_sha256": hashlib.sha256(profile.read_bytes()).hexdigest(),
            "settings": common_settings, "time_unit": "ns", "topologies": results}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("root", type=Path)
    parser.add_argument("profile", type=Path)
    parser.add_argument("--topologies", nargs="+", default=["HPN", "ROFT"])
    args = parser.parse_args()
    print(json.dumps(compare(args.root, args.profile, args.topologies), indent=2))


if __name__ == "__main__":
    main()
