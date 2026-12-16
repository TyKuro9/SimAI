#!/usr/bin/env python3
"""Compare finer P2R dynamic chunk pools for 256-GPU AG/AR."""

from __future__ import annotations

import argparse
import csv
import json
import subprocess
import sys
from concurrent.futures import Future, ThreadPoolExecutor, as_completed
from dataclasses import asdict
from pathlib import Path
from typing import Optional, Sequence


ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from scripts.generate_collective_workloads import (  # noqa: E402
    WorkloadRecord,
    generate_workloads,
    parse_byte_size,
)
from scripts.run_ns3_collective_smoke_256 import (  # noqa: E402
    DEFAULT_BINARY,
    build_case_command,
    read_summary,
    validate_completed_run,
)


DEFAULT_OUTPUT = (
    ROOT
    / "experiments"
    / "ns3_spray"
    / "p2r_chunk_sweep_256_ag_ar_64_256MiB_20260821"
)


def write_csv(path: Path, rows: Sequence[dict[str, object]]) -> None:
    if not rows:
        path.write_text("")
        return
    fields = list(rows[0])
    with path.open("w", newline="") as output:
        writer = csv.DictWriter(output, fieldnames=fields)
        writer.writeheader()
        writer.writerows(rows)


def run_case(
    output_dir: Path,
    record: WorkloadRecord,
    chunks: int,
    *,
    binary: Path,
    threads: int,
    timeout: int,
    resume: bool,
) -> dict[str, object]:
    size_mib = record.requested_size_bytes // (1 << 20)
    case_dir = (
        output_dir
        / f"chunks_{chunks}"
        / record.collective
        / f"tensor_{size_mib}MiB"
    )
    summary_path = case_dir / "summary.csv"
    child = read_summary(summary_path)
    resumed = False
    if resume and child is not None and child.get("status") == "success":
        verification = validate_completed_run(child)
        if verification["verified"]:
            resumed = True
            return make_row(record, chunks, child, resumed, verification)

    case_dir.mkdir(parents=True, exist_ok=True)
    command = build_case_command(
        binary=binary,
        workload=Path(record.path),
        output_dir=case_dir,
        topology="P2R",
        collective=record.collective,
        threads=threads,
        timeout=timeout,
        buffer_size_mib=128,
        bandwidth_monitor=False,
        p2r_lane_workers=4,
        p2r_lane_chunks=chunks,
        p2r_lane_worker_min_mib=2,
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
    return make_row(record, chunks, child, resumed, verification)


def make_row(
    record: WorkloadRecord,
    chunks: int,
    child: dict[str, str],
    resumed: bool,
    verification: dict[str, object],
) -> dict[str, object]:
    return {
        "collective": record.collective,
        "tensor_size_bytes": record.requested_size_bytes,
        "tensor_size_mib": record.requested_size_bytes // (1 << 20),
        "per_peer_bytes": record.per_peer_bytes,
        "lane_workers": 4,
        "lane_chunks": chunks,
        "min_flow_mib": 2,
        "status": child.get("status", "missing"),
        "jct_us": child.get("jct", "missing"),
        "wall_seconds": child.get("wall_seconds", ""),
        "resumed": resumed,
        "run_dir": child.get("run_dir", ""),
        "verified": verification.get("verified", False),
        "verification_error": verification.get("verification_error", ""),
    }


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output-dir", type=Path, default=DEFAULT_OUTPUT)
    parser.add_argument("--binary", type=Path, default=DEFAULT_BINARY)
    parser.add_argument("--chunks", nargs="+", type=int, default=[16, 32])
    parser.add_argument(
        "--sizes", nargs="+", type=parse_byte_size, default=[64 << 20, 256 << 20]
    )
    parser.add_argument("--collectives", nargs="+", choices=("AG", "AR"), default=["AG", "AR"])
    parser.add_argument("--jobs", type=int, default=4)
    parser.add_argument("--threads", type=int, default=4)
    parser.add_argument("--timeout", type=int, default=14400)
    parser.add_argument("--no-resume", action="store_true")
    return parser


def main(argv: Optional[Sequence[str]] = None) -> int:
    args = build_parser().parse_args(argv)
    if any(chunks < 4 or chunks > 256 for chunks in args.chunks):
        raise SystemExit("chunk counts must be between 4 and 256")
    output_dir = args.output_dir.resolve()
    output_dir.mkdir(parents=True, exist_ok=True)
    records = generate_workloads(
        output_dir / "workloads",
        args.collectives,
        args.sizes,
        mode="tensor",
        world_size=256,
        group_size=32,
        placement="rail-aligned",
    )
    (output_dir / "experiment.json").write_text(
        json.dumps(
            {
                "world_size": 256,
                "group_size": 32,
                "topology": "P2R",
                "collectives": args.collectives,
                "tensor_sizes_bytes": args.sizes,
                "lane_workers": 4,
                "lane_chunks": args.chunks,
                "min_flow_mib": 2,
                "routing": "spray_switch_dlb/global_makespan/shared_source_ledger",
                "workloads": [asdict(record) for record in records],
            },
            indent=2,
            sort_keys=True,
        )
        + "\n"
    )

    rows: list[dict[str, object]] = []
    futures: dict[Future[dict[str, object]], tuple[str, int, int]] = {}
    with ThreadPoolExecutor(max_workers=args.jobs) as executor:
        for chunks in args.chunks:
            for record in records:
                future = executor.submit(
                    run_case,
                    output_dir,
                    record,
                    chunks,
                    binary=args.binary.resolve(),
                    threads=args.threads,
                    timeout=args.timeout,
                    resume=not args.no_resume,
                )
                futures[future] = (
                    record.collective,
                    record.requested_size_bytes // (1 << 20),
                    chunks,
                )
        for future in as_completed(futures):
            collective, size_mib, chunks = futures[future]
            try:
                row = future.result()
            except Exception as error:
                row = {
                    "collective": collective,
                    "tensor_size_bytes": size_mib << 20,
                    "tensor_size_mib": size_mib,
                    "per_peer_bytes": "missing",
                    "lane_workers": 4,
                    "lane_chunks": chunks,
                    "min_flow_mib": 2,
                    "status": "driver_exception",
                    "jct_us": "missing",
                    "wall_seconds": "",
                    "resumed": False,
                    "run_dir": "",
                    "verified": False,
                    "verification_error": str(error),
                }
            rows.append(row)
            rows.sort(
                key=lambda value: (
                    int(value["lane_chunks"]),
                    str(value["collective"]),
                    int(value["tensor_size_bytes"]),
                )
            )
            write_csv(output_dir / "summary.csv", rows)
            print(
                f"[DONE] chunks={chunks} {collective}{size_mib} "
                f"status={row['status']} jct_us={row['jct_us']}",
                flush=True,
            )

    success = sum(row["status"] == "success" for row in rows)
    print(f"[SUMMARY] success={success}/{len(rows)} output={output_dir}", flush=True)
    return 0 if success == len(rows) else 1


if __name__ == "__main__":
    raise SystemExit(main())
