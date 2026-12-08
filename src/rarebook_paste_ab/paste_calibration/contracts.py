"""Contracts for the starch-paste calibration sheet (浆糊校准单) subsystem.

The calibration sheet is the artefact the restoration workshop receives from
the rework inspection: it normalises warp measurements across units and zero
points, emits one deterministic batch release conclusion, breaks brittleness
verdicts down per paper fibre, and stays durably idempotent across
interrupted/replayed issuance.
"""

from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional, Tuple

SHEET_STATUS_ISSUED = "ISSUED"
SHEET_STATUS_REVOKED = "REVOKED"

RELEASE_FOR_MOUNTING = "RELEASE_FOR_MOUNTING"
RELEASE_BATCH_HOLD = "BATCH_HOLD"

FIBER_DECISION_ALLOWED = "MOUNT_ALLOWED"
FIBER_DECISION_BLOCKED = "MOUNT_BLOCKED"

EVENT_SHEET_ISSUED = "CALIBRATION_SHEET_ISSUED"
EVENT_SHEET_REVOKED = "CALIBRATION_SHEET_REVOKED"
EVENT_REFERENCE_REGISTERED = "CALIBRATION_REFERENCE_REGISTERED"
EVENT_REFERENCE_WITHDRAWN = "CALIBRATION_REFERENCE_WITHDRAWN"
EVENT_ISSUANCE_RECOVERED = "CALIBRATION_ISSUANCE_RECOVERED"

INTENT_STATE_INTENDED = "INTENDED"
INTENT_STATE_COMMITTED = "COMMITTED"


class CalibrationError(ValueError):
    """Base class for calibration-sheet workflow errors.

    Inherits ``ValueError`` so callers/tests using the project-wide convention
    (bad batch input is a value error) keep working, while the HTTP/CLI layers
    can still specialise the calibration subclasses.
    """


class InvalidCalibrationBatchError(CalibrationError):
    """The batch payload is missing required fields or contains bad values."""


class UnknownReferenceSampleError(CalibrationError):
    """A sheet references a control sample that has never been registered."""


class ReferenceSampleWithdrawnError(CalibrationError):
    """An active issuance tries to rely on a withdrawn reference sample."""


class CalibrationSheetNotFoundError(CalibrationError):
    """No calibration sheet exists for the given id/key."""


class CalibrationSheetRevokedError(CalibrationError):
    """A revoked sheet is used as an operational mounting gate."""


class IssuanceInterruptedError(CalibrationError):
    """Raised by fault injection to simulate a crashed signing step."""


@dataclass(frozen=True)
class CalibrationPolicy:
    """Thresholds and concentration rules for per-fibre calibration verdicts."""

    max_curl_mm: float = 2.4
    max_brittleness_rework_rate: float = 0.045
    min_fiber_volume: int = 20
    min_concentrated_reworks: int = 8
    concentration_share_threshold: float = 0.4
    rate_ratio_vs_overall: float = 1.8
    fiber_rate_caps: Dict[str, float] = field(
        default_factory=lambda: {"bamboo": 0.045, "kozo": 0.045, "hemp": 0.045}
    )
    fiber_curl_caps_mm: Dict[str, float] = field(
        default_factory=lambda: {"bamboo": 2.4, "kozo": 2.4, "hemp": 2.4}
    )
    never_require_retest: bool = True
    default_recipe_id: str = "WHEAT_BASELINE_12PCT"
    policy_version: str = "cal-policy-v1"

    def fiber_rate_cap(self, fiber: str) -> float:
        return float(self.fiber_rate_caps.get(fiber, self.max_brittleness_rework_rate))

    def fiber_curl_cap(self, fiber: str) -> float:
        return float(self.fiber_curl_caps_mm.get(fiber, self.max_curl_mm))

    def digest(self) -> str:
        import hashlib
        import json

        canonical = json.dumps(
            {
                "policy_version": self.policy_version,
                "max_curl_mm": self.max_curl_mm,
                "max_brittleness_rework_rate": self.max_brittleness_rework_rate,
                "min_fiber_volume": self.min_fiber_volume,
                "min_concentrated_reworks": self.min_concentrated_reworks,
                "concentration_share_threshold": self.concentration_share_threshold,
                "rate_ratio_vs_overall": self.rate_ratio_vs_overall,
                "fiber_rate_caps": dict(sorted(self.fiber_rate_caps.items())),
                "fiber_curl_caps_mm": dict(sorted(self.fiber_curl_caps_mm.items())),
                "default_recipe_id": self.default_recipe_id,
            },
            sort_keys=True,
            separators=(",", ":"),
            ensure_ascii=False,
        )
        return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


@dataclass(frozen=True)
class ReferenceSample:
    sample_id: str
    label: str = ""
    status: str = "ACTIVE"
    withdrawn_utc: Optional[str] = None
    withdraw_reason: str = ""
    metadata: Dict[str, Any] = field(default_factory=dict)

    @property
    def active(self) -> bool:
        return self.status == "ACTIVE"


@dataclass(frozen=True)
class WarpNormalizedReading:
    record_id: str
    raw_value: float
    unit: str
    zero_value: float
    zero_unit: str
    curl_mm: float


@dataclass(frozen=True)
class FiberCalibrationVerdict:
    paper_fiber: str
    supported_fiber: bool
    volume: int
    brittle_count: int
    brittle_rate: float
    curl_observation_count: int
    curl_mean_mm: float
    curl_max_mm: float
    brittle_within_cap: bool
    curl_within_cap: bool
    concentration_share: float
    rate_ratio_vs_overall: float
    mountable: bool
    decision: str
    reason_codes: Tuple[str, ...] = ()
    evidence_note: str = ""


@dataclass(frozen=True)
class CalibrationReview:
    batch_id: str
    input_digest: str
    policy_digest: str
    total_records: int
    normalized_warp_count: int
    unit_variants: Dict[str, int]
    overall_volume: int
    overall_brittle_count: int
    overall_brittle_rate: float
    overall_curl_mean_mm: float
    overall_curl_max_mm: float
    overall_brittle_within_cap: bool
    overall_curl_within_cap: bool
    overall_within_limits: bool
    fiber_verdicts: Dict[str, FiberCalibrationVerdict]
    allowed_fibers: Tuple[str, ...]
    blocked_fibers: Tuple[str, ...]
    normalization_notes: Tuple[str, ...] = ()


@dataclass(frozen=True)
class CalibrationSheet:
    sheet_id: str
    idempotency_key: str
    batch_id: str
    input_digest: str
    policy_digest: str
    recipe_id: str
    reference_sample_ids: Tuple[str, ...]
    status: str
    release_decision: str
    usable_for_mounting: bool
    overall_volume: int
    overall_brittle_count: int
    overall_brittle_rate: float
    overall_curl_mean_mm: float
    overall_within_limits: bool
    allowed_fibers: Tuple[str, ...]
    blocked_fibers: Tuple[str, ...]
    fiber_verdicts: Dict[str, FiberCalibrationVerdict]
    unit_variants: Dict[str, int]
    sheet_hash: str
    issued_utc: str
    revoked_utc: Optional[str] = None
    revoke_reason: str = ""


@dataclass(frozen=True)
class CalibrationIssueReceipt:
    sheet: CalibrationSheet
    replayed: bool
    deduplicated: bool
    recovered: bool
    ledger_seq_no: Optional[int]
    audit_event_id: Optional[int]
