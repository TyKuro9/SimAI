#!/usr/bin/env python3
"""Run rail-aligned AG/AR and unrestricted A2A on six 256-GPU topologies."""

from __future__ import annotations

import argparse
import csv
import json
import math
import re
import subprocess
import sys
from concurrent.futures import Future, ThreadPoolExecutor, as_completed
from dataclasses import asdict
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional, Sequence


ROOT = Path(__file__).resolve().parents[1]
SCRIPTS_DIR = ROOT / "scripts"
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

from scripts.check_switch_throughput import (  # noqa: E402
    bandwidth_to_gbps,
    summarize_topology,
)
from scripts.fault_tolerance_experiments import parse_topology  # noqa: E402
from scripts.generate_collective_workloads import (  # noqa: E402
    WorkloadRecord,
    generate_workloads,
    parse_byte_size,
    write_manifest,
)
from scripts.run_ns3_ecmp_spray_256 import TOPOLOGIES  # noqa: E402


SMOKE_TOPOLOGIES = ("P2R", "Zcube", "HPN", "DeepSeek", "Meta", "ROFT")
SMOKE_COLLECTIVES = ("AG", "AR", "A2A")
DEFAULT_OUTPUT = (
    ROOT
    / "experiments"
    / "ns3_spray"
    / "collective_256_ag_ar_rail32_a2a_64_tensor64MiB_20260820"
)
DEFAULT_BINARY = ROOT / "bin" / "SimAI_simulator"
RUNNER = ROOT / "scripts" / "run_ns3_ecmp_spray_256.py"

FLOW_ACCOUNTING_RE = re.compile(
    r"\[NS3 flow accounting\] "
    r"receiver_notifications=(?P<receiver_notifications>\d+) "
    r"receiver_callbacks=(?P<receiver_callbacks>\d+) "
    r"sender_callbacks=(?P<sender_callbacks>\d+) "
    r"sender_active=(?P<sender_active>\d+) "
    r"receiver_active=(?P<receiver_active>\d+) "
    r"receiver_waiting=(?P<receiver_waiting>\d+) "
    r"recv_pending=(?P<recv_pending>\d+) "
    r"expected_pending=(?P<expected_pending>\d+)"
)
ROUTING_SUMMARY_RE = re.compile(
    r"\[NS3 ROUTING SUMMARY\].*"
    r"pending_contexts=(?P<pending_contexts>\d+) "
    r"pending_dynamic_plans=(?P<pending_dynamic_plans>\d+) "
    r"pending_send_callbacks=(?P<pending_send_callbacks>\d+) "
    r"pending_recv_callbacks=(?P<pending_recv_callbacks>\d+)"
)
FORBIDDEN_LOG_PATTERNS = {
    "flow_map_invalid": re.compile(r"flow map invalid", re.IGNORECASE),
    "headroom_full": re.compile(r"headroom full", re.IGNORECASE),
    "wall_watchdog": re.compile(r"wall watchdog", re.IGNORECASE),
}


def audit_topology(name: str, path: Path, switch_limit_gbps: float) -> dict[str, object]:
    topology = parse_topology(path)
    if topology.gpu_count != 256:
        raise ValueError(f"{name}: expected 256 GPUs, found {topology.gpu_count}")
    if topology.gpus_per_server != 8:
        raise ValueError(
            f"{name}: expected 8 GPUs/server, found {topology.gpus_per_server}"
        )

    gpu_scaleout_gbps = {gpu: 0.0 for gpu in range(topology.gpu_count)}
    scaleout_delays: set[str] = set()
    nvlink_delays: set[str] = set()
    for link in topology.links:
        src_type = topology.node_type(link.src)
        dst_type = topology.node_type(link.dst)
        if {src_type, dst_type} == {"gpu", "switch"}:
            gpu = link.src if src_type == "gpu" else link.dst
            gpu_scaleout_gbps[gpu] += bandwidth_to_gbps(link.bandwidth)
            scaleout_delays.add(link.latency)
        elif {src_type, dst_type} == {"gpu", "nvswitch"}:
            nvlink_delays.add(link.latency)

    scaleout_values = sorted(set(gpu_scaleout_gbps.values()))
    if scaleout_values != [400.0]:
        raise ValueError(
            f"{name}: expected every GPU to have 400Gbps scale-out access, "
            f"found {scaleout_values}"
        )
    if scaleout_delays != {"0.005ms"}:
        raise ValueError(
            f"{name}: expected 0.005ms GPU scale-out links, found "
            f"{sorted(scaleout_delays)}"
        )
    if nvlink_delays != {"0.001ms"}:
        raise ValueError(
            f"{name}: expected 0.001ms GPU-NVSwitch links, found "
            f"{sorted(nvlink_delays)}"
        )

    switch_summary = summarize_topology(
        topology,
        limit_gbps=switch_limit_gbps,
    )
    if switch_summary["over_limit_count"]:
        raise ValueError(
            f"{name}: {switch_summary['over_limit_count']} switches exceed "
            f"{switch_limit_gbps:g}Gbps"
        )
    return {
        "topology": name,
        "path": str(path.resolve()),
        "gpu_type": topology.gpu_type,
        "gpu_count": topology.gpu_count,
        "gpus_per_server": topology.gpus_per_server,
        "gpu_scaleout_gbps": scaleout_values[0],
        "scaleout_delays": sorted(scaleout_delays),
        "nvlink_delays": sorted(nvlink_delays),
        "ordinary_switches": len(topology.ordinary_switch_ids),
        "switch_min_gbps": switch_summary["min_gbps"],
        "switch_mean_gbps": switch_summary["mean_gbps"],
        "switch_max_gbps": switch_summary["max_gbps"],
        "switch_limit_gbps": switch_limit_gbps,
    }


def read_summary(path: Path) -> Optional[dict[str, str]]:
    if not path.exists():
        return None
    with path.open(newline="") as input_file:
        rows = list(csv.DictReader(input_file))
    return rows[-1] if rows else None


def validate_completed_run(child: dict[str, str]) -> dict[str, object]:
    errors: list[str] = []
    try:
        jct_us = float(child.get("jct", "nan"))
    except ValueError:
        jct_us = math.nan
    if not math.isfinite(jct_us) or jct_us <= 0:
        errors.append("JCT is missing, non-finite, or non-positive")

    run_dir = Path(child.get("run_dir", ""))
    run_log = run_dir / "run.log"
    if not run_log.is_file():
        errors.append(f"missing run log: {run_log}")
        return {"verified": False, "verification_error": "; ".join(errors)}

    log_text = run_log.read_text(errors="replace")
    for name, pattern in FORBIDDEN_LOG_PATTERNS.items():
        if pattern.search(log_text):
            errors.append(f"forbidden log marker: {name}")

    flow_matches = list(FLOW_ACCOUNTING_RE.finditer(log_text))
    if not flow_matches:
        errors.append("missing NS3 flow accounting summary")
        flow_values: dict[str, int] = {}
    else:
        flow_values = {
            key: int(value) for key, value in flow_matches[-1].groupdict().items()
        }
        completed_counts = (
            flow_values["receiver_notifications"],
            flow_values["receiver_callbacks"],
            flow_values["sender_callbacks"],
        )
        if min(completed_counts) <= 0 or len(set(completed_counts)) != 1:
            errors.append(f"callback counts do not match: {completed_counts}")
        for key in (
            "sender_active",
            "receiver_active",
            "receiver_waiting",
            "recv_pending",
            "expected_pending",
        ):
            if flow_values[key] != 0:
                errors.append(f"{key}={flow_values[key]}")

    routing_matches = list(ROUTING_SUMMARY_RE.finditer(log_text))
    if not routing_matches:
        errors.append("missing NS3 routing summary")
        routing_values: dict[str, int] = {}
    else:
        routing_values = {
            key: int(value) for key, value in routing_matches[-1].groupdict().items()
        }
        for key, value in routing_values.items():
            if value != 0:
                errors.append(f"{key}={value}")

    return {
        "verified": not errors,
        "verification_error": "; ".join(errors),
        **flow_values,
        **routing_values,
    }


def build_case_command(
    *,
    binary: Path,
    workload: Path,
    output_dir: Path,
    topology: str,
    collective: str,
    threads: int,
    timeout: int,
    buffer_size_mib: int,
    bandwidth_monitor: bool = True,
    p2r_lane_workers: int = 4,
    p2r_lane_chunks: int = 4,
    p2r_lane_worker_min_mib: int = 2,
    switch_dlb_reserve_all_path_edges: bool = False,
) -> list[str]:
    command = [
        sys.executable,
        str(RUNNER),
        "--binary",
        str(binary),
        "--workload",
        str(workload),
        "--output-dir",
        str(output_dir),
        "--topologies",
        topology,
        "--policies",
        "spray_switch_dlb",
        "--threads",
        str(threads),
        "--timeout",
        str(timeout),
        "--buffer-size-mib",
        str(buffer_size_mib),
        "--pxn-policy",
        "fallback",
        "--packet-dlb-hop-aware",
        "--packet-dlb-out-of-order-completion",
        "--p2r-capacity-pairing",
        "--p2r-source-completion-aware",
        "--switch-dlb-global-makespan",
        "--switch-dlb-shared-source-ledger",
        "--direct-qp-launch",
        "--route-dump-grace-seconds",
        "2",
        "--jct-only",
    ]
    if bandwidth_monitor:
        command.extend(
            [
                "--bandwidth-monitor",
                "--bandwidth-monitor-interval-us",
                "50",
                "--bandwidth-monitor-end-us",
                "200000",
            ]
        )
    if switch_dlb_reserve_all_path_edges:
        command.append("--switch-dlb-reserve-all-path-edges")
    if topology == "P2R" and collective in {"AG", "AR"}:
        command.extend(
            [
                "--switch-dlb-lane-workers",
                str(p2r_lane_workers),
                "--switch-dlb-lane-chunks",
                str(p2r_lane_chunks),
                "--switch-dlb-lane-worker-min-mib",
                str(p2r_lane_worker_min_mib),
            ]
        )
    return command


def run_case(
    output_dir: Path,
    record: WorkloadRecord,
    topology: str,
    *,
    binary: Path,
    threads: int,
    timeout: int,
    buffer_size_mib: int,
    resume: bool,
) -> dict[str, object]:
    case_dir = output_dir / "runs" / record.collective / topology
    summary_path = case_dir / "summary.csv"
    previous = read_summary(summary_path)
    if resume and previous is not None and previous.get("status") == "success":
        verification = validate_completed_run(previous)
        if verification["verified"]:
            return case_row(
                record, topology, previous, resumed=True, verification=verification
            )

    case_dir.mkdir(parents=True, exist_ok=True)
    command = build_case_command(
        binary=binary,
        workload=Path(record.path),
        output_dir=case_dir,
        topology=topology,
        collective=record.collective,
        threads=threads,
        timeout=timeout,
        buffer_size_mib=buffer_size_mib,
        bandwidth_monitor=True,
    )
    (case_dir / "command.txt").write_text(" ".join(command) + "\n")
    with (case_dir / "driver.log").open("w") as log:
        completed = subprocess.run(
            command,
            cwd=ROOT,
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
        child["status"] = "verification_failed"
    return case_row(
        record, topology, child, resumed=False, verification=verification
    )


def case_row(
    record: WorkloadRecord,
    topology: str,
    child: dict[str, str],
    *,
    resumed: bool,
    verification: Optional[dict[str, object]] = None,
) -> dict[str, object]:
    row = {
        "collective": record.collective,
        "topology": topology,
        "mode": record.mode,
        "world_size": record.world_size,
        "group_size": record.group_size,
        "group_count": record.group_count,
        "requested_size_bytes": record.requested_size_bytes,
        "workload_size_bytes": record.workload_size_bytes,
        "per_peer_bytes": record.per_peer_bytes,
        "estimated_wire_bytes_per_rank": record.estimated_wire_bytes_per_rank,
        "communicator": record.communicator,
        "status": child.get("status", "missing"),
        "return_code": child.get("return_code", "missing"),
        "jct_us": child.get("jct", "missing"),
        "wall_seconds": child.get("wall_seconds", ""),
        "resumed": resumed,
        "workload": record.path,
        "run_dir": child.get("run_dir", ""),
    }
    if verification is not None:
        row.update(verification)
    return row


def write_csv(path: Path, rows: Sequence[dict[str, object]]) -> None:
    if not rows:
        path.write_text("")
        return
    fieldnames = list(rows[0])
    known = set(fieldnames)
    for row in rows[1:]:
        for field in row:
            if field not in known:
                fieldnames.append(field)
                known.add(field)
    with path.open("w", newline="") as output:
        writer = csv.DictWriter(output, fieldnames=fieldnames)
        writer.writeheader()
        writer.writerows(rows)


def display_jct(row: dict[str, object]) -> str:
    try:
        return f"{float(row['jct_us']):,.3f}"
    except (TypeError, ValueError):
        return "missing"


def write_report(
    path: Path,
    rows: Sequence[dict[str, object]],
    audits: Sequence[dict[str, object]],
) -> None:
    indexed = {
        (str(row["collective"]), str(row["topology"])): row for row in rows
    }
    lines = [
        "# 256-GPU AG/AR/A2A NS3 Results",
        "",
        "CCT is reported using the one-layer workload JCT as its proxy.",
        "AG/AR use rail-aligned DP groups; A2A uses unrestricted contiguous TP groups.",
        "Tensor size is the SimAI per-rank collective buffer; peer chunks are tensor_size/n.",
        "",
        "| Topology | AG JCT (us) | AR JCT (us) | A2A JCT (us) |",
        "|---|---:|---:|---:|",
    ]
    for topology in SMOKE_TOPOLOGIES:
        if not any(key[1] == topology for key in indexed):
            continue
        values = [
            display_jct(indexed.get((collective, topology), {"jct_us": "missing"}))
            for collective in SMOKE_COLLECTIVES
        ]
        lines.append(f"| {topology} | {values[0]} | {values[1]} | {values[2]} |")

    lines.extend(
        [
            "",
            "## Topology Audit",
            "",
            "| Topology | GPU type | GPU scale-out | Switches | Switch min/mean/max (Gbps) |",
            "|---|---|---:|---:|---:|",
        ]
    )
    for audit in audits:
        lines.append(
            f"| {audit['topology']} | {audit['gpu_type']} | "
            f"{float(audit['gpu_scaleout_gbps']):.0f} Gbps | "
            f"{audit['ordinary_switches']} | "
            f"{float(audit['switch_min_gbps']):.0f}/"
            f"{float(audit['switch_mean_gbps']):.0f}/"
            f"{float(audit['switch_max_gbps']):.0f} |"
        )
    path.write_text("\n".join(lines) + "\n")


def git_revision(path: Path) -> str:
    completed = subprocess.run(
        ["git", "rev-parse", "HEAD"],
        cwd=path,
        text=True,
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
        check=False,
    )
    return completed.stdout.strip() if completed.returncode == 0 else "unknown"


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output-dir", type=Path, default=DEFAULT_OUTPUT)
    parser.add_argument("--binary", type=Path, default=DEFAULT_BINARY)
    parser.add_argument("--topologies", nargs="+", choices=SMOKE_TOPOLOGIES, default=list(SMOKE_TOPOLOGIES))
    parser.add_argument("--collectives", nargs="+", choices=SMOKE_COLLECTIVES, default=list(SMOKE_COLLECTIVES))
    parser.add_argument("--ag-ar-group-size", type=int, default=32)
    parser.add_argument("--a2a-group-size", type=int, default=64)
    parser.add_argument("--tensor-size", type=parse_byte_size, default=64 << 20)
    parser.add_argument("--jobs", type=int, default=6)
    parser.add_argument("--threads", type=int, default=8)
    parser.add_argument("--timeout", type=int, default=7200)
    parser.add_argument("--buffer-size-mib", type=int, default=128)
    parser.add_argument("--switch-limit-gbps", type=float, default=12800.0)
    parser.add_argument("--no-resume", action="store_true")
    parser.add_argument("--audit-only", action="store_true")
    return parser


def main(argv: Optional[Sequence[str]] = None) -> int:
    args = build_parser().parse_args(argv)
    if args.jobs < 1 or args.threads < 1 or args.timeout < 1:
        raise SystemExit("jobs, threads, and timeout must be positive")
    output_dir = args.output_dir.resolve()
    binary = args.binary.resolve()
    if not binary.exists():
        raise SystemExit(f"missing simulator binary: {binary}")
    output_dir.mkdir(parents=True, exist_ok=True)

    audits = [
        audit_topology(name, TOPOLOGIES[name], args.switch_limit_gbps)
        for name in args.topologies
    ]
    (output_dir / "topology_audit.json").write_text(
        json.dumps(audits, indent=2, sort_keys=True) + "\n"
    )
    print(f"[AUDIT] {len(audits)} topologies passed", flush=True)

    records: list[WorkloadRecord] = []
    for collective in args.collectives:
        rail_aligned = collective in ("AG", "AR")
        records.extend(
            generate_workloads(
                output_dir / "workloads" / collective,
                (collective,),
                (args.tensor_size,),
                mode="tensor",
                world_size=256,
                group_size=(
                    args.ag_ar_group_size if rail_aligned else args.a2a_group_size
                ),
                placement="rail-aligned" if rail_aligned else "contiguous",
            )
        )
    write_manifest(output_dir / "workloads", records)
    experiment = {
        "created_utc": datetime.now(timezone.utc).isoformat(),
        "root_revision": git_revision(ROOT),
        "ns3_revision": git_revision(ROOT / "ns-3-alibabacloud"),
        "binary": str(binary),
        "topologies": args.topologies,
        "collectives": args.collectives,
        "ag_ar_group_size": args.ag_ar_group_size,
        "ag_ar_placement": "rail-aligned",
        "a2a_group_size": args.a2a_group_size,
        "a2a_placement": "contiguous-unrestricted",
        "tensor_size_bytes": args.tensor_size,
        "jobs": args.jobs,
        "threads_per_run": args.threads,
        "buffer_size_mib": args.buffer_size_mib,
        "switch_limit_gbps": args.switch_limit_gbps,
        "routing": "spray_switch_dlb/global_makespan/shared_source_ledger",
        "pxn_policy": "fallback",
        "workloads": [asdict(record) for record in records],
    }
    (output_dir / "experiment.json").write_text(
        json.dumps(experiment, indent=2, sort_keys=True) + "\n"
    )
    if args.audit_only:
        return 0

    futures: dict[Future[dict[str, object]], tuple[str, str]] = {}
    rows: list[dict[str, object]] = []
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
                )
                futures[future] = (record.collective, topology)
        for future in as_completed(futures):
            collective, topology = futures[future]
            try:
                row = future.result()
            except Exception as error:  # preserve other cases and report the failure
                row = {
                    "collective": collective,
                    "topology": topology,
                    "status": "driver_exception",
                    "return_code": "missing",
                    "jct_us": "missing",
                    "wall_seconds": "",
                    "error": str(error),
                }
            rows.append(row)
            rows.sort(
                key=lambda item: (
                    SMOKE_COLLECTIVES.index(str(item["collective"])),
                    SMOKE_TOPOLOGIES.index(str(item["topology"])),
                )
            )
            write_csv(output_dir / "summary.csv", rows)
            write_report(output_dir / "report.md", rows, audits)
            print(
                f"[DONE] collective={collective} topology={topology} "
                f"status={row['status']} jct_us={row['jct_us']}",
                flush=True,
            )

    successful = all(row.get("status") == "success" for row in rows)
    print(
        f"[SUMMARY] success={sum(row.get('status') == 'success' for row in rows)}/"
        f"{len(rows)} output={output_dir}",
        flush=True,
    )
    return 0 if successful else 1


if __name__ == "__main__":
    raise SystemExit(main())
