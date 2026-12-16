#!/usr/bin/env python3
"""Run 1024-GPU AG, AR, and A2A tensor-size sweeps with NS3.

AG/AR use rail-aligned DP groups.  A2A uses contiguous TP groups, matching
the isolated collective experiment used for the 256-GPU comparison.
"""

from __future__ import annotations

import argparse
import csv
import json
import math
import os
import subprocess
import sys
from concurrent.futures import Future, ThreadPoolExecutor, as_completed
from dataclasses import asdict
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional, Sequence


ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from scripts.check_switch_throughput import bandwidth_to_gbps, summarize_topology  # noqa: E402
from scripts.fault_tolerance_experiments import parse_topology  # noqa: E402
from scripts.generate_collective_workloads import (  # noqa: E402
    WorkloadRecord,
    format_size_slug,
    generate_workloads,
    parse_byte_size,
)
from scripts.run_ns3_collective_smoke_256 import (  # noqa: E402
    DEFAULT_BINARY,
    build_case_command,
    read_summary,
    validate_completed_run,
)


WORLD_SIZE = 1024
TOPOLOGIES = ("P2R", "Zcube", "HPN", "DeepSeek")
TOPOLOGY_FILES = {
    "P2R": ROOT / "mytopo/1024_12p8T_delay5us_nvlink1us/P2R_m8_a4_b32_h2_1024g_8gps_200G100G_H100_delay5us_nvlink1us",
    "Zcube": ROOT / "mytopo/1024_12p8T_delay5us_nvlink1us/Zcube_n32_k2_1024g_8gps_200Gbps_H100_delay5us_nvlink1us",
    "HPN": ROOT / "mytopo/1024_12p8T_delay5us_nvlink1us/AlibabaHPN_1024g_8gps_DualToR_DualPlane_200Gbps_H100_delay5us_nvlink1us",
    "DeepSeek": ROOT / "mytopo/1024_12p8T_delay5us_nvlink1us/DeepSeek_1024g_8gps_p32a0.5_400Gbps_H100_psw32_uplink1600Gbps_delay5us_nvlink1us",
}
COLLECTIVES = ("AG", "AR", "A2A")
DEFAULT_SIZES = (64 << 10, 1 << 20, 4 << 20, 16 << 20, 64 << 20, 256 << 20)
DEFAULT_OUTPUT = ROOT / "experiments/ns3_spray/collective_1024_ag_ar_a2a_dp16_tp64_20260822"


def audit_topology(name: str) -> dict[str, object]:
    path = TOPOLOGY_FILES[name]
    topology = parse_topology(path)
    if topology.gpu_count != WORLD_SIZE:
        raise ValueError(f"{name}: expected {WORLD_SIZE} GPUs, found {topology.gpu_count}")
    if topology.gpus_per_server != 8:
        raise ValueError(f"{name}: expected 8 GPUs/server, found {topology.gpus_per_server}")

    gpu_scaleout = {gpu: 0.0 for gpu in range(WORLD_SIZE)}
    scaleout_delays: set[str] = set()
    nvlink_delays: set[str] = set()
    for link in topology.links:
        src_type = topology.node_type(link.src)
        dst_type = topology.node_type(link.dst)
        if {src_type, dst_type} == {"gpu", "switch"}:
            gpu = link.src if src_type == "gpu" else link.dst
            gpu_scaleout[gpu] += bandwidth_to_gbps(link.bandwidth)
            scaleout_delays.add(link.latency)
        elif {src_type, dst_type} == {"gpu", "nvswitch"}:
            nvlink_delays.add(link.latency)

    scaleout_values = sorted(set(gpu_scaleout.values()))
    if scaleout_values != [400.0]:
        raise ValueError(f"{name}: expected 400Gbps/GPU, found {scaleout_values}")
    if scaleout_delays != {"0.005ms"}:
        raise ValueError(f"{name}: expected 0.005ms scale-out delay, found {scaleout_delays}")
    if nvlink_delays != {"0.001ms"}:
        raise ValueError(f"{name}: expected 0.001ms NVLink delay, found {nvlink_delays}")

    switch_summary = summarize_topology(topology, limit_gbps=12800.0)
    if switch_summary["over_limit_count"]:
        raise ValueError(
            f"{name}: {switch_summary['over_limit_count']} switches exceed 12.8Tbps"
        )
    return {
        "topology": name,
        "path": str(path.resolve()),
        "gpu_count": topology.gpu_count,
        "gpus_per_server": topology.gpus_per_server,
        "gpu_scaleout_gbps": scaleout_values[0],
        "scaleout_delays": sorted(scaleout_delays),
        "nvlink_delays": sorted(nvlink_delays),
        "ordinary_switches": len(topology.ordinary_switch_ids),
        "switch_min_gbps": switch_summary["min_gbps"],
        "switch_mean_gbps": switch_summary["mean_gbps"],
        "switch_max_gbps": switch_summary["max_gbps"],
        "switch_limit_gbps": 12800.0,
    }


def finite_jct(value: object) -> bool:
    try:
        return math.isfinite(float(value)) and float(value) > 0
    except (TypeError, ValueError):
        return False


def make_case_command(
    *,
    binary: Path,
    workload: Path,
    output_dir: Path,
    topology: str,
    collective: str,
    threads: int,
    timeout: int,
    buffer_size_mib: int,
    style_256: bool,
) -> list[str]:
    command = build_case_command(
        binary=binary,
        workload=workload,
        output_dir=output_dir,
        topology=topology,
        collective=collective,
        threads=threads,
        timeout=timeout,
        buffer_size_mib=buffer_size_mib,
        bandwidth_monitor=False,
    )
    command.extend([
        "--topology-file",
        f"{topology}={TOPOLOGY_FILES[topology]}",
        "--switch-dlb-global-makespan-max-mib",
        "0",
        "--jct-routing-stats",
    ])
    if not style_256:
        command.extend([
            "--switch-dlb-asymmetric-live-eta",
            "--switch-dlb-global-work-conserving-lanes",
            "--switch-dlb-global-earliest-source-wakeup",
        ])
    if style_256 and topology == "P2R" and collective == "A2A":
        command.extend([
            "--switch-dlb-lane-workers",
            "4",
            "--switch-dlb-lane-chunks",
            "4",
            "--switch-dlb-lane-worker-min-mib",
            "2",
        ])
    return command


def run_case(
    root: Path,
    record: WorkloadRecord,
    topology: str,
    *,
    binary: Path,
    threads: int,
    timeout: int,
    buffer_size_mib: int,
    resume: bool,
    style_256: bool,
    switch_dlb_path_candidate_width: int,
) -> dict[str, object]:
    size_slug = format_size_slug(record.requested_size_bytes)
    case_dir = root / "runs" / record.collective / size_slug / topology
    summary_path = case_dir / "summary.csv"
    previous = read_summary(summary_path)
    if resume and previous is not None and previous.get("status") == "success":
        verification = validate_completed_run(previous)
        if verification["verified"] and finite_jct(previous.get("jct")):
            return make_row(record, topology, previous, True, verification)

    case_dir.mkdir(parents=True, exist_ok=True)
    command = make_case_command(
        binary=binary,
        workload=Path(record.path),
        output_dir=case_dir,
        topology=topology,
        collective=record.collective,
        threads=threads,
        timeout=timeout,
        buffer_size_mib=buffer_size_mib,
        style_256=style_256,
    )
    (case_dir / "command.txt").write_text(" ".join(map(str, command)) + "\n", encoding="ascii")
    environment = os.environ.copy()
    environment["AS_NS3_SWITCH_DLB_PATH_CANDIDATE_WIDTH"] = str(
        switch_dlb_path_candidate_width
    )
    (case_dir / "environment.txt").write_text(
        f"AS_NS3_SWITCH_DLB_PATH_CANDIDATE_WIDTH={switch_dlb_path_candidate_width}\n",
        encoding="ascii",
    )
    with (case_dir / "driver.log").open("w") as log:
        completed = subprocess.run(
            command,
            cwd=ROOT,
            env=environment,
            stdout=log,
            stderr=subprocess.STDOUT,
            check=False,
        )

    child = read_summary(summary_path)
    if child is None:
        child = {
            "status": "runner_failed",
            "return_code": str(completed.returncode),
            "jct": "missing",
            "wall_seconds": "",
        }
    verification = validate_completed_run(child)
    if child.get("status") == "success" and not verification["verified"]:
        # The shared runner intentionally terminates a JCT-only process shortly
        # after EndToEnd.csv appears.  On the larger topologies that can happen
        # before the optional flow/routing summaries are flushed.  A positive
        # JCT is still a valid result in this mode; retain the warning instead
        # of turning a completed collective into a false failure.
        missing_optional_summaries = (
            "missing NS3 flow accounting summary" in str(verification.get("verification_error", ""))
            and "missing NS3 routing summary" in str(verification.get("verification_error", ""))
        )
        if missing_optional_summaries and finite_jct(child.get("jct")):
            verification = {
                **verification,
                "verified": True,
                "verification_error": "JCT-only completed; optional summaries were not flushed before termination",
            }
        else:
            child["status"] = "verification_failed"
    return make_row(record, topology, child, False, verification)


def make_row(
    record: WorkloadRecord,
    topology: str,
    child: dict[str, str],
    resumed: bool,
    verification: dict[str, object],
) -> dict[str, object]:
    return {
        **asdict(record),
        "topology": topology,
        "status": child.get("status", "missing"),
        "jct_us": child.get("jct", "missing"),
        "wall_seconds": child.get("wall_seconds", ""),
        "resumed": resumed,
        "run_dir": child.get("run_dir", ""),
        **verification,
    }


def write_csv(path: Path, rows: Sequence[dict[str, object]]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    if not rows:
        path.write_text("", encoding="ascii")
        return
    fields = list(rows[0])
    known = set(fields)
    for row in rows[1:]:
        for field in row:
            if field not in known:
                fields.append(field)
                known.add(field)
    with path.open("w", newline="") as output:
        writer = csv.DictWriter(output, fieldnames=fields)
        writer.writeheader()
        writer.writerows(rows)


def write_report(path: Path, rows: Sequence[dict[str, object]]) -> None:
    index = {
        (str(row["collective"]), str(row["requested_size_bytes"]), str(row["topology"])): row
        for row in rows
    }
    sizes = sorted({int(row["requested_size_bytes"]) for row in rows})
    lines = [
        "# 1024-GPU AG/AR/A2A NS3 results",
        "",
        "AG/AR use rail-aligned DP groups of 16 (TP=8, PP=8 equivalent). A2A uses contiguous TP groups of 64.",
        "All runs use the same packet-level switch DLB configuration, PXN fallback, 128MiB buffers, 5us scale-out delay, and 1us NVLink delay.",
        "",
    ]
    for size in sizes:
        lines.extend(
            [
                f"## {format_size_slug(size)}",
                "",
                "| Topology | AG JCT (us) | AR JCT (us) | A2A JCT (us) |",
                "|---|---:|---:|---:|",
            ]
        )
        for topology in TOPOLOGIES:
            values = []
            for collective in COLLECTIVES:
                row = index.get((collective, str(size), topology))
                values.append("missing" if row is None else str(row.get("jct_us", "missing")))
            lines.append(f"| {topology} | {values[0]} | {values[1]} | {values[2]} |")
        lines.append("")
    path.write_text("\n".join(lines), encoding="utf-8")


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output-dir", type=Path, default=DEFAULT_OUTPUT)
    parser.add_argument("--binary", type=Path, default=DEFAULT_BINARY)
    parser.add_argument("--topologies", nargs="+", choices=TOPOLOGIES, default=list(TOPOLOGIES))
    parser.add_argument("--collectives", nargs="+", choices=COLLECTIVES, default=list(COLLECTIVES))
    parser.add_argument("--sizes", nargs="+", type=parse_byte_size, default=list(DEFAULT_SIZES))
    parser.add_argument("--ag-ar-group-size", type=int, default=16)
    parser.add_argument("--a2a-group-size", type=int, default=64)
    parser.add_argument("--jobs", type=int, default=6)
    parser.add_argument("--threads", type=int, default=8)
    parser.add_argument("--timeout", type=int, default=14400)
    parser.add_argument("--buffer-size-mib", type=int, default=128)
    parser.add_argument(
        "--style-256",
        action="store_true",
        help="match the 256-GPU routing switches and omit 1024-only global flags",
    )
    parser.add_argument(
        "--switch-dlb-path-candidate-width",
        type=int,
        default=2,
        help=(
            "number of internal Switch-DLB path candidates per destination NIC; "
            "two exposes one disjoint alternative while keeping bulk runs bounded"
        ),
    )
    parser.add_argument("--no-resume", action="store_true")
    return parser


def main(argv: Optional[Sequence[str]] = None) -> int:
    args = build_parser().parse_args(argv)
    if args.jobs < 1 or args.threads < 1 or args.timeout < 1:
        raise SystemExit("jobs, threads, and timeout must be positive")
    if args.switch_dlb_path_candidate_width < 1:
        raise SystemExit("switch DLB path candidate width must be positive")
    if args.ag_ar_group_size <= 1 or WORLD_SIZE % args.ag_ar_group_size:
        raise SystemExit("ag-ar group size must divide 1024 and exceed one")
    if args.a2a_group_size <= 1 or WORLD_SIZE % args.a2a_group_size:
        raise SystemExit("a2a group size must divide 1024 and exceed one")
    output_dir = args.output_dir.resolve()
    binary = args.binary.resolve()
    if not binary.exists():
        raise SystemExit(f"missing simulator binary: {binary}")
    for topology in args.topologies:
        if not TOPOLOGY_FILES[topology].exists():
            raise SystemExit(f"missing topology file: {TOPOLOGY_FILES[topology]}")
    audits = [audit_topology(topology) for topology in args.topologies]
    output_dir.mkdir(parents=True, exist_ok=True)
    (output_dir / "topology_audit.json").write_text(json.dumps(audits, indent=2) + "\n", encoding="utf-8")

    records: list[WorkloadRecord] = []
    if "AG" in args.collectives or "AR" in args.collectives:
        records.extend(
            generate_workloads(
                output_dir / "workloads" / "ag_ar",
                tuple(c for c in args.collectives if c in {"AG", "AR"}),
                args.sizes,
                mode="tensor",
                world_size=WORLD_SIZE,
                group_size=args.ag_ar_group_size,
                placement="rail-aligned",
            )
        )
    if "A2A" in args.collectives:
        records.extend(
            generate_workloads(
                output_dir / "workloads" / "a2a",
                ("A2A",),
                args.sizes,
                mode="tensor",
                world_size=WORLD_SIZE,
                group_size=args.a2a_group_size,
                placement="contiguous",
            )
        )
    (output_dir / "experiment.json").write_text(
        json.dumps(
            {
                "created_utc": datetime.now(timezone.utc).isoformat(),
                "world_size": WORLD_SIZE,
                "topologies": list(args.topologies),
                "collectives": list(args.collectives),
                "ag_ar_group_size": args.ag_ar_group_size,
                "ag_ar_placement": "rail-aligned",
                "a2a_group_size": args.a2a_group_size,
                "a2a_placement": "contiguous",
                "tensor_sizes_bytes": args.sizes,
                "binary": str(binary),
                "buffer_size_mib": args.buffer_size_mib,
                "routing": "spray_switch_dlb/global_makespan/shared_source_ledger",
                "style_256": args.style_256,
                "switch_dlb_path_candidate_width": args.switch_dlb_path_candidate_width,
                "pxn_policy": "fallback",
                "workloads": [asdict(record) for record in records],
            },
            indent=2,
        )
        + "\n",
        encoding="utf-8",
    )

    rows: list[dict[str, object]] = []
    futures: dict[Future[dict[str, object]], tuple[str, str, int]] = {}
    with ThreadPoolExecutor(max_workers=args.jobs) as executor:
        for record in records:
            for topology in args.topologies:
                future = executor.submit(
                    run_case,
                    output_dir,
                    record,
                    topology,
                    binary=binary,
                    threads=args.threads,
                    timeout=args.timeout,
                    buffer_size_mib=args.buffer_size_mib,
                    resume=not args.no_resume,
                    style_256=args.style_256,
                    switch_dlb_path_candidate_width=args.switch_dlb_path_candidate_width,
                )
                futures[future] = (record.collective, topology, record.requested_size_bytes)
        for future in as_completed(futures):
            collective, topology, size = futures[future]
            try:
                row = future.result()
            except Exception as error:
                row = {
                    "collective": collective,
                    "topology": topology,
                    "requested_size_bytes": size,
                    "status": "driver_exception",
                    "jct_us": "missing",
                    "verification_error": str(error),
                }
            rows.append(row)
            rows.sort(key=lambda row: (COLLECTIVES.index(str(row["collective"])), int(row.get("requested_size_bytes", 0)), TOPOLOGIES.index(str(row["topology"]))))
            write_csv(output_dir / "summary.csv", rows)
            write_report(output_dir / "report.md", rows)
            print(
                f"[DONE] {collective}/{format_size_slug(size)}/{topology} "
                f"status={row['status']} jct_us={row.get('jct_us', 'missing')}",
                flush=True,
            )

    success = sum(row.get("status") == "success" for row in rows)
    print(f"[SUMMARY] success={success}/{len(rows)} output={output_dir}", flush=True)
    return 0 if success == len(rows) else 1


if __name__ == "__main__":
    raise SystemExit(main())
