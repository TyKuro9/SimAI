#!/usr/bin/env python3
"""Summarize route-assigned and sampled link load for completed NS3 runs."""

from __future__ import annotations

import argparse
import csv
import importlib.util
import statistics
from collections import defaultdict
from pathlib import Path
from typing import Iterable


def load_runner():
    path = Path(__file__).with_name("run_ns3_ecmp_spray_256.py")
    spec = importlib.util.spec_from_file_location("ns3_runner", path)
    if spec is None or spec.loader is None:
        raise RuntimeError(f"cannot load {path}")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def write_csv(path: Path, rows: list[dict[str, object]]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    if not rows:
        path.write_text("")
        return
    fields: list[str] = []
    for row in rows:
        for field in row:
            if field not in fields:
                fields.append(field)
    with path.open("w", newline="") as output:
        writer = csv.DictWriter(output, fieldnames=fields)
        writer.writeheader()
        writer.writerows(rows)


def parse_run_spec(spec: str) -> tuple[str, Path]:
    if "=" not in spec:
        raise SystemExit(f"invalid --run value: {spec!r}; expected NAME=PATH")
    name, raw_path = spec.split("=", 1)
    if not name or not raw_path:
        raise SystemExit(f"invalid --run value: {spec!r}")
    path = Path(raw_path).resolve()
    if not path.is_dir():
        raise SystemExit(f"missing run directory: {path}")
    return name, path


def parse_rate(rate: str) -> int:
    units = {
        "Gbps": 1_000_000_000,
        "Tbps": 1_000_000_000_000,
        "Mbps": 1_000_000,
    }
    for suffix, multiplier in units.items():
        if rate.endswith(suffix):
            return int(float(rate[: -len(suffix)]) * multiplier)
    raise ValueError(f"unsupported topology rate: {rate}")


def load_port_rates(topology_path: Path) -> dict[int, list[int]]:
    """Recover ns-3 port order from the undirected topology edge order."""
    ports: dict[int, list[int]] = defaultdict(list)
    with topology_path.open() as input_file:
        lines = input_file.readlines()[2:]
    for line in lines:
        fields = line.split()
        if len(fields) < 3:
            continue
        try:
            source = int(fields[0])
            destination = int(fields[1])
            rate = parse_rate(fields[2])
        except (TypeError, ValueError):
            continue
        ports[source].append(rate)
        ports[destination].append(rate)
    return ports


def role_rows(
    run_dir: Path,
    topology: str,
    policy: str,
    topology_path: Path,
) -> tuple[list[dict[str, object]], list[float], list[dict[str, object]]]:
    """Aggregate route-choice bytes by the switch node type in the dump."""
    link_bytes: dict[tuple[int, int, int], int] = defaultdict(int)
    route_path = run_dir / "route_choices.csv"
    if not route_path.exists() or route_path.stat().st_size == 0:
        return [], [], []
    with route_path.open(newline="") as input_file:
        for row in csv.DictReader(input_file):
            try:
                node_type = int(row.get("node_type", "-1"))
                switch_id = int(row["sw_id"])
                out_dev = int(row["out_dev"])
                bytes_value = int(row["bytes"])
            except (KeyError, TypeError, ValueError):
                continue
            link_bytes[(node_type, switch_id, out_dev)] += bytes_value

    port_rates = load_port_rates(topology_path)
    by_type: dict[int, list[int]] = defaultdict(list)
    by_type_normalized: dict[int, list[float]] = defaultdict(list)
    by_capacity: dict[int, list[int]] = defaultdict(list)
    all_normalized: list[float] = []
    for (node_type, switch_id, out_dev), value in link_bytes.items():
        by_type[node_type].append(value)
        rates = port_rates.get(switch_id, [])
        if 0 < out_dev <= len(rates) and rates[out_dev - 1] > 0:
            capacity_gbps = rates[out_dev - 1] // 1_000_000_000
            by_capacity[capacity_gbps].append(value)
            service_ns = value * 8.0 * 1_000_000_000 / rates[out_dev - 1]
            by_type_normalized[node_type].append(service_ns)
            all_normalized.append(service_ns)

    labels = {0: "gpu", 1: "leaf_or_spine", 2: "nvswitch"}
    rows: list[dict[str, object]] = []
    for node_type, values in sorted(by_type.items()):
        mean_value = statistics.mean(values)
        stdev = statistics.pstdev(values) if len(values) > 1 else 0.0
        normalized = by_type_normalized.get(node_type, [])
        normalized_mean = statistics.mean(normalized) if normalized else None
        rows.append(
            {
                "topology": topology,
                "policy": policy,
                "node_type": node_type,
                "node_type_label": labels.get(node_type, f"type{node_type}"),
                "link_count": len(values),
                "bytes_total": sum(values),
                "bytes_mean": mean_value,
                "bytes_max": max(values),
                "max_mean_ratio": max(values) / mean_value if mean_value else "",
                "bytes_cov": stdev / mean_value if mean_value else "",
                "capacity_norm_link_count": len(normalized),
                "capacity_norm_mean_ns": normalized_mean,
                "capacity_norm_max_ns": max(normalized) if normalized else None,
                "capacity_norm_max_mean_ratio": (
                    max(normalized) / normalized_mean
                    if normalized and normalized_mean
                    else ""
                ),
            }
        )
    capacity_rows: list[dict[str, object]] = []
    for capacity_gbps, values in sorted(by_capacity.items()):
        mean_value = statistics.mean(values)
        capacity_rows.append(
            {
                "topology": topology,
                "policy": policy,
                "capacity_gbps": capacity_gbps,
                "link_count": len(values),
                "bytes_total": sum(values),
                "bytes_mean": mean_value,
                "bytes_max": max(values),
                "max_mean_ratio": max(values) / mean_value if mean_value else "",
            }
        )
    return rows, all_normalized, capacity_rows


def role_markdown(rows: Iterable[dict[str, object]]) -> list[str]:
    lines = [
        "| Topology | Policy | Route node type | Links | Total bytes | Mean bytes | Max bytes | Max/mean | COV | Rate-normalized mean (ns) | Rate-normalized max/mean |",
        "|---|---|---|---:|---:|---:|---:|---:|---:|---:|---:|",
    ]
    for row in rows:
        lines.append(
            "| "
            + " | ".join(
                [
                    str(row["topology"]),
                    str(row["policy"]),
                    str(row["node_type_label"]),
                    str(row["link_count"]),
                    str(row["bytes_total"]),
                    f"{float(row['bytes_mean']):.1f}",
                    str(row["bytes_max"]),
                    f"{float(row['max_mean_ratio']):.3f}",
                    f"{float(row['bytes_cov']):.3f}",
                    (
                        "n/a"
                        if row["capacity_norm_mean_ns"] is None
                        else f"{float(row['capacity_norm_mean_ns']):.1f}"
                    ),
                    (
                        "n/a"
                        if row["capacity_norm_max_mean_ratio"] == ""
                        else f"{float(row['capacity_norm_max_mean_ratio']):.3f}"
                    ),
                ]
            )
            + " |"
        )
    return lines


def capacity_markdown(rows: Iterable[dict[str, object]]) -> list[str]:
    lines = [
        "| Topology | Policy | Capacity | Links | Total bytes | Mean bytes | Max bytes | Max/mean |",
        "|---|---|---:|---:|---:|---:|---:|---:|",
    ]
    for row in rows:
        lines.append(
            "| "
            + " | ".join(
                [
                    str(row["topology"]),
                    str(row["policy"]),
                    f"{row['capacity_gbps']} Gbps",
                    str(row["link_count"]),
                    str(row["bytes_total"]),
                    f"{float(row['bytes_mean']):.1f}",
                    str(row["bytes_max"]),
                    f"{float(row['max_mean_ratio']):.3f}",
                ]
            )
            + " |"
        )
    return lines


def completion_state(run_dir: Path) -> tuple[str, int]:
    end_to_end = run_dir / "EndToEnd.csv"
    fct_path = run_dir / "fct.txt"
    fct_records = (
        sum(1 for line in fct_path.open(errors="replace") if line.strip())
        if fct_path.exists()
        else 0
    )
    if end_to_end.exists() and end_to_end.stat().st_size > 0:
        return "jct_complete", fct_records
    if fct_records:
        return "fct_available_no_jct", fct_records
    return "incomplete_no_fct", 0


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--run", action="append", required=True, metavar="NAME=PATH")
    parser.add_argument("--output-dir", type=Path, required=True)
    args = parser.parse_args()

    runner = load_runner()
    summary_rows: list[dict[str, object]] = []
    role_summary_rows: list[dict[str, object]] = []
    capacity_summary_rows: list[dict[str, object]] = []
    for run_spec in args.run:
        topology_policy, run_dir = parse_run_spec(run_spec)
        if "/" in topology_policy:
            topology, policy = topology_policy.split("/", 1)
        else:
            topology, policy = topology_policy, "unknown"
        analysis = runner.summarize_run(run_dir)
        state, fct_records = completion_state(run_dir)
        role_rows_for_run, normalized_values, capacity_rows_for_run = role_rows(
            run_dir,
            topology,
            policy,
            runner.TOPOLOGIES[topology],
        )
        normalized_mean = (
            statistics.mean(normalized_values) if normalized_values else None
        )
        summary_rows.append(
            {
                "topology": topology,
                "policy": policy,
                "run_dir": str(run_dir),
                "completion_state": state,
                "fct_records": fct_records,
                "link_count": analysis.get("link_count"),
                "link_bytes_total": analysis.get("link_bytes_total"),
                "link_bytes_mean": analysis.get("link_bytes_mean"),
                "link_bytes_max": analysis.get("link_bytes_max"),
                "route_link_max_mean_ratio": analysis.get("link_max_mean_ratio"),
                "route_link_bytes_cov": analysis.get("link_bytes_cov"),
                "capacity_norm_link_count": len(normalized_values),
                "capacity_norm_link_mean_ns": normalized_mean,
                "capacity_norm_link_max_ns": (
                    max(normalized_values) if normalized_values else None
                ),
                "capacity_norm_link_max_mean_ratio": (
                    max(normalized_values) / normalized_mean
                    if normalized_values and normalized_mean
                    else None
                ),
                "bandwidth_samples": analysis.get("bandwidth_samples"),
                "bandwidth_sample_times": analysis.get("bandwidth_sample_times"),
                "bandwidth_max_gbps": analysis.get("bandwidth_max_gbps"),
                "bandwidth_mean_gbps": analysis.get("bandwidth_mean_gbps"),
                "bandwidth_max_mean_ratio": analysis.get("bandwidth_max_mean_ratio"),
                "bandwidth_interval_ratio_mean": analysis.get(
                    "bandwidth_interval_ratio_mean"
                ),
                "bandwidth_interval_ratio_max": analysis.get(
                    "bandwidth_interval_ratio_max"
                ),
                "bandwidth_peak_time_ns": analysis.get("bandwidth_peak_time_ns"),
                "logical_fct_p95_ns": analysis.get("logical_fct_p95_ns"),
                "logical_fct_max_ns": analysis.get("logical_fct_max_ns"),
            }
        )
        role_summary_rows.extend(role_rows_for_run)
        capacity_summary_rows.extend(capacity_rows_for_run)

    args.output_dir.mkdir(parents=True, exist_ok=True)
    write_csv(args.output_dir / "link_load_summary.csv", summary_rows)
    write_csv(args.output_dir / "link_load_by_node_type.csv", role_summary_rows)
    write_csv(args.output_dir / "link_load_by_capacity.csv", capacity_summary_rows)

    lines = [
        "# NS3 Link Load Diagnostic",
        "",
        "`route_link_*` uses bytes assigned to each egress link in `route_choices.csv`.",
        "`bandwidth_*` uses the sampled per-port bandwidth in `bandwidth.csv`.",
        "The interval ratio is calculated independently at each timestamp, then summarized.",
        "",
        "## Run Summary",
        "",
        "| Topology | Policy | State | FCT records | Route max/mean | Route COV | Rate-normalized max/mean | Sampled BW max/mean | Sampled BW interval max/mean | BW max (Gbps) | BW mean (Gbps) | FCT p95 (ns) |",
        "|---|---|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|",
    ]
    for row in summary_rows:
        def fmt(field: str, digits: int = 3) -> str:
            value = row.get(field)
            if value is None or value == "":
                return "n/a"
            return f"{float(value):.{digits}f}"

        lines.append(
            "| "
            + " | ".join(
                [
                    str(row["topology"]),
                    str(row["policy"]),
                    str(row["completion_state"]),
                    str(row["fct_records"]),
                    fmt("route_link_max_mean_ratio"),
                    fmt("route_link_bytes_cov"),
                    fmt("capacity_norm_link_max_mean_ratio"),
                    fmt("bandwidth_max_mean_ratio"),
                    fmt("bandwidth_interval_ratio_max"),
                    fmt("bandwidth_max_gbps"),
                    fmt("bandwidth_mean_gbps"),
                    fmt("logical_fct_p95_ns", 1),
                ]
            )
            + " |"
        )
    lines.extend(
        [
            "",
            "## Per Node Type",
            "",
            *role_markdown(role_summary_rows),
            "",
            "## Per Link Capacity",
            "",
            *capacity_markdown(capacity_summary_rows),
            "",
        ]
    )
    (args.output_dir / "link_load_report.md").write_text("\n".join(lines))
    print(f"wrote {len(summary_rows)} run summaries to {args.output_dir}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
