#!/usr/bin/env python3
"""Sweep the number of fixed-size rail-aligned AG/AR collectives on 256 GPUs."""

from __future__ import annotations

import argparse
import csv
import json
import subprocess
import sys
from concurrent.futures import Future, ThreadPoolExecutor, as_completed
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional, Sequence


ROOT = Path(__file__).resolve().parents[1]
SCRIPTS_DIR = ROOT / "scripts"
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

from scripts.generate_collective_workloads import (  # noqa: E402
    format_size_slug,
    parse_byte_size,
    workload_parameters,
)
from scripts.run_ns3_collective_smoke_256 import (  # noqa: E402
    DEFAULT_BINARY,
    SMOKE_TOPOLOGIES,
    audit_topology,
    build_case_command,
    read_summary,
    validate_completed_run,
)
from scripts.run_ns3_ecmp_spray_256 import TOPOLOGIES  # noqa: E402


COLLECTIVES = ("AG", "AR")
SCHEDULES = ("serial", "parallel")
DEFAULT_OUTPUT = (
    ROOT
    / "experiments"
    / "ns3_spray"
    / "collective_count_sweep_256_tensor64MiB_20260821"
)


@dataclass(frozen=True)
class CountWorkloadRecord:
    collective: str
    schedule: str
    count: int
    world_size: int
    group_size: int
    group_count: int
    tensor_size_bytes: int
    workload_size_bytes: int
    per_peer_bytes: int
    estimated_wire_bytes_per_rank_per_collective: int
    estimated_wire_bytes_per_rank_total: int
    communicator: str
    path: str


def workload_text(
    collective: str,
    schedule: str,
    count: int,
    *,
    world_size: int,
    group_size: int,
    workload_size_bytes: int,
    tp: int,
    pp: int,
    ep: int,
) -> str:
    header = (
        "HYBRID_TRANSFORMER_FWD_IN_BCKWD "
        f"model_parallel_NPU_group: {tp} ep: {ep} pp: {pp} vpp: 1 ga: 1 "
        f"all_gpus: {world_size} checkpoints: 0 checkpoint_initiates: 0 "
        "pp_comm: 0"
    )
    operation = "ALLGATHER" if collective == "AG" else "ALLREDUCE"
    rows = []
    for index in range(count):
        instance = 0 if schedule == "serial" else index
        rows.append(
            f"synthetic_{collective.lower()}_count{count}_{index}\t-1\t"
            "1\tNONE\t0\t1\tNONE\t0\t"
            f"1\t{operation}#{instance}\t{workload_size_bytes}\t100"
        )
    return f"{header}\n{count}\n" + "\n".join(rows) + "\n"


def generate_records(
    output_dir: Path,
    *,
    collectives: Sequence[str],
    schedules: Sequence[str],
    counts: Sequence[int],
    tensor_size_bytes: int,
    group_size: int,
) -> list[CountWorkloadRecord]:
    output_dir.mkdir(parents=True, exist_ok=True)
    records: list[CountWorkloadRecord] = []
    for collective in collectives:
        workload_size, per_peer, wire_bytes, tp, pp, ep = workload_parameters(
            collective,
            "tensor",
            256,
            group_size,
            tensor_size_bytes,
            placement="rail-aligned",
        )
        for schedule in schedules:
            for count in counts:
                path = (
                    output_dir
                    / collective
                    / schedule
                    / (
                        f"synthetic_{collective.lower()}_world256_n{group_size}_"
                        f"tensor{format_size_slug(tensor_size_bytes)}_"
                        f"count{count}_{schedule}.txt"
                    )
                )
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text(
                    workload_text(
                        collective,
                        schedule,
                        count,
                        world_size=256,
                        group_size=group_size,
                        workload_size_bytes=workload_size,
                        tp=tp,
                        pp=pp,
                        ep=ep,
                    )
                )
                records.append(
                    CountWorkloadRecord(
                        collective=collective,
                        schedule=schedule,
                        count=count,
                        world_size=256,
                        group_size=group_size,
                        group_count=256 // group_size,
                        tensor_size_bytes=tensor_size_bytes,
                        workload_size_bytes=workload_size,
                        per_peer_bytes=per_peer,
                        estimated_wire_bytes_per_rank_per_collective=wire_bytes,
                        estimated_wire_bytes_per_rank_total=wire_bytes * count,
                        communicator="DP",
                        path=str(path.resolve()),
                    )
                )
    manifest = [asdict(record) for record in records]
    (output_dir / "manifest.json").write_text(
        json.dumps(manifest, indent=2, sort_keys=True) + "\n"
    )
    return records


def run_case(
    output_dir: Path,
    record: CountWorkloadRecord,
    topology: str,
    *,
    binary: Path,
    threads: int,
    timeout: int,
    buffer_size_mib: int,
    resume: bool,
) -> dict[str, object]:
    case_dir = (
        output_dir
        / "runs"
        / record.collective
        / record.schedule
        / f"count_{record.count}"
        / topology
    )
    summary_path = case_dir / "summary.csv"
    child = read_summary(summary_path)
    resumed = False
    if resume and child is not None and child.get("status") == "success":
        verification = validate_completed_run(child)
        if verification["verified"]:
            resumed = True
            return case_row(record, topology, child, resumed, verification)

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
        bandwidth_monitor=False,
    )
    command.append("--communicator-gate-summary")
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
    return case_row(record, topology, child, resumed, verification)


def case_row(
    record: CountWorkloadRecord,
    topology: str,
    child: dict[str, str],
    resumed: bool,
    verification: dict[str, object],
) -> dict[str, object]:
    return {
        **asdict(record),
        "topology": topology,
        "status": child.get("status", "missing"),
        "return_code": child.get("return_code", "missing"),
        "jct_us": child.get("jct", "missing"),
        "wall_seconds": child.get("wall_seconds", ""),
        "resumed": resumed,
        "run_dir": child.get("run_dir", ""),
        **verification,
    }


def write_csv(path: Path, rows: Sequence[dict[str, object]]) -> None:
    if not rows:
        path.write_text("")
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
    lines = [
        "# 256-GPU Fixed-Size Collective Count Sweep",
        "",
        "Each AG/AR collective uses a 64 MiB tensor and a rail-aligned DP group of 32 GPUs.",
        "`serial` reuses one communicator; `parallel` uses one communicator instance per collective.",
        "",
        "| Collective | Schedule | Count | Topology | JCT (us) | Status |",
        "|---|---|---:|---|---:|---|",
    ]
    ordering = {name: index for index, name in enumerate(SMOKE_TOPOLOGIES)}
    for row in sorted(
        rows,
        key=lambda value: (
            str(value["collective"]),
            str(value["schedule"]),
            int(value["count"]),
            ordering[str(value["topology"])],
        ),
    ):
        try:
            jct = f"{float(row['jct_us']):,.3f}"
        except (TypeError, ValueError):
            jct = "missing"
        lines.append(
            f"| {row['collective']} | {row['schedule']} | {row['count']} | "
            f"{row['topology']} | {jct} | {row['status']} |"
        )
    path.write_text("\n".join(lines) + "\n")


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output-dir", type=Path, default=DEFAULT_OUTPUT)
    parser.add_argument("--binary", type=Path, default=DEFAULT_BINARY)
    parser.add_argument(
        "--topologies",
        nargs="+",
        choices=SMOKE_TOPOLOGIES,
        default=list(SMOKE_TOPOLOGIES),
    )
    parser.add_argument(
        "--collectives", nargs="+", choices=COLLECTIVES, default=list(COLLECTIVES)
    )
    parser.add_argument(
        "--schedules", nargs="+", choices=SCHEDULES, default=list(SCHEDULES)
    )
    parser.add_argument("--counts", nargs="+", type=int, default=[1, 2, 4, 8, 16, 32])
    parser.add_argument("--tensor-size", type=parse_byte_size, default=64 << 20)
    parser.add_argument("--group-size", type=int, default=32)
    parser.add_argument("--jobs", type=int, default=6)
    parser.add_argument("--threads", type=int, default=4)
    parser.add_argument("--timeout", type=int, default=14400)
    parser.add_argument("--buffer-size-mib", type=int, default=128)
    parser.add_argument("--switch-limit-gbps", type=float, default=12800.0)
    parser.add_argument("--no-resume", action="store_true")
    parser.add_argument("--audit-only", action="store_true")
    return parser


def main(argv: Optional[Sequence[str]] = None) -> int:
    args = build_parser().parse_args(argv)
    if min(args.counts) < 1:
        raise SystemExit("collective counts must be positive")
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
    records = generate_records(
        output_dir / "workloads",
        collectives=args.collectives,
        schedules=args.schedules,
        counts=args.counts,
        tensor_size_bytes=args.tensor_size,
        group_size=args.group_size,
    )
    (output_dir / "experiment.json").write_text(
        json.dumps(
            {
                "created_utc": datetime.now(timezone.utc).isoformat(),
                "world_size": 256,
                "tensor_size_bytes": args.tensor_size,
                "group_size": args.group_size,
                "collectives": args.collectives,
                "schedules": args.schedules,
                "counts": args.counts,
                "topologies": args.topologies,
                "jobs": args.jobs,
                "threads_per_run": args.threads,
                "buffer_size_mib": args.buffer_size_mib,
                "routing": "spray_switch_dlb/global_makespan/shared_source_ledger",
                "pxn_policy": "fallback",
            },
            indent=2,
            sort_keys=True,
        )
        + "\n"
    )
    print(f"[AUDIT] {len(audits)} topologies passed", flush=True)
    print(f"[WORKLOAD] generated {len(records)} workloads", flush=True)
    if args.audit_only:
        return 0

    futures: dict[Future[dict[str, object]], tuple[str, str, int, str]] = {}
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
                futures[future] = (
                    record.collective,
                    record.schedule,
                    record.count,
                    topology,
                )
        for future in as_completed(futures):
            collective, schedule, count, topology = futures[future]
            try:
                row = future.result()
            except Exception as error:
                row = {
                    "collective": collective,
                    "schedule": schedule,
                    "count": count,
                    "topology": topology,
                    "status": "driver_exception",
                    "jct_us": "missing",
                    "error": str(error),
                }
            rows.append(row)
            write_csv(output_dir / "summary.csv", rows)
            write_report(output_dir / "report.md", rows)
            print(
                f"[DONE] {collective}/{schedule}/N={count}/{topology} "
                f"status={row['status']} jct_us={row['jct_us']}",
                flush=True,
            )

    success = sum(row.get("status") == "success" for row in rows)
    print(f"[SUMMARY] success={success}/{len(rows)} output={output_dir}", flush=True)
    return 0 if success == len(rows) else 1


if __name__ == "__main__":
    raise SystemExit(main())
