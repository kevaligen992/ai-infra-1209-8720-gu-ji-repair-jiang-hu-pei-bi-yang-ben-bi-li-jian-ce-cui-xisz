import unittest

from rarebook_paste_ab.brittle_cap_breaker.contracts import (
    GuardrailThresholds,
    UtcObservationWindow,
)
from rarebook_paste_ab.brittle_cap_breaker.service import (
    BrittleCapBreakerService,
    parse_utc_timestamp,
)
from rarebook_paste_ab.warp_srm_monitor.contracts import FolioCurlObservation


class TestBrittleCapBreaker(unittest.TestCase):
    def setUp(self) -> None:
        self.breaker = BrittleCapBreakerService(
            GuardrailThresholds(
                max_curl_mm=2.4,
                max_brittleness_rework_rate=0.045,
                srm_chi2_critical=6.6349,
                min_sample_size=6,
                baseline_recipe_id="WHEAT_BASELINE_12PCT",
            )
        )
        self.window = UtcObservationWindow("2026-11-01T00:00:00Z", "2026-12-01T00:00:00Z")

    def test_half_open_utc_window_includes_start_and_excludes_end(self) -> None:
        obs = [
            FolioCurlObservation("treatment", "2026-10-31T23:59:59Z", 9.9, 1),
            FolioCurlObservation("treatment", "2026-11-01T00:00:00Z", 1.5, 0),
            FolioCurlObservation("treatment", "2026-11-15T12:00:00+00:00", 1.7, 0),
            FolioCurlObservation("treatment", "2026-12-01T00:00:00Z", 9.9, 1),
            FolioCurlObservation("treatment", "naive-2026-11-10", 9.9, 1),
        ]
        kept, summary = self.breaker.filter_half_open_window(obs, self.window)
        self.assertEqual(len(kept), 2)
        self.assertEqual(summary.before_start_count, 1)
        self.assertEqual(summary.at_or_after_end_count, 1)
        self.assertEqual(summary.invalid_timestamp_count, 1)

    def test_auto_trips_on_curl_and_rework_breach(self) -> None:
        obs = [
            FolioCurlObservation("control", "2026-11-02T00:00:00Z", 1.1, 0),
            FolioCurlObservation("control", "2026-11-03T00:00:00Z", 1.2, 0),
            FolioCurlObservation("control", "2026-11-04T00:00:00Z", 1.0, 0),
            FolioCurlObservation("treatment", "2026-11-05T00:00:00Z", 3.5, 1),
            FolioCurlObservation("treatment", "2026-11-06T00:00:00Z", 3.8, 1),
            FolioCurlObservation("treatment", "2026-11-07T00:00:00Z", 3.2, 1),
        ]
        verdict = self.breaker.evaluate_guardrail(
            exp_id="exp_visc",
            observations=obs,
            expected_split={"control": 0.5, "treatment": 0.5},
            window=self.window,
            config_hash="cfg-1",
            version=1,
        )
        self.assertTrue(verdict.should_trip)
        self.assertEqual(verdict.recommended_status, "TRIPPED")
        self.assertEqual(verdict.fallback_recipe_id, "WHEAT_BASELINE_12PCT")
        self.assertTrue(any("CURL_MM_BREACH" in r for r in verdict.breach_reasons))
        self.assertTrue(any("BRITTLENESS_REWORK_BREACH" in r for r in verdict.breach_reasons))

    def test_passes_when_boundary_breach_is_outside_half_open_window(self) -> None:
        obs = [
            FolioCurlObservation("control", "2026-11-02T00:00:00Z", 1.1, 0),
            FolioCurlObservation("control", "2026-11-03T00:00:00Z", 1.2, 0),
            FolioCurlObservation("control", "2026-11-04T00:00:00Z", 1.3, 0),
            FolioCurlObservation("treatment", "2026-11-05T00:00:00Z", 1.4, 0),
            FolioCurlObservation("treatment", "2026-11-06T00:00:00Z", 1.5, 0),
            FolioCurlObservation("treatment", "2026-11-07T00:00:00Z", 1.6, 0),
            FolioCurlObservation("treatment", "2026-12-01T00:00:00Z", 8.0, 1),
        ]
        verdict = self.breaker.evaluate_guardrail(
            exp_id="exp_clean",
            observations=obs,
            expected_split={"control": 0.5, "treatment": 0.5},
            window=self.window,
            config_hash="cfg-1",
            version=1,
        )
        self.assertFalse(verdict.should_trip)
        self.assertEqual(verdict.recommended_status, "ACTIVE")
        self.assertEqual(verdict.window_summary.at_or_after_end_count, 1)

    def test_rejects_naive_timestamps_and_inverted_windows(self) -> None:
        with self.assertRaises(ValueError):
            parse_utc_timestamp("2026-11-10T12:00:00")
        inverted = UtcObservationWindow("2026-12-01T00:00:00Z", "2026-11-01T00:00:00Z")
        with self.assertRaises(ValueError):
            self.breaker.filter_half_open_window([], inverted)

    def test_invalidate_cache_updates_thresholds_and_clears_verdict_cache(self) -> None:
        obs = [FolioCurlObservation("treatment", "2026-11-05T00:00:00Z", 2.0, 0)]
        self.breaker.evaluate_guardrail("e1", obs, {"control": 0.5, "treatment": 0.5}, self.window, "cfg-a", 1)
        self.assertEqual(len(self.breaker.cache_state.verdict_cache), 1)
        strict_thresholds = GuardrailThresholds(max_curl_mm=1.5, min_sample_size=1)
        self.breaker.invalidate_cache("cfg-b", 2, thresholds=strict_thresholds)
        self.assertEqual(len(self.breaker.cache_state.verdict_cache), 0)
        verdict2 = self.breaker.evaluate_guardrail("e1", obs, {"control": 0.5, "treatment": 0.5}, self.window, "cfg-b", 2)
        self.assertTrue(verdict2.should_trip)

    def test_auto_trips_on_srm_breach_even_with_low_curl(self) -> None:
        obs = [FolioCurlObservation("control", "2026-11-02T00:00:00Z", 1.0, 0) for _ in range(18)]
        obs += [FolioCurlObservation("treatment", "2026-11-03T00:00:00Z", 1.1, 0) for _ in range(2)]
        verdict = self.breaker.evaluate_guardrail(
            exp_id="exp_srm",
            observations=obs,
            expected_split={"control": 0.5, "treatment": 0.5},
            window=self.window,
            config_hash="cfg-srm",
            version=1,
        )
        self.assertTrue(verdict.srm_breached)
        self.assertTrue(verdict.should_trip)
