#!/usr/bin/env python3
"""Scale only the Dense DP tail payloads of an explicit-PP workload."""

import argparse
import re
from fractions import Fraction
from pathlib import Path


def scale_dense_dp(text, factor):
    factor = Fraction(factor)
    if factor <= 0:
        raise ValueError("factor must be positive")
    lines = text.splitlines(keepends=True)
    if "pp_schedule:" not in lines[0] or int(lines[1]) != len(lines) - 2:
        raise ValueError("expected a complete explicit-PP workload")
    types = {"grad_param_comm": "REDUCESCATTER", "grad_gather": "ALLGATHER"}
    sizes = {}
    for i in range(2, len(lines)):
        fields = list(re.finditer(r"\S+", lines[i]))
        if not fields or fields[0].group() not in types:
            continue
        name = fields[0].group()
        if name in sizes or len(fields) != 12 or fields[9].group() != types[name]:
            raise ValueError(f"unexpected Dense DP row: {name}")
        payload = fields[10]
        size = int(payload.group())
        scaled = size * factor
        if size <= 0 or scaled.denominator != 1 or scaled >= 1 << 64:
            raise ValueError(f"invalid scaled payload: {scaled}")
        scaled = int(scaled)
        lines[i] = lines[i][:payload.start()] + str(scaled) + lines[i][payload.end():]
        sizes[name] = scaled
    if sizes.keys() != types.keys():
        raise ValueError("Dense workload is missing a DP tail row")
    return "".join(lines), sizes


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("source", type=Path)
    parser.add_argument("output", type=Path)
    parser.add_argument("--factor", type=Fraction, required=True)
    args = parser.parse_args()
    text, sizes = scale_dense_dp(args.source.read_text(), args.factor)
    args.output.parent.mkdir(parents=True, exist_ok=True)
    with args.output.open("x") as stream:
        stream.write(text)
    for name, size in sizes.items():
        print(f"{name}: {size} B")


if __name__ == "__main__":
    main()
