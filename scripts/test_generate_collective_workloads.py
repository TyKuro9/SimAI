#!/usr/bin/env python3
"""Tests for synthetic collective workload generation."""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from scripts.generate_collective_workloads import (
    build_rank_groups,
    format_size_slug,
    generate_workloads,
    parse_byte_size,
    workload_parameters,
)


class CollectiveWorkloadTest(unittest.TestCase):
    def test_tensor_mode_normalizes_per_rank_volume(self) -> None:
        ag = workload_parameters("AG", "tensor", 256, 64, 64 << 20)
        ar = workload_parameters("AR", "tensor", 256, 64, 64 << 20)
        a2a = workload_parameters("A2A", "tensor", 256, 64, 64 << 20)

        self.assertEqual(ag[:3], (64 << 20, 1 << 20, 63 << 20))
        self.assertEqual(ar[:3], (64 << 20, 1 << 20, 126 << 20))
        self.assertEqual(a2a[:3], (64 << 20, 1 << 20, 63 << 20))
        self.assertEqual(ag[3:], (64, 1, 1))
        self.assertEqual(ar[3:], (64, 1, 1))
        self.assertEqual(a2a[3:], (64, 1, 1))

    def test_paper_mode_keeps_a2a_per_peer_message_size(self) -> None:
        workload_size, per_peer, wire_bytes, *_ = workload_parameters(
            "A2A", "paper", 256, 64, 1 << 20
        )
        self.assertEqual(workload_size, 64 << 20)
        self.assertEqual(per_peer, 1 << 20)
        self.assertEqual(wire_bytes, 63 << 20)

        ag_size, ag_peer, ag_wire, *_ = workload_parameters(
            "AG", "paper", 256, 64, 1 << 20
        )
        self.assertEqual(ag_size, 64 << 20)
        self.assertEqual(ag_peer, 1 << 20)
        self.assertEqual(ag_wire, 63 << 20)

    def test_generator_writes_expected_collective_fields(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            records = generate_workloads(
                Path(temp_dir),
                ("AG", "AR", "A2A"),
                (64 << 20,),
                mode="tensor",
                world_size=256,
                group_size=64,
            )
            contents = {
                record.collective: Path(record.path).read_text() for record in records
            }

            self.assertIn("ALLGATHER\t67108864", contents["AG"])
            self.assertIn("ALLREDUCE\t67108864", contents["AR"])
            self.assertIn("ALLTOALL\t67108864", contents["A2A"])
            self.assertNotIn("ALLTOALL_EP", contents["A2A"])
            for record in records:
                self.assertEqual(record.communicator, "TP")
            self.assertTrue((Path(temp_dir) / "manifest.json").exists())

    def test_rail_aligned_ag_ar_use_dp_groups(self) -> None:
        groups = build_rank_groups(256, 32, "rail-aligned")
        self.assertEqual(len(groups), 8)
        self.assertEqual(groups[0], list(range(0, 256, 8)))
        for group in groups:
            self.assertEqual(len({rank % 8 for rank in group}), 1)

        with tempfile.TemporaryDirectory() as temp_dir:
            records = generate_workloads(
                Path(temp_dir),
                ("AG", "AR"),
                (64 << 20,),
                mode="tensor",
                world_size=256,
                group_size=32,
                placement="rail-aligned",
            )
            self.assertTrue(all(record.communicator == "DP" for record in records))
            self.assertTrue(all(record.tp == 8 for record in records))
            ag_fields = Path(records[0].path).read_text().splitlines()[2].split("\t")
            self.assertEqual(ag_fields[3], "NONE")
            self.assertEqual(ag_fields[9], "ALLGATHER")
            self.assertIn("model_parallel_NPU_group: 8", Path(records[0].path).read_text())
            self.assertTrue((Path(temp_dir) / "rank_groups.json").exists())

    def test_rail_aligned_group_cannot_exceed_server_count(self) -> None:
        with self.assertRaisesRegex(ValueError, "number of servers"):
            build_rank_groups(256, 64, "rail-aligned")

    def test_size_parser(self) -> None:
        self.assertEqual(parse_byte_size("100MB"), 100_000_000)
        self.assertEqual(format_size_slug(100_000_000), "100MB")
        self.assertEqual(parse_byte_size("64KiB"), 64 << 10)
        self.assertEqual(parse_byte_size("1GiB"), 1 << 30)


if __name__ == "__main__":
    unittest.main()
