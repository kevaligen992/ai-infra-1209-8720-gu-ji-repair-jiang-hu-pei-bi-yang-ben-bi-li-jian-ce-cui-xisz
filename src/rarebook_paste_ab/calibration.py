"""Flat facade for the paste calibration sheet workflow.

Canonical implementation lives in :mod:`rarebook_paste_ab.paste_calibration`;
this module and :mod:`rarebook_paste_ab.calibration_sheet` expose short names
for callers that prefer a flat import path.
"""

from .calibration_sheet import (
    CalibrationSheetService,
    PasteCalibrationService,
    evaluate_calibration_batch,
    issue_calibration_sheet,
    review_calibration_batch,
    withdraw_reference_sample,
)
from .paste_calibration.contracts import (
    CalibrationError,
    CalibrationPolicy,
    CalibrationReview,
    CalibrationSheet,
    CalibrationSheetNotFoundError,
    CalibrationSheetRevokedError,
    FiberCalibrationVerdict,
    ReferenceSample,
    ReferenceSampleWithdrawnError,
)
from .paste_calibration.benchmark import benchmark_review, stream_review_fast
from .paste_calibration.service import normalize_warp_to_mm, review_records

__all__ = [
    "PasteCalibrationService",
    "CalibrationSheetService",
    "CalibrationPolicy",
    "CalibrationSheet",
    "CalibrationReview",
    "FiberCalibrationVerdict",
    "ReferenceSample",
    "CalibrationError",
    "CalibrationSheetNotFoundError",
    "CalibrationSheetRevokedError",
    "ReferenceSampleWithdrawnError",
    "normalize_warp_to_mm",
    "review_records",
    "evaluate_calibration_batch",
    "review_calibration_batch",
    "issue_calibration_sheet",
    "withdraw_reference_sample",
    "benchmark_review",
    "stream_review_fast",
]
