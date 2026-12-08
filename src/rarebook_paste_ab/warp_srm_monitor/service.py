import math
from typing import Dict, Iterable, List, Optional

from .contracts import (
    ArmCurlStats,
    FolioCurlObservation,
    SrmCheckOutcome,
    SrmTelemetryReport,
    WelfordSnapshot,
)


class WelfordRunningStats:
    """Single-pass numerically stable Welford accumulator for online variance."""

    def __init__(self) -> None:
        self.count: int = 0
        self.mean: float = 0.0
        self.m2: float = 0.0
        self.min_value: float = math.inf
        self.max_value: float = -math.inf

    def update(self, value: float) -> None:
        if not math.isfinite(value):
            raise ValueError(f"Observation must be finite, got {value!r}")
        self.count += 1
        if value < self.min_value:
            self.min_value = value
        if value > self.max_value:
            self.max_value = value
        delta = value - self.mean
        self.mean += delta / self.count
        delta2 = value - self.mean
        self.m2 += delta * delta2

    def update_many(self, values: Iterable[float]) -> None:
        for val in values:
            self.update(float(val))

    def snapshot(self) -> WelfordSnapshot:
        if self.count == 0:
            return WelfordSnapshot(0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0)
        pop_var = max(0.0, self.m2 / self.count)
        samp_var = max(0.0, self.m2 / (self.count - 1)) if self.count > 1 else 0.0
        return WelfordSnapshot(
            count=self.count,
            mean=self.mean,
            m2=self.m2,
            sample_variance=samp_var,
            population_variance=pop_var,
            std_dev=math.sqrt(samp_var),
            min_value=self.min_value,
            max_value=self.max_value,
        )


def _chi2_p_value(chi2: float, df: int) -> float:
    if chi2 <= 0.0:
        return 1.0
    if df == 1:
        return max(0.0, min(1.0, math.erfc(math.sqrt(chi2 / 2.0))))
    # Wilson-Hilferty cube-root normal approximation for df >= 2
    k = float(df)
    term = 2.0 / (9.0 * k)
    z = (((chi2 / k) ** (1.0 / 3.0)) - (1.0 - term)) / math.sqrt(term)
    p = 0.5 * math.erfc(z / math.sqrt(2.0))
    return max(0.0, min(1.0, p))


class WarpSrmMonitorService:
    """Monitors sample ratio mismatch (SRM) and 30-day leaf-curl/brittleness metrics."""

    def __init__(self, chi2_critical: float = 6.6349, min_sample_size: int = 10) -> None:
        if chi2_critical <= 0.0:
            raise ValueError("chi2_critical must be positive")
        self.chi2_critical = chi2_critical
        self.min_sample_size = max(1, min_sample_size)

    def evaluate_srm(
        self,
        observed_counts: Dict[str, int],
        expected_split: Dict[str, float],
        chi2_critical: Optional[float] = None,
    ) -> SrmCheckOutcome:
        critical = self.chi2_critical if chi2_critical is None else chi2_critical
        clean_split = {arm: float(w) for arm, w in expected_split.items() if float(w) > 0.0}
        if len(clean_split) < 2:
            return SrmCheckOutcome(
                chi_square=0.0,
                degrees_of_freedom=0,
                p_value=1.0,
                critical_threshold=critical,
                total_samples=sum(max(0, int(v)) for v in observed_counts.values()),
                is_srm_breached=False,
                status="INVALID_EXPECTED_SPLIT",
                expected_counts={},
                observed_counts={k: int(v) for k, v in observed_counts.items()},
            )

        weight_sum = sum(clean_split.values())
        norm_split = {arm: w / weight_sum for arm, w in clean_split.items()}
        obs_by_arm = {arm: max(0, int(observed_counts.get(arm, 0))) for arm in norm_split}
        total = sum(obs_by_arm.values())

        if total == 0:
            return SrmCheckOutcome(
                chi_square=0.0,
                degrees_of_freedom=len(norm_split) - 1,
                p_value=1.0,
                critical_threshold=critical,
                total_samples=0,
                is_srm_breached=False,
                status="EMPTY_OBSERVATIONS",
                expected_counts={arm: 0.0 for arm in norm_split},
                observed_counts=obs_by_arm,
            )

        expected_counts = {arm: total * prob for arm, prob in norm_split.items()}
        chi2 = 0.0
        for arm, exp_val in expected_counts.items():
            obs_val = obs_by_arm[arm]
            chi2 += ((obs_val - exp_val) ** 2) / exp_val

        df = len(norm_split) - 1
        p_val = _chi2_p_value(chi2, df)
        if total < self.min_sample_size:
            return SrmCheckOutcome(
                chi_square=round(chi2, 6),
                degrees_of_freedom=df,
                p_value=round(p_val, 8),
                critical_threshold=critical,
                total_samples=total,
                is_srm_breached=False,
                status="INSUFFICIENT_VOLUME",
                expected_counts={k: round(v, 4) for k, v in expected_counts.items()},
                observed_counts=obs_by_arm,
            )

        breached = chi2 >= critical
        return SrmCheckOutcome(
            chi_square=round(chi2, 6),
            degrees_of_freedom=df,
            p_value=round(p_val, 8),
            critical_threshold=critical,
            total_samples=total,
            is_srm_breached=breached,
            status="SRM_BREACH" if breached else "SRM_BALANCED",
            expected_counts={k: round(v, 4) for k, v in expected_counts.items()},
            observed_counts=obs_by_arm,
        )

    def summarize_telemetry(
        self,
        exp_id: str,
        observations: Iterable[FolioCurlObservation],
        expected_split: Dict[str, float],
        chi2_critical: Optional[float] = None,
    ) -> SrmTelemetryReport:
        arm_counts: Dict[str, int] = {arm: 0 for arm in expected_split}
        arm_reworks: Dict[str, int] = {arm: 0 for arm in expected_split}
        arm_welford: Dict[str, WelfordRunningStats] = {arm: WelfordRunningStats() for arm in expected_split}
        overall_welford = WelfordRunningStats()
        total_reworks = 0
        total_obs = 0

        for obs in observations:
            arm_counts[obs.arm] = arm_counts.get(obs.arm, 0) + 1
            rework_flag = 1 if int(obs.brittle_rework) > 0 else 0
            arm_reworks[obs.arm] = arm_reworks.get(obs.arm, 0) + rework_flag
            if obs.arm not in arm_welford:
                arm_welford[obs.arm] = WelfordRunningStats()
            arm_welford[obs.arm].update(float(obs.curl_mm))
            overall_welford.update(float(obs.curl_mm))
            total_reworks += rework_flag
            total_obs += 1

        srm_outcome = self.evaluate_srm(arm_counts, expected_split, chi2_critical=chi2_critical)
        arm_stats: Dict[str, ArmCurlStats] = {}
        for arm, count in sorted(arm_counts.items()):
            rework_cnt = arm_reworks.get(arm, 0)
            rate = (rework_cnt / count) if count > 0 else 0.0
            arm_stats[arm] = ArmCurlStats(
                arm=arm,
                sample_count=count,
                brittle_rework_count=rework_cnt,
                brittle_rework_rate=round(rate, 6),
                curl_stats=arm_welford[arm].snapshot(),
            )

        overall_rate = (total_reworks / total_obs) if total_obs > 0 else 0.0
        return SrmTelemetryReport(
            exp_id=exp_id,
            srm=srm_outcome,
            arm_stats=arm_stats,
            overall_curl=overall_welford.snapshot(),
            overall_rework_rate=round(overall_rate, 6),
        )
