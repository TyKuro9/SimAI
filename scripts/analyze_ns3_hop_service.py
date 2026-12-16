#!/usr/bin/env python3
"""Analyze capacity-normalized NS3 port service and tail gaps by hop role."""

from __future__ import annotations

import argparse
import csv
import math
import statistics
from collections import defaultdict
from dataclasses import dataclass
from pathlib import Path


@dataclass(frozen=True)
class Port:
    peer: int
    rate_bps: int


@dataclass
class PortStats:
    category: str
    rate_gbps: float
    first_ns: int
    last_ns: int
    active_bins: int = 0
    bandwidth_sum_gbps: float = 0.0
    peak_gbps: float = 0.0


def parse_rate(value: str) -> int:
    units = {
        "Tbps": 1_000_000_000_000,
        "Gbps": 1_000_000_000,
        "Mbps": 1_000_000,
    }
    for suffix, multiplier in units.items():
        if value.endswith(suffix):
            return int(float(value[: -len(suffix)]) * multiplier)
    raise ValueError(f"unsupported rate: {value}")


def load_topology(path: Path) -> tuple[int, dict[int, list[Port]]]:
    lines = path.read_text().splitlines()
    if len(lines) < 2:
        raise ValueError(f"invalid topology: {path}")
    switch_ids = [int(value) for value in lines[1].split()]
    if not switch_ids:
        raise ValueError(f"topology has no switches: {path}")
    gpu_count = min(switch_ids)
    ports: dict[int, list[Port]] = defaultdict(list)
    for line in lines[2:]:
        fields = line.split()
        if len(fields) < 3:
            continue
        source = int(fields[0])
        destination = int(fields[1])
        rate_bps = parse_rate(fields[2])
        ports[source].append(Port(destination, rate_bps))
        ports[destination].append(Port(source, rate_bps))
    return gpu_count, ports


def build_roles(gpu_count: int, ports: dict[int, list[Port]]) -> dict[int, str]:
    roles: dict[int, str] = {}
    for node, node_ports in ports.items():
        if node < gpu_count:
            roles[node] = "gpu"
            continue
        gpu_ports = [port for port in node_ports if port.peer < gpu_count]
        if any(port.rate_bps >= 1_000_000_000_000 for port in gpu_ports):
            roles[node] = "nvswitch"
            continue
        if not gpu_ports:
            roles[node] = "net_transit"
            continue
        rates_gbps = sorted({port.rate_bps // 1_000_000_000 for port in gpu_ports})
        rate_label = "-".join(str(rate) for rate in rates_gbps)
        roles[node] = f"net_g{len(gpu_ports)}_r{rate_label}"
    return roles


def link_category(
    node: int,
    port: Port,
    roles: dict[int, str],
) -> str | None:
    source_role = roles.get(node, "unknown")
    peer_role = roles.get(port.peer, "unknown")
    if "nvswitch" in (source_role, peer_role):
        return None
    rate_gbps = port.rate_bps // 1_000_000_000
    return f"{source_role}->{peer_role}@{rate_gbps}G"


def percentile(values: list[float], fraction: float) -> float | None:
    if not values:
        return None
    ordered = sorted(values)
    index = max(0, min(len(ordered) - 1, math.ceil(fraction * len(ordered)) - 1))
    return ordered[index]


def analyze_run(
    name: str,
    run_dir: Path,
    topology_path: Path,
    interval_us: int,
) -> tuple[list[dict[str, object]], list[dict[str, object]]]:
    bandwidth_path = run_dir / "bandwidth.csv"
    if not bandwidth_path.is_file():
        raise FileNotFoundError(bandwidth_path)
    gpu_count, ports = load_topology(topology_path)
    roles = build_roles(gpu_count, ports)
    interval_ns = interval_us * 1000

    available_ports: dict[str, set[tuple[int, int]]] = defaultdict(set)
    for node, node_ports in ports.items():
        for index, port in enumerate(node_ports, start=1):
            category = link_category(node, port, roles)
            if category is not None:
                available_ports[category].add((node, index))

    port_stats: dict[tuple[int, int], PortStats] = {}
    category_series: dict[str, dict[int, float]] = defaultdict(
        lambda: defaultdict(float)
    )
    unmapped_rows = 0
    with bandwidth_path.open(newline="") as input_file:
        rows = csv.reader(input_file)
        next(rows, None)
        for row in rows:
            if len(row) < 4:
                continue
            try:
                time_ns = int(row[0].strip())
                node = int(row[1].strip())
                port_index = int(row[2].strip())
                bandwidth_gbps = float(row[3].strip())
                port = ports[node][port_index - 1]
            except (KeyError, IndexError, TypeError, ValueError):
                unmapped_rows += 1
                continue
            category = link_category(node, port, roles)
            if category is None:
                continue
            key = (node, port_index)
            stats = port_stats.get(key)
            if stats is None:
                stats = PortStats(
                    category=category,
                    rate_gbps=port.rate_bps / 1_000_000_000,
                    first_ns=time_ns,
                    last_ns=time_ns,
                )
                port_stats[key] = stats
            stats.first_ns = min(stats.first_ns, time_ns)
            stats.last_ns = max(stats.last_ns, time_ns)
            stats.active_bins += 1
            stats.bandwidth_sum_gbps += bandwidth_gbps
            stats.peak_gbps = max(stats.peak_gbps, bandwidth_gbps)
            category_series[category][time_ns] += bandwidth_gbps

    category_rows: list[dict[str, object]] = []
    port_rows: list[dict[str, object]] = []
    by_category: dict[str, list[PortStats]] = defaultdict(list)
    for (node, port_index), stats in port_stats.items():
        span_bins = (stats.last_ns - stats.first_ns) // interval_ns + 1
        span_util = stats.bandwidth_sum_gbps / (stats.rate_gbps * span_bins)
        active_util = stats.bandwidth_sum_gbps / (
            stats.rate_gbps * stats.active_bins
        )
        zero_ratio = 1.0 - stats.active_bins / span_bins
        port_rows.append(
            {
                "run": name,
                "category": stats.category,
                "node": node,
                "port": port_index,
                "rate_gbps": stats.rate_gbps,
                "first_ns": stats.first_ns,
                "last_ns": stats.last_ns,
                "span_us": span_bins * interval_us,
                "active_bins": stats.active_bins,
                "zero_bin_ratio": zero_ratio,
                "span_utilization": span_util,
                "active_bin_utilization": active_util,
                "peak_bin_utilization": stats.peak_gbps / stats.rate_gbps,
            }
        )
        by_category[stats.category].append(stats)

    for category, stats_list in sorted(by_category.items()):
        series = category_series[category]
        times = sorted(series)
        first_ns = times[0]
        last_ns = times[-1]
        span_bins = (last_ns - first_ns) // interval_ns + 1
        active_capacity_gbps = sum(stats.rate_gbps for stats in stats_list)
        bandwidth_sum = sum(series.values())
        span_utilization = bandwidth_sum / (active_capacity_gbps * span_bins)
        peak_utilization = max(series.values()) / active_capacity_gbps

        cumulative = 0.0
        threshold = bandwidth_sum * 0.9
        tail_start_ns = last_ns
        for time_ns in times:
            cumulative += series[time_ns]
            if cumulative >= threshold:
                tail_start_ns = time_ns
                break
        tail_bins = (last_ns - tail_start_ns) // interval_ns + 1
        tail_bandwidth_sum = sum(
            bandwidth for time_ns, bandwidth in series.items()
            if time_ns >= tail_start_ns
        )
        tail_utilization = tail_bandwidth_sum / (
            active_capacity_gbps * tail_bins
        )

        category_port_rows = [
            row for row in port_rows
            if row["category"] == category
        ]
        span_utils = [float(row["span_utilization"]) for row in category_port_rows]
        zero_ratios = [float(row["zero_bin_ratio"]) for row in category_port_rows]
        category_rows.append(
            {
                "run": name,
                "category": category,
                "active_ports": len(stats_list),
                "available_ports": len(available_ports.get(category, set())),
                "first_us": first_ns / 1000,
                "last_us": last_ns / 1000,
                "span_us": span_bins * interval_us,
                "traffic_mib": (
                    bandwidth_sum
                    * interval_us
                    * 1000
                    / 8
                    / (1024 * 1024)
                ),
                "span_utilization": span_utilization,
                "peak_bin_utilization": peak_utilization,
                "tail10_span_us": tail_bins * interval_us,
                "tail10_utilization": tail_utilization,
                "port_span_util_mean": statistics.mean(span_utils),
                "port_span_util_p95": percentile(span_utils, 0.95),
                "port_zero_bin_ratio_mean": statistics.mean(zero_ratios),
                "unmapped_rows": unmapped_rows,
            }
        )
    return category_rows, port_rows


def write_csv(path: Path, rows: list[dict[str, object]]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    if not rows:
        path.write_text("")
        return
    with path.open("w", newline="") as output:
        writer = csv.DictWriter(output, fieldnames=list(rows[0]))
        writer.writeheader()
        writer.writerows(rows)


def write_report(path: Path, rows: list[dict[str, object]]) -> None:
    lines = [
        "# NS3 hop service diagnostics",
        "",
        "| Run | Directed hop class | Ports | Span (us) | Traffic (MiB) | "
        "Span util. | Tail 10% span (us) | Tail util. | Mean zero-bin ratio |",
        "|---|---|---:|---:|---:|---:|---:|---:|---:|",
    ]
    for row in rows:
        lines.append(
            "| "
            + " | ".join(
                [
                    str(row["run"]),
                    str(row["category"]),
                    f"{row['active_ports']}/{row['available_ports']}",
                    f"{float(row['span_us']):.1f}",
                    f"{float(row['traffic_mib']):.2f}",
                    f"{100 * float(row['span_utilization']):.2f}%",
                    f"{float(row['tail10_span_us']):.1f}",
                    f"{100 * float(row['tail10_utilization']):.2f}%",
                    f"{100 * float(row['port_zero_bin_ratio_mean']):.2f}%",
                ]
            )
            + " |"
        )
    path.write_text("\n".join(lines) + "\n")


def parse_named_path(value: str) -> tuple[str, Path]:
    if "=" not in value:
        raise argparse.ArgumentTypeError("expected NAME=PATH")
    name, raw_path = value.split("=", 1)
    return name, Path(raw_path).resolve()


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--run", action="append", type=parse_named_path, required=True)
    parser.add_argument(
        "--topology", action="append", type=parse_named_path, required=True
    )
    parser.add_argument("--interval-us", type=int, default=1)
    parser.add_argument("--output-dir", type=Path, required=True)
    args = parser.parse_args()
    topology_paths = dict(args.topology)
    category_rows: list[dict[str, object]] = []
    port_rows: list[dict[str, object]] = []
    for name, run_dir in args.run:
        if name not in topology_paths:
            raise SystemExit(f"missing --topology for run {name}")
        run_category_rows, run_port_rows = analyze_run(
            name,
            run_dir,
            topology_paths[name],
            args.interval_us,
        )
        category_rows.extend(run_category_rows)
        port_rows.extend(run_port_rows)
    output_dir = args.output_dir.resolve()
    write_csv(output_dir / "hop_service_summary.csv", category_rows)
    write_csv(output_dir / "hop_service_ports.csv", port_rows)
    write_report(output_dir / "report.md", category_rows)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
