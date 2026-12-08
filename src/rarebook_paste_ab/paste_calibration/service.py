"""Paste calibration sheet issuance, per-fibre guardrail review and lifecycle.

The service turns a rework batch of folio measurements into a signed
``CalibrationSheet`` that the restoration workshop can use for 托裱 (mounting):

* warp readings in any supported unit and any instrument zero are canonicalised
  to millimetres before thresholds are evaluated, so changing units or the zero
  point can never produce a false over-limit alarm;
* a batch has one deterministic release conclusion derived from a canonical
  input digest, so repeated / re-run reviews agree;
* sheets cite reference (control) samples; withdrawing a sample immediately
  revokes every sheet signed from it, durably and across process restarts;
* issuance is journaled in SQLite with an idempotency key: an interrupted
  signing resumed by re-running the same batch never signs a second sheet and
  returns the exact same result as a one-shot run;
* brittleness is judged per paper fibre (bamboo/kozo/hemp), including
  concentration detection, so a batch that passes overall still yields an
  explicit allow/block verdict for every fibre -- rare bamboo volumes are
  decided immediately instead of waiting for supplementary tests.

The 100k-volume review path is a single streaming pass with constant
per-fibre accumulator state (see :func:`review_records`).
"""

import hashlib
import json
import math
import unicodedata
from dataclasses import asdict, dataclass, replace
from functools import lru_cache
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Tuple

from rarebook_paste_ab.folio_req_router.contracts import FIBER_ALIASES

from .contracts import (
    EVENT_ISSUANCE_RECOVERED,
    EVENT_REFERENCE_REGISTERED,
    EVENT_REFERENCE_WITHDRAWN,
    EVENT_SHEET_ISSUED,
    EVENT_SHEET_REVOKED,
    FIBER_DECISION_ALLOWED,
    FIBER_DECISION_BLOCKED,
    RELEASE_BATCH_HOLD,
    RELEASE_FOR_MOUNTING,
    SHEET_STATUS_ISSUED,
    SHEET_STATUS_REVOKED,
    CalibrationIssueReceipt,
    CalibrationPolicy,
    CalibrationReview,
    CalibrationSheet,
    CalibrationSheetNotFoundError,
    CalibrationSheetRevokedError,
    FiberCalibrationVerdict,
    InvalidCalibrationBatchError,
    IssuanceInterruptedError,
    ReferenceSample,
    ReferenceSampleWithdrawnError,
    UnknownReferenceSampleError,
    WarpNormalizedReading,
)
from .store import CalibrationStore, _DuplicateSheetError, utc_now_iso

# ---------------------------------------------------------------------------
# Unit / zero canonicalisation
# ---------------------------------------------------------------------------

#: Conversion factor from each supported warp unit into canonical millimetres.
WARP_UNIT_FACTORS_MM: Dict[str, float] = {
    "mm": 1.0,
    "millimeter": 1.0,
    "millimetre": 1.0,
    "millimeters": 1.0,
    "millimetres": 1.0,
    "毫米": 1.0,
    "cm": 10.0,
    "centimeter": 10.0,
    "centimetre": 10.0,
    "centimeters": 10.0,
    "centimetres": 10.0,
    "厘米": 10.0,
    "m": 1000.0,
    "meter": 1000.0,
    "metre": 1000.0,
    "meters": 1000.0,
    "metres": 1000.0,
    "米": 1000.0,
    "um": 0.001,
    "μm": 0.001,
    "µm": 0.001,
    "micron": 0.001,
    "microns": 0.001,
    "micrometer": 0.001,
    "micrometre": 0.001,
    "micrometers": 0.001,
    "micrometres": 0.001,
    "微米": 0.001,
    "in": 25.4,
    "inch": 25.4,
    "inches": 25.4,
    "英寸": 25.4,
    "mil": 0.0254,
    "thou": 0.0254,
    "thousandth": 0.0254,
    "密耳": 0.0254,
}

WARP_VALUE_KEYS = ("curl_mm", "curl_value", "curl", "warp_mm", "warp_value", "warp")
WARP_UNIT_KEYS = ("curl_unit", "warp_unit", "unit", "measure_unit")
WARP_ZERO_KEYS = ("curl_zero", "zero_value", "zero_offset", "warp_zero", "instrument_zero")
WARP_ZERO_UNIT_KEYS = ("curl_zero_unit", "zero_unit", "zero_unit_name")


@lru_cache(maxsize=512)
def _normalize_unit_text(text: str) -> str:
    return unicodedata.normalize("NFKC", text).strip().lower() or "mm"


def normalize_unit_name(unit: Any) -> str:
    if unit is None:
        return "mm"
    return _normalize_unit_text(str(unit))


@lru_cache(maxsize=512)
def _unit_factor_cached(unit_text: str) -> float:
    """Resolve a (possibly Unicode/alias) unit name to its mm factor."""
    if unit_text in WARP_UNIT_FACTORS_MM:
        return WARP_UNIT_FACTORS_MM[unit_text]
    normalized = _normalize_unit_text(unit_text)
    if normalized in WARP_UNIT_FACTORS_MM:
        return WARP_UNIT_FACTORS_MM[normalized]
    raise InvalidCalibrationBatchError(
        f"Unsupported warp unit {unit_text!r}; supported: {sorted(set(WARP_UNIT_FACTORS_MM))}"
    )


def normalize_warp_to_mm(
    value: Any,
    unit: Any = "mm",
    zero_value: Any = 0.0,
    zero_unit: Any = None,
) -> float:
    """Convert a warp displacement to canonical millimetres.

    The zero point is a reading on the same instrument scale: the physical
    warp is ``value - zero_value``. Both the measurement and the zero may carry
    their own units; the result is rounded to 6 decimals (1 nm resolution) so
    that equivalent representations compare identical.
    """
    try:
        raw = float(value)
    except (TypeError, ValueError) as exc:
        raise InvalidCalibrationBatchError(f"Warp value must be numeric, got {value!r}") from exc
    if not math.isfinite(raw):
        raise InvalidCalibrationBatchError(f"Warp value must be finite, got {value!r}")
    unit_text = "mm" if unit is None else str(unit)
    factor = _unit_factor_cached(unit_text)
    try:
        zero = float(zero_value if zero_value is not None else 0.0)
    except (TypeError, ValueError) as exc:
        raise InvalidCalibrationBatchError(f"Warp zero must be numeric, got {zero_value!r}") from exc
    if not math.isfinite(zero):
        raise InvalidCalibrationBatchError(f"Warp zero must be finite, got {zero_value!r}")
    zero_unit_text = unit_text if zero_unit is None else str(zero_unit)
    zero_factor = _unit_factor_cached(zero_unit_text)
    if factor == 1.0 and zero == 0.0 and zero_factor == 1.0:
        return round(raw, 6)
    canonical = raw * factor - zero * zero_factor
    return round(canonical, 6)


@lru_cache(maxsize=2048)
def normalize_fiber_name(raw: Any) -> str:
    text = unicodedata.normalize("NFKC", str(raw if raw is not None else "")).strip().lower()
    return FIBER_ALIASES.get(text, text)


def _first_present(record: Dict[str, Any], keys: Tuple[str, ...], default: Any = None) -> Any:
    for key in keys:
        if key in record and record[key] is not None:
            return record[key]
    return default


def extract_warp_reading(
    record: Dict[str, Any],
    batch_defaults: Optional[Dict[str, Any]] = None,
    record_id: str = "",
) -> Optional[WarpNormalizedReading]:
    """Extract and canonicalise the warp measurement from one batch record."""
    defaults = batch_defaults or {}
    raw_value = _first_present(record, WARP_VALUE_KEYS)
    if raw_value is None:
        return None
    unit = _first_present(record, WARP_UNIT_KEYS, default=_first_present(defaults, WARP_UNIT_KEYS, "mm"))
    zero_value = _first_present(
        record, WARP_ZERO_KEYS, default=_first_present(defaults, WARP_ZERO_KEYS, 0.0)
    )
    zero_unit = _first_present(
        record,
        WARP_ZERO_UNIT_KEYS,
        default=_first_present(defaults, WARP_ZERO_UNIT_KEYS, None),
    )
    canonical = normalize_warp_to_mm(raw_value, unit=unit, zero_value=zero_value, zero_unit=zero_unit)
    return WarpNormalizedReading(
        record_id=record_id,
        raw_value=float(raw_value),
        unit=normalize_unit_name(unit),
        zero_value=float(zero_value if zero_value is not None else 0.0),
        zero_unit=normalize_unit_name(zero_unit if zero_unit is not None else unit),
        curl_mm=canonical,
    )


def extract_curl_fast(
    record: Dict[str, Any],
    defaults: Optional[Dict[str, Any]] = None,
) -> Optional[Tuple[float, str]]:
    """Lean hot-path extraction returning ``(canonical_mm, unit_name)``.

    Same key/unit/zero semantics as :func:`extract_warp_reading` but without
    allocating a provenance dataclass per record; used by the 100k review loop.
    """
    defaults = defaults or {}
    raw_value = record.get("curl_mm")
    if raw_value is None:
        raw_value = record.get("curl_value")
    if raw_value is None:
        raw_value = record.get("curl")
    if raw_value is None:
        raw_value = record.get("warp_mm")
    if raw_value is None:
        raw_value = record.get("warp_value")
    if raw_value is None:
        raw_value = record.get("warp")
    if raw_value is None:
        return None

    unit = record.get("curl_unit")
    if unit is None:
        unit = record.get("warp_unit")
    if unit is None:
        unit = record.get("unit")
    if unit is None:
        unit = defaults.get("curl_unit") or defaults.get("warp_unit") or defaults.get("unit") or "mm"

    zero_value = record.get("curl_zero")
    if zero_value is None:
        zero_value = record.get("zero_value")
    if zero_value is None:
        zero_value = record.get("zero_offset")
    if zero_value is None:
        zero_value = record.get("warp_zero")
    if zero_value is None:
        zero_value = defaults.get("curl_zero") or defaults.get("zero_offset") or defaults.get("warp_zero") or 0.0

    zero_unit = record.get("curl_zero_unit") or record.get("zero_unit")
    if zero_unit is None:
        zero_unit = defaults.get("zero_unit") or unit

    canonical = normalize_warp_to_mm(
        raw_value, unit=unit, zero_value=zero_value, zero_unit=zero_unit
    )
    return canonical, normalize_unit_name(unit)


def resolve_warp_fast(
    record: Dict[str, Any],
    defaults: Optional[Dict[str, Any]] = None,
) -> Optional[Tuple[float, str]]:
    """Hot-path warp resolution returning ``(canonical_mm, unit_name)``.

    Covers the conventional ``curl_mm``/``curl`` + ``curl_unit`` +
    ``curl_zero`` schema with minimal per-record overhead; any other key
    convention falls back to the fully general :func:`extract_curl_fast`.
    """
    defaults = defaults or {}
    raw_value = record.get("curl_mm")
    if raw_value is not None:
        pass
    elif record.get("curl") is not None:
        raw_value = record.get("curl")
    else:
        return extract_curl_fast(record, defaults)

    unit = record.get("curl_unit")
    if unit is None:
        unit = record.get("warp_unit")
    if unit is None:
        unit = record.get("unit")
    if unit is None:
        unit = defaults.get("curl_unit") or defaults.get("warp_unit") or defaults.get("unit") or "mm"

    zero_value = record.get("curl_zero")
    if zero_value is None:
        zero_value = record.get("zero_value")
    if zero_value is None:
        zero_value = record.get("zero_offset")
    if zero_value is None:
        zero_value = record.get("warp_zero")
    if zero_value is None:
        zero_value = (
            defaults.get("curl_zero")
            or defaults.get("zero_offset")
            or defaults.get("warp_zero")
            or 0.0
        )

    zero_unit = record.get("curl_zero_unit") or record.get("zero_unit")
    if zero_unit is None:
        zero_unit = defaults.get("zero_unit") or unit

    canonical = normalize_warp_to_mm(
        raw_value, unit=unit, zero_value=zero_value, zero_unit=zero_unit
    )
    return canonical, _normalize_unit_text(str(unit))


def canonical_json(obj: Any) -> str:
    return json.dumps(obj, sort_keys=True, separators=(",", ":"), ensure_ascii=False)


def compute_input_digest(
    batch_id: str,
    records: Iterable[Dict[str, Any]],
    reference_sample_ids: Iterable[str],
) -> str:
    """Digest of the *physical* batch content.

    The stream only feeds canonicalised (mm, zero-corrected) values, so the
    same physical batch expressed in cm/um/mil or against a shifted zero has
    the same digest and therefore the same idempotency key / sheet identity.
    """
    digest = hashlib.sha256()
    digest.update(b"cal-batch-v1\n")
    digest.update(str(batch_id or "").encode("utf-8"))
    digest.update(b"\nrefs=")
    digest.update(",".join(sorted(str(r) for r in reference_sample_ids)).encode("utf-8"))
    digest.update(b"\nrecords\n")
    for idx, record in enumerate(records):
        if not isinstance(record, dict):
            raise InvalidCalibrationBatchError(f"Record #{idx} must be a JSON object")
        rid = str(
            record.get("record_id")
            or record.get("folio_id")
            or record.get("volume_id")
            or f"#{idx}"
        )
        fiber = normalize_fiber_name(record.get("paper_fiber") or record.get("fiber") or "")
        reading = extract_warp_reading(record)
        curl_token = f"{reading.curl_mm:.6f}" if reading is not None else "NA"
        brittle = 1 if int(record.get("brittle_rework", record.get("brittle", 0)) or 0) > 0 else 0
        digest.update(f"{rid}|{fiber}|{curl_token}|{brittle}\n".encode("utf-8"))
    return digest.hexdigest()


# ---------------------------------------------------------------------------
# Streaming per-fibre aggregation (O(n) time, O(fibres) memory)
# ---------------------------------------------------------------------------


class _FiberAccumulator:
    __slots__ = (
        "fiber",
        "supported",
        "volume",
        "brittle_count",
        "curl_count",
        "curl_sum",
        "curl_max",
    )

    def __init__(self, fiber: str, supported: bool) -> None:
        self.fiber = fiber
        self.supported = supported
        self.volume = 0
        self.brittle_count = 0
        self.curl_count = 0
        self.curl_sum = 0.0
        self.curl_max = -math.inf

    def add(self, brittle: int, curl_mm: Optional[float]) -> None:
        self.volume += 1
        self.brittle_count += brittle
        if curl_mm is not None and math.isfinite(curl_mm):
            self.curl_count += 1
            self.curl_sum += curl_mm
            if curl_mm > self.curl_max:
                self.curl_max = curl_mm

    @property
    def brittle_rate(self) -> float:
        return (self.brittle_count / self.volume) if self.volume else 0.0

    @property
    def curl_mean(self) -> float:
        return (self.curl_sum / self.curl_count) if self.curl_count else 0.0


def review_records(
    records: Iterable[Dict[str, Any]],
    policy: Optional[CalibrationPolicy] = None,
    batch_defaults: Optional[Dict[str, Any]] = None,
    batch_id: str = "",
    input_digest: Optional[str] = None,
    reference_sample_ids: Optional[Iterable[str]] = None,
    compute_digest: bool = False,
) -> CalibrationReview:
    """Single-pass batch review producing per-fibre verdicts.

    This is the performance-critical path for the 100k-volume rework review:
    records are consumed from an iterator and only one accumulator per fibre is
    retained. ``compute_digest=True`` additionally maintains the canonical
    physical-batch digest in the same pass (same scheme as
    :func:`compute_input_digest`), used by the signing flow.
    """
    pol = policy or CalibrationPolicy()
    accs: Dict[str, _FiberAccumulator] = {}
    unit_variants: Dict[str, int] = {}
    notes: List[str] = []

    norm_warp = normalize_warp_to_mm
    norm_fiber = normalize_fiber_name
    norm_unit_text = _normalize_unit_text
    defaults = batch_defaults or {}
    default_unit = str(
        defaults.get("curl_unit") or defaults.get("warp_unit") or defaults.get("unit") or "mm"
    )
    default_zero = (
        defaults.get("curl_zero")
        or defaults.get("zero_offset")
        or defaults.get("warp_zero")
        or 0.0
    )
    default_zero_unit = defaults.get("zero_unit")

    digest_hasher: Optional[hashlib._Hash] = None
    if input_digest is None and compute_digest:
        digest_hasher = hashlib.sha256()
        digest_hasher.update(b"cal-batch-v1\n")
        digest_hasher.update(str(batch_id or "").encode("utf-8"))
        digest_hasher.update(b"\nrefs=")
        digest_hasher.update(
            ",".join(sorted(str(r) for r in (reference_sample_ids or []))).encode("utf-8")
        )
        digest_hasher.update(b"\nrecords\n")

    total = 0
    total_brittle = 0
    total_curl_count = 0
    total_curl_sum = 0.0
    total_curl_max = -math.inf

    for idx, record in enumerate(records):
        if not isinstance(record, dict):
            raise InvalidCalibrationBatchError(f"Record #{idx} must be a JSON object")
        total += 1
        fiber = norm_fiber(record.get("paper_fiber") or record.get("fiber") or "")
        supported = fiber in ("bamboo", "kozo", "hemp")
        acc = accs.get(fiber)
        if acc is None:
            acc = _FiberAccumulator(fiber, supported)
            accs[fiber] = acc
        rid = None
        if digest_hasher is not None:
            rid = str(
                record.get("record_id")
                or record.get("folio_id")
                or record.get("volume_id")
                or f"#{idx}"
            )

        # Tight single-record warp resolution for the conventional schema;
        # exotic key conventions fall back to the general extractor.
        raw_value = record.get("curl_mm")
        if raw_value is not None:
            unit = record.get("curl_unit")
            if unit is None:
                unit = record.get("warp_unit")
            if unit is None:
                unit = record.get("unit")
            if unit is None:
                unit = default_unit
            zero_value = record.get("curl_zero")
            if zero_value is None:
                zero_value = record.get("zero_value")
            if zero_value is None:
                zero_value = record.get("zero_offset")
            if zero_value is None:
                zero_value = record.get("warp_zero")
            if zero_value is None:
                zero_value = default_zero
            zero_unit = record.get("curl_zero_unit") or record.get("zero_unit")
            if zero_unit is None:
                zero_unit = default_zero_unit or unit
            curl_mm = norm_warp(
                raw_value, unit=unit, zero_value=zero_value, zero_unit=zero_unit
            )
            unit_name = norm_unit_text(str(unit))
        elif record.get("curl") is not None:
            raw_value = record["curl"]
            unit = record.get("curl_unit") or record.get("unit") or default_unit
            zero_value = record.get("curl_zero")
            if zero_value is None:
                zero_value = default_zero
            zero_unit = (
                record.get("curl_zero_unit")
                or record.get("zero_unit")
                or default_zero_unit
                or unit
            )
            curl_mm = norm_warp(
                raw_value, unit=unit, zero_value=zero_value, zero_unit=zero_unit
            )
            unit_name = norm_unit_text(str(unit))
        else:
            generic_warp = resolve_warp_fast(record, batch_defaults)
            if generic_warp is None:
                curl_mm = None
                unit_name = None
            else:
                curl_mm, unit_name = generic_warp

        if curl_mm is not None:
            unit_variants[unit_name] = unit_variants.get(unit_name, 0) + 1
            total_curl_count += 1
            total_curl_sum += curl_mm
            if curl_mm > total_curl_max:
                total_curl_max = curl_mm

        brittle = 1 if int(record.get("brittle_rework", record.get("brittle", 0)) or 0) > 0 else 0
        total_brittle += brittle
        acc.add(brittle, curl_mm)
        if digest_hasher is not None:
            curl_token = f"{curl_mm:.6f}" if curl_mm is not None else "NA"
            digest_hasher.update(
                f"{rid}|{fiber}|{curl_token}|{brittle}\n".encode("utf-8")
            )

    overall_rate = (total_brittle / total) if total else 0.0
    overall_curl_mean = (total_curl_sum / total_curl_count) if total_curl_count else 0.0
    overall_curl_max = total_curl_max if total_curl_count else 0.0
    overall_brittle_pass = overall_rate <= pol.max_brittleness_rework_rate + 1e-12
    overall_curl_pass = (
        total_curl_count == 0 or overall_curl_mean <= pol.max_curl_mm + 1e-9
    )
    overall_pass = overall_brittle_pass and overall_curl_pass

    verdicts: Dict[str, FiberCalibrationVerdict] = {}
    allowed: List[str] = []
    blocked: List[str] = []
    for fiber in sorted(accs):
        acc = accs[fiber]
        rate = acc.brittle_rate
        curl_mean = acc.curl_mean
        curl_max = acc.curl_max if acc.curl_count else 0.0
        share = (acc.brittle_count / total_brittle) if total_brittle > 0 else 0.0
        ratio = (rate / overall_rate) if overall_rate > 0 else (float("inf") if acc.brittle_count else 0.0)

        cap_rate = pol.fiber_rate_cap(fiber) if acc.supported else pol.max_brittleness_rework_rate
        cap_curl = pol.fiber_curl_cap(fiber) if acc.supported else pol.max_curl_mm
        brittle_pass = rate <= cap_rate + 1e-12
        curl_pass = acc.curl_count == 0 or curl_mean <= cap_curl + 1e-9

        reasons: List[str] = []
        if not acc.supported:
            reasons.append(f"UNSUPPORTED_PAPER_FIBER({fiber!r})")
        if not brittle_pass:
            reasons.append(
                f"FIBER_BRITTLE_RATE_BREACH({fiber}:{rate:.4f}>{cap_rate:.4f},n={acc.volume})"
            )
        concentrated = (
            acc.brittle_count >= pol.min_concentrated_reworks
            and rate > pol.max_brittleness_rework_rate + 1e-12
            and (
                share >= pol.concentration_share_threshold
                or (math.isfinite(ratio) and ratio >= pol.rate_ratio_vs_overall)
            )
        )
        if concentrated:
            reasons.append(
                f"FIBER_CONCENTRATED_CRACKING({fiber}:share={share:.3f},"
                f"rate_ratio={ratio:.2f},brittle={acc.brittle_count})"
            )
        if not curl_pass:
            reasons.append(
                f"FIBER_CURL_MM_BREACH({fiber}:mean={curl_mean:.4f}>{cap_curl:.4f})"
            )

        mountable = len(reasons) == 0
        note = ""
        if acc.volume < pol.min_fiber_volume:
            note = "LOW_VOLUME_EVIDENCE_DECIDED_WITHOUT_RETEST"
            if pol.never_require_retest:
                notes.append(f"{fiber}: only {acc.volume} folios; verdict issued without retest")
        if acc.curl_count < acc.volume:
            note = (note + ";" if note else "") + "PARTIAL_WARP_MEASUREMENTS"

        verdict = FiberCalibrationVerdict(
            paper_fiber=fiber,
            supported_fiber=acc.supported,
            volume=acc.volume,
            brittle_count=acc.brittle_count,
            brittle_rate=round(rate, 6),
            curl_observation_count=acc.curl_count,
            curl_mean_mm=round(curl_mean, 6),
            curl_max_mm=round(curl_max, 6),
            brittle_within_cap=brittle_pass,
            curl_within_cap=curl_pass,
            concentration_share=round(share, 6),
            rate_ratio_vs_overall=(round(ratio, 4) if math.isfinite(ratio) else 9999.0),
            mountable=mountable,
            decision=FIBER_DECISION_ALLOWED if mountable else FIBER_DECISION_BLOCKED,
            reason_codes=tuple(reasons),
            evidence_note=note,
        )
        verdicts[fiber] = verdict
        (allowed if mountable else blocked).append(fiber)

    if input_digest is not None:
        digest = input_digest
    elif digest_hasher is not None:
        digest = digest_hasher.hexdigest()
    else:  # pragma: no cover - defensive
        digest = ""
    return CalibrationReview(
        batch_id=batch_id,
        input_digest=digest,
        policy_digest=pol.digest(),
        total_records=total,
        normalized_warp_count=sum(unit_variants.values()),
        unit_variants=dict(sorted(unit_variants.items())),
        overall_volume=total,
        overall_brittle_count=total_brittle,
        overall_brittle_rate=round(overall_rate, 6),
        overall_curl_mean_mm=round(overall_curl_mean, 6),
        overall_curl_max_mm=round(overall_curl_max, 6),
        overall_brittle_within_cap=overall_brittle_pass,
        overall_curl_within_cap=overall_curl_pass,
        overall_within_limits=overall_pass,
        fiber_verdicts=verdicts,
        allowed_fibers=tuple(sorted(allowed)),
        blocked_fibers=tuple(sorted(blocked)),
        normalization_notes=tuple(notes),
    )


def evaluate_calibration_batch(
    batch: Dict[str, Any],
    policy: Optional[CalibrationPolicy] = None,
) -> CalibrationReview:
    """Validate a batch payload and run the pure review (no persistence)."""
    if not isinstance(batch, dict):
        raise InvalidCalibrationBatchError("Calibration batch must be a JSON object")
    records = batch.get("records", batch.get("volumes", batch.get("items")))
    if records is None:
        raise InvalidCalibrationBatchError("Batch must contain 'records' (or 'volumes'/'items')")
    if not isinstance(records, (list, tuple)):
        raise InvalidCalibrationBatchError("Batch records must be a list")
    batch_id = str(batch.get("batch_id") or batch.get("batch") or "").strip()
    ref_ids = _reference_ids_from_batch(batch)
    review = review_records(
        records,
        policy=policy,
        batch_defaults=batch,
        batch_id=batch_id,
        reference_sample_ids=ref_ids,
        compute_digest=True,
    )
    if not batch_id:
        review = replace(review, batch_id=f"BATCH-{review.input_digest[:12]}")
    return review


def _reference_ids_from_batch(batch: Dict[str, Any]) -> List[str]:
    ids = [str(x) for x in batch.get("reference_sample_ids", []) if str(x)]
    for item in batch.get("reference_samples", []) or []:
        if isinstance(item, dict) and item.get("sample_id"):
            ids.append(str(item["sample_id"]))
        elif isinstance(item, str):
            ids.append(item)
    # de-duplicate preserving order
    seen = set()
    unique: List[str] = []
    for rid in ids:
        if rid not in seen:
            seen.add(rid)
            unique.append(rid)
    return unique


# ---------------------------------------------------------------------------
# Sheet content hashing / (de)serialisation
# ---------------------------------------------------------------------------


def sheet_content_dict(sheet: CalibrationSheet) -> Dict[str, Any]:
    """Deterministic signed content; excludes volatile status/timestamps."""
    return {
        "sheet_id": sheet.sheet_id,
        "idempotency_key": sheet.idempotency_key,
        "batch_id": sheet.batch_id,
        "input_digest": sheet.input_digest,
        "policy_digest": sheet.policy_digest,
        "recipe_id": sheet.recipe_id,
        "reference_sample_ids": list(sheet.reference_sample_ids),
        "release_decision": sheet.release_decision,
        # NOTE: ``usable_for_mounting`` is the *current lifecycle* flag (flipped
        # to False on reference-withdrawal revocation) and is derived from
        # ``overall_within_limits`` at signing; it is deliberately excluded
        # from the signed content hash so a revocation keeps the original
        # signature verifiable while status/audit events carry the transition.
        "overall_volume": sheet.overall_volume,
        "overall_brittle_count": sheet.overall_brittle_count,
        "overall_brittle_rate": sheet.overall_brittle_rate,
        "overall_curl_mean_mm": sheet.overall_curl_mean_mm,
        "overall_within_limits": sheet.overall_within_limits,
        "allowed_fibers": list(sheet.allowed_fibers),
        "blocked_fibers": list(sheet.blocked_fibers),
        "fiber_verdicts": {
            fiber: asdict(verdict) for fiber, verdict in sorted(sheet.fiber_verdicts.items())
        },
        "unit_variants": dict(sorted(sheet.unit_variants.items())),
    }


def compute_sheet_hash(sheet: CalibrationSheet) -> str:
    return hashlib.sha256(canonical_json(sheet_content_dict(sheet)).encode("utf-8")).hexdigest()


def sheet_from_dict(data: Dict[str, Any]) -> CalibrationSheet:
    verdicts_raw = data.get("fiber_verdicts", {}) or {}
    verdicts: Dict[str, FiberCalibrationVerdict] = {}
    for fiber, vd in verdicts_raw.items():
        if isinstance(vd, FiberCalibrationVerdict):
            verdicts[fiber] = vd
        else:
            verdicts[fiber] = FiberCalibrationVerdict(
                paper_fiber=str(vd["paper_fiber"]),
                supported_fiber=bool(vd.get("supported_fiber", True)),
                volume=int(vd["volume"]),
                brittle_count=int(vd["brittle_count"]),
                brittle_rate=float(vd["brittle_rate"]),
                curl_observation_count=int(vd.get("curl_observation_count", 0)),
                curl_mean_mm=float(vd["curl_mean_mm"]),
                curl_max_mm=float(vd.get("curl_max_mm", 0.0)),
                brittle_within_cap=bool(vd["brittle_within_cap"]),
                curl_within_cap=bool(vd["curl_within_cap"]),
                concentration_share=float(vd.get("concentration_share", 0.0)),
                rate_ratio_vs_overall=float(vd.get("rate_ratio_vs_overall", 0.0)),
                mountable=bool(vd["mountable"]),
                decision=str(vd["decision"]),
                reason_codes=tuple(vd.get("reason_codes", ())),
                evidence_note=str(vd.get("evidence_note", "")),
            )
    return CalibrationSheet(
        sheet_id=str(data["sheet_id"]),
        idempotency_key=str(data["idempotency_key"]),
        batch_id=str(data["batch_id"]),
        input_digest=str(data["input_digest"]),
        policy_digest=str(data["policy_digest"]),
        recipe_id=str(data["recipe_id"]),
        reference_sample_ids=tuple(data.get("reference_sample_ids", ())),
        status=str(data.get("status", SHEET_STATUS_ISSUED)),
        release_decision=str(data["release_decision"]),
        usable_for_mounting=bool(data["usable_for_mounting"]),
        overall_volume=int(data["overall_volume"]),
        overall_brittle_count=int(data["overall_brittle_count"]),
        overall_brittle_rate=float(data["overall_brittle_rate"]),
        overall_curl_mean_mm=float(data["overall_curl_mean_mm"]),
        overall_within_limits=bool(data["overall_within_limits"]),
        allowed_fibers=tuple(data.get("allowed_fibers", ())),
        blocked_fibers=tuple(data.get("blocked_fibers", ())),
        fiber_verdicts=verdicts,
        unit_variants=dict(data.get("unit_variants", {})),
        sheet_hash=str(data["sheet_hash"]),
        issued_utc=str(data["issued_utc"]),
        revoked_utc=data.get("revoked_utc"),
        revoke_reason=str(data.get("revoke_reason", "")),
    )


# ---------------------------------------------------------------------------
# Service facade
# ---------------------------------------------------------------------------


class PasteCalibrationService:
    """Issues and manages paste calibration sheets for rework batches."""

    def __init__(
        self,
        db_path: Optional[str] = None,
        ledger: Any = None,
        policy: Optional[CalibrationPolicy] = None,
        clock: Any = None,
    ) -> None:
        self.store = CalibrationStore(db_path)
        self.ledger = ledger
        self.policy = policy or CalibrationPolicy()
        self._clock = clock or utc_now_iso

    # ---------------------------------------------------------- reference data
    def seed_reference_samples(self, samples: Iterable[Dict[str, Any]]) -> List[ReferenceSample]:
        seeded: List[ReferenceSample] = []
        for item in samples or []:
            sample_id = str(item["sample_id"])
            if self.store.get_reference_sample(sample_id) is not None:
                continue  # never overwrite a lifecycle transition such as withdrawal
            sample = ReferenceSample(
                sample_id=sample_id,
                label=str(item.get("label", "")),
                status=str(item.get("status", "ACTIVE")),
                metadata=dict(item.get("metadata", {})),
            )
            self.store.upsert_reference_sample(sample)
            self.store.append_event(
                EVENT_REFERENCE_REGISTERED,
                {"sample_id": sample_id, "seeded": True},
                sheet_id=None,
                key=None,
            )
            seeded.append(sample)
        return seeded

    def register_reference_sample(
        self,
        sample_id: str,
        label: str = "",
        status: str = "ACTIVE",
        metadata: Optional[Dict[str, Any]] = None,
    ) -> ReferenceSample:
        sample = ReferenceSample(
            sample_id=str(sample_id),
            label=label,
            status=str(status),
            metadata=dict(metadata or {}),
        )
        self.store.upsert_reference_sample(sample)
        self.store.append_event(
            EVENT_REFERENCE_REGISTERED,
            {"sample_id": sample.sample_id, "label": label, "status": sample.status},
        )
        return sample

    def list_reference_samples(self) -> List[ReferenceSample]:
        return self.store.list_reference_samples()

    def withdraw_reference_sample(self, sample_id: str, reason: str = "") -> Dict[str, Any]:
        """Withdraw a control sample and immediately revoke dependent sheets."""
        sample = self.store.get_reference_sample(str(sample_id))
        if sample is None:
            raise KeyError(f"Unknown reference sample: {sample_id}")

        if not sample.active:
            revoked_ids = [
                row["sheet_id"]
                for row in self.store.list_sheet_rows()
                if row["status"] == SHEET_STATUS_REVOKED
                and sample_id in sheet_from_dict(json.loads(row["sheet_json"])).reference_sample_ids
            ]
            return {
                "sample": asdict(sample),
                "already_withdrawn": True,
                "revoked_sheet_ids": revoked_ids,
                "revoked_count": len(revoked_ids),
            }

        ts = self._clock()
        updated = self.store.mark_reference_withdrawn(str(sample_id), reason or "manual_withdrawal", ts)
        assert updated is not None

        revoked_sheet_ids: List[str] = []
        for row in self.store.list_sheet_rows(status=SHEET_STATUS_ISSUED):
            sheet = sheet_from_dict(json.loads(row["sheet_json"]))
            if str(sample_id) not in sheet.reference_sample_ids:
                continue
            reason_text = f"REFERENCE_SAMPLE_WITHDRAWN:{sample_id}"
            if reason:
                reason_text = f"{reason_text}:{reason}"
            revoked_dict = asdict(sheet)
            revoked_dict.update(
                {
                    "status": SHEET_STATUS_REVOKED,
                    "usable_for_mounting": False,
                    "revoked_utc": ts,
                    "revoke_reason": reason_text,
                }
            )
            revoked_json = canonical_json(revoked_dict)
            self.store.update_sheet_status(
                sheet.sheet_id,
                SHEET_STATUS_REVOKED,
                revoked_json,
                ts,
                reason_text,
            )
            event_id = self.store.append_event(
                EVENT_SHEET_REVOKED,
                {
                    "sheet_id": sheet.sheet_id,
                    "batch_id": sheet.batch_id,
                    "reference_sample_id": str(sample_id),
                    "reason": reason_text,
                },
                sheet_id=sheet.sheet_id,
                key=sheet.idempotency_key,
            )
            ledger_seq = None
            if self.ledger is not None:
                entry = self.ledger.record_calibration_sheet_revoked(revoked_dict, reason_text)
                ledger_seq = entry.seq_no
            revoked_sheet_ids.append(sheet.sheet_id)

        self.store.append_event(
            EVENT_REFERENCE_WITHDRAWN,
            {
                "sample_id": str(sample_id),
                "reason": reason,
                "revoked_sheet_ids": revoked_sheet_ids,
            },
        )
        return {
            "sample": asdict(updated),
            "already_withdrawn": False,
            "revoked_sheet_ids": revoked_sheet_ids,
            "revoked_count": len(revoked_sheet_ids),
        }

    # ----------------------------------------------------------------- review
    def review_batch(self, batch: Dict[str, Any]) -> CalibrationReview:
        return evaluate_calibration_batch(batch, policy=self.policy)

    # ----------------------------------------------------------------- issuing
    def _ensure_references(self, batch: Dict[str, Any]) -> List[ReferenceSample]:
        inline = batch.get("reference_samples", []) or []
        inline_by_id: Dict[str, Dict[str, Any]] = {}
        for item in inline:
            if isinstance(item, dict) and item.get("sample_id"):
                inline_by_id[str(item["sample_id"])] = item
            elif isinstance(item, str):
                inline_by_id[item] = {"sample_id": item}

        ids = _reference_ids_from_batch(batch)
        resolved: List[ReferenceSample] = []
        for rid in ids:
            existing = self.store.get_reference_sample(rid)
            if existing is None and rid in inline_by_id:
                item = inline_by_id[rid]
                existing = ReferenceSample(
                    sample_id=rid,
                    label=str(item.get("label", "")),
                    status=str(item.get("status", "ACTIVE")),
                    metadata=dict(item.get("metadata", {})),
                )
                self.store.upsert_reference_sample(existing)
                self.store.append_event(
                    EVENT_REFERENCE_REGISTERED,
                    {"sample_id": rid, "inline": True},
                )
            if existing is None:
                raise UnknownReferenceSampleError(
                    f"Calibration sheet references unknown control sample {rid!r}; "
                    "register it or include it in 'reference_samples'"
                )
            if not existing.active:
                raise ReferenceSampleWithdrawnError(
                    f"Reference sample {rid!r} was withdrawn at {existing.withdrawn_utc}; "
                    "no calibration sheet may be signed from it"
                )
            resolved.append(existing)
        return resolved

    def _build_sheet(
        self,
        batch: Dict[str, Any],
        review: CalibrationReview,
        ref_ids: List[str],
        key: str,
        issued_utc: str,
    ) -> CalibrationSheet:
        recipe_id = str(batch.get("recipe_id") or self.policy.default_recipe_id)
        sheet_id = f"CS-{review.batch_id}-{review.input_digest[:12]}"
        usable = review.overall_within_limits
        sheet = CalibrationSheet(
            sheet_id=sheet_id,
            idempotency_key=key,
            batch_id=review.batch_id,
            input_digest=review.input_digest,
            policy_digest=review.policy_digest,
            recipe_id=recipe_id,
            reference_sample_ids=tuple(ref_ids),
            status=SHEET_STATUS_ISSUED,
            release_decision=(
                RELEASE_FOR_MOUNTING if review.overall_within_limits else RELEASE_BATCH_HOLD
            ),
            usable_for_mounting=usable,
            overall_volume=review.overall_volume,
            overall_brittle_count=review.overall_brittle_count,
            overall_brittle_rate=review.overall_brittle_rate,
            overall_curl_mean_mm=review.overall_curl_mean_mm,
            overall_within_limits=review.overall_within_limits,
            allowed_fibers=review.allowed_fibers,
            blocked_fibers=review.blocked_fibers,
            fiber_verdicts=review.fiber_verdicts,
            unit_variants=review.unit_variants,
            sheet_hash="",
            issued_utc=issued_utc,
        )
        return CalibrationSheet(**{**asdict(sheet), "sheet_hash": compute_sheet_hash(sheet)})

    def issue_sheet(
        self,
        batch: Dict[str, Any],
        idempotency_key: Optional[str] = None,
        _crash_point: Optional[str] = None,
    ) -> CalibrationIssueReceipt:
        """Sign (or replay) the calibration sheet for a batch.

        Idempotency key defaults to the canonical physical-batch digest, so
        re-running the same batch after an interruption returns the stored
        sheet and never appends a second issuance.
        """
        review = self.review_batch(batch)
        ref_ids = _reference_ids_from_batch(batch)
        key = idempotency_key or f"CALKEY-{review.input_digest}"

        existing_row = self.store.get_sheet_row_by_key(key)
        if existing_row is not None:
            sheet = sheet_from_dict(json.loads(existing_row["sheet_json"]))
            return CalibrationIssueReceipt(
                sheet=sheet,
                replayed=True,
                deduplicated=True,
                recovered=False,
                ledger_seq_no=self._ledger_seq_for_sheet(sheet.sheet_id),
                audit_event_id=None,
            )

        self._ensure_references(batch)
        intent = self.store.upsert_intent(key, review.batch_id, canonical_json(batch))
        if _crash_point == "after_intent":
            raise IssuanceInterruptedError(
                f"Simulated interruption after writing intent {key} (attempts={intent['attempts']})"
            )

        sheet = self._build_sheet(batch, review, ref_ids, key, self._clock())
        sheet_dict = asdict(sheet)
        sheet_json = canonical_json(sheet_dict)
        try:
            self.store.commit_sheet_issuance(sheet_dict, sheet_json, key)
        except _DuplicateSheetError:
            # A concurrent/duplicate signing already committed this key: replay
            # the durable sheet instead of surfacing a uniqueness failure.
            existing_row = self.store.get_sheet_row_by_key(key)
            if existing_row is not None:
                existing_sheet = sheet_from_dict(json.loads(existing_row["sheet_json"]))
                return CalibrationIssueReceipt(
                    sheet=existing_sheet,
                    replayed=True,
                    deduplicated=True,
                    recovered=False,
                    ledger_seq_no=self._ledger_seq_for_sheet(existing_sheet.sheet_id),
                    audit_event_id=None,
                )
            raise

        if _crash_point == "after_commit":
            raise IssuanceInterruptedError(
                f"Simulated interruption after durable sheet commit {sheet.sheet_id}"
            )

        event_id = self.store.append_event(
            EVENT_SHEET_ISSUED,
            {
                "sheet_id": sheet.sheet_id,
                "batch_id": sheet.batch_id,
                "input_digest": sheet.input_digest,
                "sheet_hash": sheet.sheet_hash,
                "allowed_fibers": list(sheet.allowed_fibers),
                "blocked_fibers": list(sheet.blocked_fibers),
                "recovered": False,
            },
            sheet_id=sheet.sheet_id,
            key=key,
        )
        ledger_seq = None
        if self.ledger is not None:
            entry = self.ledger.record_calibration_sheet_issued(sheet_dict)
            ledger_seq = entry.seq_no
        return CalibrationIssueReceipt(
            sheet=sheet,
            replayed=False,
            deduplicated=False,
            recovered=False,
            ledger_seq_no=ledger_seq,
            audit_event_id=event_id,
        )

    def _ledger_seq_for_sheet(self, sheet_id: str) -> Optional[int]:
        if self.ledger is None:
            return None
        for entry in getattr(self.ledger, "entries", []):
            if entry.event_type == EVENT_SHEET_ISSUED and entry.request_id == sheet_id:
                return entry.seq_no
        return None

    def recover_pending_issuances(self) -> List[CalibrationIssueReceipt]:
        """Resume interrupted signing: finish journaled intents without duplicates."""
        receipts: List[CalibrationIssueReceipt] = []
        for intent in self.store.list_pending_intents():
            key = str(intent["idempotency_key"])
            batch = json.loads(str(intent["batch_json"]))

            existing_row = self.store.get_sheet_row_by_key(key)
            if existing_row is not None:
                sheet = sheet_from_dict(json.loads(existing_row["sheet_json"]))
                self.store.mark_intent_committed(key, sheet.sheet_id)
                event_id = self.store.append_event(
                    EVENT_ISSUANCE_RECOVERED,
                    {"sheet_id": sheet.sheet_id, "key": key, "mode": "commit_exists"},
                    sheet_id=sheet.sheet_id,
                    key=key,
                )
                ledger_seq = None
                if self.ledger is not None and self._ledger_seq_for_sheet(sheet.sheet_id) is None:
                    entry = self.ledger.record_calibration_sheet_issued(asdict(sheet))
                    ledger_seq = entry.seq_no
                receipts.append(
                    CalibrationIssueReceipt(
                        sheet=sheet,
                        replayed=True,
                        deduplicated=True,
                        recovered=True,
                        ledger_seq_no=ledger_seq,
                        audit_event_id=event_id,
                    )
                )
                continue

            # Intent without a sheet: complete the one-shot signing now.
            review = self.review_batch(batch)
            ref_ids = _reference_ids_from_batch(batch)
            self._ensure_references(batch)
            sheet = self._build_sheet(batch, review, ref_ids, key, self._clock())
            sheet_dict = asdict(sheet)
            self.store.commit_sheet_issuance(sheet_dict, canonical_json(sheet_dict), key)
            event_id = self.store.append_event(
                EVENT_ISSUANCE_RECOVERED,
                {"sheet_id": sheet.sheet_id, "key": key, "mode": "rebuilt"},
                sheet_id=sheet.sheet_id,
                key=key,
            )
            ledger_seq = None
            if self.ledger is not None:
                entry = self.ledger.record_calibration_sheet_issued(sheet_dict)
                ledger_seq = entry.seq_no
            receipts.append(
                CalibrationIssueReceipt(
                    sheet=sheet,
                    replayed=False,
                    deduplicated=False,
                    recovered=True,
                    ledger_seq_no=ledger_seq,
                    audit_event_id=event_id,
                )
            )
        return receipts

    # ----------------------------------------------------------------- queries
    def get_sheet(self, sheet_id: str) -> CalibrationSheet:
        row = self.store.get_sheet_row(sheet_id)
        if row is None:
            raise CalibrationSheetNotFoundError(f"Calibration sheet not found: {sheet_id}")
        return sheet_from_dict(json.loads(row["sheet_json"]))

    def get_sheet_by_key(self, key: str) -> CalibrationSheet:
        row = self.store.get_sheet_row_by_key(key)
        if row is None:
            raise CalibrationSheetNotFoundError(f"Calibration sheet not found for key: {key}")
        return sheet_from_dict(json.loads(row["sheet_json"]))

    def list_sheets(self, status: Optional[str] = None) -> List[CalibrationSheet]:
        return [sheet_from_dict(json.loads(row["sheet_json"])) for row in self.store.list_sheet_rows(status=status)]

    def verify_sheet_integrity(self, sheet_id: str) -> Dict[str, Any]:
        sheet = self.get_sheet(sheet_id)
        recomputed = compute_sheet_hash(sheet)
        valid = recomputed == sheet.sheet_hash
        return {
            "sheet_id": sheet_id,
            "valid": valid,
            "stored_hash": sheet.sheet_hash,
            "recomputed_hash": recomputed,
            "status": sheet.status,
        }

    def export_sheet_atomic(self, sheet_id: str, output_path: str) -> Dict[str, Any]:
        """Write the calibration sheet document to JSON atomically (fsync + replace)."""
        import os
        import tempfile

        target = Path(output_path)
        target.parent.mkdir(parents=True, exist_ok=True)
        sheet = self.get_sheet(sheet_id)
        doc = {
            "document_type": "PASTE_CALIBRATION_SHEET",
            "schema_version": "cal-sheet-v1",
            "sheet": asdict(sheet),
            "integrity": self.verify_sheet_integrity(sheet_id),
        }
        encoded = canonical_json(doc).encode("utf-8")
        fd, tmp_name = tempfile.mkstemp(prefix=".cal-sheet-", suffix=".tmp", dir=str(target.parent))
        try:
            with os.fdopen(fd, "wb") as handle:
                handle.write(encoded)
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(tmp_name, target)
        except Exception:
            if os.path.exists(tmp_name):
                os.unlink(tmp_name)
            raise
        return {
            "export_path": str(target),
            "bytes_written": len(encoded),
            "sheet_id": sheet_id,
            "sheet_hash": sheet.sheet_hash,
            "status": sheet.status,
            "chain_or_hash_valid": doc["integrity"]["valid"],
        }

    def mounting_gate(self, sheet_id: str, paper_fiber: str) -> Dict[str, Any]:
        """Operational gate used by the workshop before 托裱 one paper fibre."""
        sheet = self.get_sheet(sheet_id)
        fiber = normalize_fiber_name(paper_fiber)
        verdict = sheet.fiber_verdicts.get(fiber)

        if sheet.status == SHEET_STATUS_REVOKED:
            return {
                "sheet_id": sheet.sheet_id,
                "batch_id": sheet.batch_id,
                "paper_fiber": fiber,
                "allowed": False,
                "decision": FIBER_DECISION_BLOCKED,
                "reason_code": "SHEET_REVOKED_REFERENCE_SAMPLE_WITHDRAWN",
                "reason": sheet.revoke_reason,
                "recipe_id": sheet.recipe_id,
                "sheet_status": sheet.status,
            }
        if sheet.release_decision != RELEASE_FOR_MOUNTING or not sheet.usable_for_mounting:
            return {
                "sheet_id": sheet.sheet_id,
                "batch_id": sheet.batch_id,
                "paper_fiber": fiber,
                "allowed": False,
                "decision": FIBER_DECISION_BLOCKED,
                "reason_code": "BATCH_OVERALL_HOLD",
                "reason": "Batch aggregate guardrail did not pass; sheet not cleared for mounting",
                "recipe_id": sheet.recipe_id,
                "sheet_status": sheet.status,
            }
        if verdict is None:
            return {
                "sheet_id": sheet.sheet_id,
                "batch_id": sheet.batch_id,
                "paper_fiber": fiber,
                "allowed": False,
                "decision": FIBER_DECISION_BLOCKED,
                "reason_code": "FIBER_NOT_COVERED_BY_SHEET",
                "reason": f"No calibration evidence for paper fibre {fiber!r}",
                "recipe_id": sheet.recipe_id,
                "sheet_status": sheet.status,
            }
        if not verdict.mountable:
            return {
                "sheet_id": sheet.sheet_id,
                "batch_id": sheet.batch_id,
                "paper_fiber": fiber,
                "allowed": False,
                "decision": FIBER_DECISION_BLOCKED,
                "reason_code": "FIBER_GUARDRAIL_BLOCK",
                "reason": "; ".join(verdict.reason_codes),
                "recipe_id": sheet.recipe_id,
                "sheet_status": sheet.status,
                "fiber_verdict": asdict(verdict),
            }
        return {
            "sheet_id": sheet.sheet_id,
            "batch_id": sheet.batch_id,
            "paper_fiber": fiber,
            "allowed": True,
            "decision": FIBER_DECISION_ALLOWED,
            "reason_code": "FIBER_WITHIN_CALIBRATED_LIMITS",
            "reason": verdict.evidence_note or "Per-fibre metrics within calibrated limits",
            "recipe_id": sheet.recipe_id,
            "sheet_status": sheet.status,
            "fiber_verdict": asdict(verdict),
        }

    def require_mountable(self, sheet_id: str, paper_fiber: str) -> Dict[str, Any]:
        gate = self.mounting_gate(sheet_id, paper_fiber)
        if not gate["allowed"]:
            if gate["reason_code"] == "SHEET_REVOKED_REFERENCE_SAMPLE_WITHDRAWN":
                raise CalibrationSheetRevokedError(gate["reason"])
            raise CalibrationError(f"Mounting not allowed: {gate['reason_code']}")
        return gate


# Backwards/alias naming for callers expecting a "SheetService" class name.
CalibrationSheetService = PasteCalibrationService
CalibrationService = PasteCalibrationService
CalibrationSheetIssuer = PasteCalibrationService
CalibrationSheetManager = PasteCalibrationService
CalibrationSheetBuilder = PasteCalibrationService
