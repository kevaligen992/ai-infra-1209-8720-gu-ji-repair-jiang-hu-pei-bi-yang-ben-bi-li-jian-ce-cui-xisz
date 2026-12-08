import unittest

from rarebook_paste_ab.archival_oos_probe.contracts import (
    ALL_NEGATIVE_BUCKET,
    EMPTY_PREDICTIONS,
    EMPTY_RELEVANT_SET,
    OosBucketSample,
)
from rarebook_paste_ab.archival_oos_probe.service import ArchivalOosProbeService


class TestArchivalOosProbe(unittest.TestCase):
    def setUp(self) -> None:
        self.probe = ArchivalOosProbeService()

    def test_surfaces_empty_relevant_set_without_zero_division(self) -> None:
        sample = OosBucketSample(
            bucket_id="B-EMPTY-REL",
            relevant_ids=(),
            predicted_ids=("WHEAT_BASELINE_12PCT", "RICE_SOFT_08PCT"),
        )
        verdict = self.probe.evaluate_bucket(sample, top_k=3)
        self.assertFalse(verdict.valid)
        self.assertEqual(verdict.status, "DEGRADED")
        self.assertEqual(verdict.diagnostic_code, EMPTY_RELEVANT_SET)
        self.assertIsNone(verdict.precision_at_k)
        self.assertIsNone(verdict.recall_at_k)

    def test_surfaces_empty_predictions_without_zero_division(self) -> None:
        sample = OosBucketSample(
            bucket_id="B-EMPTY-PRED",
            relevant_ids=("WHEAT_BASELINE_12PCT",),
            predicted_ids=(),
        )
        verdict = self.probe.evaluate_bucket(sample, top_k=3)
        self.assertFalse(verdict.valid)
        self.assertEqual(verdict.status, "DEGRADED")
        self.assertEqual(verdict.diagnostic_code, EMPTY_PREDICTIONS)
        self.assertIsNone(verdict.ndcg_at_k)

    def test_surfaces_all_negative_bucket_when_zero_hits(self) -> None:
        sample = OosBucketSample(
            bucket_id="B-ALL-NEG",
            relevant_ids=("LOTUS_BLEND_09PCT",),
            predicted_ids=("WHEAT_BASELINE_12PCT", "RICE_SOFT_08PCT"),
            scores=(0.5, 0.4),
        )
        verdict = self.probe.evaluate_bucket(sample, top_k=3)
        self.assertTrue(verdict.valid)
        self.assertEqual(verdict.status, "DEGRADED")
        self.assertEqual(verdict.diagnostic_code, ALL_NEGATIVE_BUCKET)
        self.assertEqual(verdict.precision_at_k, 0.0)
        self.assertEqual(verdict.mrr, 0.0)

    def test_computes_exact_precision_recall_ndcg_and_mrr_on_hits(self) -> None:
        sample = OosBucketSample(
            bucket_id="B-HIT",
            relevant_ids=("WHEAT_LOW_ALUM_10PCT", "LOTUS_BLEND_09PCT"),
            predicted_ids=("RICE_SOFT_08PCT", "WHEAT_LOW_ALUM_10PCT", "LOTUS_BLEND_09PCT"),
            scores=(0.2, 4.1, 3.8),
        )
        verdict = self.probe.evaluate_bucket(sample, top_k=3)
        self.assertTrue(verdict.valid)
        self.assertEqual(verdict.status, "OK")
        self.assertEqual(verdict.diagnostic_code, "HIT_POSITIVE")
        self.assertAlmostEqual(verdict.precision_at_k or 0.0, 2.0 / 3.0, places=5)
        self.assertAlmostEqual(verdict.recall_at_k or 0.0, 1.0, places=5)
        self.assertAlmostEqual(verdict.mrr or 0.0, 0.5, places=5)
        self.assertFalse(verdict.is_ood_logits)

    def test_batch_report_aggregates_diagnostic_counts_and_skips_invalid_buckets(self) -> None:
        samples = [
            OosBucketSample("B1", (), ("A",)),
            OosBucketSample("B2", ("A",), ()),
            OosBucketSample("B3", ("A",), ("B",)),
            OosBucketSample("B4", ("A",), ("A", "B")),
        ]
        report = self.probe.evaluate_batch(samples, top_k=2)
        self.assertEqual(report.total_buckets, 4)
        self.assertEqual(report.valid_buckets, 2)
        self.assertEqual(report.degraded_buckets, 3)
        self.assertEqual(report.diagnostic_counts[EMPTY_RELEVANT_SET], 1)
        self.assertEqual(report.diagnostic_counts[EMPTY_PREDICTIONS], 1)
        self.assertEqual(report.diagnostic_counts[ALL_NEGATIVE_BUCKET], 1)
        self.assertAlmostEqual(report.mean_recall_at_k or 0.0, 0.5, places=5)

    def test_rejects_non_positive_top_k(self) -> None:
        with self.assertRaises(ValueError):
            self.probe.evaluate_bucket(OosBucketSample("B", ("A",), ("A",)), top_k=0)
