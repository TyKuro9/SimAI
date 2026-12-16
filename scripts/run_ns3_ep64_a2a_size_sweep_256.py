#!/usr/bin/env python3
"""Run a 256-GPU EP=64 ALLTOALL_EP tensor-size sweep."""

from __future__ import annotations

import argparse
import csv
import json
import subprocess
import sys
from concurrent.futures import Future, ThreadPoolExecutor, as_completed
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional, Sequence


ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from scripts.generate_collective_workloads import format_size_slug, parse_byte_size  # noqa: E402
from scripts.run_ns3_collective_smoke_256 import (  # noqa: E402
    DEFAULT_BINARY,
    SMOKE_TOPOLOGIES,
    build_case_command,
    read_summary,
    validate_completed_run,
)


TOPOLOGIES = ("P2R", "Zcube", "HPN", "DeepSeek")
DEFAULT_SIZES = (64 << 10, 1 << 20, 4 << 20, 16 << 20, 64 << 20, 256 << 20)


def workload_text(tensor_size_bytes: int) -> str:
    header = (
        "HYBRID_TRANSFORMER_FWD_IN_BCKWD "
        "model_parallel_NPU_group: 8 ep: 64 pp: 8 vpp: 6 ga: 1 "
        "all_gpus: 256 checkpoints: 0 checkpoint_initiates: 0 "
        "pp_comm: 3145728.0"
    )
    row = (
        "mlp_moelayer\t-1\t1\tALLTOALL_EP\t"
        f"{tensor_size_bytes}\t1\tALLTOALL_EP\t{tensor_size_bytes}\t"
        "1\tNONE\t0\t100"
    )
    return f"{header}\n1\n{row}\n"


def generate_workloads(output_dir: Path, sizes: Sequence[int]) -> list[dict[str, object]]:
    workload_dir = output_dir / "workloads"
    workload_dir.mkdir(parents=True, exist_ok=True)
    records: list[dict[str, object]] = []
    for tensor_size in sizes:
        slug = format_size_slug(tensor_size)
        path = workload_dir / f"synthetic_ep64_a2a_world256_tp8_pp8_{slug}.txt"
        path.write_text(workload_text(tensor_size), encoding="ascii")
        records.append(
            {
                "collective": "A2A_EP",
                "communicator": "EP",
                "world_size": 256,
                "tp": 8,
                "pp": 8,
                "ep": 64,
                "group_size": 64,
                "group_count": 4,
                "tensor_size_bytes": tensor_size,
                "path": str(path.resolve()),
            }
        )
    (workload_dir / "manifest.json").write_text(
        json.dumps(records, indent=2, sort_keys=True) + "\n", encoding="ascii"
    )
    return records


def run_case(
    output_dir: Path,
    record: dict[str, object],
    topology: str,
    *,
    binary: Path,
    threads: int,
    timeout: int,
    buffer_size_mib: int,
    resume: bool,
) -> dict[str, object]:
    tensor_size = int(record["tensor_size_bytes"])
    slug = format_size_slug(tensor_size)
    case_dir = output_dir / "A2A_EP" / slug / topology
    summary_path = case_dir / "summary.csv"
    previous = read_summary(summary_path)
    if resume and previous is not None and previous.get("status") == "success":
        verification = validate_completed_run(previous)
        if verification["verified"]:
            return make_row(record, topology, previous, True, verification)

    case_dir.mkdir(parents=True, exist_ok=True)
    command = build_case_command(
        binary=binary,
        workload=Path(str(record["path"])),
        output_dir=case_dir,
        topology=topology,
        collective="A2A",
        threads=threads,
        timeout=timeout,
        buffer_size_mib=buffer_size_mib,
        bandwidth_monitor=False,
    )
    command.extend(
        [
            "--switch-dlb-global-makespan-max-mib",
            "0",
            "--jct-routing-stats",
            "--switch-dlb-asymmetric-live-eta",
            "--switch-dlb-global-work-conserving-lanes",
            "--switch-dlb-global-earliest-source-wakeup",
        ]
    )
    (case_dir / "command.txt").write_text(" ".join(command) + "\n", encoding="ascii")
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
    return make_row(record, topology, child, False, verification)


def make_row(
    record: dict[str, object],
    topology: str,
    child: dict[str, str],
    resumed: bool,
    verification: dict[str, object],
) -> dict[str, object]:
    return {
        **record,
        "topology": topology,
        "status": child.get("status", "missing"),
        "jct_us": child.get("jct", "missing"),
        "wall_seconds": child.get("wall_seconds", ""),
        "resumed": resumed,
        "run_dir": child.get("run_dir", ""),
        **verification,
    }


def write_csv(path: Path, rows: Sequence[dict[str, object]]) -> None:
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


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output-dir", type=Path, required=True)
    parser.add_argument("--binary", type=Path, default=DEFAULT_BINARY)
    parser.add_argument("--topologies", nargs="+", choices=TOPOLOGIES, default=list(TOPOLOGIES))
    parser.add_argument("--sizes", nargs="+", type=parse_byte_size, default=list(DEFAULT_SIZES))
    parser.add_argument("--jobs", type=int, default=4)
    parser.add_argument("--threads", type=int, default=4)
    parser.add_argument("--timeout", type=int, default=14400)
    parser.add_argument("--buffer-size-mib", type=int, default=128)
    parser.add_argument("--no-resume", action="store_true")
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
    records = generate_workloads(output_dir, args.sizes)
    experiment = {
        "created_utc": datetime.now(timezone.utc).isoformat(),
        "binary": str(binary),
        "world_size": 256,
        "tp": 8,
        "pp": 8,
        "ep": 64,
        "communicator": "EP",
        "group_size": 64,
        "group_count": 4,
        "topologies": args.topologies,
        "tensor_sizes_bytes": args.sizes,
        "buffer_size_mib": args.buffer_size_mib,
        "routing": "spray_switch_dlb/global_makespan/shared_source_ledger",
        "pxn_policy": "fallback",
        "workloads": records,
    }
    (output_dir / "experiment.json").write_text(
        json.dumps(experiment, indent=2, sort_keys=True) + "\n", encoding="ascii"
    )

    rows: list[dict[str, object]] = []
    futures: dict[Future[dict[str, object]], tuple[int, str]] = {}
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
                futures[future] = (int(record["tensor_size_bytes"]), topology)
        for future in as_completed(futures):
            tensor_size, topology = futures[future]
            try:
                row = future.result()
            except Exception as error:
                row = {
                    "collective": "A2A_EP",
                    "communicator": "EP",
                    "tensor_size_bytes": tensor_size,
                    "topology": topology,
                    "status": "driver_exception",
                    "jct_us": "missing",
                    "verification_error": str(error),
                }
            rows.append(row)
            rows.sort(key=lambda item: (int(item["tensor_size_bytes"]), TOPOLOGIES.index(str(item["topology"]))))
            write_csv(output_dir / "summary.csv", rows)
            print(
                f"[DONE] A2A_EP/{format_size_slug(tensor_size)}/{topology} "
                f"status={row['status']} jct_us={row['jct_us']}",
                flush=True,
            )

    success = sum(row.get("status") == "success" for row in rows)
    print(f"[SUMMARY] success={success}/{len(rows)} output={output_dir}", flush=True)
    return 0 if success == len(rows) else 1


if __name__ == "__main__":
    raise SystemExit(main())
