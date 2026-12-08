import unittest

from rarebook_paste_ab.folio_req_router.contracts import (
    LayerHashToken,
    NormalizedConserveProfile,
)
from rarebook_paste_ab.starch_ortho_matrix.contracts import OrthoExperimentSpec
from rarebook_paste_ab.starch_ortho_matrix.service import StarchOrthoMatrixService


def _sample_profile(req_id: str = "REQ-1", subj: str = "R1:B1:bamboo") -> NormalizedConserveProfile:
    return NormalizedConserveProfile(
        request_id=req_id,
        restorer_id="R1",
        folio_batch="B1",
        subject_key=subj,
        paper_fiber="bamboo",
        leaf_gsm=28.0,
        starch_pct=10.5,
        alum_ratio=0.01,
        ambient_rh_pct=55.0,
        sanitized_note="",
    )


def _token(layer_id: str, slot_index: int, arm_fraction: float = 0.75) -> LayerHashToken:
    return LayerHashToken(
        layer_id=layer_id,
        subject_key="R1:B1:bamboo",
        slot_index=slot_index,
        total_slots=1000,
        arm_fraction=arm_fraction,
        digest_hex="ab" * 32,
    )


class TestStarchOrthoMatrix(unittest.TestCase):
    def setUp(self) -> None:
        self.matrix = StarchOrthoMatrixService(baseline_recipe_id="WHEAT_BASELINE_12PCT")

    def test_mutex_priority_arbitration_preempts_lower_priority_experiment(self) -> None:
        profile = _sample_profile()
        tokens = {
            "paste_viscosity_layer": _token("paste_viscosity_layer", 120, arm_fraction=0.72),
            "drying_press_layer": _token("drying_press_layer", 150, arm_fraction=0.81),
        }
        exps = [
            OrthoExperimentSpec(
                exp_id="exp_low_press",
                layer_id="drying_press_layer",
                mutex_group="folio_adhesion_press",
                priority=40,
                slot_start=0,
                slot_end=500,
                status="ACTIVE",
                control_recipe="WHEAT_BASELINE_12PCT",
                treatment_recipe="LOTUS_BLEND_09PCT",
                traffic_split={"control": 0.5, "treatment": 0.5},
            ),
            OrthoExperimentSpec(
                exp_id="exp_high_viscosity",
                layer_id="paste_viscosity_layer",
                mutex_group="folio_adhesion_press",
                priority=95,
                slot_start=0,
                slot_end=500,
                status="ACTIVE",
                control_recipe="WHEAT_BASELINE_12PCT",
                treatment_recipe="WHEAT_LOW_ALUM_10PCT",
                traffic_split={"control": 0.5, "treatment": 0.5},
            ),
        ]
        verdict = self.matrix.allocate_slots(profile, tokens, exps, config_hash="hash-v1", version=1)
        self.assertEqual(verdict.primary_recipe_id, "WHEAT_LOW_ALUM_10PCT")
        self.assertEqual(len(verdict.arbitration_records), 1)
        self.assertEqual(verdict.arbitration_records[0].winner_exp_id, "exp_high_viscosity")
        self.assertEqual(verdict.arbitration_records[0].preempted_exp_ids, ("exp_low_press",))
        by_exp = {d.exp_id: d for d in verdict.assigned_decisions}
        self.assertEqual(by_exp["exp_high_viscosity"].outcome, "ASSIGNED")
        self.assertEqual(by_exp["exp_low_press"].outcome, "MUTEX_PREEMPTED")

    def test_orthogonal_independent_mutex_groups_coexist(self) -> None:
        profile = _sample_profile()
        tokens = {
            "paste_viscosity_layer": _token("paste_viscosity_layer", 100, arm_fraction=0.65),
            "alum_buffering_layer": _token("alum_buffering_layer", 300, arm_fraction=0.20),
        }
        exps = [
            OrthoExperimentSpec(
                exp_id="exp_visc",
                layer_id="paste_viscosity_layer",
                mutex_group="folio_adhesion_press",
                priority=90,
                slot_start=0,
                slot_end=500,
                status="ACTIVE",
                control_recipe="WHEAT_BASELINE_12PCT",
                treatment_recipe="WHEAT_LOW_ALUM_10PCT",
                traffic_split={"control": 0.5, "treatment": 0.5},
            ),
            OrthoExperimentSpec(
                exp_id="exp_alum",
                layer_id="alum_buffering_layer",
                mutex_group="alum_ph_stability",
                priority=70,
                slot_start=200,
                slot_end=600,
                status="ACTIVE",
                control_recipe="WHEAT_BASELINE_12PCT",
                treatment_recipe="RICE_SOFT_08PCT",
                traffic_split={"control": 0.5, "treatment": 0.5},
            ),
        ]
        verdict = self.matrix.allocate_slots(profile, tokens, exps, config_hash="hash-ortho", version=1)
        assigned = [d for d in verdict.assigned_decisions if d.outcome == "ASSIGNED"]
        self.assertEqual(len(assigned), 2)
        self.assertEqual(verdict.arbitration_records, [])

    def test_tripped_experiment_falls_back_to_baseline_recipe(self) -> None:
        profile = _sample_profile()
        tokens = {"paste_viscosity_layer": _token("paste_viscosity_layer", 100, arm_fraction=0.90)}
        exps = [
            OrthoExperimentSpec(
                exp_id="exp_tripped",
                layer_id="paste_viscosity_layer",
                mutex_group="folio_adhesion_press",
                priority=90,
                slot_start=0,
                slot_end=500,
                status="TRIPPED",
                control_recipe="WHEAT_BASELINE_12PCT",
                treatment_recipe="WHEAT_LOW_ALUM_10PCT",
                traffic_split={"control": 0.5, "treatment": 0.5},
            )
        ]
        verdict = self.matrix.allocate_slots(profile, tokens, exps, config_hash="hash-trip", version=2)
        self.assertEqual(verdict.primary_recipe_id, "WHEAT_BASELINE_12PCT")
        self.assertEqual(verdict.assigned_decisions[0].outcome, "CIRCUIT_TRIPPED_BASELINE")

    def test_config_hash_invalidation_clears_cached_verdicts(self) -> None:
        profile = _sample_profile()
        tokens = {"paste_viscosity_layer": _token("paste_viscosity_layer", 100, arm_fraction=0.80)}
        exp_active = [
            OrthoExperimentSpec(
                exp_id="exp_v1",
                layer_id="paste_viscosity_layer",
                mutex_group="folio_adhesion_press",
                priority=90,
                slot_start=0,
                slot_end=500,
                status="ACTIVE",
                control_recipe="WHEAT_BASELINE_12PCT",
                treatment_recipe="WHEAT_LOW_ALUM_10PCT",
                traffic_split={"control": 0.5, "treatment": 0.5},
            )
        ]
        v1 = self.matrix.allocate_slots(profile, tokens, exp_active, config_hash="cfg-1", version=1)
        self.assertFalse(v1.cache_hit)
        v1_cached = self.matrix.allocate_slots(profile, tokens, exp_active, config_hash="cfg-1", version=1)
        self.assertTrue(v1_cached.cache_hit)

        self.matrix.invalidate_cache("cfg-2", version=2)
        exp_tripped = [
            OrthoExperimentSpec(
                exp_id="exp_v1",
                layer_id="paste_viscosity_layer",
                mutex_group="folio_adhesion_press",
                priority=90,
                slot_start=0,
                slot_end=500,
                status="TRIPPED",
                control_recipe="WHEAT_BASELINE_12PCT",
                treatment_recipe="WHEAT_LOW_ALUM_10PCT",
                traffic_split={"control": 0.5, "treatment": 0.5},
            )
        ]
        v2 = self.matrix.allocate_slots(profile, tokens, exp_tripped, config_hash="cfg-2", version=2)
        self.assertFalse(v2.cache_hit)
        self.assertEqual(v2.primary_recipe_id, "WHEAT_BASELINE_12PCT")
        self.assertGreaterEqual(self.matrix.cache_state.invalidations, 2)

    def test_tie_break_uses_lexicographic_exp_id_on_equal_priority(self) -> None:
        profile = _sample_profile()
        tokens = {
            "layer_a": _token("layer_a", 50, arm_fraction=0.8),
            "layer_b": _token("layer_b", 50, arm_fraction=0.8),
        }
        exps = [
            OrthoExperimentSpec("exp_beta", "layer_b", "same_group", 80, 0, 500, "ACTIVE", "C", "T_BETA", {"control": 0.5, "treatment": 0.5}),
            OrthoExperimentSpec("exp_alpha", "layer_a", "same_group", 80, 0, 500, "ACTIVE", "C", "T_ALPHA", {"control": 0.5, "treatment": 0.5}),
        ]
        verdict = self.matrix.allocate_slots(profile, tokens, exps, config_hash="tie-1", version=1)
        self.assertEqual(verdict.primary_recipe_id, "T_ALPHA")
        self.assertEqual(verdict.arbitration_records[0].winner_exp_id, "exp_alpha")

    def test_summarize_layer_coverage_counts_active_and_tripped_slots(self) -> None:
        exps = [
            OrthoExperimentSpec("e1", "l1", "g1", 90, 0, 300, "ACTIVE", "C", "T", {"control": 0.5, "treatment": 0.5}),
            OrthoExperimentSpec("e2", "l1", "g2", 60, 300, 700, "TRIPPED", "C", "T", {"control": 0.5, "treatment": 0.5}),
        ]
        cov = self.matrix.summarize_layer_coverage(exps)
        self.assertEqual(cov["l1"]["active_slots"], 300)
        self.assertEqual(cov["l1"]["tripped_slots"], 400)
