#!/usr/bin/env python3
"""Run small end-to-end PP correctness controls, not topology performance claims."""

import argparse
import csv
import json
import os
import subprocess
import sys
from dataclasses import replace
from pathlib import Path

from fault_tolerance_experiments import parse_topology, write_topology
from run_ns3_ecmp_spray_256 import TOPOLOGIES
from validate_pp_trace import validate
from prepare_pp_workload import annotate

ROOT = Path(__file__).resolve().parents[1]
CASES = ("pp_only", "pp_single_thread", "pp_gpipe", "pp_delay10", "pp_payload1mib", "pp_ga12",
         "pp_ga1", "pp_zero_compute", "pp_payload3mib_ga1", "pp1", "mixed", "mixed_pp1",
         "mixed_async_dp", "mixed_tp_singleton", "mixed_dp_singleton",
         "mixed_ep_singleton", "mixed_ep_singleton_noop", "mixed_ep_dp_singleton",
         "mixed_ep", "mixed_ep_folded", "legacy",
         "legacy_reference", "dense22b_ga6_cap64k")


def workload(case):
    if case == "dense22b_ga6_cap64k":
        source = ROOT / "my_workloads/H100-gpt_22B-world_size256-tp8-pp8-ep1-gbs24-mbs1-seq2048-MOE-False-GEMM-False-flash_attn-True-GA6.txt"
        lines = source.read_text().splitlines()
        header = lines[0].split()
        header[header.index("pp_comm:") + 1] = "65536"
        rows = [line.split() for line in lines[2:]]
        for row in rows:
            for column in (4, 7, 10):
                row[column] = str(min(int(row[column]), 65536))
        text = "\n".join([" ".join(header), lines[1], *(" ".join(row) for row in rows)]) + "\n"
        converted, _ = annotate(text)
        return converted, 6, 8, 65536
    ga = {"pp_ga1": 1, "pp_zero_compute": 1, "pp_payload3mib_ga1": 1, "pp_ga12": 12}.get(case, 3)
    pp = {"pp1": 1, "mixed_pp1": 1, "mixed_dp_singleton": 32}.get(case, 8)
    tp = 1 if case == "mixed_tp_singleton" else 8
    ep = {"mixed_ep_folded": 8, "mixed_ep": 4, "mixed_ep_dp_singleton": 4}.get(case, 1)
    payload = {"pp_payload3mib_ga1": 3 << 20, "pp_payload1mib": 1 << 20}.get(case, 16384)
    if pp == 1:
        payload = 0
    rows = []
    mixed = case.startswith("mixed") or case.startswith("legacy")
    if mixed:
        rows.extend([
            "grad_gather -1 1 NONE 0 1 NONE 0 1 ALLGATHER 65536 100",
            "grad_param_comm -1 1 NONE 0 1 NONE 0 1 REDUCESCATTER 65536 100",
            "grad_param_compute -1 1 NONE 0 10000 NONE 0 1 NONE 0 100",
        ])
        if case in ("mixed_ep_folded", "mixed_ep_dp_singleton"):
            rows.append("expert_grad_gather -1 1 NONE 0 1 NONE 0 1 ALLGATHER_DP_EP 65536 100")
    ranges = []
    for mb in range(ga):
        start = len(rows)
        comm = "ALLREDUCE" if mixed else "NONE"
        size = 16384 if mixed else 0
        rows.append(f"embedding_layer -1 10000 {comm} {size} 10000 {comm} {size} 1000 NONE 0 100")
        if case.startswith("mixed_ep"):
            expert = "NONE 0" if case == "mixed_ep_singleton_noop" else "ALLTOALL_EP 16384"
            rows.append(f"expert_dispatch -1 10000 {expert} 10000 {expert} 1000 NONE 0 100")
        wg = "ALLREDUCE 65536" if case == "mixed_async_dp" else "NONE 0"
        rows.append(f"final_column -1 10000 NONE 0 10000 NONE 0 1000 {wg} 100")
        ranges.append(f"{start}-{len(rows) - 1}")
    if case == "pp_zero_compute":
        for i, text in enumerate(rows):
            row = text.split()
            for column in (2, 5, 8):
                row[column] = "0"
            rows[i] = " ".join(row)
    header = (f"HYBRID_TRANSFORMER_FWD_IN_BCKWD model_parallel_NPU_group: {tp} ep: {ep} "
              f"pp: {pp} vpp: 1 ga: {ga} all_gpus: 256 checkpoints: 0 "
              f"checkpoint_initiates: 0 pp_comm: {payload}")
    if not case.startswith("legacy"):
        schedule = "gpipe" if case == "pp_gpipe" else "1f1b"
        header += f" pp_schedule: {schedule} pp_microbatch_ranges: {','.join(ranges)}"
    return "\n".join([header, str(len(rows)), *rows]) + "\n", ga, pp, payload


def run_case(case, output, binary, reference, threads=8, dense_timeout=2400):
    directory = output / case
    if directory.exists():
        raise ValueError(f"refusing to overwrite an existing validation case: {directory}")
    directory.mkdir(parents=True)
    text, ga, pp, payload = workload(case)
    path = directory / "workload.txt"
    path.write_text(text)
    topology = TOPOLOGIES["Zcube"]
    if case == "pp_delay10":
        parsed = parse_topology(topology)
        changed = []
        for link in parsed.links:
            if parsed.is_inter_server_link(link):
                raw = f"{link.src} {link.dst} {link.bandwidth} 0.010ms {link.error_rate}"
                changed.append(replace(link, latency="0.010ms", raw=raw))
            else:
                changed.append(link)
        topology = directory / "zcube_delay10us.txt"
        write_topology(replace(parsed, links=changed), set(), topology)
    selected_binary = reference if case == "legacy_reference" else binary
    if selected_binary is None:
        raise ValueError("legacy_reference requires --reference-binary")
    command = [sys.executable, str(ROOT / "scripts/run_ns3_ecmp_spray_256.py"),
               "--binary", str(selected_binary), "--workload", str(path),
               "--output-dir", str(directory / "run"), "--topologies", "Zcube",
               "--topology-file", f"Zcube={topology}", "--policies", "spray_switch_dlb",
               "--threads", "1" if case == "pp_single_thread" else str(threads),
               "--buffer-size-mib", "128", "--jct-only", "--timeout", str(dense_timeout) if case == "dense22b_ga6_cap64k" else "180",
               "--route-dump-grace-seconds", "1", "--communicator-gate-summary"]
    environment = {**os.environ, "AS_PP_TRACE": "1", "AS_REPEAT_LAYER_CACHE": "0",
                   "AS_NS3_WALL_WATCHDOG_SECONDS": "90"}
    (directory / "command.json").write_text(json.dumps(command, indent=2) + "\n")
    with (directory / "runner.log").open("w") as log:
        subprocess.run(command, cwd=ROOT, env=environment, stdout=log,
                       stderr=subprocess.STDOUT, timeout=dense_timeout + 30 if case == "dense22b_ga6_cap64k" else 210, check=True)
    run_dir = directory / "run/Zcube/spray_switch_dlb"
    if case.startswith("legacy"):
        with (directory / "run/summary.csv").open() as stream:
            record = list(csv.DictReader(stream))[-1]
        if record["status"] != "success":
            raise ValueError(f"legacy run failed: {record}")
        if list(run_dir.glob("pp_trace_rank*.csv")):
            raise ValueError("legacy workload unexpectedly enabled PP")
        result = {"verified": True, "jct_ns": round(float(record["jct"]) * 1000)}
    else:
        header = text.splitlines()[0].split()
        tp = int(header[header.index("model_parallel_NPU_group:") + 1])
        result = validate(run_dir, 256, tp, pp, ga, payload,
                          schedule="gpipe" if case == "pp_gpipe" else "1f1b", profile=path)
        expected_compute = sum(int(row.split()[column])
                               for row in text.splitlines()[2:]
                               for column in (2, 5, 8))
        if (result["min_rank_compute_ticks"], result["max_rank_compute_ticks"]) != (expected_compute, expected_compute):
            raise ValueError("PP changed the workload's computation budget")
    result["case"] = case
    (directory / "validation.json").write_text(json.dumps(result, indent=2) + "\n")
    print(json.dumps(result), flush=True)
    return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--cases", nargs="+", choices=CASES,
                        default=[case for case in CASES if case != "legacy_reference"])
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--binary", type=Path, default=ROOT / "bin/SimAI_simulator")
    parser.add_argument("--reference-binary", type=Path)
    parser.add_argument("--threads", type=int, default=8)
    parser.add_argument("--dense-timeout", type=int, default=2400)
    args = parser.parse_args()
    args.output = args.output.resolve()
    results = [run_case(case, args.output, args.binary.resolve(), args.reference_binary,
                        args.threads, args.dense_timeout)
               for case in args.cases]
    (args.output / "summary.json").write_text(json.dumps(results, indent=2) + "\n")


if __name__ == "__main__":
    main()
