#!/usr/bin/env python3
"""Validate, merge, and plot the 256-GPU collective tensor-size sweep."""

from __future__ import annotations

import argparse
import csv
import os
from collections import defaultdict
from pathlib import Path
from typing import Optional, Sequence


os.environ.setdefault("MPLCONFIGDIR", "/tmp/matplotlib-codex-zty")

import matplotlib

matplotlib.use("Agg")

import matplotlib.pyplot as plt


COLLECTIVES = ("AG", "AR", "A2A")
TOPOLOGIES = ("P2R", "Zcube", "HPN", "DeepSeek", "Meta", "ROFT")
TOPOLOGY_LABELS = {
    "P2R": "P2R",
    "Zcube": "ZCube",
    "HPN": "HPN",
    "DeepSeek": "DeepSeek",
    "Meta": "Meta",
    "ROFT": "ROFT",
}
STYLES = {
    "P2R": ("#E67E22", "o", "-"),
    "Zcube": ("#2878B5", "s", "-"),
    "HPN": ("#2E8B57", "^", "-"),
    "DeepSeek": ("#C44E52", "D", "-"),
    "Meta": ("#8C6BB1", "P", "-"),
    "ROFT": ("#666666", "X", "--"),
}


def format_size(size_bytes: int) -> str:
    for suffix, multiplier in (("GiB", 1 << 30), ("MiB", 1 << 20), ("KiB", 1 << 10)):
        if size_bytes % multiplier == 0:
            return f"{size_bytes // multiplier} {suffix}"
    return f"{size_bytes} B"


def load_rows(input_dirs: Sequence[Path]) -> list[dict[str, object]]:
    merged: list[dict[str, object]] = []
    seen: set[tuple[str, str, int]] = set()
    for input_dir in input_dirs:
        summary = input_dir / "summary.csv"
        if not summary.is_file():
            raise ValueError(f"missing summary: {summary}")
        with summary.open(newline="") as input_file:
            rows = list(csv.DictReader(input_file))
        if len(rows) != len(COLLECTIVES) * len(TOPOLOGIES):
            raise ValueError(f"{summary}: expected 18 rows, found {len(rows)}")

        for row in rows:
            collective = row["collective"]
            topology = row["topology"]
            size_bytes = int(row["requested_size_bytes"])
            key = (collective, topology, size_bytes)
            if collective not in COLLECTIVES or topology not in TOPOLOGIES:
                raise ValueError(f"{summary}: unexpected case {key}")
            if key in seen:
                raise ValueError(f"duplicate case: {key}")
            if row["status"] != "success":
                raise ValueError(f"{summary}: unsuccessful case {key}: {row['status']}")
            if row.get("verified", "").lower() != "true":
                raise ValueError(f"{summary}: unverified case {key}")
            seen.add(key)
            merged.append(
                {
                    "collective": collective,
                    "topology": topology,
                    "tensor_size_bytes": size_bytes,
                    "tensor_size": format_size(size_bytes),
                    "group_size": int(row["group_size"]),
                    "group_count": int(row["group_count"]),
                    "per_peer_bytes": int(row["per_peer_bytes"]),
                    "estimated_wire_bytes_per_rank": int(
                        row["estimated_wire_bytes_per_rank"]
                    ),
                    "communicator": row["communicator"],
                    "jct_us": float(row["jct_us"]),
                    "source_summary": str(summary.resolve()),
                }
            )

    expected_sizes = {int(row["tensor_size_bytes"]) for row in merged}
    expected_count = len(expected_sizes) * len(COLLECTIVES) * len(TOPOLOGIES)
    if len(merged) != expected_count:
        raise ValueError(
            f"incomplete matrix: expected {expected_count} cases, found {len(merged)}"
        )
    return sorted(
        merged,
        key=lambda row: (
            COLLECTIVES.index(str(row["collective"])),
            int(row["tensor_size_bytes"]),
            TOPOLOGIES.index(str(row["topology"])),
        ),
    )


def load_combined_rows(path: Path) -> list[dict[str, object]]:
    if not path.is_file():
        raise ValueError(f"missing combined CSV: {path}")
    rows: list[dict[str, object]] = []
    with path.open(newline="") as input_file:
        for row in csv.DictReader(input_file):
            rows.append(
                {
                    "collective": row["collective"],
                    "topology": row["topology"],
                    "tensor_size_bytes": int(row["tensor_size_bytes"]),
                    "tensor_size": row["tensor_size"],
                    "group_size": int(row["group_size"]),
                    "group_count": int(row["group_count"]),
                    "per_peer_bytes": int(row["per_peer_bytes"]),
                    "estimated_wire_bytes_per_rank": int(
                        row["estimated_wire_bytes_per_rank"]
                    ),
                    "communicator": row["communicator"],
                    "jct_us": float(row["jct_us"]),
                    "source_summary": row["source_summary"],
                }
            )
    expected = len(COLLECTIVES) * len(TOPOLOGIES) * len(
        {int(row["tensor_size_bytes"]) for row in rows}
    )
    if len(rows) != expected:
        raise ValueError(f"{path}: expected {expected} rows, found {len(rows)}")
    return rows


def apply_override_manifest(
    rows: list[dict[str, object]], manifest: Path
) -> None:
    indexed = {
        (
            str(row["collective"]),
            str(row["topology"]),
            int(row["tensor_size_bytes"]),
        ): row
        for row in rows
    }
    with manifest.open(newline="") as input_file:
        overrides = list(csv.DictReader(input_file))
    for override in overrides:
        key = (
            override["collective"],
            override["topology"],
            int(override["tensor_size_bytes"]),
        )
        if key not in indexed:
            raise ValueError(f"override does not match a base case: {key}")
        summary = Path(override["source_summary"]).resolve()
        if not summary.is_file():
            raise ValueError(f"missing override summary: {summary}")
        with summary.open(newline="") as summary_file:
            candidates = list(csv.DictReader(summary_file))
        candidates = [
            row
            for row in candidates
            if row.get("topology") == key[1]
            and (not row.get("collective") or row["collective"] == key[0])
            and (
                not row.get("requested_size_bytes")
                or int(row["requested_size_bytes"]) == key[2]
            )
        ]
        if len(candidates) != 1:
            raise ValueError(
                f"{summary}: expected one override row for {key}, "
                f"found {len(candidates)}"
            )
        source = candidates[0]
        if source.get("status") != "success":
            raise ValueError(f"{summary}: override is not successful: {key}")
        if source.get("verified") and source["verified"].lower() != "true":
            raise ValueError(f"{summary}: override is not verified: {key}")
        jct_text = source.get("jct_us") or source.get("jct")
        if not jct_text:
            raise ValueError(f"{summary}: override has no JCT: {key}")
        indexed[key]["jct_us"] = float(jct_text)
        indexed[key]["source_summary"] = str(summary)


def write_csv(path: Path, rows: Sequence[dict[str, object]]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", newline="") as output_file:
        writer = csv.DictWriter(output_file, fieldnames=list(rows[0]))
        writer.writeheader()
        writer.writerows(rows)


def plot(path: Path, rows: Sequence[dict[str, object]]) -> None:
    indexed: dict[tuple[str, str], list[dict[str, object]]] = defaultdict(list)
    for row in rows:
        indexed[(str(row["collective"]), str(row["topology"]))].append(row)

    sizes = sorted({int(row["tensor_size_bytes"]) for row in rows})
    labels = [format_size(size) for size in sizes]
    plt.rcParams.update(
        {
            "font.size": 10,
            "axes.titlesize": 12,
            "axes.labelsize": 11,
            "legend.fontsize": 10,
            "figure.facecolor": "white",
            "axes.facecolor": "#FAFAFA",
            "axes.edgecolor": "#444444",
            "axes.grid": True,
            "grid.color": "#D9D9D9",
            "grid.linestyle": "--",
            "grid.linewidth": 0.7,
        }
    )
    figure, axes = plt.subplots(1, 3, figsize=(15.5, 4.8), sharex=True)
    for axis, collective in zip(axes, COLLECTIVES):
        for topology in TOPOLOGIES:
            points = sorted(
                indexed[(collective, topology)],
                key=lambda row: int(row["tensor_size_bytes"]),
            )
            color, marker, linestyle = STYLES[topology]
            axis.plot(
                [int(row["tensor_size_bytes"]) for row in points],
                [float(row["jct_us"]) for row in points],
                color=color,
                marker=marker,
                linestyle=linestyle,
                linewidth=1.8,
                markersize=5.5,
                label=TOPOLOGY_LABELS[topology],
            )
        axis.set_title(collective)
        axis.set_xscale("log", base=2)
        axis.set_yscale("log")
        axis.set_xticks(sizes, labels, rotation=35, ha="right")
        axis.set_xlabel("Per-rank tensor size")
        axis.grid(True, which="major")
        axis.grid(False, which="minor")
    axes[0].set_ylabel("Collective JCT (us)")
    handles, legend_labels = axes[0].get_legend_handles_labels()
    figure.legend(
        handles,
        legend_labels,
        loc="upper center",
        bbox_to_anchor=(0.5, 1.02),
        ncol=6,
        frameon=False,
    )
    figure.suptitle(
        "256-GPU collective completion time vs. tensor size",
        y=1.10,
        fontsize=14,
    )
    figure.tight_layout()
    path.parent.mkdir(parents=True, exist_ok=True)
    figure.savefig(path, dpi=240, bbox_inches="tight")
    figure.savefig(path.with_suffix(".pdf"), bbox_inches="tight")
    plt.close(figure)


def print_rankings(rows: Sequence[dict[str, object]]) -> None:
    groups: dict[tuple[str, int], list[dict[str, object]]] = defaultdict(list)
    for row in rows:
        groups[(str(row["collective"]), int(row["tensor_size_bytes"]))].append(row)
    for collective in COLLECTIVES:
        for size_bytes in sorted(size for coll, size in groups if coll == collective):
            ranked = sorted(groups[(collective, size_bytes)], key=lambda row: float(row["jct_us"]))
            values = ", ".join(
                f"{TOPOLOGY_LABELS[str(row['topology'])]}={float(row['jct_us']):.3f}"
                for row in ranked
            )
            print(f"{collective} {format_size(size_bytes)}: {values}")


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    source_group = parser.add_mutually_exclusive_group(required=True)
    source_group.add_argument("--input-dir", type=Path, action="append")
    source_group.add_argument("--base-csv", type=Path)
    parser.add_argument("--override-manifest", type=Path)
    parser.add_argument("--output-dir", type=Path, required=True)
    return parser


def main(argv: Optional[Sequence[str]] = None) -> int:
    args = build_parser().parse_args(argv)
    rows = (
        load_combined_rows(args.base_csv.resolve())
        if args.base_csv
        else load_rows([path.resolve() for path in args.input_dir])
    )
    if args.override_manifest:
        apply_override_manifest(rows, args.override_manifest.resolve())
    output_dir = args.output_dir.resolve()
    write_csv(output_dir / "combined_summary.csv", rows)
    plot(output_dir / "collective_jct_vs_tensor_size.png", rows)
    print_rankings(rows)
    print(f"validated_cases={len(rows)} output={output_dir}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
