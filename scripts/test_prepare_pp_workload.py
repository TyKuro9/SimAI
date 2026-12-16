import unittest
from pathlib import Path

from prepare_pp_workload import annotate

ROOT = Path(__file__).resolve().parents[1]
DENSE = ROOT / "my_workloads/H100-gpt_22B-world_size256-tp8-pp8-ep1-gbs24-mbs1-seq2048-MOE-False-GEMM-False-flash_attn-True-GA6.txt"


class PreparePipelineTests(unittest.TestCase):
    def setUp(self):
        self.text = DENSE.read_text()

    def test_retains_all_computation_collectives_and_rows(self):
        result, metadata = annotate(self.text)
        self.assertEqual(self.text.splitlines()[1:], result.splitlines()[1:])
        self.assertEqual(metadata["pp_groups"], 32)
        self.assertEqual(metadata["expected_pp_messages_per_iteration"], 2688)
        self.assertEqual(metadata["expected_pp_payload_bytes_per_iteration"], 8455716864)
        self.assertEqual(len(metadata["microbatch_ranges_inclusive_zero_based"]), 6)

    def test_rejects_cross_stage_experts(self):
        with self.assertRaisesRegex(ValueError, "stage-local"):
            annotate(self.text.replace("ep: 1", "ep: 64"))

    def test_rejects_missing_microbatch(self):
        with self.assertRaisesRegex(ValueError, "complete microbatches"):
            annotate(self.text.replace("ga: 6", "ga: 7"))

    def test_rejects_nested_markers(self):
        with self.assertRaisesRegex(ValueError, "nested"):
            annotate(self.text.replace("final_column", "embedding_layer", 1))

    def test_rejects_bad_rows(self):
        with self.assertRaisesRegex(ValueError, "schema mismatch"):
            annotate(self.text + "extra\n")

    def test_does_not_reinterpret_vpp(self):
        _, original = annotate(self.text)
        _, modified = annotate(self.text.replace("vpp: 6", "vpp: 123"))
        self.assertEqual(original["expected_pp_messages_per_iteration"],
                         modified["expected_pp_messages_per_iteration"])

    def test_no_double_annotation(self):
        result, _ = annotate(self.text)
        with self.assertRaisesRegex(ValueError, "already annotated"):
            annotate(result)

    def test_pp1_requires_zero_payload(self):
        with self.assertRaisesRegex(ValueError, "zero for PP=1"):
            annotate(self.text.replace("pp: 8", "pp: 1"))

    def test_rejects_negative_compute(self):
        with self.assertRaisesRegex(ValueError, "nonnegative"):
            annotate(self.text.replace("799000", "-799000", 1))


if __name__ == "__main__":
    unittest.main()
