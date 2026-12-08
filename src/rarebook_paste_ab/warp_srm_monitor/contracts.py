from dataclasses import dataclass, field
from typing import Dict, List


@dataclass(frozen=True)
class FolioCurlObservation:
    arm: str
    observed_utc: str
    curl_mm: float
    brittle_rework: int


@dataclass(frozen=True)
class WelfordSnapshot:
    count: int
    mean: float
    m2: float
    sample_variance: float
    population_variance: float
    std_dev: float
    min_value: float
    max_value: float


@dataclass(frozen=True)
class ArmCurlStats:
    arm: str
    sample_count: int
    brittle_rework_count: int
    brittle_rework_rate: float
    curl_stats: WelfordSnapshot


@dataclass(frozen=True)
class SrmCheckOutcome:
    chi_square: float
    degrees_of_freedom: int
    p_value: float
    critical_threshold: float
    total_samples: int
    is_srm_breached: bool
    status: str
    expected_counts: Dict[str, float] = field(default_factory=dict)
    observed_counts: Dict[str, int] = field(default_factory=dict)


@dataclass(frozen=True)
class SrmTelemetryReport:
    exp_id: str
    srm: SrmCheckOutcome
    arm_stats: Dict[str, ArmCurlStats] = field(default_factory=dict)
    overall_curl: WelfordSnapshot = field(
        default_factory=lambda: WelfordSnapshot(0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0)
    )
    overall_rework_rate: float = 0.0
