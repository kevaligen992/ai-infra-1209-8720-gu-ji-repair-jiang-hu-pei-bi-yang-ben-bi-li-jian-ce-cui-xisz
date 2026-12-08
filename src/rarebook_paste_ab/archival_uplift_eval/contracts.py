from dataclasses import dataclass, field
from typing import Dict, List, Optional, Tuple


@dataclass(frozen=True)
class ArchivalLogitProfile:
    profile_id: str
    logits: Tuple[float, ...]
    recipe_labels: Tuple[str, ...]
    baseline_recipe_id: str = "WHEAT_BASELINE_12PCT"


@dataclass(frozen=True)
class HelmholtzOodConfig:
    temperature: float = 1.0
    energy_threshold: float = -1.5
    min_confidence_margin: float = 0.05


@dataclass(frozen=True)
class RecipePosteriorSummary:
    recipe_id: str
    logit: float
    probability: float


@dataclass(frozen=True)
class UpliftEvalVerdict:
    profile_id: str
    valid: bool
    is_ood: bool
    recommended_recipe_id: str
    helmholtz_energy: float
    logsumexp_value: float
    confidence_margin: float
    entropy: float
    reason_code: str
    posteriors: List[RecipePosteriorSummary] = field(default_factory=list)
