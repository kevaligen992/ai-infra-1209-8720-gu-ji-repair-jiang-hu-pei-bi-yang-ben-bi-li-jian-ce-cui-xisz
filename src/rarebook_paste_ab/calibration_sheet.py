"""Convenience facade for the paste calibration sheet workflow.

The canonical implementation lives in :mod:`rarebook_paste_ab.paste_calibration`;
this module exposes short, domain-natural names for callers (and test suites)
that prefer a flat import path.
"""

from typing import Any, Dict, Optional

from .paste_calibration.contracts import (
    CalibrationPolicy,
    CalibrationSheet,
    CalibrationSheetNotFoundError,
    CalibrationSheetRevokedError,
    FiberCalibrationVerdict,
    ReferenceSample,
    ReferenceSampleWithdrawnError,
)
from .paste_calibration.service import (
    CalibrationSheetService,
    PasteCalibrationService,
    evaluate_calibration_batch,
    normalize_warp_to_mm,
)

__all__ = [
    "CalibrationSheetService",
    "PasteCalibrationService",
    "CalibrationPolicy",
    "CalibrationSheet",
    "FiberCalibrationVerdict",
    "ReferenceSample",
    "CalibrationSheetNotFoundError",
    "CalibrationSheetRevokedError",
    "ReferenceSampleWithdrawnError",
    "evaluate_calibration_batch",
    "normalize_warp_to_mm",
    "issue_calibration_sheet",
    "review_calibration_batch",
    "withdraw_reference_sample",
]


def _default_service(db_path: Optional[str] = None) -> PasteCalibrationService:
    import os

    resolved = db_path or os.environ.get("PASTE_DB_PATH") or "/tmp/rarebook_paste_ab.sqlite"
    return PasteCalibrationService(db_path=resolved)


def review_calibration_batch(batch: Dict[str, Any], policy: Optional[CalibrationPolicy] = None):
    """Pure per-fibre review of a rework batch (no persistence)."""
    return evaluate_calibration_batch(batch, policy=policy)


def issue_calibration_sheet(
    batch: Dict[str, Any],
    db_path: Optional[str] = None,
    idempotency_key: Optional[str] = None,
) -> CalibrationSheet:
    """Issue (or idempotently replay) a calibration sheet via the default store."""
    service = _default_service(db_path)
    receipt = service.issue_sheet(batch, idempotency_key=idempotency_key)
    return receipt.sheet


def withdraw_reference_sample(sample_id: str, reason: str = "", db_path: Optional[str] = None) -> Dict[str, Any]:
    """Withdraw a reference sample and cascade revocation to its sheets."""
    return _default_service(db_path).withdraw_reference_sample(sample_id, reason=reason)
