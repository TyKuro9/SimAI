#!/usr/bin/env python3
"""Validate and plot the 256-GPU one-QP AG/AR tensor-size sweep."""

from __future__ import annotations

import argparse
import csv
import json
import os
from collections import defaultdict
from pathlib import Path
from typing import Sequence


os.environ.setdefault("MPLCONFIGDIR", "/tmp/matplotlib-codex-zty")

import matplotlib

matplotlib.use("Agg")

import matplotlib.pyplot as plt


COLLECTIVES = ("AG", "AR")
TOPOLOGIES = ("P2R", "Zcube", "HPN", "DeepSeek")
TOPOLOGY_LABELS = {
    "P2R": "P2R",
    "Zcube": "ZCube",
    "HPN": "HPN",
    "DeepSeek": "DeepSeek",
}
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

    sizes = sorted({int(row["tensor_size_bytes"]) for row in source_rows})
    expected = len(COLLECTIVES) * len(TOPOLOGIES) * len(sizes)
    if len(source_rows) != expected:
        raise ValueError(f"expected {expected} cases, found {len(source_rows)}")

    rows: list[dict[str, object]] = []
    seen: set[tuple[str, str, int]] = set()
    for source in source_rows:
        collective = source["collective"]
        topology = source["topology"]
        size_bytes = int(source["tensor_size_bytes"])
        key = (collective, topology, size_bytes)
        if collective not in COLLECTIVES or topology not in TOPOLOGIES:
            raise ValueError(f"unexpected case: {key}")
        if key in seen:
            raise ValueError(f"duplicate case: {key}")
        if source["status"] != "success":
            raise ValueError(f"unsuccessful case: {key}")
        if source.get("verified", "").lower() != "true":
            raise ValueError(f"unverified case: {key}")
        seen.add(key)
        rows.append(
            {
                "collective": collective,
                "topology": topology,
                "tensor_size_bytes": size_bytes,
                "tensor_size": format_size(size_bytes),
                "jct_us": float(source["jct_us"]),
                "wall_seconds": float(source["wall_seconds"]),
                "run_dir": source["run_dir"],
            }
        )
    return sorted(
        rows,
        key=lambda row: (
            COLLECTIVES.index(str(row["collective"])),
            int(row["tensor_size_bytes"]),
            TOPOLOGIES.index(str(row["topology"])),
        ),
    )


def write_csv(path: Path, rows: Sequence[dict[str, object]]) -> None:
    with path.open("w", newline="") as output_file:
        writer = csv.DictWriter(output_file, fieldnames=list(rows[0]))
        writer.writeheader()
        writer.writerows(rows)


def ranked_rows(rows: Sequence[dict[str, object]]) -> list[dict[str, object]]:
    groups: dict[tuple[str, int], list[dict[str, object]]] = defaultdict(list)
    for row in rows:
        groups[(str(row["collective"]), int(row["tensor_size_bytes"]))].append(row)

    ranked: list[dict[str, object]] = []
    for collective in COLLECTIVES:
        for size_bytes in sorted(size for coll, size in groups if coll == collective):
            cases = sorted(
                groups[(collective, size_bytes)], key=lambda row: float(row["jct_us"])
            )
            best = float(cases[0]["jct_us"])
            for rank, row in enumerate(cases, start=1):
                ranked.append(
                    {
                        "collective": collective,
                        "tensor_size_bytes": size_bytes,
                        "tensor_size": format_size(size_bytes),
                        "rank": rank,
                        "topology": row["topology"],
                        "jct_us": row["jct_us"],
                        "gap_to_best_percent":
                            (float(row["jct_us"]) / best - 1.0) * 100.0,
                    }
                )
    return ranked


def plot(
    path: Path,
    rows: Sequence[dict[str, object]],
    *,
    group_size: int,
) -> None:
    groups: dict[tuple[str, str], list[dict[str, object]]] = defaultdict(list)
    for row in rows:
        groups[(str(row["collective"]), str(row["topology"]))].append(row)
    sizes = sorted({int(row["tensor_size_bytes"]) for row in rows})

    plt.rcParams.update(
        {
            "font.size": 10,
            "axes.titlesize": 12,
            "axes.labelsize": 11,
            "legend.fontsize": 10,
            "axes.grid": True,
            "grid.color": "#D9D9D9",
            "grid.linestyle": "--",
            "grid.linewidth": 0.7,
        }
    )
    figure, axes = plt.subplots(1, 2, figsize=(11.5, 4.6), sharex=True)
    for axis, collective in zip(axes, COLLECTIVES):
        for topology in TOPOLOGIES:
            points = sorted(
                groups[(collective, topology)],
                key=lambda row: int(row["tensor_size_bytes"]),
            )
            color, marker = STYLES[topology]
            axis.plot(
                [int(row["tensor_size_bytes"]) for row in points],
                [float(row["jct_us"]) for row in points],
                color=color,
                marker=marker,
                linewidth=1.8,
                markersize=5.5,
                label=TOPOLOGY_LABELS[topology],
            )
        axis.set_title(collective)
        axis.set_xscale("log", base=2)
        axis.set_yscale("log")
        axis.set_xticks(sizes, [format_size(size) for size in sizes], rotation=35)
        axis.set_xlabel("Per-rank tensor size")
        axis.grid(False, which="minor")
    axes[0].set_ylabel("Collective JCT (us)")
    handles, labels = axes[0].get_legend_handles_labels()
    figure.suptitle(
        f"256-GPU rail-aligned DP={group_size} AG/AR size sweep",
        y=0.98,
        fontsize=14,
    )
    figure.legend(
        handles,
        labels,
        loc="upper center",
        bbox_to_anchor=(0.5, 0.91),
        ncol=4,
        frameon=False,
    )
    figure.tight_layout(rect=(0, 0, 1, 0.82))
    figure.savefig(path, dpi=240, bbox_inches="tight")
    figure.savefig(path.with_suffix(".pdf"), bbox_inches="tight")
    plt.close(figure)


def write_report(
    path: Path,
    summary: Path,
    rankings: Sequence[dict[str, object]],
    experiment: dict[str, object],
) -> None:
    world_size = int(experiment["world_size"])
    group_size = int(experiment["group_size"])
    group_count = world_size // group_size
    hierarchical_2d = bool(experiment.get("hierarchical_2d", False))
    if hierarchical_2d:
        ag_description = (
            "local-first hierarchical 2D with "
            f"{experiment.get('hierarchical_2d_global_algorithm', 'ring')} "
            "global phase"
        )
    else:
        ag_description = "existing ring AllGather generator"
    lines = [
        "# 256-GPU AG/AR Tensor-Size Sweep",
        "",
        "## Scope",
        "",
        "- Topologies: P2R, ZCube, HPN, DeepSeek",
        f"- Grouping: {group_count} rail-aligned DP groups, {group_size} GPUs per group",
        "- Routing: one logical QP, one chunk, packet DLB, PXN fallback",
        f"- AG: {ag_description}",
        "- AR: existing ring AllReduce generator; the hierarchical AG override does not apply",
        f"- Source: `{summary.resolve()}`",
        "",
    ]
    for collective in COLLECTIVES:
        lines.extend([f"## {collective}", "", "| Tensor | Ranking (JCT us) |", "|---:|---|"])
        sizes = sorted(
            {int(row["tensor_size_bytes"]) for row in rankings if row["collective"] == collective}
        )
        for size_bytes in sizes:
            cases = [
                row
                for row in rankings
                if row["collective"] == collective
                and int(row["tensor_size_bytes"]) == size_bytes
            ]
            text = " < ".join(
                f"{TOPOLOGY_LABELS[str(row['topology'])]} {float(row['jct_us']):,.3f}"
                for row in cases
            )
            lines.append(f"| {format_size(size_bytes)} | {text} |")
        lines.append("")
    path.write_text("\n".join(lines), encoding="ascii")


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser()
    parser.add_argument("input_dir", type=Path)
    parser.add_argument("--output-dir", type=Path)
    return parser.parse_args()


def main() -> None:
    args = parse_args()
    output_dir = args.output_dir or args.input_dir / "analysis"
    output_dir.mkdir(parents=True, exist_ok=True)
    summary = args.input_dir / "summary.csv"
    experiment = json.loads((args.input_dir / "experiment.json").read_text())
    rows = load_rows(summary)
    rankings = ranked_rows(rows)
    write_csv(output_dir / "validated_results.csv", rows)
    write_csv(output_dir / "rankings.csv", rankings)
    plot(
        output_dir / "ag_ar_jct_vs_tensor_size.png",
        rows,
        group_size=int(experiment["group_size"]),
    )
    write_report(output_dir / "report.md", summary, rankings, experiment)
    print(f"validated={len(rows)} output={output_dir.resolve()}")


if __name__ == "__main__":
    main()
