import math
import unittest

from rarebook_paste_ab.warp_srm_monitor.contracts import FolioCurlObservation
from rarebook_paste_ab.warp_srm_monitor.service import (
    WarpSrmMonitorService,
    WelfordRunningStats,
)


class TestWarpSrmMonitor(unittest.TestCase):
    def setUp(self) -> None:
        self.monitor = WarpSrmMonitorService(chi2_critical=6.6349, min_sample_size=20)

    def test_welford_avoids_catastrophic_cancellation_on_high_offset_series(self) -> None:
        welford = WelfordRunningStats()
        samples = [10000.001, 10000.002, 10000.003, 10000.004, 10000.005]
        welford.update_many(samples)
        snap = welford.snapshot()
        self.assertEqual(snap.count, 5)
        self.assertAlmostEqual(snap.mean, 10000.003, places=6)
        # Exact sample variance of {1,2,3,4,5}*1e-3 is 2.5e-6
        self.assertAlmostEqual(snap.sample_variance, 2.5e-6, places=10)
        self.assertAlmostEqual(snap.std_dev, math.sqrt(2.5e-6), places=8)

    def test_srm_detects_severe_traffic_skew(self) -> None:
        outcome = self.monitor.evaluate_srm(
            observed_counts={"control": 85, "treatment": 15},
            expected_split={"control": 0.5, "treatment": 0.5},
        )
        self.assertTrue(outcome.is_srm_breached)
        self.assertEqual(outcome.status, "SRM_BREACH")
        self.assertAlmostEqual(outcome.chi_square, 49.0, places=4)
        self.assertLess(outcome.p_value, 0.001)

    def test_srm_passes_balanced_traffic_split(self) -> None:
        outcome = self.monitor.evaluate_srm(
            observed_counts={"control": 51, "treatment": 49},
            expected_split={"control": 0.5, "treatment": 0.5},
        )
        self.assertFalse(outcome.is_srm_breached)
        self.assertEqual(outcome.status, "SRM_BALANCED")
        self.assertLess(outcome.chi_square, 1.0)

    def test_srm_handles_low_volume_and_empty_observations(self) -> None:
        empty = self.monitor.evaluate_srm({"control": 0, "treatment": 0}, {"control": 0.5, "treatment": 0.5})
        self.assertEqual(empty.status, "EMPTY_OBSERVATIONS")
        self.assertFalse(empty.is_srm_breached)

        low = self.monitor.evaluate_srm({"control": 9, "treatment": 1}, {"control": 0.5, "treatment": 0.5})
        self.assertEqual(low.status, "INSUFFICIENT_VOLUME")
        self.assertFalse(low.is_srm_breached)

    def test_summarize_telemetry_computes_per_arm_rework_rates_and_curl(self) -> None:
        obs = [FolioCurlObservation("control", "2026-11-02T00:00:00Z", 1.2, 0) for _ in range(10)]
        obs += [FolioCurlObservation("treatment", "2026-11-03T00:00:00Z", 3.0, 1) for _ in range(10)]
        report = self.monitor.summarize_telemetry("exp_1", obs, {"control": 0.5, "treatment": 0.5})
        self.assertEqual(report.arm_stats["control"].brittle_rework_rate, 0.0)
        self.assertEqual(report.arm_stats["treatment"].brittle_rework_rate, 1.0)
        self.assertAlmostEqual(report.arm_stats["treatment"].curl_stats.mean, 3.0)
        self.assertAlmostEqual(report.overall_rework_rate, 0.5)

    def test_welford_rejects_non_finite_observation(self) -> None:
        welford = WelfordRunningStats()
        with self.assertRaises(ValueError):
            welford.update(float("nan"))
        with self.assertRaises(ValueError):
            welford.update(float("inf"))
