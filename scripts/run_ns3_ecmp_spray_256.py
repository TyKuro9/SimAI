#!/usr/bin/env python3
"""Run 256-GPU NS3 ECMP, QP spray, and dynamic flowlet comparisons."""

from __future__ import annotations

import argparse
import csv
import math
import os
import re
import statistics
import subprocess
import time
from collections import defaultdict
from pathlib import Path
from typing import Iterable, Optional, Sequence


ROOT = Path(__file__).resolve().parents[1]
GPUS_PER_SERVER = 8

TOPOLOGIES = {
    "Zcube": ROOT
    / "mytopo"
    / "Zcube_n16_k2_256g_8gps_200Gbps_H100_delay5us_nvlink1us",
    "DeepSeek": ROOT
    / "mytopo"
    / "DeepSeek_256g_8gps_p16a0.5_400Gbps_H800_delay5us_nvlink1us",
    "HPN": ROOT
    / "mytopo"
    / "AlibabaHPN_256g_8gps_DualToR_DualPlane_200Gbps_H100_delay5us_nvlink1us",
    "ROFT": ROOT
    / "mytopo"
    / "ROFT_256g_8gps_p16a0.5_400Gbps_H100_delay5us_nvlink1us",
    "Meta": ROOT
    / "mytopo"
    / "Meta_Topo_256g_8gps_400Gbps_A100_delay5us_nvlink1us",
    "RO": ROOT
    / "mytopo"
    / "RailOnly_256g_8gps_p16a0.5_400Gbps_H100_delay5us_nvlink1us",
    "R2R": ROOT
    / "mytopo"
    / "Zcube_R2R_m8_a2_b16_h2_256g_8gps_200G100G_H100_delay5us_nvlink1us",
    "P2R": ROOT
    / "mytopo"
    / "P2R_m8_a2_b16_h2_256g_8gps_200G100G_H100_delay5us_nvlink1us",
}

DEFAULT_WORKLOAD = (
    ROOT / "my_workloads" / "synthetic_alltoall_global_world_size256_1MiB.txt"
)
DEFAULT_OUTPUT = ROOT / "experiments" / "ns3_spray" / "ecmp_spray_256_zcube_roft"
DEFAULT_BINARY = ROOT / "bin" / "SimAI_simulator"

CONFIG_TEMPLATE = """ENABLE_QCN 1
USE_DYNAMIC_PFC_THRESHOLD 1

PACKET_PAYLOAD_SIZE 9000

FLOW_FILE {flow_file}
TRACE_FILE {trace_file}
TRACE_OUTPUT_FILE /dev/null
FCT_OUTPUT_FILE {fct_output_file}
PFC_OUTPUT_FILE {pfc_output_file}

SIMULATOR_STOP_TIME 40000000000000.00

CC_MODE 1
ALPHA_RESUME_INTERVAL 1
RATE_DECREASE_INTERVAL 4
CLAMP_TARGET_RATE 0
RP_TIMER 900
EWMA_GAIN 0.00390625
FAST_RECOVERY_TIMES 1
RATE_AI 50Mb/s
RATE_HAI 100Mb/s
MIN_RATE 100Mb/s
DCTCP_RATE_AI 1000Mb/s

ERROR_RATE_PER_LINK 0.0000
L2_CHUNK_SIZE 4000
L2_ACK_INTERVAL 1
L2_BACK_TO_ZERO 0

HAS_WIN {has_win}
GLOBAL_T {global_t}
VAR_WIN 1
FAST_REACT 1
U_TARGET 0.95
MI_THRESH 0
INT_MULTI 1
MULTI_RATE 0
SAMPLE_FEEDBACK 0
PINT_LOG_BASE 1.05
PINT_PROB 1.0

RATE_BOUND 1
ACK_HIGH_PRIO 0
LINK_DOWN 0 0 0
ENABLE_TRACE 0

KMAX_MAP 6 25000000000 400 50000000000 800 100000000000 1600 200000000000 1200 400000000000 3200 1600000000000 2400
KMIN_MAP 6 25000000000 100 50000000000 200 100000000000 400 200000000000 300 400000000000 800 1600000000000 600
PMAX_MAP 6 25000000000 0.2 50000000000 0.2 100000000000 0.2 200000000000 0.8 400000000000 0.2 1600000000000 0.2

BUFFER_SIZE {buffer_size_mib}
{bandwidth_monitor_config}
"""

SUMMARY_RE = re.compile(
    r"\[NS3 ROUTING SUMMARY\] policy=(?P<policy>\w+) width=(?P<width>\d+) "
    r"fabric_legs=(?P<fabric_legs>\d+) sprayed_legs=(?P<sprayed_legs>\d+) "
    r"subflows=(?P<subflows>\d+) fabric_bytes=(?P<fabric_bytes>\d+) "
    r"pending_contexts=(?P<pending_contexts>\d+) "
    r"pending_send_callbacks=(?P<pending_send_callbacks>\d+) "
    r"pending_recv_callbacks=(?P<pending_recv_callbacks>\d+)"
)

FLOWLET_SUMMARY_RE = re.compile(
    r"\[NS3 (?:FLOWLET|PACKET DLB) SUMMARY\] decisions=(?P<flowlet_decisions>\d+) "
    r"switches=(?P<flowlet_switches>\d+) "
    r"gap_triggers=(?P<flowlet_gap_triggers>\d+) "
    r"byte_triggers=(?P<flowlet_byte_triggers>\d+) "
    r"link_triggers=(?P<flowlet_link_triggers>\d+) "
    r"gap_ns=(?P<flowlet_gap_ns>\d+) "
    r"max_bytes=(?P<flowlet_max_bytes>\d+) "
    r"hysteresis_ns=(?P<flowlet_hysteresis_ns>\d+)"
    r"(?: source_decisions=(?P<source_flowlet_decisions>\d+)"
    r" source_switches=(?P<source_flowlet_switches>\d+))?"
)

PATH_SUMMARY_RE = re.compile(r"\[NS3 PATH SUMMARY\](?P<fields>[^\r\n]+)")
PACKET_DLB_DETAIL_RE = re.compile(
    r"\[NS3 PACKET DLB SUMMARY\][^\r\n]* "
    r"reordered_packets=(?P<reordered_packets>\d+) "
    r"reordered_bytes=(?P<reordered_bytes>\d+) "
    r"reorder_drained_packets=(?P<reorder_drained_packets>\d+) "
    r"reorder_drained_bytes=(?P<reorder_drained_bytes>\d+) "
    r"reorder_peak_bytes=(?P<reorder_peak_bytes>\d+) "
    r"duplicate_packets=(?P<duplicate_packets>\d+) "
    r"reorder_nacks=(?P<reorder_nacks>\d+)"
    r"(?: selective_credit_acks=(?P<selective_credit_acks>\d+) "
    r"selective_credit_bytes=(?P<selective_credit_bytes>\d+) "
    r"selective_credit_ooo_acks=(?P<selective_credit_ooo_acks>\d+))?"
)


def write_config(
    run_dir: Path,
    fct_output_file: Optional[Path] = None,
    buffer_size_mib: int = 32,
    global_bdp_window: bool = False,
    has_window: bool = True,
    bandwidth_monitor: bool = False,
    bandwidth_monitor_interval_us: int = 50,
    bandwidth_monitor_end_us: int = 20000,
    pfc_output: bool = False,
    qp_monitor: bool = False,
    qp_monitor_interval_us: int = 10,
    qp_monitor_end_us: int = 20000,
) -> Path:
    run_dir.mkdir(parents=True, exist_ok=True)
    for stale_name in (
        "EndToEnd.csv",
        "fct.txt",
        "fct_summary.csv",
        "link_load.csv",
        "path_dispersion.csv",
        "packet_dlb_paths.csv",
        "packet_dlb_paths.csv.tmp",
        "pfc.txt",
        "route_choices.csv",
        "route_choices.csv.tmp",
        "run.log",
        "send.txt",
        "spray_subflows.csv",
        "stripe_metrics.csv",
        "stripe_flow_metrics.csv",
        "bandwidth.csv",
        "qp_rate.csv",
        "qp_cnp.csv",
    ):
        stale_path = run_dir / stale_name
        if stale_path.exists():
            stale_path.unlink()
    flow_file = run_dir / "flow.txt"
    trace_file = run_dir / "trace.txt"
    flow_file.write_text("0\n")
    trace_file.write_text("0\n")
    monitor_lines = []
    monitor_end_us = 0
    if bandwidth_monitor:
        monitor_lines.extend(
            [
                f"BW_MON_FILE {run_dir / 'bandwidth.csv'}",
                f"BW_MON_INTERVAL {bandwidth_monitor_interval_us}",
            ]
        )
        monitor_end_us = max(monitor_end_us, bandwidth_monitor_end_us)
    if qp_monitor:
        monitor_lines.extend(
            [
                f"RATE_MON_FILE {run_dir / 'qp_rate.csv'}",
                f"CNP_MON_FILE {run_dir / 'qp_cnp.csv'}",
                f"QP_MON_INTERVAL {qp_monitor_interval_us}",
            ]
        )
        monitor_end_us = max(monitor_end_us, qp_monitor_end_us)
    if monitor_lines:
        monitor_lines.extend(["MON_START 0", f"MON_END {monitor_end_us}"])

    config = run_dir / "ns3.conf"
    config.write_text(
        CONFIG_TEMPLATE.format(
            flow_file=flow_file,
            trace_file=trace_file,
            fct_output_file=fct_output_file or run_dir / "fct.txt",
            pfc_output_file=run_dir / "pfc.txt" if pfc_output else "/dev/null",
            buffer_size_mib=buffer_size_mib,
            global_t=1 if global_bdp_window else 0,
            has_win=1 if has_window else 0,
            bandwidth_monitor_config="\n".join(monitor_lines),
        )
    )
    return config


def read_jct(path: Path) -> Optional[float]:
    if not path.exists():
        return None
    for line in reversed(path.read_text(errors="replace").splitlines()):
        for field in reversed([field.strip() for field in line.split(",")]):
            try:
                return float(field)
            except ValueError:
                continue
    return None


def count_file_lines(path: Path) -> int:
    if not path.exists():
        return 0
    with path.open("rb") as input_file:
        return sum(1 for _ in input_file)


def percentile(values: Sequence[float], q: float) -> Optional[float]:
    if not values:
        return None
    if len(values) == 1:
        return values[0]
    ordered = sorted(values)
    pos = (len(ordered) - 1) * q
    lo = math.floor(pos)
    hi = math.ceil(pos)
    if lo == hi:
        return ordered[lo]
    return ordered[lo] * (hi - pos) + ordered[hi] * (pos - lo)


def write_csv(path: Path, rows: Sequence[dict[str, object]]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    if not rows:
        path.write_text("")
        return
    fieldnames: list[str] = []
    for row in rows:
        for key in row:
            if key not in fieldnames:
                fieldnames.append(key)
    with path.open("w", newline="") as output:
        writer = csv.DictWriter(output, fieldnames=fieldnames)
        writer.writeheader()
        writer.writerows(rows)


def parse_summary(log_path: Path) -> dict[str, str]:
    if not log_path.exists():
        return {}
    text = log_path.read_text(errors="replace")
    result: dict[str, str] = {}
    matches = list(SUMMARY_RE.finditer(text))
    if matches:
        result.update(matches[-1].groupdict())
    flowlet_matches = list(FLOWLET_SUMMARY_RE.finditer(text))
    if flowlet_matches:
        result.update(flowlet_matches[-1].groupdict())
    path_matches = list(PATH_SUMMARY_RE.finditer(text))
    if path_matches:
        for key, value in re.findall(
            r"([a-zA-Z0-9_]+)=(\d+)", path_matches[-1].group("fields")
        ):
            result[key] = value
    packet_dlb_matches = list(PACKET_DLB_DETAIL_RE.finditer(text))
    if packet_dlb_matches:
        result.update(packet_dlb_matches[-1].groupdict())
    return result


def parse_fct(path: Path) -> list[dict[str, object]]:
    rows: list[dict[str, object]] = []
    if not path.exists():
        return rows
    for line in path.read_text(errors="replace").splitlines():
        fields = line.split()
        if len(fields) < 14:
            continue
        rows.append(
            {
                "sip_hex": fields[0].lower(),
                "dip_hex": fields[1].lower(),
                "sport": int(fields[2]),
                "dport": int(fields[3]),
                "bytes": int(fields[4]),
                "start_ns": int(fields[5]),
                "fct_ns": int(fields[6]),
                "standalone_fct_ns": int(fields[7]),
                "orig_src": int(fields[8]),
                "orig_dst": int(fields[9]),
                "leg_kind": fields[10],
                "leg_index": int(fields[11]),
                "leg_count": int(fields[12]),
                "flow_id": int(fields[13]),
            }
        )
    return rows


def qp_key(row: dict[str, object]) -> tuple[str, str, int, int]:
    return (
        str(row["sip_hex"]).lower(),
        str(row["dip_hex"]).lower(),
        int(row["sport"]),
        int(row["dport"]),
    )


def logical_key(row: dict[str, object]) -> tuple[int, int, int]:
    return (int(row["flow_id"]), int(row["orig_src"]), int(row["orig_dst"]))


def parse_route_choices(
    path: Path,
) -> dict[tuple[str, str, int, int], list[dict[str, object]]]:
    by_qp: dict[tuple[str, str, int, int], list[dict[str, object]]] = defaultdict(list)
    if not path.exists():
        return by_qp
    with path.open(newline="") as input_file:
        for row in csv.DictReader(input_file):
            key = (
                row["sip_hex"].lower(),
                row["dip_hex"].lower(),
                int(row["sport"]),
                int(row["dport"]),
            )
            by_qp[key].append(
                {
                    "sw_id": int(row["sw_id"]),
                    "node_type": int(row.get("node_type", "1") or 1),
                    "in_dev": int(row["in_dev"]),
                    "out_dev": int(row["out_dev"]),
                    "next_hop_count": int(row["next_hop_count"]),
                    "packets": int(row["packets"]),
                    "bytes": int(row["bytes"]),
                    "routing_mode": row.get("routing_mode", "ecmp_hash"),
                    "bind_candidate_count": int(
                        row.get("bind_candidate_count", "0") or 0
                    ),
                    "bind_queue_bytes": int(row.get("bind_queue_bytes", "0") or 0),
                    "bind_tx_bytes": int(row.get("bind_tx_bytes", "0") or 0),
                    "bind_prior_port_qps": int(
                        row.get("bind_prior_port_qps", "0") or 0
                    ),
                    "bind_path_score_ns": int(
                        row.get("bind_path_score_ns", "0") or 0
                    ),
                    "bind_path_queue_delay_ns": int(
                        row.get("bind_path_queue_delay_ns", "0") or 0
                    ),
                    "bind_path_propagation_ns": int(
                        row.get("bind_path_propagation_ns", "0") or 0
                    ),
                    "bind_path_reserved_bytes": int(
                        row.get("bind_path_reserved_bytes", "0") or 0
                    ),
                    "bind_path_hops": int(
                        row.get("bind_path_hops", "0") or 0
                    ),
                    "flowlet_decisions": int(
                        row.get("flowlet_decisions", "0") or 0
                    ),
                    "flowlet_switches": int(
                        row.get("flowlet_switches", "0") or 0
                    ),
                    "flowlet_gap_triggers": int(
                        row.get("flowlet_gap_triggers", "0") or 0
                    ),
                    "flowlet_byte_triggers": int(
                        row.get("flowlet_byte_triggers", "0") or 0
                    ),
                    "flowlet_link_triggers": int(
                        row.get("flowlet_link_triggers", "0") or 0
                    ),
                    "flowlet_last_id": int(
                        row.get("flowlet_last_id", "0") or 0
                    ),
                    "flowlet_selected_score_ns": int(
                        row.get("flowlet_selected_score_ns", "0") or 0
                    ),
                    "flowlet_previous_score_ns": int(
                        row.get("flowlet_previous_score_ns", "0") or 0
                    ),
                }
            )
    return by_qp


def load_subflow_rows(path: Path) -> list[dict[str, object]]:
    if not path.exists():
        return []
    out: list[dict[str, object]] = []
    with path.open(newline="") as input_file:
        for row in csv.DictReader(input_file):
            converted: dict[str, object] = dict(row)
            for key in (
                "orig_src",
                "orig_dst",
                "physical_src",
                "physical_dst",
                "flow_id",
                "tag_id",
                "channel_id",
                "leg_index",
                "leg_count",
                "stripe_index",
                "stripe_count",
                "sport",
                "dport",
                "bytes",
            ):
                converted[key] = int(converted[key])
            converted["sip_hex"] = str(converted["sip_hex"]).lower()
            converted["dip_hex"] = str(converted["dip_hex"]).lower()
            out.append(converted)
    return out


def parse_bandwidth_stats(path: Path) -> dict[str, object]:
    """Summarize sampled per-port bandwidth without mixing time slices."""
    if not path.exists() or path.stat().st_size == 0:
        return {
            "bandwidth_samples": 0,
            "bandwidth_sample_times": 0,
            "bandwidth_max_gbps": None,
            "bandwidth_mean_gbps": None,
            "bandwidth_max_mean_ratio": None,
            "bandwidth_interval_ratio_mean": None,
            "bandwidth_interval_ratio_max": None,
            "bandwidth_peak_time_ns": None,
        }

    values: list[float] = []
    by_time: dict[int, list[float]] = defaultdict(list)
    with path.open(newline="") as input_file:
        reader = csv.DictReader(input_file, skipinitialspace=True)
        for row in reader:
            try:
                timestamp = int(str(row["time"]).strip())
                bandwidth = float(str(row["bandwidth"]).strip())
            except (KeyError, TypeError, ValueError):
                continue
            if not math.isfinite(bandwidth) or bandwidth < 0:
                continue
            values.append(bandwidth)
            by_time[timestamp].append(bandwidth)

    interval_ratios: dict[int, float] = {}
    for timestamp, samples in by_time.items():
        mean_value = statistics.mean(samples)
        if mean_value:
            interval_ratios[timestamp] = max(samples) / mean_value

    overall_mean = statistics.mean(values) if values else None
    peak_time = (
        max(interval_ratios, key=interval_ratios.get)
        if interval_ratios
        else None
    )
    return {
        "bandwidth_samples": len(values),
        "bandwidth_sample_times": len(by_time),
        "bandwidth_max_gbps": max(values) if values else None,
        "bandwidth_mean_gbps": overall_mean,
        "bandwidth_max_mean_ratio": (
            max(values) / overall_mean
            if values and overall_mean
            else None
        ),
        "bandwidth_interval_ratio_mean": (
            statistics.mean(interval_ratios.values())
            if interval_ratios
            else None
        ),
        "bandwidth_interval_ratio_max": (
            max(interval_ratios.values())
            if interval_ratios
            else None
        ),
        "bandwidth_peak_time_ns": peak_time,
    }


def summarize_run(run_dir: Path) -> dict[str, object]:
    fct_rows = parse_fct(run_dir / "fct.txt")
    subflow_rows = load_subflow_rows(run_dir / "spray_subflows.csv")
    routes_by_qp = parse_route_choices(run_dir / "route_choices.csv")

    qp_fct = {qp_key(row): int(row["fct_ns"]) for row in fct_rows}
    logical_fct_groups: dict[tuple[int, int, int], list[int]] = defaultdict(list)
    for row in fct_rows:
        logical_fct_groups[logical_key(row)].append(int(row["fct_ns"]))
    logical_fcts = [max(values) for values in logical_fct_groups.values()]

    dispersion_rows: list[dict[str, object]] = []
    by_logical: dict[tuple[int, int, int], list[dict[str, object]]] = defaultdict(list)
    for row in subflow_rows:
        by_logical[logical_key(row)].append(row)

    for key, rows in by_logical.items():
        path_signatures = set()
        routed_qps = 0
        largest_local_choice_set = 1
        for row in rows:
            route_rows = routes_by_qp.get(qp_key(row), [])
            if route_rows:
                routed_qps += 1
                largest_local_choice_set = max(
                    largest_local_choice_set,
                    *(int(route["next_hop_count"]) for route in route_rows),
                )
                signature = tuple(
                    sorted(
                        (r["sw_id"], r["in_dev"], r["out_dev"])
                        for r in route_rows
                    )
                )
                path_signatures.add(signature)
        subflows = len(rows)
        unique_paths = len(path_signatures)
        target_unique_paths = min(routed_qps, largest_local_choice_set)
        is_fabric = int(
            any(
                int(row["physical_src"]) // GPUS_PER_SERVER
                != int(row["physical_dst"]) // GPUS_PER_SERVER
                for row in rows
            )
        )
        dispersion_rows.append(
            {
                "flow_id": key[0],
                "orig_src": key[1],
                "orig_dst": key[2],
                "is_fabric": is_fabric,
                "subflows": subflows,
                "routed_subflows": routed_qps,
                "unique_paths": unique_paths,
                "path_spread": unique_paths / routed_qps if routed_qps else "",
                "hash_collision": int(unique_paths < routed_qps) if routed_qps else 0,
                "largest_local_choice_set": largest_local_choice_set,
                "target_unique_paths": target_unique_paths,
                "path_coverage": unique_paths / target_unique_paths
                if target_unique_paths
                else "",
                "avoidable_collision": int(unique_paths < target_unique_paths)
                if target_unique_paths
                else 0,
                "logical_fct_ns": max(
                    (qp_fct.get(qp_key(row), 0) for row in rows),
                    default=0,
                ),
            }
        )

    link_bytes: dict[tuple[int, int], int] = defaultdict(int)
    source_nic_bytes: dict[tuple[int, int], int] = defaultdict(int)
    for qp, route_rows in routes_by_qp.items():
        source_node = (int(qp[0], 16) >> 8) & 0xFFFF
        destination_node = (int(qp[1], 16) >> 8) & 0xFFFF
        is_fabric_qp = (
            source_node // GPUS_PER_SERVER
            != destination_node // GPUS_PER_SERVER
        )
        for row in route_rows:
            link_bytes[(row["sw_id"], row["out_dev"])] += row["bytes"]
            if row["node_type"] == 0 and is_fabric_qp:
                source_nic_bytes[(row["sw_id"], row["out_dev"])] += row["bytes"]
    link_rows = [
        {"sw_id": sw, "out_dev": out, "bytes": bytes_value}
        for (sw, out), bytes_value in sorted(link_bytes.items())
    ]
    source_nic_rows = [
        {"gpu_id": gpu, "out_dev": out, "bytes": bytes_value}
        for (gpu, out), bytes_value in sorted(source_nic_bytes.items())
    ]

    write_csv(run_dir / "path_dispersion.csv", dispersion_rows)
    write_csv(run_dir / "link_load.csv", link_rows)
    write_csv(run_dir / "source_nic_load.csv", source_nic_rows)

    fabric_dispersion_rows = [row for row in dispersion_rows if row["is_fabric"]]
    spreads = [
        float(row["path_spread"])
        for row in fabric_dispersion_rows
        if row["path_spread"] != ""
    ]
    coverages = [
        float(row["path_coverage"])
        for row in fabric_dispersion_rows
        if row["path_coverage"] != ""
    ]
    unique_paths = [float(row["unique_paths"]) for row in fabric_dispersion_rows]
    link_values = [float(row["bytes"]) for row in link_rows]
    source_ports_by_gpu: dict[int, set[int]] = defaultdict(set)
    source_port_bytes: dict[int, int] = defaultdict(int)
    for row in source_nic_rows:
        if int(row["bytes"]) <= 0:
            continue
        source_ports_by_gpu[int(row["gpu_id"])].add(int(row["out_dev"]))
        source_port_bytes[int(row["out_dev"])] += int(row["bytes"])
    source_active_port_counts = [
        len(ports) for ports in source_ports_by_gpu.values()
    ]
    source_total_bytes = sum(source_port_bytes.values())
    source_port_shares = ",".join(
        f"{port}:{100.0 * bytes_value / source_total_bytes:.2f}%"
        for port, bytes_value in sorted(source_port_bytes.items())
    ) if source_total_bytes else ""
    physical_fcts = [float(row["fct_ns"]) for row in fct_rows]
    dynamic_bindings = [
        row
        for route_rows in routes_by_qp.values()
        for row in route_rows
        if row.get("routing_mode") in {
            "dynamic_qp",
            "path_aware_qp",
            "dynamic_flowlet",
            "dual_table_flowlet",
            "packet_dlb",
            "switch_packet_dlb",
        }
    ]
    path_aware_bindings = [
        row
        for row in dynamic_bindings
        if row.get("routing_mode") in {"path_aware_qp", "dual_table_flowlet"}
    ]
    dynamic_bind_queue_bytes = [
        float(row["bind_queue_bytes"]) for row in dynamic_bindings
    ]
    path_scores = [float(row["bind_path_score_ns"]) for row in path_aware_bindings]
    path_queue_delays = [
        float(row["bind_path_queue_delay_ns"]) for row in path_aware_bindings
    ]
    path_reserved_bytes = [
        float(row["bind_path_reserved_bytes"]) for row in path_aware_bindings
    ]
    path_hops = [float(row["bind_path_hops"]) for row in path_aware_bindings]
    flowlet_bindings: dict[tuple[object, ...], dict[str, object]] = {}
    for qp, route_rows in routes_by_qp.items():
        for route in route_rows:
            if route.get("routing_mode") in {
                "dynamic_flowlet",
                "dual_table_flowlet",
                "packet_dlb",
                "switch_packet_dlb",
            }:
                flowlet_bindings[(*qp, route["sw_id"])] = route
    flowlet_binding_rows = list(flowlet_bindings.values())

    fct_summary = {
        "physical_qps": len(fct_rows),
        "logical_flows": len(logical_fcts),
        "physical_fct_p50_ns": percentile(physical_fcts, 0.50),
        "physical_fct_p95_ns": percentile(physical_fcts, 0.95),
        "physical_fct_p99_ns": percentile(physical_fcts, 0.99),
        "logical_fct_p50_ns": percentile(logical_fcts, 0.50),
        "logical_fct_p95_ns": percentile(logical_fcts, 0.95),
        "logical_fct_p99_ns": percentile(logical_fcts, 0.99),
        "logical_fct_max_ns": max(logical_fcts) if logical_fcts else None,
    }
    write_csv(run_dir / "fct_summary.csv", [fct_summary])

    link_mean = statistics.mean(link_values) if link_values else None
    link_stdev = statistics.pstdev(link_values) if len(link_values) > 1 else 0.0
    bandwidth_summary = parse_bandwidth_stats(run_dir / "bandwidth.csv")
    return {
        **fct_summary,
        **bandwidth_summary,
        "subflow_records": len(subflow_rows),
        "route_qps": len(routes_by_qp),
        "route_rows": sum(len(rows) for rows in routes_by_qp.values()),
        "fabric_logical_flows": len(fabric_dispersion_rows),
        "mean_unique_paths_per_flow": statistics.mean(unique_paths)
        if unique_paths
        else None,
        "mean_path_spread": statistics.mean(spreads) if spreads else None,
        "mean_path_coverage": statistics.mean(coverages) if coverages else None,
        "hash_collision_ratio": statistics.mean(
            [float(row["hash_collision"]) for row in fabric_dispersion_rows]
        )
        if fabric_dispersion_rows
        else None,
        "avoidable_collision_ratio": statistics.mean(
            [float(row["avoidable_collision"]) for row in fabric_dispersion_rows]
        )
        if fabric_dispersion_rows
        else None,
        "dynamic_qp_bindings": len(dynamic_bindings),
        "dynamic_bind_queue_p50": percentile(dynamic_bind_queue_bytes, 0.50),
        "dynamic_bind_queue_p95": percentile(dynamic_bind_queue_bytes, 0.95),
        "dynamic_bind_queue_max": max(dynamic_bind_queue_bytes)
        if dynamic_bind_queue_bytes
        else None,
        "dynamic_bind_zero_queue_ratio": statistics.mean(
            [float(value == 0) for value in dynamic_bind_queue_bytes]
        )
        if dynamic_bind_queue_bytes
        else None,
        "path_aware_qp_bindings": len(path_aware_bindings),
        "path_score_p50_ns": percentile(path_scores, 0.50),
        "path_score_p95_ns": percentile(path_scores, 0.95),
        "path_queue_delay_p95_ns": percentile(path_queue_delays, 0.95),
        "path_reserved_bytes_p95": percentile(path_reserved_bytes, 0.95),
        "path_hops_mean": statistics.mean(path_hops) if path_hops else None,
        "flowlet_binding_count": len(flowlet_binding_rows),
        "flowlet_route_decisions": sum(
            int(row["flowlet_decisions"]) for row in flowlet_binding_rows
        ),
        "flowlet_route_switches": sum(
            int(row["flowlet_switches"]) for row in flowlet_binding_rows
        ),
        "source_gpu_count": len(source_ports_by_gpu),
        "source_nic_active_ports_min": min(source_active_port_counts)
        if source_active_port_counts
        else None,
        "source_nic_active_ports_mean": statistics.mean(
            source_active_port_counts
        )
        if source_active_port_counts
        else None,
        "source_nic_active_ports_max": max(source_active_port_counts)
        if source_active_port_counts
        else None,
        "source_nic_port_shares": source_port_shares,
        "link_count": len(link_values),
        "link_bytes_total": sum(link_values) if link_values else None,
        "link_bytes_mean": link_mean,
        "link_bytes_p95": percentile(link_values, 0.95),
        "link_bytes_max": max(link_values) if link_values else None,
        "link_max_mean_ratio": max(link_values) / link_mean
        if link_values and link_mean
        else None,
        "link_bytes_cov": link_stdev / link_mean
        if link_values and link_mean
        else None,
    }


DIFFR_MODES = ("min_packet", "detour_static", "diffr_local_packet", "diffr_local_remote_packet",
               "diffr_redundancy_packet")


def run_one(args: argparse.Namespace, topology_name: str, policy: str) -> dict[str, object]:
    jct_only = bool(getattr(args, "jct_only", False))
    fct_only = bool(getattr(args, "fct_only", False))
    no_fct_output = bool(getattr(args, "no_fct_output", False))
    run_dir = args.output_dir / topology_name / policy
    diffr = policy if policy in DIFFR_MODES else None
    if diffr:
        if args.pxn_policy != "off" or args.nvls_enable or args.threads != 1 or jct_only:
            raise ValueError("DiffR requires --threads 1, PXN and NVLS off, and completion tracing")
        if not 0 <= args.diffr_tq <= 2**32 - 1:
            raise ValueError("invalid DiffR queue threshold in bytes")
        if not 0 <= args.diffr_detour_cap_pct <= 100:
            raise ValueError("--diffr-detour-cap-pct must be 0..100")
        if args.diffr_detour_cap_pct != 100 and diffr not in ("diffr_local_remote_packet", "diffr_redundancy_packet"):
            raise ValueError("detour caps require a DiffR mode with remote feedback")
        if diffr == "diffr_redundancy_packet" and not (args.diffr_demand and args.diffr_demand.is_file()):
            raise ValueError("redundancy routing requires a pre-run --diffr-demand matrix")
        if (run_dir / "counters.csv").exists():
            raise ValueError("use a new output directory for a DiffR run")
        # Reuse the switch packet transport (NIC arbitration and receiver credits).
        policy = "spray_switch_dlb"
        fct_only = True
    config = write_config(
        run_dir,
        Path("/dev/null") if jct_only or no_fct_output else None,
        args.buffer_size_mib,
        args.global_bdp_window,
        not args.disable_send_window,
        args.bandwidth_monitor,
        args.bandwidth_monitor_interval_us,
        args.bandwidth_monitor_end_us,
        args.pfc_output,
        args.qp_monitor,
        args.qp_monitor_interval_us,
        args.qp_monitor_end_us,
    )
    if jct_only or fct_only:
        (run_dir / "send.txt").symlink_to("/dev/null")
    route_choice_file = run_dir / "route_choices.csv"
    env = os.environ.copy()
    direct_qp_launch = bool(
        args.direct_qp_launch
        or (
            env.get("AS_NS3_DIRECT_QP_LAUNCH")
            and env["AS_NS3_DIRECT_QP_LAUNCH"] != "0"
        )
    )
    repeat_layer_cache = bool(
        args.repeat_layer_cache
        or (
            env.get("AS_REPEAT_LAYER_CACHE")
            and env["AS_REPEAT_LAYER_CACHE"] != "0"
        )
    )
    env.update(
        {
            "AS_SEND_LAT": str(args.send_latency),
            "AS_NVLS_ENABLE": "1" if args.nvls_enable else "0",
            "AS_PXN_ENABLE": "1" if args.pxn_policy != "off" else "0",
            "AS_PXN_POLICY": args.pxn_policy,
            "AS_NS3_ROUTING_POLICY": policy,
            "AS_NS3_SPRAY_WIDTH": str(args.spray_width),
            "AS_NS3_MULTI_QP_COUNT": str(args.multi_qp_count),
            "AS_NS3_SWITCH_DLB_LANE_WORKERS": str(
                args.switch_dlb_lane_workers
            ),
            "AS_NS3_SWITCH_DLB_LANE_CHUNKS": str(
                args.switch_dlb_lane_chunks
            ),
            "AS_NS3_SWITCH_DLB_LANE_WORKER_MIN_BYTES": str(
                args.switch_dlb_lane_worker_min_mib * 1024 * 1024
            ),
            "AS_NS3_SWITCH_DLB_LANE_CHUNK_MIN_BYTES": str(
                args.switch_dlb_lane_chunk_min_mib * 1024 * 1024
            ),
            "AS_NS3_SWITCH_DLB_PATH_CANDIDATE_WIDTH": str(
                args.switch_dlb_path_candidate_width
            ),
            "AS_NS3_SWITCH_DLB_P2R_LANE_LATENCY_COMPENSATION_NS": str(
                args.p2r_lane_latency_compensation_us * 1000
            ),
            "AS_NS3_PACKET_DLB_PATH_SAMPLE_WIDTH": str(
                args.packet_dlb_path_width
            ),
            "AS_NS3_PACKET_DLB_BALANCED_THREE_HOP": (
                "1" if args.packet_dlb_balanced_three_hop else "0"
            ),
            "AS_NS3_PACKET_DLB_TWO_FOUR_HOP": (
                "1" if args.packet_dlb_two_four_hop else "0"
            ),
            "AS_NS3_PACKET_DLB_HOP_AWARE": (
                "1" if args.packet_dlb_hop_aware else "0"
            ),
            "AS_NS3_PACKET_DLB_EXTRA_HOP_PENALTY_NS": str(
                max(0, args.packet_dlb_extra_hop_penalty_ns)
            ),
        "AS_NS3_PACKET_DLB_SELECTIVE_CREDIT": (
				"0"
				if args.disable_packet_dlb_selective_credit
				or policy == "spray_packet_dlb_legacy"
				else "1"
			),
            "AS_NS3_PACKET_DLB_WINDOW_BYTES": str(
                max(0, args.packet_window_bytes)
            ),
        "AS_NS3_PACKET_DLB_OUT_OF_ORDER_COMPLETION": (
				"1"
				if args.packet_dlb_out_of_order_completion
				and policy != "spray_packet_dlb_legacy"
				else "0"
			),
            "AS_NS3_PACKET_DLB_OUT_OF_ORDER_MIN_BYTES": str(
                args.packet_dlb_out_of_order_min_mib * 1024 * 1024
            ),
            "AS_NS3_PACKET_DLB_P2R_CAPACITY_PAIRING": (
                "1" if args.p2r_capacity_pairing else "0"
            ),
            "AS_NS3_PACKET_DLB_P2R_DYNAMIC_ENDPOINT_PAIRING": (
                "1" if args.p2r_dynamic_endpoint_pairing else "0"
            ),
            "AS_NS3_PACKET_DLB_P2R_CROSS_CAPACITY_PAIRING": (
                "1" if args.p2r_cross_capacity_pairing else "0"
            ),
            "AS_NS3_SWITCH_DLB_P2R_SOURCE_COMPLETION_AWARE": (
                "1" if args.p2r_source_completion_aware else "0"
            ),
            "AS_NS3_SWITCH_DLB_P2R_HYBRID_ENDPOINT_PAIRING": (
                "1" if args.p2r_hybrid_endpoint_pairing else "0"
            ),
            "AS_NS3_SWITCH_DLB_ENDPOINT_ETA": (
                "0" if args.disable_switch_dlb_endpoint_eta else "1"
            ),
            "AS_NS3_SWITCH_DLB_LOW_CONCURRENCY_LEGACY": (
                "0"
                if args.disable_switch_dlb_low_concurrency_legacy
                else "1"
            ),
            "AS_NS3_SWITCH_DLB_BULK_MAKESPAN": (
                "0" if args.disable_switch_dlb_bulk_makespan else "1"
            ),
            "AS_NS3_SWITCH_DLB_SMALL_COLLECTIVE_MAKESPAN": (
                "0"
                if args.disable_switch_dlb_small_collective_makespan
                else "1"
            ),
            "AS_NS3_SWITCH_DLB_SMALL_COLLECTIVE_MIN_BYTES": str(
                args.switch_dlb_small_collective_min_mib * 1024 * 1024
            ),
            "AS_NS3_SWITCH_DLB_SMALL_COLLECTIVE_MAX_BYTES": str(
                args.switch_dlb_small_collective_max_mib * 1024 * 1024
            ),
            "AS_NS3_SWITCH_DLB_SMALL_COLLECTIVE_MIN_ACTIVE_QPS": str(
                args.switch_dlb_small_collective_min_active_qps
            ),
            "AS_NS3_SWITCH_DLB_HYBRID_MAKESPAN": (
                "1" if args.switch_dlb_hybrid_makespan else "0"
            ),
            "AS_NS3_SWITCH_DLB_GLOBAL_MAKESPAN": (
                "1" if args.switch_dlb_global_makespan else "0"
            ),
            "AS_NS3_SWITCH_DLB_ASYMMETRIC_LIVE_ETA": (
                "1" if args.switch_dlb_asymmetric_live_eta else "0"
            ),
            "AS_NS3_SWITCH_DLB_GLOBAL_WORK_CONSERVING_LANES": (
                "1"
                if args.switch_dlb_global_work_conserving_lanes
                else "0"
            ),
            "AS_NS3_SWITCH_DLB_GLOBAL_EARLIEST_SOURCE_WAKEUP": (
                "1"
                if args.switch_dlb_global_earliest_source_wakeup
                else "0"
            ),
            "AS_NS3_SWITCH_DLB_SHARED_SOURCE_LEDGER": (
                "1" if args.switch_dlb_shared_source_ledger else "0"
            ),
            "AS_NS3_SWITCH_DLB_RESERVE_ALL_PATH_EDGES": (
                "1" if args.switch_dlb_reserve_all_path_edges else "0"
            ),
            "AS_NS3_SWITCH_DLB_GLOBAL_MAKESPAN_MAX_BYTES": str(
                args.switch_dlb_global_makespan_max_mib * 1024 * 1024
            ),
            "AS_NS3_SWITCH_DLB_BULK_MAKESPAN_MIN_BYTES": str(
                args.switch_dlb_bulk_threshold_mib * 1024 * 1024
            ),
            "AS_NS3_SWITCH_DLB_HYBRID_INDIRECT_MIN_BYTES": str(
                args.switch_dlb_hybrid_indirect_min_mib * 1024 * 1024
            ),
            "AS_NS3_SWITCH_DLB_SOURCE_SERVICE_MAX_BYTES": str(
                args.switch_dlb_source_service_max_mib * 1024 * 1024
            ),
            "AS_NS3_SWITCH_DLB_EAGER_PREBIND_MAX_BYTES": str(
                args.switch_dlb_eager_prebind_max_mib * 1024 * 1024
            ),
            "AS_NS3_DYNAMIC_CHUNKS": str(
                getattr(args, "dynamic_chunks", 8)
            ),
            "AS_NS3_FLOWLET_GAP_NS": str(args.flowlet_gap_ns),
            "AS_NS3_FLOWLET_BYTES": str(args.flowlet_bytes),
            "AS_NS3_FLOWLET_HYSTERESIS_NS": str(args.flowlet_hysteresis_ns),
            "AS_NS3_COMPLETION_LOG": "0" if jct_only else "1",
            "AS_FCT_OUTPUT": "0" if jct_only or no_fct_output else "1",
            "AS_NS3_ROUTING_STATS": (
                "1" if not jct_only or args.jct_routing_stats else "0"
            ),
            "AS_NS3_PFC_FLUSH": "1" if args.pfc_output else "0",
            "AS_NS3_DIRECT_QP_LAUNCH": "1" if direct_qp_launch else "0",
            "AS_REPEAT_LAYER_CACHE": "1" if repeat_layer_cache else "0",
            "AS_COMMUNICATOR_GATE_SUMMARY": (
                "1" if args.communicator_gate_summary else "0"
            ),
        }
    )
    env.update(getattr(args, "extra_env", {}))
    if diffr:
        env.update(AS_DIFFR_MODE=diffr, AS_DIFFR_DIR=str(run_dir.resolve()),
                   AS_DIFFR_DETOUR_CAP_PCT=str(args.diffr_detour_cap_pct),
                   AS_DIFFR_TQ=str(args.diffr_tq), AS_DIFFR_LOW=str(args.diffr_tq // 2),
                   AS_DIFFR_SCOPE=args.diffr_relay_scope, AS_DIFFR_SEED=str(args.diffr_seed))
        if diffr == "diffr_redundancy_packet":
            env["AS_DIFFR_DEMAND"] = str(args.diffr_demand.resolve())
    for variable in (
        "AS_NS3_SUBFLOW_OUTPUT_FILE",
        "AS_NS3_ROUTE_CHOICE_FILE",
        "AS_NS3_ROUTE_CHOICE_DUMP_INTERVAL_MS",
        "AS_NS3_PACKET_DLB_PATH_STATS_FILE",
        "AS_NS3_STRIPE_METRICS_FILE",
    ):
        env.pop(variable, None)
    if args.packet_dlb_path_stats:
        env["AS_NS3_PACKET_DLB_PATH_STATS_FILE"] = str(
            run_dir / "packet_dlb_paths.csv"
        )
    if not jct_only and not fct_only:
        env["AS_NS3_STRIPE_METRICS_FILE"] = str(
            run_dir / "stripe_metrics.csv"
        )
    # FCT-only runs keep the completion records but skip million-row routing
    # dumps; use the normal diagnostic mode when route/path statistics are
    # needed.
    if not jct_only and not fct_only:
        env.update(
            {
                "AS_NS3_SUBFLOW_OUTPUT_FILE": str(run_dir / "spray_subflows.csv"),
                "AS_NS3_ROUTE_CHOICE_FILE": str(route_choice_file),
                "AS_NS3_ROUTE_CHOICE_DUMP_INTERVAL_MS": str(
                    args.route_dump_interval_ms
                ),
                "AS_NS3_PACKET_DLB_PATH_STATS_FILE": str(
                    run_dir / "packet_dlb_paths.csv"
                ),
            }
        )
    command = [
        str(args.binary),
        "-t",
        str(args.threads),
        "-w",
        str(args.workload),
        "-n",
        str(TOPOLOGIES[topology_name]),
        "-c",
        str(config),
        "-o",
        str(run_dir) + "/",
    ]
    started = time.monotonic()
    status = "success"
    return_code: object = 0
    log_path = run_dir / "run.log"
    with log_path.open("w") as log:
        proc = subprocess.Popen(
            command,
            cwd=run_dir,
            env=env,
            stdout=log,
            stderr=subprocess.STDOUT,
        )
        saw_jct = False
        jct_seen_at: Optional[float] = None
        route_seen_at: Optional[float] = None
        fct_signature: Optional[tuple[int, int]] = None
        fct_idle_since: Optional[float] = None
        while True:
            now = time.monotonic()
            current_jct = read_jct(run_dir / "EndToEnd.csv")
            fct_path = run_dir / "fct.txt"
            fct_records = (
                count_file_lines(fct_path)
                if args.expected_fct_count > 0
                else 0
            )
            expected_fct_ready = (
                args.expected_fct_count == 0
                or fct_records >= args.expected_fct_count
            )
            if current_jct is not None and not saw_jct:
                saw_jct = True
                jct_seen_at = now
                log.write(f"\n[RUNNER] EndToEnd.csv complete with JCT={current_jct}\n")
                log.flush()
            if (
                jct_only
                and saw_jct
                and jct_seen_at is not None
                and now - jct_seen_at >= args.route_dump_grace_seconds
            ):
                log.write("\n[RUNNER] JCT observed; terminating JCT-only run.\n")
                log.flush()
                if proc.poll() is None:
                    proc.terminate()
                    try:
                        proc.wait(timeout=10)
                    except subprocess.TimeoutExpired:
                        proc.kill()
                        proc.wait(timeout=10)
                # A completed JCT is the success condition in this mode; the
                # runner deliberately stops NS3 before its optional teardown.
                return_code = 0
                break
            if fct_only and saw_jct and not diffr:
                if args.expected_fct_count > 0 and expected_fct_ready:
                    log.write(
                        "\n[RUNNER] JCT observed and expected FCT count "
                        f"reached ({fct_records}/{args.expected_fct_count}); "
                        "terminating FCT-only run.\n"
                    )
                    log.flush()
                    if proc.poll() is None:
                        proc.terminate()
                        try:
                            proc.wait(timeout=10)
                        except subprocess.TimeoutExpired:
                            proc.kill()
                            proc.wait(timeout=10)
                    return_code = 0
                    break
                if fct_path.exists() and fct_path.stat().st_size > 0:
                    stat = fct_path.stat()
                    current_signature = (stat.st_size, stat.st_mtime_ns)
                    if current_signature != fct_signature:
                        fct_signature = current_signature
                        fct_idle_since = now
                    elif (
                        args.expected_fct_count == 0
                        and
                        fct_idle_since is not None
                        and now - fct_idle_since >= args.fct_idle_grace_seconds
                    ):
                        log.write(
                            "\n[RUNNER] JCT observed and FCT output idle for "
                            f"{args.fct_idle_grace_seconds}s; terminating "
                            "FCT-only run.\n"
                        )
                        log.flush()
                        if proc.poll() is None:
                            proc.terminate()
                            try:
                                proc.wait(timeout=10)
                            except subprocess.TimeoutExpired:
                                proc.kill()
                                proc.wait(timeout=10)
                        return_code = 0
                        break
            if (
                saw_jct
                and expected_fct_ready
                and route_choice_file.exists()
                and route_choice_file.stat().st_size > 0
            ):
                if route_seen_at is None:
                    route_seen_at = now
                if now - route_seen_at >= args.route_dump_grace_seconds:
                    log.write("\n[RUNNER] route choice dump observed; terminating NS3.\n")
                    log.flush()
                    if proc.poll() is None:
                        proc.terminate()
                        try:
                            proc.wait(timeout=10)
                        except subprocess.TimeoutExpired:
                            proc.kill()
                            proc.wait(timeout=10)
                    return_code = 0
                    break
            if proc.poll() is not None:
                return_code = proc.returncode
                if return_code != 0 and not saw_jct:
                    status = "failed"
                break
            if now - started > args.timeout:
                status = "timeout"
                return_code = "timeout"
                log.write(f"\n[TIMEOUT] exceeded {args.timeout} seconds\n")
                log.flush()
                proc.terminate()
                try:
                    proc.wait(timeout=10)
                except subprocess.TimeoutExpired:
                    proc.kill()
                    proc.wait(timeout=10)
                break
            if (
                not jct_only
                and not fct_only
                and saw_jct
                and expected_fct_ready
                and jct_seen_at is not None
                and now - jct_seen_at
                > max(30, args.route_dump_grace_seconds + 5)
            ):
                log.write("\n[RUNNER] route dump not refreshed after JCT; terminating anyway.\n")
                log.flush()
                if proc.poll() is None:
                    proc.terminate()
                    try:
                        proc.wait(timeout=10)
                    except subprocess.TimeoutExpired:
                        proc.kill()
                        proc.wait(timeout=10)
                return_code = 0
                break
            time.sleep(1.0)
    wall_seconds = round(time.monotonic() - started, 3)
    jct = read_jct(run_dir / "EndToEnd.csv")
    fct_records = count_file_lines(run_dir / "fct.txt")
    routing = parse_summary(log_path)
    if status == "success" and jct is None:
        status = "missing_jct"
    if (
        status == "success"
        and args.expected_fct_count > 0
        and fct_records < args.expected_fct_count
    ):
        status = "incomplete_fct"

    analysis = (
        {}
        if jct_only
        or fct_only
        or bool(getattr(args, "skip_analysis", False))
        else summarize_run(run_dir)
    )
    if (
        not jct_only
        and not fct_only
        and status == "success"
        and int(analysis.get("route_qps") or 0) == 0
    ):
        status = "missing_route_choices"
    row: dict[str, object] = {
        "topology": topology_name,
        "policy": policy,
        "spray_width": args.spray_width,
        "multi_qp_count": args.multi_qp_count,
        "switch_dlb_lane_workers": (
            args.switch_dlb_lane_workers
            if policy == "spray_switch_dlb"
            else 1
        ),
        "switch_dlb_lane_chunks": (
            args.switch_dlb_lane_chunks
            if policy == "spray_switch_dlb"
            else 1
        ),
        "switch_dlb_lane_worker_min_mib": (
            args.switch_dlb_lane_worker_min_mib
            if policy == "spray_switch_dlb"
            else 0
        ),
        "switch_dlb_lane_chunk_min_mib": (
            args.switch_dlb_lane_chunk_min_mib
            if policy == "spray_switch_dlb"
            else 0
        ),
        "p2r_lane_latency_compensation_us": (
            args.p2r_lane_latency_compensation_us
            if policy == "spray_switch_dlb"
            else 0
        ),
        "packet_dlb_path_width": args.packet_dlb_path_width,
        "packet_dlb_balanced_three_hop": (
            args.packet_dlb_balanced_three_hop
        ),
        "packet_dlb_two_four_hop": args.packet_dlb_two_four_hop,
        "packet_dlb_hop_aware": args.packet_dlb_hop_aware,
        "packet_dlb_extra_hop_penalty_ns": max(
            0, args.packet_dlb_extra_hop_penalty_ns
        ),
        "packet_window_bytes": max(0, args.packet_window_bytes),
        "packet_dlb_selective_credit": (
			policy in {"spray_packet_dlb", "spray_packet_dlb_legacy", "spray_switch_dlb"}
			and not args.disable_packet_dlb_selective_credit
			and policy != "spray_packet_dlb_legacy"
		),
        "packet_dlb_out_of_order_completion": (
			policy in {"spray_packet_dlb", "spray_packet_dlb_legacy", "spray_switch_dlb"}
			and args.packet_dlb_out_of_order_completion
			and policy != "spray_packet_dlb_legacy"
		),
        "packet_dlb_out_of_order_min_mib": (
            args.packet_dlb_out_of_order_min_mib
        ),
        "p2r_capacity_pairing": (
            policy == "spray_switch_dlb" and args.p2r_capacity_pairing
        ),
        "p2r_dynamic_endpoint_pairing": (
            policy == "spray_switch_dlb"
            and args.p2r_dynamic_endpoint_pairing
        ),
        "p2r_cross_capacity_pairing": (
            policy == "spray_switch_dlb"
            and args.p2r_cross_capacity_pairing
        ),
        "p2r_source_completion_aware": (
            policy == "spray_switch_dlb"
            and args.p2r_source_completion_aware
        ),
        "switch_dlb_endpoint_eta": (
            not args.disable_switch_dlb_endpoint_eta
        ),
        "switch_dlb_low_concurrency_legacy": (
            not args.disable_switch_dlb_low_concurrency_legacy
        ),
        "switch_dlb_bulk_makespan": (
            not args.disable_switch_dlb_bulk_makespan
        ),
        "switch_dlb_small_collective_makespan": (
            not args.disable_switch_dlb_small_collective_makespan
        ),
        "switch_dlb_small_collective_min_mib": (
            args.switch_dlb_small_collective_min_mib
        ),
        "switch_dlb_small_collective_max_mib": (
            args.switch_dlb_small_collective_max_mib
        ),
        "switch_dlb_small_collective_min_active_qps": (
            args.switch_dlb_small_collective_min_active_qps
        ),
        "switch_dlb_hybrid_makespan": (
            args.switch_dlb_hybrid_makespan
        ),
        "switch_dlb_global_makespan": (
            args.switch_dlb_global_makespan
        ),
        "switch_dlb_shared_source_ledger": (
            args.switch_dlb_shared_source_ledger
        ),
        "switch_dlb_global_work_conserving_lanes": (
            args.switch_dlb_global_work_conserving_lanes
        ),
        "switch_dlb_global_earliest_source_wakeup": (
            args.switch_dlb_global_earliest_source_wakeup
        ),
        "switch_dlb_global_makespan_max_mib": (
            args.switch_dlb_global_makespan_max_mib
        ),
        "switch_dlb_bulk_threshold_mib": (
            args.switch_dlb_bulk_threshold_mib
        ),
        "switch_dlb_hybrid_indirect_min_mib": (
            args.switch_dlb_hybrid_indirect_min_mib
        ),
        "switch_dlb_source_service_max_mib": (
            args.switch_dlb_source_service_max_mib
        ),
        "switch_dlb_eager_prebind_max_mib": (
            args.switch_dlb_eager_prebind_max_mib
        ),
        "dynamic_chunks": getattr(args, "dynamic_chunks", 8),
        "configured_flowlet_gap_ns": args.flowlet_gap_ns,
        "configured_flowlet_bytes": args.flowlet_bytes,
        "configured_flowlet_hysteresis_ns": args.flowlet_hysteresis_ns,
        "pxn_policy": args.pxn_policy,
        "workload": str(args.workload),
        "topology_file": str(TOPOLOGIES[topology_name]),
        "binary": str(args.binary),
        "threads": args.threads,
        "send_latency": args.send_latency,
        "buffer_size_mib": args.buffer_size_mib,
        "direct_qp_launch": direct_qp_launch,
        "repeat_layer_cache": repeat_layer_cache,
        "communicator_gate_summary": args.communicator_gate_summary,
        "send_window_enabled": not args.disable_send_window,
        "pfc_output": args.pfc_output,
        "bandwidth_monitor": args.bandwidth_monitor,
        "bandwidth_monitor_interval_us": args.bandwidth_monitor_interval_us,
        "bandwidth_monitor_end_us": args.bandwidth_monitor_end_us,
        "qp_monitor": args.qp_monitor,
        "qp_monitor_interval_us": args.qp_monitor_interval_us,
        "qp_monitor_end_us": args.qp_monitor_end_us,
        "expected_fct_count": args.expected_fct_count,
        "fct_records": fct_records,
        "status": status,
        "return_code": return_code,
        "jct": jct if jct is not None else "missing",
        "wall_seconds": wall_seconds,
        "run_dir": str(run_dir),
    }
    row.update(routing)
    row.update(analysis)
    if diffr:
        row["policy"] = diffr
        row["diffr_detour_cap_pct"] = args.diffr_detour_cap_pct
        if args.diffr_detour_cap_pct < 100 and not (run_dir / "detour_budget.csv").is_file():
            row["status"] = "missing_detour_budget"
        if status == "success" and not (run_dir / "counters.csv").is_file():
            row["status"] = "missing_diffr_telemetry"
    return row


def validate_inputs(paths: Iterable[Path]) -> None:
    for path in paths:
        if not path.exists():
            raise SystemExit(f"missing input: {path}")


def format_metric(value: object, digits: int = 3) -> str:
    if value is None or value == "" or value == "missing":
        return "n/a"
    try:
        return f"{float(value):.{digits}f}"
    except (TypeError, ValueError):
        return str(value)


def write_report(path: Path, rows: Sequence[dict[str, object]]) -> None:
    baselines = {
        str(row["topology"]): float(row["jct"])
        for row in rows
        if row["policy"] == "ecmp" and row["jct"] != "missing"
    }
    lines = [
        "# NS3 QP Spray, 256-GPU Topology",
        "",
        "The path-dispersion metrics below include fabric flows only; same-server transfers are excluded.",
        "Path coverage compares observed paths with the largest local next-hop choice set, capped by spray width.",
        f"Workload: `{rows[0]['workload']}`" if rows else "",
        "",
        "| Topology | Policy | Status | JCT (us) | vs ECMP | Source NICs/GPU | Source NIC byte share | Logical FCT p95 (ns) | Mean unique paths | Path coverage | Avoidable collision | Route link max/mean | Sampled BW max/mean | Sampled BW interval max/mean | Link COV | Dynamic bindings | Flowlet decisions | Flowlet switches | Predicted path score p95 (ns) |",
        "|---|---|---|---:|---:|---:|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|",
    ]
    for row in rows:
        topology = str(row["topology"])
        jct = row["jct"]
        baseline = baselines.get(topology)
        delta = "n/a"
        if baseline and jct != "missing":
            delta = f"{(float(jct) / baseline - 1.0) * 100:+.2f}%"
        lines.append(
            "| "
            + " | ".join(
                [
                    topology,
                    str(row["policy"]),
                    str(row["status"]),
                    format_metric(jct),
                    delta,
                    format_metric(row.get("source_nic_active_ports_mean")),
                    str(row.get("source_nic_port_shares") or "n/a"),
                    format_metric(row.get("logical_fct_p95_ns"), 1),
                    format_metric(row.get("mean_unique_paths_per_flow")),
                    format_metric(row.get("mean_path_coverage")),
                    format_metric(row.get("avoidable_collision_ratio")),
                    format_metric(row.get("link_max_mean_ratio")),
                    format_metric(row.get("bandwidth_max_mean_ratio")),
                    format_metric(row.get("bandwidth_interval_ratio_max")),
                    format_metric(row.get("link_bytes_cov")),
                    format_metric(row.get("dynamic_qp_bindings"), 0),
                    format_metric(row.get("flowlet_decisions"), 0),
                    format_metric(row.get("flowlet_switches"), 0),
                    format_metric(row.get("path_score_p95_ns"), 1),
                ]
            )
            + " |"
        )
    path.write_text("\n".join(lines) + "\n")


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--binary", type=Path, default=DEFAULT_BINARY)
    parser.add_argument("--workload", type=Path, default=DEFAULT_WORKLOAD)
    parser.add_argument("--output-dir", type=Path, default=DEFAULT_OUTPUT)
    parser.add_argument(
        "--topologies",
        nargs="+",
        choices=sorted(TOPOLOGIES),
        default=["Zcube", "ROFT"],
    )
    parser.add_argument(
        "--topology-file",
        action="append",
        default=[],
        metavar="NAME=PATH",
        help="override a built-in topology path for this run",
    )
    parser.add_argument(
        "--policies",
        nargs="+",
        choices=[
            "ecmp",
            "spray",
            "spray_dynamic",
            "spray_path",
            "spray_flowlet",
            "spray_dual_table",
            "spray_adaptive",
            "spray_dynamic_chunk",
            "spray_disjoint_chunk",
            "spray_packet_dlb",
            "spray_packet_dlb_legacy",
            "spray_switch_dlb",
            "spray_multi_qp_dlb",
            *DIFFR_MODES,
        ],
        default=[
            "ecmp",
            "spray",
            "spray_dynamic",
            "spray_path",
            "spray_flowlet",
        ],
    )
    parser.add_argument("--diffr-tq", type=int, default=800000, help="detour threshold in egress bytes")
    parser.add_argument("--diffr-seed", type=int, default=1)
    parser.add_argument("--diffr-detour-cap-pct", type=int, default=100,
                        help="Maximum percent of directed Leaf-pair payload on 6-hop routes (100: uncapped)")
    parser.add_argument("--diffr-demand", type=Path, help="rows of srcLeaf dstLeaf q_numerator q_denominator")
    parser.add_argument("--diffr-relay-scope", choices=["all_legal", "same_rail"], default="all_legal")
    parser.add_argument("--spray-width", type=int, default=4)
    parser.add_argument(
        "--multi-qp-count",
        type=int,
        default=4,
        help=(
            "fixed source-NIC QPs per logical fabric flow for "
            "spray_multi_qp_dlb (default: 4)"
        ),
    )
    parser.add_argument(
        "--switch-dlb-lane-workers",
        type=int,
        default=1,
        help=(
            "parallel fixed-source QP workers beneath one logical "
            "spray_switch_dlb flow (default: 1)"
        ),
    )
    parser.add_argument(
        "--switch-dlb-lane-chunks",
        type=int,
        default=1,
        help=(
            "chunks in the shared spray_switch_dlb lane-worker pool; "
            "values above the worker count enable dynamic work stealing "
            "(default: 1, raised to the worker count by the backend)"
        ),
    )
    parser.add_argument(
        "--switch-dlb-lane-worker-min-mib",
        type=int,
        default=0,
        help=(
            "minimum logical physical-flow size that is split across fixed "
            "source-NIC lane workers; zero preserves all-size splitting "
            "(default: 0)"
        ),
    )
    parser.add_argument(
        "--switch-dlb-lane-chunk-min-mib",
        type=int,
        default=0,
        help=(
            "minimum logical physical-flow size that uses the dynamic "
            "lane chunk pool (default: 0 MiB)"
        ),
    )
    parser.add_argument(
        "--switch-dlb-path-candidate-width",
        type=int,
        default=2,
        help=(
            "internal Switch-DLB path candidates per destination NIC; "
            "2 keeps one disjoint alternative (default: 2)"
        ),
    )
    parser.add_argument(
        "--p2r-lane-latency-compensation-us",
        type=int,
        default=0,
        help=(
            "shift bytes from P2R's 200G long-path workers to its two "
            "100G short-path workers to compensate this propagation gap; "
            "applies only to same-rail static three/four-worker flows "
            "(default: 0)"
        ),
    )
    parser.add_argument(
        "--packet-dlb-path-width",
        type=int,
        default=16,
        help="candidate paths sampled per source NIC by spray_packet_dlb",
    )
    packet_dlb_hop_group = parser.add_mutually_exclusive_group()
    packet_dlb_hop_group.add_argument(
        "--packet-dlb-balanced-three-hop",
        action="store_true",
        help=(
            "prefer three-link endpoint-complementary packet-DLB paths, "
            "falling back to the normal candidate set when none are live"
        ),
    )
    packet_dlb_hop_group.add_argument(
        "--packet-dlb-two-four-hop",
        action="store_true",
        help=(
            "prefer only two-link or four-link packet-DLB paths, falling "
            "back to the normal candidate set when neither is live"
        ),
    )
    parser.add_argument(
        "--packet-dlb-hop-aware",
        action="store_true",
        help=(
            "scan all candidate paths, prefer the shortest viable hop class, "
            "and use a longer path only when its ETA gain exceeds the hop "
            "penalty"
        ),
    )
    parser.add_argument(
        "--packet-dlb-extra-hop-penalty-ns",
        type=int,
        default=5000,
        help=(
            "additional per-hop margin for hop-aware packet DLB; default "
            "5000 ns matches the 5 us inter-switch link delay"
        ),
    )
    parser.add_argument(
        "--disable-packet-dlb-selective-credit",
        action="store_true",
        help=(
            "use cumulative ACK progress for the switch packet-DLB send "
            "window; the default returns the matching source-lane credit "
            "for every uniquely received packet"
        ),
    )
    parser.add_argument(
        "--packet-window-bytes",
        type=int,
        default=0,
        help=(
            "override cross-server packet-DLB windows in bytes; zero keeps "
            "the normal BDP window (use 1000 for one ns-3 MTU)"
        ),
    )
    parser.add_argument(
        "--packet-dlb-out-of-order-completion",
        action="store_true",
        help=(
            "complete a switch packet-DLB QP after every unique payload "
            "byte has been independently credited, without waiting for "
            "the cumulative ACK sequence to close all reorder gaps"
        ),
    )
    parser.add_argument(
        "--packet-dlb-out-of-order-min-mib",
        type=int,
        default=0,
        help=(
            "minimum physical QP size in MiB for out-of-order completion; "
            "zero preserves the all-size behavior (default: 0)"
        ),
    )
    parser.add_argument(
        "--p2r-capacity-pairing",
        action="store_true",
        help=(
            "use capacity-conserving P2R endpoint pairs and reserve the "
            "selected destination NIC service time for every packet"
        ),
    )
    parser.add_argument(
        "--p2r-dynamic-endpoint-pairing",
        action="store_true",
        help=(
            "let P2R packets select any reachable destination NIC using "
            "live end-to-end ETA and per-destination service reservations; "
            "requires --p2r-capacity-pairing"
        ),
    )
    parser.add_argument(
        "--p2r-cross-capacity-pairing",
        action="store_true",
        help=(
            "pair P2R's 200G source lane with both 100G destination lanes "
            "and its two 100G source lanes with the 200G destination lane"
        ),
    )
    parser.add_argument(
        "--p2r-source-completion-aware",
        action="store_true",
        help=(
            "include source-NIC serialization of the remaining QP bytes in "
            "P2R switch-DLB path selection for 8-16 MiB physical QPs"
        ),
    )
    parser.add_argument(
        "--p2r-hybrid-endpoint-pairing",
        action="store_true",
        help=(
            "allow all reachable P2R destination NICs and let switch-DLB "
            "choose 2+4 or 3+3 using live source and destination ETA"
        ),
    )
    parser.add_argument(
        "--disable-switch-dlb-endpoint-eta",
        action="store_true",
        help=(
            "use the legacy source-local switch-DLB score instead of "
            "including the selected destination NIC's projected finish time"
        ),
    )
    parser.add_argument(
        "--switch-dlb-asymmetric-live-eta",
        action="store_true",
        help=(
            "use live ETA for equal-rate source lanes whose shortest path "
            "lengths differ, while retaining makespan planning elsewhere"
        ),
    )
    parser.add_argument(
        "--switch-dlb-global-work-conserving-lanes",
        action="store_true",
        help=(
            "prefer an immediately ready source lane during global "
            "makespan bulk scheduling before comparing equal-readiness ETAs"
        ),
    )
    parser.add_argument(
        "--switch-dlb-global-earliest-source-wakeup",
        action="store_true",
        help=(
            "when every source lane is busy, attach a one-QP global "
            "makespan transfer to the lane that becomes sendable first"
        ),
    )
    parser.add_argument(
        "--disable-switch-dlb-low-concurrency-legacy",
        action="store_true",
        help=(
            "use endpoint ETA even when a host has only one active large "
            "fabric QP"
        ),
    )
    parser.add_argument(
        "--disable-switch-dlb-bulk-makespan",
        action="store_true",
        help=(
            "disable the QP-local bulk-flow completion score and use pure "
            "next-packet endpoint ETA for every message size"
        ),
    )
    parser.add_argument(
        "--disable-switch-dlb-small-collective-makespan",
        action="store_true",
        help=(
            "disable automatic makespan planning for concurrent small "
            "cross-server QPs"
        ),
    )
    parser.add_argument(
        "--switch-dlb-small-collective-min-mib",
        type=int,
        default=1,
        help=(
            "minimum physical QP size in MiB for automatic small-collective "
            "makespan planning (default: 1)"
        ),
    )
    parser.add_argument(
        "--switch-dlb-small-collective-min-active-qps",
        type=int,
        default=2,
        help=(
            "minimum simultaneous cross-server QPs per source for automatic "
            "small-collective makespan planning (default: 2)"
        ),
    )
    parser.add_argument(
        "--switch-dlb-small-collective-max-mib",
        type=int,
        default=0,
        help=(
            "exclusive upper size bound for concurrency-gated small "
            "collectives; zero keeps the bulk threshold as the bound "
            "(default: 0)"
        ),
    )
    parser.add_argument(
        "--switch-dlb-hybrid-makespan",
        action="store_true",
        help=(
            "use the bulk-flow score for heterogeneous-rate or direct paths, "
            "and for sufficiently large indirect flows when striping has a "
            "predicted completion-time advantage"
        ),
    )
    parser.add_argument(
        "--switch-dlb-global-makespan",
        action="store_true",
        help=(
            "schedule committed packets from every source QP against shared "
            "source- and destination-NIC virtual finish times"
        ),
    )
    parser.add_argument(
        "--switch-dlb-shared-source-ledger",
        action="store_true",
        help=(
            "share rate-normalized source-NIC virtual finish times between "
            "global and QP-local switch-DLB makespan planners"
        ),
    )
    parser.add_argument(
        "--switch-dlb-reserve-all-path-edges",
        action="store_true",
        help=(
            "reserve source, transit, and destination edges in the shared "
            "virtual-finish ledger when committing a packet path"
        ),
    )
    parser.add_argument(
        "--switch-dlb-global-makespan-max-mib",
        type=int,
        default=8,
        help=(
            "exclusive physical-QP size limit in MiB for global makespan; "
            "zero applies it to every size (default: 8)"
        ),
    )
    parser.add_argument(
        "--switch-dlb-bulk-threshold-mib",
        type=int,
        default=8,
        help=(
            "minimum physical QP size in MiB that uses the bulk-flow "
            "makespan score (default: 8)"
        ),
    )
    parser.add_argument(
        "--switch-dlb-hybrid-indirect-min-mib",
        type=int,
        default=8,
        help=(
            "minimum physical QP size in MiB at which hybrid makespan may "
            "stripe equal-rate indirect paths (default: 8)"
        ),
    )
    parser.add_argument(
        "--switch-dlb-source-service-max-mib",
        type=int,
        default=16,
        help=(
            "largest physical QP in MiB that may use source-service and "
            "P2R source-completion scoring (default: 16)"
        ),
    )
    parser.add_argument(
        "--switch-dlb-eager-prebind-max-mib",
        type=int,
        default=16,
        help=(
            "largest physical QP in MiB whose next packet is bound after "
            "the previous send; 0 keeps dequeue-time late binding for all "
            "QPs (default: 16)"
        ),
    )
    parser.add_argument(
        "--dynamic-chunks",
        type=int,
        default=8,
        help=(
            "total chunks per logical flow for spray_dynamic_chunk and "
            "spray_disjoint_chunk"
        ),
    )
    parser.add_argument("--flowlet-gap-ns", type=int, default=5000)
    parser.add_argument(
        "--flowlet-bytes",
        type=int,
        default=0,
        help="force reevaluation after this many QP bytes; 0 keeps gap-only flowlets",
    )
    parser.add_argument("--flowlet-hysteresis-ns", type=int, default=500)
    parser.add_argument(
        "--pxn-policy",
        choices=["off", "force", "fallback", "balanced", "aggregate"],
        default="off",
        help="fallback and balanced prefer direct routes; balanced spreads proxy bytes across reachable destination GPUs",
    )
    parser.add_argument(
        "--nvls-enable",
        action="store_true",
        help="enable NVLS algorithm selection for eligible H100/H800 AllReduce groups",
    )
    parser.add_argument("--threads", type=int, default=1)
    parser.add_argument("--buffer-size-mib", type=int, default=32)
    parser.add_argument(
        "--direct-qp-launch",
        action="store_true",
        help=(
            "schedule RdmaDriver queue-pair creation directly instead of "
            "retaining one ns-3 Application per physical flow"
        ),
    )
    parser.add_argument(
        "--repeat-layer-cache",
        action="store_true",
        help=(
            "simulate the first matching collective layer and replay its "
            "duration for later identical layers"
        ),
    )
    parser.add_argument(
        "--communicator-gate-summary",
        action="store_true",
        help=(
            "summarize per-communicator and per-layer wait time without "
            "printing every gate event"
        ),
    )
    parser.add_argument(
        "--pfc-output",
        action="store_true",
        help="record PFC pause/resume events in each run directory",
    )
    parser.add_argument(
        "--global-bdp-window",
        action="store_true",
        help=(
            "use the topology-wide max BDP/RTT for every QP; on the current "
            "Zcube topology this forces the window to the 3-hop value"
        ),
    )
    parser.add_argument(
        "--disable-send-window",
        action="store_true",
        help=(
            "set HAS_WIN=0 while retaining ACK processing and receiver-side "
            "completion; intended only for ACK-window ablation"
        ),
    )
    parser.add_argument("--send-latency", type=int, default=3)
    parser.add_argument(
        "--bandwidth-monitor",
        action="store_true",
        help=(
            "record compact per-port bandwidth samples without enabling "
            "per-QP route dumps"
        ),
    )
    parser.add_argument(
        "--bandwidth-monitor-interval-us",
        type=int,
        default=50,
        help="bandwidth monitor sampling interval in microseconds",
    )
    parser.add_argument(
        "--bandwidth-monitor-end-us",
        type=int,
        default=20000,
        help="stop bandwidth monitoring at this simulated time",
    )
    parser.add_argument(
        "--qp-monitor",
        action="store_true",
        help="record per-QP rate changes and cumulative CNP counts",
    )
    parser.add_argument(
        "--qp-monitor-interval-us",
        type=int,
        default=10,
        help="QP rate/CNP monitor sampling interval in microseconds",
    )
    parser.add_argument(
        "--qp-monitor-end-us",
        type=int,
        default=20000,
        help="stop QP rate/CNP monitoring at this simulated time",
    )
    parser.add_argument("--timeout", type=int, default=7200)
    parser.add_argument("--route-dump-interval-ms", type=int, default=2000)
    parser.add_argument("--route-dump-grace-seconds", type=int, default=3)
    parser.add_argument(
        "--fct-idle-grace-seconds",
        type=int,
        default=10,
        help="in FCT-only mode, stop after JCT once fct.txt stays unchanged this long",
    )
    parser.add_argument(
        "--expected-fct-count",
        type=int,
        default=0,
        help=(
            "wait for at least this many fct.txt records before terminating "
            "after JCT; 0 keeps the legacy completion behavior"
        ),
    )
    output_group = parser.add_mutually_exclusive_group()
    output_group.add_argument(
        "--jct-only",
        action="store_true",
        help="disable FCT/path dumps and stop shortly after final JCT is emitted",
    )
    output_group.add_argument(
        "--fct-only",
        action="store_true",
        help="save FCT without route/subflow dumps and stop after final JCT",
    )
    parser.add_argument(
        "--jct-routing-stats",
        action="store_true",
        help=(
            "retain in-memory DLB summary counters in JCT-only mode without "
            "enabling per-packet route or FCT output"
        ),
    )
    parser.add_argument(
        "--packet-dlb-path-stats",
        action="store_true",
        help=(
            "write aggregate packet-DLB path counters without enabling FCT, "
            "subflow, or per-packet route dumps"
        ),
    )
    parser.add_argument(
        "--no-fct-output",
        action="store_true",
        help="save route/subflow dumps but disable FCT output to reduce disk usage",
    )
    return parser


def main(argv: Optional[Sequence[str]] = None) -> int:
    args = build_parser().parse_args(argv)
    args.binary = args.binary.resolve()
    args.workload = args.workload.resolve()
    args.output_dir = args.output_dir.resolve()
    for override in args.topology_file:
        if "=" not in override:
            raise SystemExit(f"invalid --topology-file value: {override}")
        name, path = override.split("=", 1)
        if name not in TOPOLOGIES:
            raise SystemExit(
                f"unknown topology override {name!r}; expected one of "
                f"{', '.join(sorted(TOPOLOGIES))}"
            )
        TOPOLOGIES[name] = Path(path).resolve()
    if not 1 <= args.spray_width <= 16:
        raise SystemExit("--spray-width must be between 1 and 16")
    if not 1 <= args.multi_qp_count <= 16:
        raise SystemExit("--multi-qp-count must be between 1 and 16")
    if not 1 <= args.switch_dlb_lane_workers <= 16:
        raise SystemExit(
            "--switch-dlb-lane-workers must be between 1 and 16"
        )
    if not 1 <= args.switch_dlb_lane_chunks <= 256:
        raise SystemExit(
            "--switch-dlb-lane-chunks must be between 1 and 256"
        )
    if args.switch_dlb_lane_chunk_min_mib < 0:
        raise SystemExit(
            "--switch-dlb-lane-chunk-min-mib must be non-negative"
        )
    if not 1 <= args.switch_dlb_path_candidate_width <= 64:
        raise SystemExit(
            "--switch-dlb-path-candidate-width must be between 1 and 64"
        )
    if args.switch_dlb_lane_worker_min_mib < 0:
        raise SystemExit(
            "--switch-dlb-lane-worker-min-mib must be non-negative"
        )
    if args.p2r_lane_latency_compensation_us < 0:
        raise SystemExit(
            "--p2r-lane-latency-compensation-us must be non-negative"
        )
    if not 1 <= args.packet_dlb_path_width <= 64:
        raise SystemExit("--packet-dlb-path-width must be between 1 and 64")
    if not 1 <= args.dynamic_chunks <= 256:
        raise SystemExit("--dynamic-chunks must be between 1 and 256")
    if args.bandwidth_monitor_interval_us <= 0:
        raise SystemExit("--bandwidth-monitor-interval-us must be positive")
    if args.bandwidth_monitor_end_us <= 0:
        raise SystemExit("--bandwidth-monitor-end-us must be positive")
    if args.qp_monitor_interval_us <= 0:
        raise SystemExit("--qp-monitor-interval-us must be positive")
    if args.qp_monitor_end_us <= 0:
        raise SystemExit("--qp-monitor-end-us must be positive")
    if (
        args.threads < 1
        or args.buffer_size_mib < 1
        or args.timeout < 1
        or args.send_latency < 0
        or args.switch_dlb_bulk_threshold_mib < 0
        or args.packet_dlb_out_of_order_min_mib < 0
        or args.switch_dlb_small_collective_min_mib < 0
        or args.switch_dlb_small_collective_max_mib < 0
        or args.switch_dlb_small_collective_min_active_qps < 1
        or args.switch_dlb_global_makespan_max_mib < 0
        or args.switch_dlb_hybrid_indirect_min_mib < 0
        or args.switch_dlb_source_service_max_mib < 0
        or args.switch_dlb_eager_prebind_max_mib < 0
        or args.flowlet_gap_ns < 0
        or args.flowlet_bytes < 0
        or args.flowlet_hysteresis_ns < 0
        or args.route_dump_interval_ms < 1
        or args.route_dump_grace_seconds < 0
        or args.fct_idle_grace_seconds < 1
        or args.expected_fct_count < 0
    ):
        raise SystemExit(
            "threads/buffer-size/timeout must be positive and latency/threshold "
            "values non-negative"
        )
    if (
        args.switch_dlb_small_collective_max_mib > 0
        and args.switch_dlb_small_collective_max_mib
        <= args.switch_dlb_small_collective_min_mib
    ):
        raise SystemExit(
            "--switch-dlb-small-collective-max-mib must exceed the minimum"
        )
    if args.fct_only and args.no_fct_output:
        raise SystemExit("--fct-only and --no-fct-output cannot be combined")
    if args.p2r_dynamic_endpoint_pairing and not args.p2r_capacity_pairing:
        raise SystemExit(
            "--p2r-dynamic-endpoint-pairing requires --p2r-capacity-pairing"
        )
    if args.p2r_cross_capacity_pairing and not args.p2r_capacity_pairing:
        raise SystemExit(
            "--p2r-cross-capacity-pairing requires --p2r-capacity-pairing"
        )
    validate_inputs([args.binary, args.workload, *(TOPOLOGIES[name] for name in args.topologies)])

    args.output_dir.mkdir(parents=True, exist_ok=True)
    rows: list[dict[str, object]] = []
    for topology in args.topologies:
        for policy in args.policies:
            print(f"[RUN] topology={topology} policy={policy}", flush=True)
            row = run_one(args, topology, policy)
            rows.append(row)
            write_csv(args.output_dir / "summary.csv", rows)
            write_report(args.output_dir / "report.md", rows)
            print(
                f"[DONE] topology={topology} policy={policy} "
                f"status={row['status']} jct={row['jct']} wall={row['wall_seconds']}s",
                flush=True,
            )
    write_csv(args.output_dir / "summary.csv", rows)
    write_report(args.output_dir / "report.md", rows)
    return 0 if all(row["status"] == "success" for row in rows) else 1


if __name__ == "__main__":
    raise SystemExit(main())
