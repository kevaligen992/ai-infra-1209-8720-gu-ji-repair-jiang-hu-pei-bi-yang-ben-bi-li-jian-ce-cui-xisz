from datetime import datetime, timezone
from typing import Dict, Iterable, List, Optional, Tuple

from rarebook_paste_ab.warp_srm_monitor.contracts import FolioCurlObservation
from rarebook_paste_ab.warp_srm_monitor.service import WarpSrmMonitorService

from .contracts import (
    BreakerPolicyCache,
    GuardrailBreakerVerdict,
    GuardrailThresholds,
    UtcObservationWindow,
    WindowFilterSummary,
)


def parse_utc_timestamp(ts_str: str) -> datetime:
    if not isinstance(ts_str, str) or not ts_str.strip():
        raise ValueError("Timestamp must be a non-empty ISO-8601 UTC string")
    raw = ts_str.strip()
    if raw.endswith("Z"):
        raw = raw[:-1] + "+00:00"
    dt = datetime.fromisoformat(raw)
    if dt.tzinfo is None or dt.utcoffset() is None:
        raise ValueError(f"Timestamp must include explicit UTC offset or Z suffix: {ts_str!r}")
    return dt.astimezone(timezone.utc)


class BrittleCapBreakerService:
    """Evaluates 30-day leaf-curl/brittleness guardrails over UTC [start, end) windows."""

    def __init__(self, thresholds: Optional[GuardrailThresholds] = None) -> None:
        self._cache = BreakerPolicyCache(thresholds=thresholds or GuardrailThresholds())

    @property
    def cache_state(self) -> BreakerPolicyCache:
        return self._cache

    def invalidate_cache(
        self,
        config_hash: str,
        version: int,
        thresholds: Optional[GuardrailThresholds] = None,
    ) -> None:
        if config_hash != self._cache.config_hash or version != self._cache.version:
            self._cache.verdict_cache.clear()
            self._cache.config_hash = config_hash
            self._cache.version = version
            self._cache.invalidations += 1
            if thresholds is not None:
                self._cache.thresholds = thresholds

    def filter_half_open_window(
        self,
        observations: Iterable[FolioCurlObservation],
        window: UtcObservationWindow,
    ) -> Tuple[List[FolioCurlObservation], WindowFilterSummary]:
        start_dt = parse_utc_timestamp(window.start_utc)
        end_dt = parse_utc_timestamp(window.end_utc)
        if start_dt >= end_dt:
            raise ValueError(f"Invalid UTC window: start_utc {window.start_utc} >= end_utc {window.end_utc}")

        total = 0
        before = 0
        after_or_end = 0
        invalid_ts = 0
        kept: List[FolioCurlObservation] = []

        for obs in observations:
            total += 1
            try:
                obs_dt = parse_utc_timestamp(obs.observed_utc)
            except ValueError:
                invalid_ts += 1
                continue
            if obs_dt < start_dt:
                before += 1
            elif obs_dt >= end_dt:
                after_or_end += 1
            else:
                kept.append(obs)

        summary = WindowFilterSummary(
            total_received=total,
            in_window_count=len(kept),
            before_start_count=before,
            at_or_after_end_count=after_or_end,
            invalid_timestamp_count=invalid_ts,
        )
        return kept, summary

    def evaluate_guardrail(
        self,
        exp_id: str,
        observations: Iterable[FolioCurlObservation],
        expected_split: Dict[str, float],
        window: UtcObservationWindow,
        config_hash: str,
        version: int = 1,
        thresholds: Optional[GuardrailThresholds] = None,
    ) -> GuardrailBreakerVerdict:
        if config_hash != self._cache.config_hash or version != self._cache.version:
            self.invalidate_cache(config_hash, version, thresholds=thresholds)
        active_thresholds = thresholds or self._cache.thresholds

        in_window, win_summary = self.filter_half_open_window(observations, window)
        srm_monitor = WarpSrmMonitorService(
            chi2_critical=active_thresholds.srm_chi2_critical,
            min_sample_size=active_thresholds.min_sample_size,
        )
        report = srm_monitor.summarize_telemetry(
            exp_id=exp_id,
            observations=in_window,
            expected_split=expected_split,
            chi2_critical=active_thresholds.srm_chi2_critical,
        )

        breach_reasons: List[str] = []
        treat_stats = report.arm_stats.get("treatment")
        treat_curl_mean = treat_stats.curl_stats.mean if treat_stats else 0.0
        treat_rework_rate = treat_stats.brittle_rework_rate if treat_stats else 0.0
        treat_count = treat_stats.sample_count if treat_stats else 0

        if report.srm.is_srm_breached:
            breach_reasons.append(
                f"SRM_CHI2_BREACH({report.srm.chi_square:.4f}>={active_thresholds.srm_chi2_critical:.4f})"
            )
        if treat_count > 0 and treat_curl_mean > active_thresholds.max_curl_mm:
            breach_reasons.append(
                f"CURL_MM_BREACH({treat_curl_mean:.4f}>{active_thresholds.max_curl_mm:.4f})"
            )
        if treat_count > 0 and treat_rework_rate > active_thresholds.max_brittleness_rework_rate:
            breach_reasons.append(
                f"BRITTLENESS_REWORK_BREACH({treat_rework_rate:.4f}>{active_thresholds.max_brittleness_rework_rate:.4f})"
            )

        should_trip = len(breach_reasons) > 0
        recommended_status = "TRIPPED" if should_trip else "ACTIVE"
        verdict = GuardrailBreakerVerdict(
            exp_id=exp_id,
            window=window,
            config_hash=config_hash,
            should_trip=should_trip,
            recommended_status=recommended_status,
            fallback_recipe_id=active_thresholds.baseline_recipe_id,
            breach_reasons=tuple(breach_reasons),
            treatment_curl_mean=round(treat_curl_mean, 6),
            treatment_rework_rate=round(treat_rework_rate, 6),
            srm_chi_square=report.srm.chi_square,
            srm_breached=report.srm.is_srm_breached,
            window_summary=win_summary,
        )
        cache_key = f"{exp_id}|{window.start_utc}|{window.end_utc}|{config_hash}|{len(in_window)}"
        self._cache.verdict_cache[cache_key] = verdict
        return verdict
