#!/usr/bin/env python3
"""Generate one-layer collectives with explicit byte and rank-map semantics."""

from __future__ import annotations

import argparse
import csv
import json
import re
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Iterable, Optional, Sequence


MIN_WORKLOAD_MESSAGE_BYTES = 4096
COLLECTIVES = ("AG", "AR", "A2A")
SIZE_RE = re.compile(
    r"^(?P<value>[0-9]+)(?P<unit>B|KB|MB|GB|KiB|MiB|GiB)?$",
    re.IGNORECASE,
)
SIZE_MULTIPLIERS = {
    "b": 1,
    "kb": 1000,
    "mb": 1000**2,
    "gb": 1000**3,
    "kib": 1 << 10,
    "mib": 1 << 20,
    "gib": 1 << 30,
}


@dataclass(frozen=True)
class WorkloadRecord:
    collective: str
    mode: str
    placement: str
    world_size: int
    group_size: int
    group_count: int
    requested_size_bytes: int
    workload_size_bytes: int
    per_peer_bytes: int
    estimated_wire_bytes_per_rank: int
    communicator: str
    tp: int
    pp: int
    ep: int
    path: str


def parse_byte_size(value: str) -> int:
    match = SIZE_RE.fullmatch(value.strip())
    if match is None:
        raise argparse.ArgumentTypeError(
            f"invalid byte size {value!r}; use values such as 100MB or 64MiB"
        )
    unit = (match.group("unit") or "B").lower()
    return int(match.group("value")) * SIZE_MULTIPLIERS[unit]


def normalize_collective(value: str) -> str:
    normalized = value.upper().replace("-", "")
    aliases = {
        "AG": "AG",
        "ALLGATHER": "AG",
        "AR": "AR",
        "ALLREDUCE": "AR",
        "A2A": "A2A",
        "ALLTOALL": "A2A",
    }
    if normalized not in aliases:
        raise argparse.ArgumentTypeError(
            f"unknown collective {value!r}; expected AG, AR, or A2A"
        )
    return aliases[normalized]


def format_size_slug(size_bytes: int) -> str:
    for suffix, multiplier in (("GiB", 1 << 30), ("MiB", 1 << 20), ("KiB", 1 << 10)):
        if size_bytes % multiplier == 0:
            return f"{size_bytes // multiplier}{suffix}"
    for suffix, multiplier in (("GB", 1000**3), ("MB", 1000**2), ("KB", 1000)):
        if size_bytes % multiplier == 0:
            return f"{size_bytes // multiplier}{suffix}"
    return f"{size_bytes}B"


def workload_parameters(
    collective: str,
    mode: str,
    world_size: int,
    group_size: int,
    requested_size_bytes: int,
    *,
    placement: str = "contiguous",
    gpus_per_server: int = 8,
) -> tuple[int, int, int, int, int, int]:
    if world_size <= 0 or group_size <= 1:
        raise ValueError("world size must be positive and group size must exceed one")
    if world_size % group_size != 0:
        raise ValueError("group size must divide world size")
    if requested_size_bytes <= 0:
        raise ValueError("message size must be positive")

    if mode == "tensor":
        # SimAI's collective field is the total tensor operated on by one
        # rank.  AG and A2A divide this field by n when constructing flows.
        workload_size = requested_size_bytes
    elif mode == "paper":
        # In the paper, m is one rank's AG contribution or one A2A peer
        # message.  SimAI expects the aggregate n*m buffer for these two
        # collectives.  For AR, m already denotes the reduced tensor.
        workload_size = (
            requested_size_bytes * group_size
            if collective in ("AG", "A2A")
            else requested_size_bytes
        )
    else:
        raise ValueError(f"unsupported workload mode: {mode}")

    if workload_size < MIN_WORKLOAD_MESSAGE_BYTES:
        raise ValueError(
            f"workload field would be {workload_size} bytes, below SimAI's "
            f"{MIN_WORKLOAD_MESSAGE_BYTES}-byte minimum"
        )

    if placement == "contiguous":
        tp, pp, ep = group_size, 1, 1
    elif placement == "rail-aligned":
        servers = world_size // gpus_per_server
        group_count = world_size // group_size
        if group_size > servers:
            raise ValueError(
                f"a single rail has only {servers} GPUs; requested n={group_size}"
            )
        if group_count % gpus_per_server != 0:
            raise ValueError(
                "rail-aligned DP groups require world_size/group_size to be "
                "a multiple of GPUs per server"
            )
        # Workload.cc derives DP = world/(TP*PP). MockNcclGroup then builds DP
        # group i as i + j*TP, preserving rank % gpus_per_server.
        tp, pp, ep = group_count, 1, 1
    else:
        raise ValueError(f"unsupported placement: {placement}")
    per_peer = workload_size // group_size
    if collective == "AG":
        wire_bytes = (group_size - 1) * workload_size // group_size
    elif collective == "AR":
        wire_bytes = 2 * (group_size - 1) * workload_size // group_size
    elif collective == "A2A":
        wire_bytes = (group_size - 1) * workload_size // group_size
    else:
        raise ValueError(f"unsupported collective: {collective}")
    return workload_size, per_peer, wire_bytes, tp, pp, ep


def build_rank_groups(
    world_size: int,
    group_size: int,
    placement: str,
    *,
    gpus_per_server: int = 8,
) -> list[list[int]]:
    if world_size % group_size != 0:
        raise ValueError("group size must divide world size")
    group_count = world_size // group_size
    if placement == "contiguous":
        return [
            list(range(group * group_size, (group + 1) * group_size))
            for group in range(group_count)
        ]
    if placement != "rail-aligned":
        raise ValueError(f"unsupported placement: {placement}")
    if group_size > world_size // gpus_per_server:
        raise ValueError("rail-aligned group exceeds the number of servers")
    if group_count % gpus_per_server != 0:
        raise ValueError(
            "rail-aligned group stride must be a multiple of GPUs per server"
        )
    groups = [
        [group + offset * group_count for offset in range(group_size)]
        for group in range(group_count)
    ]
    if any(len({rank % gpus_per_server for rank in group}) != 1 for group in groups):
        raise ValueError("generated group is not rail-aligned")
    return groups


def workload_text(
    collective: str,
    world_size: int,
    group_size: int,
    workload_size_bytes: int,
    tp: int,
    pp: int,
    ep: int,
    communicator: str,
) -> str:
    header = (
        "HYBRID_TRANSFORMER_FWD_IN_BCKWD "
        f"model_parallel_NPU_group: {tp} ep: {ep} pp: {pp} vpp: 1 ga: 1 "
        f"all_gpus: {world_size} checkpoints: 0 checkpoint_initiates: 0 "
        "pp_comm: 0"
    )
    name = f"synthetic_{collective.lower()}_n{group_size}"
    if collective == "AG" and communicator == "TP":
        row = (
            f"{name}\t-1\t1\tALLGATHER\t{workload_size_bytes}\t"
            "1\tNONE\t0\t1\tNONE\t0\t100"
        )
    elif collective == "AR" and communicator == "TP":
        row = (
            f"{name}\t-1\t1\tALLREDUCE\t{workload_size_bytes}\t"
            "1\tNONE\t0\t1\tNONE\t0\t100"
        )
    elif collective == "A2A" and communicator == "TP":
        row = (
            f"{name}\t-1\t1\tALLTOALL\t{workload_size_bytes}\t"
            "1\tNONE\t0\t1\tNONE\t0\t100"
        )
    elif collective == "AG" and communicator == "DP":
        row = (
            f"{name}\t-1\t1\tNONE\t0\t1\tNONE\t0\t"
            f"1\tALLGATHER\t{workload_size_bytes}\t100"
        )
    elif collective == "AR" and communicator == "DP":
        row = (
            f"{name}\t-1\t1\tNONE\t0\t1\tNONE\t0\t"
            f"1\tALLREDUCE\t{workload_size_bytes}\t100"
        )
    else:
        raise ValueError(
            f"unsupported collective/communicator: {collective}/{communicator}"
        )
    return f"{header}\n1\n{row}\n"


def generate_workloads(
    output_dir: Path,
    collectives: Iterable[str],
    sizes: Iterable[int],
    *,
    mode: str,
    world_size: int,
    group_size: int,
    placement: str = "contiguous",
    gpus_per_server: int = 8,
) -> list[WorkloadRecord]:
    output_dir.mkdir(parents=True, exist_ok=True)
    rank_groups = build_rank_groups(
        world_size,
        group_size,
        placement,
        gpus_per_server=gpus_per_server,
    )
    (output_dir / "rank_groups.json").write_text(
        json.dumps(rank_groups, indent=2) + "\n"
    )
    records: list[WorkloadRecord] = []
    for requested_size in sizes:
        for collective in collectives:
            workload_size, per_peer, wire_bytes, tp, pp, ep = workload_parameters(
                collective,
                mode,
                world_size,
                group_size,
                requested_size,
                placement=placement,
                gpus_per_server=gpus_per_server,
            )
            communicator = "DP" if placement == "rail-aligned" else "TP"
            filename = (
                f"synthetic_{collective.lower()}_world{world_size}_n{group_size}_"
                f"{mode}_{placement}_{format_size_slug(requested_size)}.txt"
            )
            path = output_dir / filename
            path.write_text(
                workload_text(
                    collective,
                    world_size,
                    group_size,
                    workload_size,
                    tp,
                    pp,
                    ep,
                    communicator,
                )
            )
            records.append(
                WorkloadRecord(
                    collective=collective,
                    mode=mode,
                    placement=placement,
                    world_size=world_size,
                    group_size=group_size,
                    group_count=world_size // group_size,
                    requested_size_bytes=requested_size,
                    workload_size_bytes=workload_size,
                    per_peer_bytes=per_peer,
                    estimated_wire_bytes_per_rank=wire_bytes,
                    communicator=communicator,
                    tp=tp,
                    pp=pp,
                    ep=ep,
                    path=str(path.resolve()),
                )
            )
    write_manifest(output_dir, records)
    return records


def write_manifest(output_dir: Path, records: Sequence[WorkloadRecord]) -> None:
    dictionaries = [asdict(record) for record in records]
    (output_dir / "manifest.json").write_text(
        json.dumps(dictionaries, indent=2, sort_keys=True) + "\n"
    )
    if not dictionaries:
        (output_dir / "manifest.csv").write_text("")
        return
    with (output_dir / "manifest.csv").open("w", newline="") as output:
        writer = csv.DictWriter(output, fieldnames=list(dictionaries[0]))
        writer.writeheader()
        writer.writerows(dictionaries)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output-dir", required=True, type=Path)
    parser.add_argument("--world-size", type=int, default=256)
    parser.add_argument("--group-size", type=int, default=64)
    parser.add_argument("--mode", choices=("tensor", "paper"), default="tensor")
    parser.add_argument(
        "--placement",
        choices=("contiguous", "rail-aligned"),
        default="contiguous",
    )
    parser.add_argument(
        "--collectives",
        nargs="+",
        type=normalize_collective,
        default=list(COLLECTIVES),
    )
    parser.add_argument(
        "--sizes",
        nargs="+",
        type=parse_byte_size,
        default=[64 << 20],
    )
    return parser


def main(argv: Optional[Sequence[str]] = None) -> int:
    args = build_parser().parse_args(argv)
    records = generate_workloads(
        args.output_dir.resolve(),
        args.collectives,
        args.sizes,
        mode=args.mode,
        world_size=args.world_size,
        group_size=args.group_size,
        placement=args.placement,
    )
    for record in records:
        print(
            f"[GENERATED] {record.collective} n={record.group_size} "
            f"workload_bytes={record.workload_size_bytes} path={record.path}"
        )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
