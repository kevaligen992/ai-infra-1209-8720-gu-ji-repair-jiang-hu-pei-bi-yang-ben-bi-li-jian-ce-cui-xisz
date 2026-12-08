import math
from typing import Iterable, List, Optional, Sequence, Tuple

from .contracts import (
    ArchivalLogitProfile,
    HelmholtzOodConfig,
    RecipePosteriorSummary,
    UpliftEvalVerdict,
)


def _validate_finite_logits(logits: Sequence[float]) -> List[float]:
    if not logits:
        raise ValueError("logits sequence cannot be empty")
    cleaned: List[float] = []
    for idx, val in enumerate(logits):
        fval = float(val)
        if not math.isfinite(fval):
            raise ValueError(f"Non-finite logit at index {idx}: {val!r}")
        cleaned.append(fval)
    return cleaned


def shifted_logsumexp(logits: Sequence[float]) -> float:
    """Computes log(sum(exp(z_i))) with max-shift stability for extreme logits."""
    vals = _validate_finite_logits(logits)
    max_z = max(vals)
    acc = 0.0
    for z in vals:
        acc += math.exp(z - max_z)
    return max_z + math.log(acc)


def shifted_softmax(logits: Sequence[float], temperature: float = 1.0) -> List[float]:
    """Computes temperature-scaled softmax probabilities with max-shift stability."""
    if temperature <= 0.0 or not math.isfinite(temperature):
        raise ValueError(f"temperature must be positive and finite, got {temperature!r}")
    vals = _validate_finite_logits(logits)
    scaled = [z / temperature for z in vals]
    lse = shifted_logsumexp(scaled)
    probs = [math.exp(s - lse) for s in scaled]
    total = sum(probs)
    if total <= 0.0 or not math.isfinite(total):
        raise ValueError("Softmax normalization produced invalid probability mass")
    return [p / total for p in probs]


def helmholtz_free_energy(logits: Sequence[float], temperature: float = 1.0) -> float:
    """Computes Helmholtz free energy E(x) = -T * logsumexp(logits / T)."""
    if temperature <= 0.0 or not math.isfinite(temperature):
        raise ValueError(f"temperature must be positive and finite, got {temperature!r}")
    vals = _validate_finite_logits(logits)
    scaled = [z / temperature for z in vals]
    return -temperature * shifted_logsumexp(scaled)


class ArchivalUpliftEvalService:
    """Evaluates paste recipe posteriors, uplift stability, and Helmholtz OOD rejection."""

    def __init__(self, config: Optional[HelmholtzOodConfig] = None) -> None:
        self.config = config or HelmholtzOodConfig()

    def evaluate_profile(
        self,
        profile: ArchivalLogitProfile,
        config: Optional[HelmholtzOodConfig] = None,
    ) -> UpliftEvalVerdict:
        cfg = config or self.config
        if len(profile.logits) != len(profile.recipe_labels) or not profile.logits:
            return UpliftEvalVerdict(
                profile_id=profile.profile_id,
                valid=False,
                is_ood=True,
                recommended_recipe_id=profile.baseline_recipe_id,
                helmholtz_energy=0.0,
                logsumexp_value=0.0,
                confidence_margin=0.0,
                entropy=0.0,
                reason_code="INVALID_LOGIT_SHAPE",
                posteriors=[],
            )
        try:
            vals = _validate_finite_logits(profile.logits)
            lse = shifted_logsumexp(vals)
            probs = shifted_softmax(vals, temperature=cfg.temperature)
            energy = helmholtz_free_energy(vals, temperature=cfg.temperature)
        except ValueError:
            return UpliftEvalVerdict(
                profile_id=profile.profile_id,
                valid=False,
                is_ood=True,
                recommended_recipe_id=profile.baseline_recipe_id,
                helmholtz_energy=0.0,
                logsumexp_value=0.0,
                confidence_margin=0.0,
                entropy=0.0,
                reason_code="NON_FINITE_LOGITS",
                posteriors=[],
            )

        posteriors = [
            RecipePosteriorSummary(
                recipe_id=label,
                logit=round(logit, 6),
                probability=round(prob, 8),
            )
            for label, logit, prob in zip(profile.recipe_labels, vals, probs)
        ]
        ranked = sorted(posteriors, key=lambda item: (-item.probability, item.recipe_id))
        top1_prob = ranked[0].probability
        top2_prob = ranked[1].probability if len(ranked) > 1 else 0.0
        margin = max(0.0, top1_prob - top2_prob)
        entropy = -sum(p * math.log(p) for p in probs if p > 0.0)

        is_ood = energy > cfg.energy_threshold
        if is_ood:
            return UpliftEvalVerdict(
                profile_id=profile.profile_id,
                valid=True,
                is_ood=True,
                recommended_recipe_id=profile.baseline_recipe_id,
                helmholtz_energy=round(energy, 6),
                logsumexp_value=round(lse, 6),
                confidence_margin=round(margin, 6),
                entropy=round(entropy, 6),
                reason_code="HELMHOLTZ_OOD_REJECTED",
                posteriors=ranked,
            )

        if margin < cfg.min_confidence_margin:
            return UpliftEvalVerdict(
                profile_id=profile.profile_id,
                valid=True,
                is_ood=False,
                recommended_recipe_id=profile.baseline_recipe_id,
                helmholtz_energy=round(energy, 6),
                logsumexp_value=round(lse, 6),
                confidence_margin=round(margin, 6),
                entropy=round(entropy, 6),
                reason_code="LOW_MARGIN_BASELINE_FALLBACK",
                posteriors=ranked,
            )

        return UpliftEvalVerdict(
            profile_id=profile.profile_id,
            valid=True,
            is_ood=False,
            recommended_recipe_id=ranked[0].recipe_id,
            helmholtz_energy=round(energy, 6),
            logsumexp_value=round(lse, 6),
            confidence_margin=round(margin, 6),
            entropy=round(entropy, 6),
            reason_code="IN_DISTRIBUTION_ACCEPTED",
            posteriors=ranked,
        )

    def batch_evaluate(
        self,
        profiles: Iterable[ArchivalLogitProfile],
        config: Optional[HelmholtzOodConfig] = None,
    ) -> List[UpliftEvalVerdict]:
        return [self.evaluate_profile(item, config=config) for item in profiles]
