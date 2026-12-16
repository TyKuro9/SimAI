#!/usr/bin/env python3
"""Tests for the 256-GPU collective smoke driver."""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from scripts.run_ns3_collective_smoke_256 import (
    ROOT,
    TOPOLOGIES,
    audit_topology,
    build_case_command,
    validate_completed_run,
)


class CollectiveSmokeDriverTest(unittest.TestCase):
    def test_known_topologies_pass_hardware_audit(self) -> None:
        for topology in ("P2R", "Zcube", "HPN", "DeepSeek", "Meta", "ROFT"):
            audit = audit_topology(topology, TOPOLOGIES[topology], 12800.0)
            self.assertEqual(audit["gpu_count"], 256)
            self.assertEqual(audit["gpu_scaleout_gbps"], 400.0)

    def test_case_command_enables_fixed_smoke_policy(self) -> None:
        command = build_case_command(
            binary=ROOT / "bin" / "SimAI_simulator",
            workload=ROOT / "workload.txt",
            output_dir=ROOT / "output",
            topology="P2R",
            collective="AG",
            threads=8,
            timeout=7200,
            buffer_size_mib=128,
        )
        self.assertIn("--switch-dlb-global-makespan", command)
        self.assertIn("--switch-dlb-shared-source-ledger", command)
        self.assertIn("--packet-dlb-out-of-order-completion", command)
        self.assertIn("--switch-dlb-lane-workers", command)
        lane_worker_index = command.index("--switch-dlb-lane-workers")
        lane_chunk_index = command.index("--switch-dlb-lane-chunks")
        self.assertEqual(command[lane_worker_index + 1], "4")
        self.assertEqual(command[lane_chunk_index + 1], "4")
        self.assertIn("--jct-only", command)

        chunk16_command = build_case_command(
            binary=ROOT / "bin" / "SimAI_simulator",
            workload=ROOT / "workload.txt",
            output_dir=ROOT / "output",
            topology="P2R",
            collective="AG",
            threads=8,
            timeout=7200,
            buffer_size_mib=128,
            p2r_lane_chunks=16,
        )
        lane_chunk_index = chunk16_command.index("--switch-dlb-lane-chunks")
        self.assertEqual(chunk16_command[lane_chunk_index + 1], "16")

        reserve_command = build_case_command(
            binary=ROOT / "bin" / "SimAI_simulator",
            workload=ROOT / "workload.txt",
            output_dir=ROOT / "output",
            topology="P2R",
            collective="AG",
            threads=8,
            timeout=7200,
            buffer_size_mib=128,
            p2r_lane_workers=1,
            p2r_lane_chunks=1,
            switch_dlb_reserve_all_path_edges=True,
        )
        self.assertIn("--switch-dlb-reserve-all-path-edges", reserve_command)
        lane_worker_index = reserve_command.index("--switch-dlb-lane-workers")
        self.assertEqual(reserve_command[lane_worker_index + 1], "1")

        zcube_command = build_case_command(
            binary=ROOT / "bin" / "SimAI_simulator",
            workload=ROOT / "workload.txt",
            output_dir=ROOT / "output",
            topology="Zcube",
            collective="AG",
            threads=8,
            timeout=7200,
            buffer_size_mib=128,
        )
        self.assertNotIn("--switch-dlb-lane-workers", zcube_command)
        self.assertNotIn(
            "--p2r-lane-latency-compensation-us", zcube_command
        )

        p2r_a2a_command = build_case_command(
            binary=ROOT / "bin" / "SimAI_simulator",
            workload=ROOT / "workload.txt",
            output_dir=ROOT / "output",
            topology="P2R",
            collective="A2A",
            threads=8,
            timeout=7200,
            buffer_size_mib=128,
        )
        self.assertNotIn("--switch-dlb-lane-workers", p2r_a2a_command)

    def test_completed_run_requires_balanced_empty_accounting(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            run_dir = Path(temp_dir)
            (run_dir / "run.log").write_text(
                "[NS3 flow accounting] receiver_notifications=12 "
                "receiver_callbacks=12 sender_callbacks=12 sender_active=0 "
                "receiver_active=0 receiver_waiting=0 recv_pending=0 "
                "expected_pending=0\n"
                "[NS3 ROUTING SUMMARY] policy=spray_switch_dlb width=4 "
                "pending_contexts=0 pending_dynamic_plans=0 "
                "pending_send_callbacks=0 pending_recv_callbacks=0\n"
            )
            result = validate_completed_run(
                {"jct": "123.5", "run_dir": str(run_dir)}
            )
            self.assertTrue(result["verified"])
            self.assertEqual(result["receiver_callbacks"], 12)

            (run_dir / "run.log").write_text(
                "[NS3 flow accounting] receiver_notifications=12 "
                "receiver_callbacks=12 sender_callbacks=12 sender_active=0 "
                "receiver_active=0 receiver_waiting=0 recv_pending=1 "
                "expected_pending=0\n"
                "[NS3 ROUTING SUMMARY] policy=spray_switch_dlb width=4 "
                "pending_contexts=0 pending_dynamic_plans=0 "
                "pending_send_callbacks=0 pending_recv_callbacks=0\n"
            )
            result = validate_completed_run(
                {"jct": "123.5", "run_dir": str(run_dir)}
            )
            self.assertFalse(result["verified"])
            self.assertIn("recv_pending=1", result["verification_error"])


if __name__ == "__main__":
    unittest.main()
