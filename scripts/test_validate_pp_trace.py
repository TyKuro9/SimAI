import csv
import tempfile
import unittest
from pathlib import Path

from validate_pp_trace import compute_profile, validate


class TraceValidationTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.root = Path(self.directory.name)
        self.rows = {0: [], 1: []}

        def event(rank, tick, name, direction, layer=-1, peer=-1):
            self.rows[rank].append([tick, rank, rank, 0, 0, 0, name, 0,
                                   direction, layer, peer, 1024 if peer >= 0 else 0])

        def action(rank, start, end, direction):
            event(rank, start, "action_start", direction)
            event(rank, start, "compute_start", direction, 0)
            event(rank, end, "compute_end", direction, 0)
            event(rank, end, "action_end", direction)

        action(0, 0, 10, "forward")
        event(0, 10, "send", "forward", peer=1)
        event(0, 11, "send_complete", "forward", peer=1)
        event(0, 50, "receive", "backward", peer=1)
        action(0, 50, 60, "backward")
        event(0, 60, "iteration_end", "tail")
        event(1, 20, "receive", "forward", peer=0)
        action(1, 20, 30, "forward")
        action(1, 30, 40, "backward")
        event(1, 40, "send", "backward", peer=0)
        event(1, 41, "send_complete", "backward", peer=0)
        event(1, 41, "iteration_end", "tail")

    def tearDown(self):
        self.directory.cleanup()

    def write(self, final=60):
        header = "tick,rank,stage,replica,tp_rank,pass,event,microbatch,direction,layer,peer,bytes".split(",")
        for rank, rows in self.rows.items():
            with (self.root / f"pp_trace_rank{rank}.csv").open("w") as stream:
                writer = csv.writer(stream)
                writer.writerow(header)
                writer.writerows(rows)
        (self.root / "run.log").write_text(
            f"all passes finished at time: {final}\n"
            "[NS3 flow accounting] receiver_notifications=2 receiver_callbacks=2 "
            "sender_callbacks=2 sender_active=0 receiver_active=0 receiver_waiting=0 "
            "recv_pending=0 expected_pending=0\n")

    def check(self):
        return validate(self.root, 2, 1, 2, 1, 1024)

    def test_valid_trace(self):
        self.write()
        self.assertEqual(self.check()["jct_ns"], 60)

    def test_rejects_early_compute_dependency(self):
        self.rows[1][1][0] = 19
        self.rows[1].sort(key=lambda row: row[0])
        self.write()
        with self.assertRaisesRegex(ValueError, "before activation"):
            self.check()

    def test_rejects_wrong_jct(self):
        self.write(final=61)
        with self.assertRaisesRegex(ValueError, "JCT differs"):
            self.check()

    def test_rejects_time_reversal(self):
        self.rows[1][0][0] = 21
        self.write()
        with self.assertRaisesRegex(ValueError, "time reversal"):
            self.check()

    def test_rejects_duplicate_send(self):
        self.rows[0].insert(5, list(self.rows[0][4]))
        self.write()
        with self.assertRaisesRegex(ValueError, "duplicate PP send"):
            self.check()

    def test_rejects_early_iteration_end(self):
        self.rows[0].insert(2, [5, 0, 0, 0, 0, 0, "iteration_end", -1, "tail", -1, -1, 0])
        self.write()
        with self.assertRaisesRegex(ValueError, "premature"):
            self.check()

    def test_rejects_wrong_iteration(self):
        self.rows[0][0][5] = 1
        self.write()
        with self.assertRaisesRegex(ValueError, "iteration outside"):
            self.check()

    def test_gpipe_validation_control(self):
        self.write()
        self.assertTrue(validate(self.root, 2, 1, 2, 1, 1024, schedule="gpipe")["verified"])

    def test_compute_profile_has_distinct_backward_phases(self):
        profile = self.root / "profile.txt"
        profile.write_text("HYBRID pp_microbatch_ranges: 0-0\n1\n"
                           "layer -1 10 NONE 0 6 NONE 0 4 NONE 0 100\n")
        self.assertEqual(compute_profile(profile, [("forward", 0), ("backward", 0)]),
                         [(0, 0, "forward", 10), (0, 0, "backward", 6), (0, 0, "backward", 4)])
        self.write()
        with self.assertRaisesRegex(ValueError, "per-row computation"):
            validate(self.root, 2, 1, 2, 1, 1024, profile=profile)

    def test_rejects_compute_before_action(self):
        self.rows[1][2][0] = 10
        self.rows[1][3][0] = 19
        self.rows[1].sort(key=lambda row: row[0])
        self.write()
        with self.assertRaisesRegex(ValueError, "outside active"):
            self.check()

    def test_rejects_action_end_during_compute(self):
        self.rows[0][3][0] = 5
        self.rows[0].sort(key=lambda row: row[0])
        self.write()
        with self.assertRaisesRegex(ValueError, "unfinished compute"):
            self.check()

    def test_rejects_work_after_iteration_end(self):
        self.rows[1].append([42, 1, 1, 0, 0, 0, "compute_start", -1, "tail", 1, -1, 0])
        self.rows[1].append([43, 1, 1, 0, 0, 0, "compute_end", -1, "tail", 1, -1, 0])
        self.write()
        with self.assertRaisesRegex(ValueError, "after iteration end"):
            self.check()


if __name__ == "__main__":
    unittest.main()
