#!/usr/bin/env python3
"""Verify that unsupported explicit-PP configurations fail before training."""

import argparse
import json
import os
import resource
import subprocess
from pathlib import Path

from run_ns3_ecmp_spray_256 import TOPOLOGIES

ROOT = Path(__file__).resolve().parents[1]


def no_core_dump():
    resource.setrlimit(resource.RLIMIT_CORE, (0, 0))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("base_case", type=Path, help="Completed pp_ga1 validation directory")
    parser.add_argument("output", type=Path)
    parser.add_argument("--binary", type=Path, default=ROOT / "bin/SimAI_simulator")
    args = parser.parse_args()
    source = (args.base_case / "workload.txt").read_text().splitlines()
    config = (args.base_case / "run/Zcube/spray_switch_dlb/ns3.conf").resolve()
    cases = (
        ("ep_crosses_stages", "ep:", "64", "stage-local expert mesh", {}),
        ("missing_ranges", "pp_microbatch_ranges:", None, "range count must equal GA", {}),
        ("invalid_ranges", "pp_microbatch_ranges:", "0-0,0-0", "invalid or non-contiguous", {}),
        ("unknown_schedule", "pp_schedule:", "unknown", "invalid pipeline schedule", {}),
        ("repeat_cache", None, None, "requires AS_REPEAT_LAYER_CACHE=0", {"AS_REPEAT_LAYER_CACHE": "1"}),
    )
    results = []
    for name, field, value, error, overrides in cases:
        directory = args.output.resolve() / name
        directory.mkdir(parents=True, exist_ok=False)
        tokens = source[0].split()
        if field is not None:
            index = tokens.index(field)
            if value is None:
                del tokens[index:index + 2]
            else:
                tokens[index + 1] = value
        workload = directory / "workload.txt"
        workload.write_text("\n".join([" ".join(tokens), *source[1:]]) + "\n")
        command = [str(args.binary.resolve()), "-t", "1", "-w", str(workload),
                   "-n", str(TOPOLOGIES["Zcube"]), "-c", str(config), "-o", str(directory) + "/"]
        environment = {**os.environ, "AS_PP_TRACE": "0", "AS_REPEAT_LAYER_CACHE": "0", **overrides}
        result = subprocess.run(command, cwd=directory, env=environment,
                                stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                                text=True, timeout=30, preexec_fn=no_core_dump)
        (directory / "run.log").write_text(result.stdout)
        if result.returncode == 0 or error not in result.stdout or "all passes finished" in result.stdout:
            raise AssertionError(f"{name}: expected rejection {error!r}, got {result.returncode}")
        results.append({"case": name, "verified": True, "return_code": result.returncode,
                        "expected_error": error})
    (args.output / "summary.json").write_text(json.dumps(results, indent=2) + "\n")
    print(json.dumps(results, indent=2))


if __name__ == "__main__":
    main()
