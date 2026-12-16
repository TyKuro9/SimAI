#!/usr/bin/env python3
"""Annotate an AICB expanded-microbatch profile for explicit PP simulation.

All computation, collective sizes, and per-iteration rows are retained. This
models identical per-stage profiles, not an inferred layer-to-stage partition.
"""

import argparse
import hashlib
import json
from pathlib import Path


def annotate(text, schedule="1f1b", start_name="embedding_layer", end_name="final_column"):
    lines = text.splitlines()
    if len(lines) < 3 or not lines[0].startswith("HYBRID_TRANSFORMER_FWD_IN_BCKWD "):
        raise ValueError("expected an expanded TransformerFwdInBckwd workload")
    tokens = lines[0].split()
    fields = {token.rstrip(":"): tokens[i + 1] for i, token in enumerate(tokens[:-1])
              if token.endswith(":")}
    if "pp_schedule" in fields:
        raise ValueError("workload is already annotated for PP")
    if schedule not in ("1f1b", "gpipe"):
        raise ValueError("schedule must be 1f1b or gpipe")
    world, tp, pp, ga, ep = (int(fields[key]) for key in
                             ("all_gpus", "model_parallel_NPU_group", "pp", "ga", "ep"))
    if min(world, tp, pp, ga, ep) <= 0 or world % (tp * pp):
        raise ValueError("invalid TP/PP/DP mesh")
    dp = world // (tp * pp)
    expert_mesh = world // pp if ep > dp else dp
    if expert_mesh % ep:
        raise ValueError("EP must divide its stage-local expert mesh; EP cannot cross PP stages")
    if any(int(fields.get(key, "0")) for key in ("checkpoints", "checkpoint_initiates")):
        raise ValueError("explicit checkpoint schedules are not supported")
    pp_bytes = float(fields["pp_comm"])
    if (not pp_bytes.is_integer() or pp_bytes < 0 or
            (pp > 1 and pp_bytes == 0) or (pp == 1 and pp_bytes != 0)):
        raise ValueError("pp_comm must be an integer payload size, positive for PP > 1 and zero for PP=1")
    rows = [line.split() for line in lines[2:]]
    if len(rows) != int(lines[1]) or any(len(row) != 12 for row in rows):
        raise ValueError("row count or 12-column workload schema mismatch")
    if any(int(row[column]) < 0 for row in rows for column in (2, 4, 5, 7, 8, 10)):
        raise ValueError("compute times and communication sizes must be nonnegative")
    ranges = []
    begin = None
    for i, row in enumerate(rows):
        if row[0] == start_name:
            if begin is not None:
                raise ValueError("nested microbatch start markers")
            begin = i
        if row[0] == end_name:
            if begin is None:
                raise ValueError("microbatch end without start")
            ranges.append((begin, i))
            begin = None
    if begin is not None or len(ranges) != ga:
        raise ValueError(f"expected {ga} complete microbatches, found {len(ranges)}")
    if any(b[0] != a[1] + 1 for a, b in zip(ranges, ranges[1:])):
        raise ValueError("microbatch bodies must be contiguous")
    sizes = {last - first + 1 for first, last in ranges}
    if len(sizes) != 1:
        raise ValueError("microbatch profiles have different row counts")
    encoded = ",".join(f"{first}-{last}" for first, last in ranges)
    lines[0] += f" pp_schedule: {schedule} pp_microbatch_ranges: {encoded}"
    messages = 2 * (world // pp) * (pp - 1) * ga
    manifest = {
        "model": "homogeneous-stage-expanded-profile-v1", "schedule": schedule,
        "world": world, "tp": tp, "pp": pp, "dp": dp, "ga": ga, "ep": ep,
        "pp_groups": world // pp, "pp_bytes_per_message": int(pp_bytes),
        "expected_pp_messages_per_iteration": messages,
        "expected_pp_payload_bytes_per_iteration": messages * int(pp_bytes),
        "microbatch_ranges_inclusive_zero_based": ranges,
        "legacy_prefix_rows": ranges[0][0],
        "legacy_postamble_rows": len(rows) - ranges[-1][1] - 1,
        "source_sha256": hashlib.sha256(text.encode()).hexdigest(),
        "row_payloads_unchanged": True,
        "legacy_vpp_is_not_used_as_virtual_pipeline_chunks": True,
    }
    return "\n".join(lines) + "\n", manifest


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("source", type=Path)
    parser.add_argument("output", type=Path)
    parser.add_argument("--schedule", choices=("1f1b", "gpipe"), default="1f1b")
    parser.add_argument("--microbatch-start", default="embedding_layer")
    parser.add_argument("--microbatch-end", default="final_column")
    args = parser.parse_args()
    if args.source.resolve() == args.output.resolve():
        parser.error("output must not overwrite the source workload")
    converted, manifest = annotate(args.source.read_text(), args.schedule,
                                   args.microbatch_start, args.microbatch_end)
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(converted)
    args.output.with_suffix(".json").write_text(json.dumps(manifest, indent=2) + "\n")
    print(json.dumps(manifest, indent=2))


if __name__ == "__main__":
    main()
