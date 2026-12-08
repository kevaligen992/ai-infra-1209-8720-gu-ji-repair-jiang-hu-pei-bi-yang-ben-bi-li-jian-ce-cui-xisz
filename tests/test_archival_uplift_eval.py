import math
import unittest

from rarebook_paste_ab.archival_uplift_eval.contracts import (
    ArchivalLogitProfile,
    HelmholtzOodConfig,
)
from rarebook_paste_ab.archival_uplift_eval.service import (
    ArchivalUpliftEvalService,
    helmholtz_free_energy,
    shifted_logsumexp,
    shifted_softmax,
)


class TestArchivalUpliftEval(unittest.TestCase):
    def setUp(self) -> None:
        self.svc = ArchivalUpliftEvalService(
            HelmholtzOodConfig(temperature=1.0, energy_threshold=-1.5, min_confidence_margin=0.05)
        )

    def test_shifted_logsumexp_and_softmax_handle_extreme_plus_minus_500_logits(self) -> None:
        logits = [500.0, 498.5, -500.0]
        lse = shifted_logsumexp(logits)
        probs = shifted_softmax(logits)
        self.assertTrue(math.isfinite(lse))
        self.assertAlmostEqual(lse, 500.0 + math.log(1.0 + math.exp(-1.5) + math.exp(-1000.0)), places=6)
        self.assertAlmostEqual(sum(probs), 1.0, places=8)
        self.assertTrue(all(math.isfinite(p) and 0.0 <= p <= 1.0 for p in probs))

    def test_shifted_softmax_handles_all_large_negative_logits(self) -> None:
        logits = [-800.0, -801.0, -805.0]
        probs = shifted_softmax(logits)
        self.assertAlmostEqual(sum(probs), 1.0, places=8)
        self.assertGreater(probs[0], probs[1])
        self.assertGreater(probs[1], probs[2])

    def test_helmholtz_free_energy_rejects_flat_ood_profile(self) -> None:
        ood_profile = ArchivalLogitProfile(
            profile_id="OOD-FLAT",
            logits=(0.2, 0.15, 0.1),
            recipe_labels=("LOTUS_BLEND_09PCT", "WHEAT_LOW_ALUM_10PCT", "WHEAT_BASELINE_12PCT"),
            baseline_recipe_id="WHEAT_BASELINE_12PCT",
        )
        verdict = self.svc.evaluate_profile(ood_profile)
        self.assertTrue(verdict.valid)
        self.assertTrue(verdict.is_ood)
        self.assertEqual(verdict.reason_code, "HELMHOLTZ_OOD_REJECTED")
        self.assertEqual(verdict.recommended_recipe_id, "WHEAT_BASELINE_12PCT")
        self.assertGreater(verdict.helmholtz_energy, -1.5)

    def test_accepts_strong_in_distribution_profile(self) -> None:
        in_dist = ArchivalLogitProfile(
            profile_id="IN-DIST-01",
            logits=(4.2, 0.5, -1.0),
            recipe_labels=("WHEAT_LOW_ALUM_10PCT", "LOTUS_BLEND_09PCT", "WHEAT_BASELINE_12PCT"),
            baseline_recipe_id="WHEAT_BASELINE_12PCT",
        )
        verdict = self.svc.evaluate_profile(in_dist)
        self.assertTrue(verdict.valid)
        self.assertFalse(verdict.is_ood)
        self.assertEqual(verdict.reason_code, "IN_DISTRIBUTION_ACCEPTED")
        self.assertEqual(verdict.recommended_recipe_id, "WHEAT_LOW_ALUM_10PCT")
        self.assertLess(verdict.helmholtz_energy, -1.5)

    def test_low_margin_falls_back_to_baseline_recipe(self) -> None:
        tied = ArchivalLogitProfile(
            profile_id="LOW-MARGIN",
            logits=(3.0, 2.99, -2.0),
            recipe_labels=("LOTUS_BLEND_09PCT", "RICE_SOFT_08PCT", "WHEAT_BASELINE_12PCT"),
            baseline_recipe_id="WHEAT_BASELINE_12PCT",
        )
        verdict = self.svc.evaluate_profile(tied)
        self.assertTrue(verdict.valid)
        self.assertFalse(verdict.is_ood)
        self.assertEqual(verdict.reason_code, "LOW_MARGIN_BASELINE_FALLBACK")
        self.assertEqual(verdict.recommended_recipe_id, "WHEAT_BASELINE_12PCT")

    def test_non_finite_and_mismatched_logits_return_safe_invalid_verdict(self) -> None:
        bad_shape = ArchivalLogitProfile("BAD-SHAPE", (1.0, 2.0), ("A",))
        v1 = self.svc.evaluate_profile(bad_shape)
        self.assertFalse(v1.valid)
        self.assertEqual(v1.reason_code, "INVALID_LOGIT_SHAPE")

        nan_logits = ArchivalLogitProfile("BAD-NAN", (1.0, float("nan")), ("A", "B"))
        v2 = self.svc.evaluate_profile(nan_logits)
        self.assertFalse(v2.valid)
        self.assertEqual(v2.reason_code, "NON_FINITE_LOGITS")
        self.assertLess(helmholtz_free_energy([500.0, 0.0]), 0.0)
