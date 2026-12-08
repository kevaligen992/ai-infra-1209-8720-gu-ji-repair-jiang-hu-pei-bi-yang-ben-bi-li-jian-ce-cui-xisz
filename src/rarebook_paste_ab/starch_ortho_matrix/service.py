from typing import Dict, Iterable, List, Optional, Tuple

from rarebook_paste_ab.folio_req_router.contracts import (
    LayerHashToken,
    NormalizedConserveProfile,
)

from .contracts import (
    MatrixCacheState,
    MutexArbitrationRecord,
    OrthoExperimentSpec,
    SlotAllocationDecision,
    SlotAllocationVerdict,
)


class StarchOrthoMatrixService:
    """Orthogonal layer slot allocator with mutex-group priority arbitration."""

    def __init__(self, baseline_recipe_id: str = "WHEAT_BASELINE_12PCT") -> None:
        self.baseline_recipe_id = baseline_recipe_id
        self._cache = MatrixCacheState()

    @property
    def cache_state(self) -> MatrixCacheState:
        return self._cache

    def invalidate_cache(self, config_hash: str, version: int) -> None:
        if config_hash != self._cache.config_hash or version != self._cache.version:
            self._cache.cached_decisions.clear()
            self._cache.config_hash = config_hash
            self._cache.version = version
            self._cache.invalidations += 1

    def _select_arm(self, arm_fraction: float, traffic_split: Dict[str, float]) -> str:
        ctrl_w = max(0.0, float(traffic_split.get("control", 0.5)))
        treat_w = max(0.0, float(traffic_split.get("treatment", 0.5)))
        total = ctrl_w + treat_w
        if total <= 0.0:
            return "control"
        threshold = ctrl_w / total
        return "control" if arm_fraction < threshold else "treatment"

    def _match_experiment_to_slot(
        self,
        exp: OrthoExperimentSpec,
        token: Optional[LayerHashToken],
    ) -> Tuple[bool, str]:
        if token is None:
            return False, "MISSING_LAYER_TOKEN"
        if exp.status == "TRIPPED":
            return False, "CIRCUIT_TRIPPED_BASELINE"
        if exp.status != "ACTIVE":
            return False, f"STATUS_{exp.status}"
        if not (exp.slot_start <= token.slot_index < exp.slot_end):
            return False, "SLOT_OUT_OF_RANGE"
        return True, "ELIGIBLE"

    def allocate_slots(
        self,
        profile: NormalizedConserveProfile,
        layer_tokens: Dict[str, LayerHashToken],
        experiments: Iterable[OrthoExperimentSpec],
        config_hash: str,
        version: int = 1,
    ) -> SlotAllocationVerdict:
        if config_hash != self._cache.config_hash or version != self._cache.version:
            self.invalidate_cache(config_hash, version)

        cache_key = f"{profile.subject_key}|{config_hash}"
        if cache_key in self._cache.cached_decisions:
            cached = self._cache.cached_decisions[cache_key]
            return SlotAllocationVerdict(
                request_id=profile.request_id,
                subject_key=cached.subject_key,
                config_hash=cached.config_hash,
                assigned_decisions=list(cached.assigned_decisions),
                arbitration_records=list(cached.arbitration_records),
                primary_recipe_id=cached.primary_recipe_id,
                cache_hit=True,
            )

        grouped_candidates: Dict[str, List[Tuple[OrthoExperimentSpec, LayerHashToken]]] = {}
        fallback_decisions: List[SlotAllocationDecision] = []

        for exp in experiments:
            token = layer_tokens.get(exp.layer_id)
            eligible, reason = self._match_experiment_to_slot(exp, token)
            slot_idx = token.slot_index if token is not None else -1
            if eligible and token is not None:
                grouped_candidates.setdefault(exp.mutex_group, []).append((exp, token))
            else:
                fallback_decisions.append(
                    SlotAllocationDecision(
                        exp_id=exp.exp_id,
                        layer_id=exp.layer_id,
                        mutex_group=exp.mutex_group,
                        slot_index=slot_idx,
                        arm="baseline",
                        recipe_id=self.baseline_recipe_id,
                        outcome=reason,
                        priority=exp.priority,
                    )
                )

        assigned: List[SlotAllocationDecision] = []
        arbitrations: List[MutexArbitrationRecord] = []

        for mutex_group in sorted(grouped_candidates.keys()):
            candidates = sorted(
                grouped_candidates[mutex_group],
                key=lambda item: (-item[0].priority, item[0].exp_id),
            )
            winner_exp, winner_token = candidates[0]
            arm = self._select_arm(winner_token.arm_fraction, winner_exp.traffic_split)
            recipe = winner_exp.control_recipe if arm == "control" else winner_exp.treatment_recipe
            assigned.append(
                SlotAllocationDecision(
                    exp_id=winner_exp.exp_id,
                    layer_id=winner_exp.layer_id,
                    mutex_group=mutex_group,
                    slot_index=winner_token.slot_index,
                    arm=arm,
                    recipe_id=recipe,
                    outcome="ASSIGNED",
                    priority=winner_exp.priority,
                )
            )

            preempted_ids: List[str] = []
            for loser_exp, loser_token in candidates[1:]:
                preempted_ids.append(loser_exp.exp_id)
                fallback_decisions.append(
                    SlotAllocationDecision(
                        exp_id=loser_exp.exp_id,
                        layer_id=loser_exp.layer_id,
                        mutex_group=mutex_group,
                        slot_index=loser_token.slot_index,
                        arm="preempted",
                        recipe_id=self.baseline_recipe_id,
                        outcome="MUTEX_PREEMPTED",
                        priority=loser_exp.priority,
                    )
                )
            if preempted_ids:
                arbitrations.append(
                    MutexArbitrationRecord(
                        mutex_group=mutex_group,
                        winner_exp_id=winner_exp.exp_id,
                        preempted_exp_ids=tuple(preempted_ids),
                        reason=f"Priority {winner_exp.priority} preempted lower-priority overlapping experiments",
                    )
                )

        assigned_sorted = sorted(assigned, key=lambda d: (-d.priority, d.exp_id))
        primary_recipe = assigned_sorted[0].recipe_id if assigned_sorted else self.baseline_recipe_id
        all_decisions = assigned_sorted + sorted(fallback_decisions, key=lambda d: (-d.priority, d.exp_id))

        verdict = SlotAllocationVerdict(
            request_id=profile.request_id,
            subject_key=profile.subject_key,
            config_hash=config_hash,
            assigned_decisions=all_decisions,
            arbitration_records=arbitrations,
            primary_recipe_id=primary_recipe,
            cache_hit=False,
        )
        self._cache.cached_decisions[cache_key] = verdict
        return verdict

    def summarize_layer_coverage(
        self,
        experiments: Iterable[OrthoExperimentSpec],
    ) -> Dict[str, Dict[str, int]]:
        coverage: Dict[str, Dict[str, int]] = {}
        for exp in experiments:
            bucket = coverage.setdefault(exp.layer_id, {"active_slots": 0, "tripped_slots": 0, "other_slots": 0})
            span = max(0, exp.slot_end - exp.slot_start)
            if exp.status == "ACTIVE":
                bucket["active_slots"] += span
            elif exp.status == "TRIPPED":
                bucket["tripped_slots"] += span
            else:
                bucket["other_slots"] += span
        return coverage
