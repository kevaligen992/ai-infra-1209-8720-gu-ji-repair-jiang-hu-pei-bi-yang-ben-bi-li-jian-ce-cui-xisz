from dataclasses import dataclass, field
from typing import Dict, List, Tuple


@dataclass(frozen=True)
class UtcObservationWindow:
    start_utc: str
    end_utc: str


@dataclass(frozen=True)
class GuardrailThresholds:
    max_curl_mm: float = 2.4
    max_brittleness_rework_rate: float = 0.045
    srm_chi2_critical: float = 6.6349
    min_sample_size: int = 10
    baseline_recipe_id: str = "WHEAT_BASELINE_12PCT"


@dataclass(frozen=True)
class WindowFilterSummary:
    total_received: int
    in_window_count: int
    before_start_count: int
    at_or_after_end_count: int
    invalid_timestamp_count: int


@dataclass(frozen=True)
class GuardrailBreakerVerdict:
    exp_id: str
    window: UtcObservationWindow
    config_hash: str
    should_trip: bool
    recommended_status: str
    fallback_recipe_id: str
    breach_reasons: Tuple[str, ...] = ()
    treatment_curl_mean: float = 0.0
    treatment_rework_rate: float = 0.0
    srm_chi_square: float = 0.0
    srm_breached: bool = False
    window_summary: WindowFilterSummary = field(
        default_factory=lambda: WindowFilterSummary(0, 0, 0, 0, 0)
    )


@dataclass
class BreakerPolicyCache:
    config_hash: str = ""
    version: int = 0
    invalidations: int = 0
    thresholds: GuardrailThresholds = field(default_factory=GuardrailThresholds)
    verdict_cache: Dict[str, GuardrailBreakerVerdict] = field(default_factory=dict)
