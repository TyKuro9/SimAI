#!/usr/bin/env python3
"""Run one-QP packet-DLB AG/AR experiments on four 256-GPU topologies."""

from __future__ import annotations

import argparse
import csv
import json
import os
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


TOPOLOGIES = ("P2R", "Zcube", "HPN", "DeepSeek")
DEFAULT_OUTPUT = (
    ROOT
    / "experiments"
    / "ns3_spray"
    / "single_qp_global_makespan_256_ag_ar_64_256MiB_20260821"
)


def dual_ring_permutations(group_size: int = 32) -> str:
    forward = ",".join(str(index) for index in range(group_size))
    reverse = ",".join(
        str(index) for index in [0, *range(group_size - 1, 0, -1)]
    )
    return f"{forward};{reverse}"


def grouped_ring_permutation(group_size: int = 32) -> str:
    order = [*range(0, group_size, 2), *range(1, group_size, 2)]
    return ",".join(str(index) for index in order)


def all_three_hop_ring_permutation(group_size: int = 32) -> str:
    if group_size != 32:
        raise ValueError("all-three-hop currently requires a 32-rank rail group")
    module_count = group_size // 2
    order: list[int] = []
    for module in range(module_count):
        order.extend((2 * module, 2 * ((module + 2) % module_count) + 1))
    return ",".join(str(index) for index in order)


def module_stride_ring_permutation(stride: int, group_size: int = 32) -> str:
    if group_size != 32:
        raise ValueError("module-stride layouts currently require a 32-rank rail group")
    module_count = group_size // 2
    modules = [(index * stride) % module_count for index in range(module_count)]
    if len(set(modules)) != module_count:
        raise ValueError(f"module stride {stride} does not cover all modules")
    order = [rank for module in modules for rank in (2 * module, 2 * module + 1)]
    return ",".join(str(index) for index in order)


def ring_spec(layout: str, group_size: int = 32) -> str:
    if layout == "dual-reverse":
        return dual_ring_permutations(group_size)
    if layout == "grouped":
        return grouped_ring_permutation(group_size)
    if layout == "all-three-hop":
        return all_three_hop_ring_permutation(group_size)
    if layout.startswith("module-stride-"):
        return module_stride_ring_permutation(
            int(layout.rsplit("-", 1)[1]), group_size
        )
    return ""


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
    topology: str,
    *,
    binary: Path,
    threads: int,
    timeout: int,
    resume: bool,
    reserve_all_path_edges: bool,
    bandwidth_monitor: bool,
    packet_dlb_path_stats: bool,
    asymmetric_live_eta: bool,
    global_work_conserving_lanes: bool,
    global_earliest_source_wakeup: bool,
    hierarchical_2d: bool,
    hierarchical_2d_order: str,
    hierarchical_2d_global_algorithm: str,
    ring_layout: str,
    ag_pipeline_chunks: int,
) -> dict[str, object]:
    size_mib = record.requested_size_bytes // (1 << 20)
    case_dir = output_dir / record.collective / f"tensor_{size_mib}MiB" / topology
    summary_path = case_dir / "summary.csv"
    child = read_summary(summary_path)
    if resume and child is not None and child.get("status") == "success":
        verification = validate_completed_run(child)
        if verification["verified"]:
            return make_row(
                record,
                topology,
                child,
                True,
                verification,
                reserve_all_path_edges,
                bandwidth_monitor,
                packet_dlb_path_stats,
                asymmetric_live_eta,
                global_work_conserving_lanes,
                global_earliest_source_wakeup,
                hierarchical_2d,
                hierarchical_2d_order,
                hierarchical_2d_global_algorithm,
                ring_layout,
                ag_pipeline_chunks,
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
        buffer_size_mib=128,
        bandwidth_monitor=bandwidth_monitor,
        p2r_lane_workers=1,
        p2r_lane_chunks=1,
        p2r_lane_worker_min_mib=2,
        switch_dlb_reserve_all_path_edges=reserve_all_path_edges,
    )
    command.extend(
        [
            "--switch-dlb-global-makespan-max-mib",
            "0",
            "--jct-routing-stats",
        ]
    )
    if packet_dlb_path_stats:
        command.append("--packet-dlb-path-stats")
    if asymmetric_live_eta:
        command.append("--switch-dlb-asymmetric-live-eta")
    if global_work_conserving_lanes:
        command.append("--switch-dlb-global-work-conserving-lanes")
    if global_earliest_source_wakeup:
        command.append("--switch-dlb-global-earliest-source-wakeup")
    (case_dir / "command.txt").write_text(" ".join(command) + "\n")
    env = os.environ.copy()
    configured_rings = ring_spec(ring_layout, record.group_size)
    if configured_rings:
        env["AS_NCCL_DP_RING_PERMUTATIONS"] = configured_rings
    else:
        env.pop("AS_NCCL_DP_RING_PERMUTATIONS", None)
    env["AS_NCCL_AG_PIPELINE_CHUNKS"] = str(ag_pipeline_chunks)
    env["AS_NCCL_AG_HIERARCHICAL_2D"] = "1" if hierarchical_2d else "0"
    env["AS_NCCL_AG_HIERARCHICAL_2D_ORDER"] = hierarchical_2d_order
    env["AS_NCCL_AG_HIERARCHICAL_2D_GLOBAL_ALGORITHM"] = (
        hierarchical_2d_global_algorithm
    )
    (case_dir / "environment.json").write_text(
        json.dumps(
            {
                "AS_NCCL_DP_RING_PERMUTATIONS": env.get(
                    "AS_NCCL_DP_RING_PERMUTATIONS", ""
                ),
                "AS_NCCL_AG_PIPELINE_CHUNKS": env[
                    "AS_NCCL_AG_PIPELINE_CHUNKS"
                ],
                "AS_NCCL_AG_HIERARCHICAL_2D": env[
                    "AS_NCCL_AG_HIERARCHICAL_2D"
                ],
                "AS_NCCL_AG_HIERARCHICAL_2D_ORDER": env[
                    "AS_NCCL_AG_HIERARCHICAL_2D_ORDER"
                ],
                "AS_NCCL_AG_HIERARCHICAL_2D_GLOBAL_ALGORITHM": env[
                    "AS_NCCL_AG_HIERARCHICAL_2D_GLOBAL_ALGORITHM"
                ],
            },
            indent=2,
            sort_keys=True,
        )
        + "\n"
    )
    with (case_dir / "driver.log").open("w") as log:
        completed = subprocess.run(
            command,
            cwd=ROOT,
            env=env,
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
    return make_row(
        record,
        topology,
        child,
        False,
        verification,
        reserve_all_path_edges,
        bandwidth_monitor,
        packet_dlb_path_stats,
        asymmetric_live_eta,
        global_work_conserving_lanes,
        global_earliest_source_wakeup,
        hierarchical_2d,
        hierarchical_2d_order,
        hierarchical_2d_global_algorithm,
        ring_layout,
        ag_pipeline_chunks,
    )


def make_row(
    record: WorkloadRecord,
    topology: str,
    child: dict[str, str],
    resumed: bool,
    verification: dict[str, object],
    reserve_all_path_edges: bool = False,
    bandwidth_monitor: bool = False,
    packet_dlb_path_stats: bool = False,
    asymmetric_live_eta: bool = False,
    global_work_conserving_lanes: bool = False,
    global_earliest_source_wakeup: bool = False,
    hierarchical_2d: bool = False,
    hierarchical_2d_order: str = "local-first",
    hierarchical_2d_global_algorithm: str = "ring",
    ring_layout: str = "baseline",
    ag_pipeline_chunks: int = 1,
) -> dict[str, object]:
    return {
        "collective": record.collective,
        "topology": topology,
        "group_size": record.group_size,
        "group_count": record.group_count,
        "tensor_size_bytes": record.requested_size_bytes,
        "tensor_size_mib": record.requested_size_bytes // (1 << 20),
        "per_peer_bytes": record.per_peer_bytes,
        "lane_workers": 1,
        "lane_chunks": 1,
        "global_makespan_max_mib": 0,
        "reserve_all_path_edges": reserve_all_path_edges,
        "bandwidth_monitor": bandwidth_monitor,
        "packet_dlb_path_stats": packet_dlb_path_stats,
        "asymmetric_live_eta": asymmetric_live_eta,
        "global_work_conserving_lanes": global_work_conserving_lanes,
        "global_earliest_source_wakeup": global_earliest_source_wakeup,
        "hierarchical_2d": hierarchical_2d,
        "hierarchical_2d_order": hierarchical_2d_order,
        "hierarchical_2d_global_algorithm": hierarchical_2d_global_algorithm,
        "dp_ring_layout": ring_layout,
        "dp_ring_channels": 2 if ring_layout == "dual-reverse" else 1,
        "ag_pipeline_chunks": ag_pipeline_chunks,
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
    parser.add_argument("--topologies", nargs="+", choices=TOPOLOGIES, default=list(TOPOLOGIES))
    parser.add_argument("--collectives", nargs="+", choices=("AG", "AR"), default=["AG", "AR"])
    parser.add_argument("--sizes", nargs="+", type=parse_byte_size, default=[64 << 20, 256 << 20])
    parser.add_argument(
        "--group-size",
        type=int,
        default=32,
        help="number of GPUs in each rail-aligned DP communicator",
    )
    parser.add_argument("--jobs", type=int, default=8)
    parser.add_argument("--threads", type=int, default=4)
    parser.add_argument("--timeout", type=int, default=14400)
    parser.add_argument("--no-resume", action="store_true")
    parser.add_argument(
        "--reserve-all-path-edges",
        action="store_true",
        help="reserve every transit edge in addition to endpoint service",
    )
    parser.add_argument(
        "--bandwidth-monitor",
        action="store_true",
        help="record sampled per-port bandwidth for endpoint-balance analysis",
    )
    parser.add_argument(
        "--packet-dlb-path-stats",
        action="store_true",
        help="record aggregate selected-byte counters by physical path",
    )
    parser.add_argument(
        "--asymmetric-live-eta",
        action="store_true",
        help="use live ETA only for equal-rate asymmetric-hop source lanes",
    )
    parser.add_argument(
        "--global-work-conserving-lanes",
        action="store_true",
        help="prefer an immediately ready source lane during bulk scheduling",
    )
    parser.add_argument(
        "--global-earliest-source-wakeup",
        action="store_true",
        help="when all lanes are busy, wake a one-QP transfer on the earliest lane",
    )
    parser.add_argument(
        "--hierarchical-2d",
        action="store_true",
        help="use the 2x16 topology-aware DP AllGather schedule",
    )
    parser.add_argument(
        "--hierarchical-2d-order",
        choices=("local-first", "global-first"),
        default="local-first",
    )
    parser.add_argument(
        "--hierarchical-2d-global-algorithm",
        choices=("ring", "recursive-doubling"),
        default="ring",
    )
    parser.add_argument(
        "--ring-layout",
        choices=(
            "baseline",
            "dual-reverse",
            "grouped",
            "all-three-hop",
            "module-stride-3",
            "module-stride-5",
            "module-stride-7",
        ),
        default="baseline",
        help="select the DP ring channel layout",
    )
    parser.add_argument("--ag-pipeline-chunks", type=int, default=1)
    return parser


def main(argv: Optional[Sequence[str]] = None) -> int:
    args = build_parser().parse_args(argv)
    if args.ag_pipeline_chunks < 1 or args.ag_pipeline_chunks > 64:
        raise SystemExit("--ag-pipeline-chunks must be between 1 and 64")
    if args.group_size <= 1 or 256 % args.group_size != 0:
        raise SystemExit("--group-size must exceed one and divide 256")
    output_dir = args.output_dir.resolve()
    output_dir.mkdir(parents=True, exist_ok=True)
    records = generate_workloads(
        output_dir / "workloads",
        args.collectives,
        args.sizes,
        mode="tensor",
        world_size=256,
        group_size=args.group_size,
        placement="rail-aligned",
    )
    (output_dir / "experiment.json").write_text(
        json.dumps(
            {
                "world_size": 256,
                "group_size": args.group_size,
                "topologies": args.topologies,
                "collectives": args.collectives,
                "tensor_sizes_bytes": args.sizes,
                "lane_workers": 1,
                "lane_chunks": 1,
                "global_makespan_max_mib": 0,
                "reserve_all_path_edges": args.reserve_all_path_edges,
                "bandwidth_monitor": args.bandwidth_monitor,
                "packet_dlb_path_stats": args.packet_dlb_path_stats,
                "asymmetric_live_eta": args.asymmetric_live_eta,
                "global_work_conserving_lanes": (
                    args.global_work_conserving_lanes
                ),
                "global_earliest_source_wakeup": (
                    args.global_earliest_source_wakeup
                ),
                "hierarchical_2d": args.hierarchical_2d,
                "hierarchical_2d_order": args.hierarchical_2d_order,
                "hierarchical_2d_global_algorithm": (
                    args.hierarchical_2d_global_algorithm
                ),
                "dp_ring_layout": args.ring_layout,
                "dp_ring_channels": 2 if args.ring_layout == "dual-reverse" else 1,
                "ag_pipeline_chunks": args.ag_pipeline_chunks,
                "packet_dlb": True,
                "out_of_order_completion": True,
                "workloads": [asdict(record) for record in records],
            },
            indent=2,
            sort_keys=True,
        )
        + "\n"
    )

    rows: list[dict[str, object]] = []
    futures: dict[Future[dict[str, object]], tuple[str, int, str]] = {}
    with ThreadPoolExecutor(max_workers=args.jobs) as executor:
        for record in records:
            for topology in args.topologies:
                future = executor.submit(
                    run_case,
                    output_dir,
                    record,
                    topology,
                    binary=args.binary.resolve(),
                    threads=args.threads,
                    timeout=args.timeout,
                    resume=not args.no_resume,
                    reserve_all_path_edges=args.reserve_all_path_edges,
                    bandwidth_monitor=args.bandwidth_monitor,
                    packet_dlb_path_stats=args.packet_dlb_path_stats,
                    asymmetric_live_eta=args.asymmetric_live_eta,
                    global_work_conserving_lanes=(
                        args.global_work_conserving_lanes
                    ),
                    global_earliest_source_wakeup=(
                        args.global_earliest_source_wakeup
                    ),
                    hierarchical_2d=args.hierarchical_2d,
                    hierarchical_2d_order=args.hierarchical_2d_order,
                    hierarchical_2d_global_algorithm=(
                        args.hierarchical_2d_global_algorithm
                    ),
                    ring_layout=args.ring_layout,
                    ag_pipeline_chunks=args.ag_pipeline_chunks,
                )
                futures[future] = (
                    record.collective,
                    record.requested_size_bytes // (1 << 20),
                    topology,
                )
        for future in as_completed(futures):
            collective, size_mib, topology = futures[future]
            try:
                row = future.result()
            except Exception as error:
                row = {
                    "collective": collective,
                    "topology": topology,
                    "group_size": args.group_size,
                    "group_count": 256 // args.group_size,
                    "tensor_size_bytes": size_mib << 20,
                    "tensor_size_mib": size_mib,
                    "per_peer_bytes": "missing",
                    "lane_workers": 1,
                    "lane_chunks": 1,
                    "global_makespan_max_mib": 0,
                    "reserve_all_path_edges": args.reserve_all_path_edges,
                    "bandwidth_monitor": args.bandwidth_monitor,
                    "packet_dlb_path_stats": args.packet_dlb_path_stats,
                    "asymmetric_live_eta": args.asymmetric_live_eta,
                    "global_work_conserving_lanes": (
                        args.global_work_conserving_lanes
                    ),
                    "global_earliest_source_wakeup": (
                        args.global_earliest_source_wakeup
                    ),
                    "hierarchical_2d": args.hierarchical_2d,
                    "hierarchical_2d_order": args.hierarchical_2d_order,
                    "hierarchical_2d_global_algorithm": (
                        args.hierarchical_2d_global_algorithm
                    ),
                    "dp_ring_layout": args.ring_layout,
                    "dp_ring_channels": 2 if args.ring_layout == "dual-reverse" else 1,
                    "ag_pipeline_chunks": args.ag_pipeline_chunks,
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
                    str(value["collective"]),
                    int(value["tensor_size_bytes"]),
                    TOPOLOGIES.index(str(value["topology"])),
                )
            )
            write_csv(output_dir / "summary.csv", rows)
            print(
                f"[DONE] {collective}{size_mib}/{topology} "
                f"status={row['status']} jct_us={row['jct_us']}",
                flush=True,
            )

    success = sum(row["status"] == "success" for row in rows)
    print(f"[SUMMARY] success={success}/{len(rows)} output={output_dir}", flush=True)
    return 0 if success == len(rows) else 1


if __name__ == "__main__":
    raise SystemExit(main())
