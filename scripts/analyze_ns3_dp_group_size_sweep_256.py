#!/usr/bin/env python3
"""Compare 256-GPU AG/AR tensor sweeps across DP group sizes."""

from __future__ import annotations

import argparse
import csv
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
LABELS = {"P2R": "P2R", "Zcube": "ZCube", "HPN": "HPN", "DeepSeek": "DeepSeek"}
STYLES = {
    "P2R": ("#E67E22", "o", "-"),
    "Zcube": ("#2878B5", "s", "-"),
    "HPN": ("#2E8B57", "^", "-"),
    "DeepSeek": ("#C44E52", "D", "-"),
}


def format_size(size_bytes: int) -> str:
    if size_bytes < 1 << 20:
        return f"{size_bytes // (1 << 10)} KiB"
    return f"{size_bytes // (1 << 20)} MiB"


def parse_input(value: str) -> tuple[int, Path]:
    if "=" not in value:
        raise argparse.ArgumentTypeError("expected GROUP_SIZE=EXPERIMENT_DIR")
    size, path = value.split("=", 1)
    return int(size), Path(path)


def load_rows(inputs: Sequence[tuple[int, Path]]) -> list[dict[str, object]]:
    rows: list[dict[str, object]] = []
    expected_sizes: set[int] | None = None
    for group_size, input_dir in inputs:
        summary = input_dir / "summary.csv"
        with summary.open(newline="") as input_file:
            source_rows = list(csv.DictReader(input_file))
        sizes = {int(row["tensor_size_bytes"]) for row in source_rows}
        if expected_sizes is None:
            expected_sizes = sizes
        elif sizes != expected_sizes:
            raise ValueError(f"tensor sizes differ in {summary}")
        expected_count = len(COLLECTIVES) * len(TOPOLOGIES) * len(sizes)
        if len(source_rows) != expected_count:
            raise ValueError(
                f"{summary}: expected {expected_count} rows, found {len(source_rows)}"
            )
        seen: set[tuple[str, str, int]] = set()
        for source in source_rows:
            collective = source["collective"]
            topology = source["topology"]
            tensor_size = int(source["tensor_size_bytes"])
            key = (collective, topology, tensor_size)
            if collective not in COLLECTIVES or topology not in TOPOLOGIES:
                raise ValueError(f"unexpected case in {summary}: {key}")
            if key in seen:
                raise ValueError(f"duplicate case in {summary}: {key}")
            if source["status"] != "success" or source.get("verified", "").lower() != "true":
                raise ValueError(f"unsuccessful or unverified case in {summary}: {key}")
            recorded_group_size = int(source.get("group_size") or group_size)
            if recorded_group_size != group_size:
                raise ValueError(
                    f"{summary}: expected group size {group_size}, found {recorded_group_size}"
                )
            seen.add(key)
            rows.append(
                {
                    "group_size": group_size,
                    "collective": collective,
                    "topology": topology,
                    "tensor_size_bytes": tensor_size,
                    "tensor_size": format_size(tensor_size),
                    "jct_us": float(source["jct_us"]),
                    "source_summary": str(summary.resolve()),
                }
            )
    return sorted(
        rows,
        key=lambda row: (
            int(row["group_size"]),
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


def plot(path: Path, rows: Sequence[dict[str, object]]) -> None:
    group_sizes = sorted({int(row["group_size"]) for row in rows})
    tensor_sizes = sorted({int(row["tensor_size_bytes"]) for row in rows})
    indexed: dict[tuple[int, str, str], list[dict[str, object]]] = defaultdict(list)
    for row in rows:
        indexed[
            (int(row["group_size"]), str(row["collective"]), str(row["topology"]))
        ].append(row)

    plt.rcParams.update(
        {
            "font.size": 9.5,
            "axes.titlesize": 11,
            "axes.labelsize": 10.5,
            "legend.fontsize": 10,
            "axes.grid": True,
            "grid.color": "#D9D9D9",
            "grid.linestyle": "--",
            "grid.linewidth": 0.7,
        }
    )
    figure, axes = plt.subplots(
        len(COLLECTIVES),
        len(group_sizes),
        figsize=(15.5, 8.2),
        sharex=True,
        sharey="row",
    )
    for row_index, collective in enumerate(COLLECTIVES):
        for column_index, group_size in enumerate(group_sizes):
            axis = axes[row_index][column_index]
            for topology in TOPOLOGIES:
                points = sorted(
                    indexed[(group_size, collective, topology)],
                    key=lambda row: int(row["tensor_size_bytes"]),
                )
                color, marker, linestyle = STYLES[topology]
                axis.plot(
                    [int(row["tensor_size_bytes"]) for row in points],
                    [float(row["jct_us"]) for row in points],
                    color=color,
                    marker=marker,
                    linestyle=linestyle,
                    linewidth=1.7,
                    markersize=5,
                    label=LABELS[topology],
                )
            axis.set_title(f"{collective}, DP={group_size}")
            axis.set_xscale("log", base=2)
            axis.set_yscale("log")
            axis.set_xticks(
                tensor_sizes,
                [format_size(size) for size in tensor_sizes],
                rotation=34,
                ha="right",
            )
            axis.grid(False, which="minor")
            if row_index == len(COLLECTIVES) - 1:
                axis.set_xlabel("Per-rank tensor size")
            if column_index == 0:
                axis.set_ylabel("Collective JCT (us)")
    handles, labels = axes[0][0].get_legend_handles_labels()
    figure.suptitle("256-GPU rail-aligned AG/AR by DP group size", y=0.985, fontsize=14)
    figure.legend(
        handles,
        labels,
        loc="upper center",
        bbox_to_anchor=(0.5, 0.94),
        ncol=4,
        frameon=False,
    )
    figure.tight_layout(rect=(0, 0, 1, 0.88))
    figure.savefig(path, dpi=240, bbox_inches="tight")
    figure.savefig(path.with_suffix(".pdf"), bbox_inches="tight")
    plt.close(figure)


def write_report(path: Path, rows: Sequence[dict[str, object]]) -> None:
    group_sizes = sorted({int(row["group_size"]) for row in rows})
    tensor_sizes = sorted({int(row["tensor_size_bytes"]) for row in rows})
    lines = [
        "# 256-GPU DP Group-Size AG/AR Sweep",
        "",
        "All cases use rail-aligned DP groups, one logical QP, one chunk, packet DLB, and PXN fallback.",
        "",
    ]
    for group_size in group_sizes:
        lines.extend([f"## DP={group_size}", ""])
        for collective in COLLECTIVES:
            lines.extend(
                [
                    f"### {collective}",
                    "",
                    "| Tensor | Ranking (JCT us) |",
                    "|---:|---|",
                ]
            )
            for tensor_size in tensor_sizes:
                cases = sorted(
                    (
                        row
                        for row in rows
                        if int(row["group_size"]) == group_size
                        and row["collective"] == collective
                        and int(row["tensor_size_bytes"]) == tensor_size
                    ),
                    key=lambda row: float(row["jct_us"]),
                )
                ranking = " < ".join(
                    f"{LABELS[str(row['topology'])]} {float(row['jct_us']):,.3f}"
                    for row in cases
                )
                lines.append(f"| {format_size(tensor_size)} | {ranking} |")
            lines.append("")
    path.write_text("\n".join(lines), encoding="ascii")


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--input", action="append", type=parse_input, required=True)
    parser.add_argument("--output-dir", type=Path, required=True)
    args = parser.parse_args()
    if len({group_size for group_size, _ in args.input}) != len(args.input):
        raise SystemExit("duplicate group size")
    args.output_dir.mkdir(parents=True, exist_ok=True)
    rows = load_rows(args.input)
    write_csv(args.output_dir / "combined_results.csv", rows)
    plot(args.output_dir / "ag_ar_jct_by_dp_group_size.png", rows)
    write_report(args.output_dir / "report.md", rows)
    print(f"validated={len(rows)} output={args.output_dir.resolve()}")


if __name__ == "__main__":
    main()
