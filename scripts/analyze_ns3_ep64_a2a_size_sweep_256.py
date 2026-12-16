#!/usr/bin/env python3
"""Validate and plot the 256-GPU EP64 ALLTOALL_EP sweep."""

from __future__ import annotations

import argparse
import csv
import json
import os
from collections import defaultdict
from pathlib import Path


os.environ.setdefault("MPLCONFIGDIR", "/tmp/matplotlib-codex-zty")

import matplotlib

matplotlib.use("Agg")

import matplotlib.pyplot as plt


TOPOLOGIES = ("P2R", "Zcube", "HPN", "DeepSeek")
STYLES = {
    "P2R": ("#E67E22", "o"),
    "Zcube": ("#2878B5", "s"),
    "HPN": ("#2E8B57", "^"),
    "DeepSeek": ("#C44E52", "D"),
}


def format_size(size_bytes: int) -> str:
    if size_bytes < 1 << 20:
        return f"{size_bytes // (1 << 10)} KiB"
    return f"{size_bytes // (1 << 20)} MiB"


def load_rows(summary: Path) -> list[dict[str, object]]:
    with summary.open(newline="") as input_file:
        source_rows = list(csv.DictReader(input_file))
    expected = 4 * len({int(row["tensor_size_bytes"]) for row in source_rows})
    if len(source_rows) != expected:
        raise ValueError(f"expected {expected} rows, found {len(source_rows)}")

    rows: list[dict[str, object]] = []
    seen: set[tuple[str, int]] = set()
    for source in source_rows:
        topology = source["topology"]
        size_bytes = int(source["tensor_size_bytes"])
        key = (topology, size_bytes)
        if topology not in TOPOLOGIES:
            raise ValueError(f"unexpected topology: {topology}")
        if key in seen:
            raise ValueError(f"duplicate case: {key}")
        if source["status"] != "success" or source.get("verified", "").lower() != "true":
            raise ValueError(f"unsuccessful or unverified case: {key}")
        seen.add(key)
        rows.append(
            {
                "topology": topology,
                "tensor_size_bytes": size_bytes,
                "tensor_size": format_size(size_bytes),
                "jct_us": float(source["jct_us"]),
                "wall_seconds": float(source["wall_seconds"]),
                "run_dir": source["run_dir"],
            }
        )
    return sorted(rows, key=lambda row: (int(row["tensor_size_bytes"]), TOPOLOGIES.index(str(row["topology"]))))


def write_csv(path: Path, rows: list[dict[str, object]]) -> None:
    with path.open("w", newline="") as output_file:
        writer = csv.DictWriter(output_file, fieldnames=list(rows[0]))
        writer.writeheader()
        writer.writerows(rows)


def write_rankings(path: Path, rows: list[dict[str, object]]) -> list[dict[str, object]]:
    grouped: dict[int, list[dict[str, object]]] = defaultdict(list)
    for row in rows:
        grouped[int(row["tensor_size_bytes"])].append(row)
    rankings: list[dict[str, object]] = []
    for size_bytes in sorted(grouped):
        cases = sorted(grouped[size_bytes], key=lambda row: float(row["jct_us"]))
        best = float(cases[0]["jct_us"])
        for rank, row in enumerate(cases, start=1):
            rankings.append(
                {
                    "tensor_size_bytes": size_bytes,
                    "tensor_size": format_size(size_bytes),
                    "rank": rank,
                    "topology": row["topology"],
                    "jct_us": row["jct_us"],
                    "gap_to_best_percent": (float(row["jct_us"]) / best - 1) * 100,
                }
            )
    write_csv(path, rankings)
    return rankings


def plot(path: Path, rows: list[dict[str, object]]) -> None:
    grouped: dict[str, list[dict[str, object]]] = defaultdict(list)
    for row in rows:
        grouped[str(row["topology"])].append(row)
    sizes = sorted({int(row["tensor_size_bytes"]) for row in rows})
    plt.rcParams.update(
        {
            "font.size": 10,
            "axes.titlesize": 13,
            "axes.labelsize": 11,
            "legend.fontsize": 10,
            "axes.grid": True,
            "grid.color": "#D9D9D9",
            "grid.linestyle": "--",
            "grid.linewidth": 0.7,
        }
    )
    figure, axis = plt.subplots(figsize=(9.5, 5.3))
    for topology in TOPOLOGIES:
        points = sorted(grouped[topology], key=lambda row: int(row["tensor_size_bytes"]))
        color, marker = STYLES[topology]
        axis.plot(
            [int(row["tensor_size_bytes"]) for row in points],
            [float(row["jct_us"]) for row in points],
            color=color,
            marker=marker,
            linewidth=1.9,
            markersize=6,
            label=topology,
        )
    axis.set_xscale("log", base=2)
    axis.set_yscale("log")
    axis.set_xticks(sizes, [format_size(size) for size in sizes], rotation=35, ha="right")
    axis.set_xlabel("Per-rank EP tensor size")
    axis.set_ylabel("A2A JCT (us)")
    axis.set_title("256-GPU EP=64 ALLTOALL_EP performance")
    axis.grid(False, which="minor")
    axis.legend(frameon=False, ncol=4, loc="upper left")
    figure.tight_layout()
    figure.savefig(path, dpi=240, bbox_inches="tight")
    figure.savefig(path.with_suffix(".pdf"), bbox_inches="tight")
    plt.close(figure)


def write_report(path: Path, summary: Path, rankings: list[dict[str, object]]) -> None:
    lines = [
        "# 256-GPU EP64 ALLTOALL_EP Tensor-Size Sweep",
        "",
        "- Model mesh: TP=8, PP=8, EP=64, world size=256",
        "- Communicator: EP, four 64-GPU expert groups",
        "- Workload: isolated MoE `ALLTOALL_EP` entry with the full-workload header",
        "- Routing: one logical QP, one chunk, packet DLB, global makespan, PXN fallback",
        f"- Source: `{summary.resolve()}`",
        "",
        "| Tensor | Ranking (JCT us) |",
        "|---:|---|",
    ]
    sizes = sorted({int(row["tensor_size_bytes"]) for row in rankings})
    for size_bytes in sizes:
        cases = [
            row
            for row in rankings
            if int(row["tensor_size_bytes"]) == size_bytes
        ]
        ranking = " < ".join(
            f"{row['topology']} {float(row['jct_us']):,.3f}" for row in cases
        )
        lines.append(f"| {format_size(size_bytes)} | {ranking} |")
    path.write_text("\n".join(lines) + "\n", encoding="ascii")


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("input_dir", type=Path)
    args = parser.parse_args()
    output_dir = args.input_dir / "analysis"
    output_dir.mkdir(parents=True, exist_ok=True)
    summary = args.input_dir / "summary.csv"
    rows = load_rows(summary)
    experiment = json.loads((args.input_dir / "experiment.json").read_text())
    if experiment.get("ep") != 64 or experiment.get("group_size") != 64:
        raise ValueError("input is not an EP64 sweep")
    write_csv(output_dir / "validated_results.csv", rows)
    rankings = write_rankings(output_dir / "rankings.csv", rows)
    plot(output_dir / "ep64_a2a_jct_vs_tensor_size.png", rows)
    write_report(output_dir / "report.md", summary, rankings)
    print(f"validated={len(rows)} output={output_dir.resolve()}")


if __name__ == "__main__":
    main()
