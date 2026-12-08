import hashlib
import math
import re
import unicodedata
from typing import Any, Dict, Iterable, List, Optional, Tuple

from .contracts import (
    ALLOWED_FIBERS,
    FIBER_ALIASES,
    ConserveRequest,
    LayerHashToken,
    NormalizedConserveProfile,
    RequestValidationIssue,
    RoutingNormalizationResult,
)

ZERO_WIDTH_RE = re.compile(r"[\ufeff\u200b\u200c\u200d\u2060\u00ad]")
CONTROL_RE = re.compile(r"[\x00-\x1f\x7f-\x9f]")
NUMERIC_EXTRACT_RE = re.compile(r"^[+-]?(?:\d+(?:\.\d+)?|\.\d+)$")


def _strip_pictographs(text: str) -> Tuple[str, bool]:
    kept: List[str] = []
    removed = False
    for ch in text:
        code = ord(ch)
        cat = unicodedata.category(ch)
        if cat == "So" or code >= 0x1F000:
            removed = True
            continue
        kept.append(ch)
    return "".join(kept), removed


def clean_conservation_text(raw: Any, field_name: str, issues: List[RequestValidationIssue]) -> Tuple[str, bool]:
    if raw is None:
        return "", False
    original = str(raw)
    step = original.replace("\u00a0", " ")
    step = ZERO_WIDTH_RE.sub("", step)
    step = CONTROL_RE.sub("", step)
    step, had_emoji = _strip_pictographs(step)
    normalized = unicodedata.normalize("NFKC", step).strip()
    dirty = (normalized != original.strip()) or had_emoji or (ZERO_WIDTH_RE.search(original) is not None)
    if dirty:
        issues.append(
            RequestValidationIssue(
                field_name=field_name,
                code="SANITIZED_DIRTY_INPUT",
                severity="WARN",
                detail=f"Normalized encoding or invisible characters in {field_name}",
            )
        )
    return normalized, dirty


def parse_clean_float(
    raw: Any,
    field_name: str,
    issues: List[RequestValidationIssue],
    strip_percent: bool = False,
) -> Tuple[Optional[float], bool]:
    if isinstance(raw, bool):
        issues.append(RequestValidationIssue(field_name, "INVALID_BOOLEAN", "ERROR", "Boolean not valid as scalar"))
        return None, True
    if isinstance(raw, (int, float)):
        val = float(raw)
        if not math.isfinite(val):
            issues.append(RequestValidationIssue(field_name, "NON_FINITE_NUMBER", "ERROR", "Value must be finite"))
            return None, True
        return val, False
    cleaned, dirty = clean_conservation_text(raw, field_name, issues)
    if not cleaned:
        issues.append(RequestValidationIssue(field_name, "MISSING_VALUE", "ERROR", f"{field_name} is empty"))
        return None, True
    if strip_percent and cleaned.endswith("%"):
        cleaned = cleaned[:-1].strip()
        dirty = True
    if cleaned.lower() in {"nan", "inf", "-inf", "+inf", "infinity"}:
        issues.append(RequestValidationIssue(field_name, "NON_FINITE_NUMBER", "ERROR", f"{field_name} is {cleaned}"))
        return None, True
    if not NUMERIC_EXTRACT_RE.match(cleaned):
        issues.append(RequestValidationIssue(field_name, "MALFORMED_NUMBER", "ERROR", f"Cannot parse {cleaned!r}"))
        return None, True
    val = float(cleaned)
    if not math.isfinite(val):
        issues.append(RequestValidationIssue(field_name, "NON_FINITE_NUMBER", "ERROR", "Parsed float is non-finite"))
        return None, True
    return val, dirty


class FolioReqRouterService:
    """Normalizes conservation requests and computes SHA-256 orthogonal layer tokens."""

    def __init__(self, default_total_slots: int = 1000) -> None:
        if default_total_slots <= 0:
            raise ValueError("default_total_slots must be positive")
        self.default_total_slots = default_total_slots

    def compute_layer_token(
        self,
        subject_key: str,
        layer_id: str,
        salt: str = "",
        total_slots: Optional[int] = None,
    ) -> LayerHashToken:
        slots = total_slots or self.default_total_slots
        if slots <= 0:
            raise ValueError("total_slots must be positive")
        payload = f"{layer_id}|{salt}|{subject_key}".encode("utf-8")
        digest = hashlib.sha256(payload).hexdigest()
        slot_int = int(digest[:16], 16)
        slot_index = slot_int % slots
        arm_int = int(digest[16:32], 16)
        arm_fraction = (arm_int % 10000) / 10000.0
        return LayerHashToken(
            layer_id=layer_id,
            subject_key=subject_key,
            slot_index=slot_index,
            total_slots=slots,
            arm_fraction=round(arm_fraction, 6),
            digest_hex=digest,
        )

    def normalize_and_hash(
        self,
        req: ConserveRequest,
        layers: Optional[Iterable[Dict[str, Any]]] = None,
    ) -> RoutingNormalizationResult:
        issues: List[RequestValidationIssue] = []
        dirty_fields: List[str] = []

        req_id, d1 = clean_conservation_text(req.request_id, "request_id", issues)
        restorer_id, d2 = clean_conservation_text(req.restorer_id, "restorer_id", issues)
        folio_batch, d3 = clean_conservation_text(req.folio_batch, "folio_batch", issues)
        fiber_raw, d4 = clean_conservation_text(req.paper_fiber, "paper_fiber", issues)
        note_clean, d5 = clean_conservation_text(req.note, "note", issues)

        for fname, flag in (
            ("request_id", d1),
            ("restorer_id", d2),
            ("folio_batch", d3),
            ("paper_fiber", d4),
            ("note", d5),
        ):
            if flag:
                dirty_fields.append(fname)

        if not req_id:
            issues.append(RequestValidationIssue("request_id", "EMPTY_REQUEST_ID", "ERROR", "request_id is required"))
        if not restorer_id:
            issues.append(RequestValidationIssue("restorer_id", "EMPTY_RESTORER_ID", "ERROR", "restorer_id is required"))
        if not folio_batch:
            issues.append(RequestValidationIssue("folio_batch", "EMPTY_FOLIO_BATCH", "ERROR", "folio_batch is required"))

        fiber_key = fiber_raw.lower()
        paper_fiber = FIBER_ALIASES.get(fiber_key, "")
        if paper_fiber not in ALLOWED_FIBERS:
            issues.append(
                RequestValidationIssue(
                    "paper_fiber",
                    "UNSUPPORTED_FIBER",
                    "ERROR",
                    f"Unsupported paper_fiber {fiber_raw!r}; expected one of {ALLOWED_FIBERS}",
                )
            )

        leaf_gsm, g_dirty = parse_clean_float(req.leaf_gsm, "leaf_gsm", issues)
        starch_pct, s_dirty = parse_clean_float(req.starch_pct, "starch_pct", issues, strip_percent=True)
        alum_ratio, a_dirty = parse_clean_float(req.alum_ratio, "alum_ratio", issues)
        ambient_rh, r_dirty = parse_clean_float(req.ambient_rh_pct, "ambient_rh_pct", issues, strip_percent=True)

        for fname, flag in (
            ("leaf_gsm", g_dirty),
            ("starch_pct", s_dirty),
            ("alum_ratio", a_dirty),
            ("ambient_rh_pct", r_dirty),
        ):
            if flag and fname not in dirty_fields:
                dirty_fields.append(fname)

        if leaf_gsm is not None and not (5.0 <= leaf_gsm <= 300.0):
            issues.append(RequestValidationIssue("leaf_gsm", "GSM_OUT_OF_RANGE", "ERROR", f"leaf_gsm={leaf_gsm} outside [5, 300]"))
        if starch_pct is not None and not (1.0 <= starch_pct <= 40.0):
            issues.append(RequestValidationIssue("starch_pct", "STARCH_OUT_OF_RANGE", "ERROR", f"starch_pct={starch_pct} outside [1, 40]"))
        if alum_ratio is not None and not (0.0 <= alum_ratio <= 0.25):
            issues.append(RequestValidationIssue("alum_ratio", "ALUM_OUT_OF_RANGE", "ERROR", f"alum_ratio={alum_ratio} outside [0, 0.25]"))
        if ambient_rh is not None and not (10.0 <= ambient_rh <= 95.0):
            issues.append(RequestValidationIssue("ambient_rh_pct", "RH_OUT_OF_RANGE", "ERROR", f"ambient_rh_pct={ambient_rh} outside [10, 95]"))

        has_error = any(item.severity == "ERROR" for item in issues)
        if has_error or leaf_gsm is None or starch_pct is None or alum_ratio is None or ambient_rh is None:
            return RoutingNormalizationResult(valid=False, profile=None, issues=issues)

        if alum_ratio > 0.03:
            issues.append(
                RequestValidationIssue(
                    "alum_ratio",
                    "HIGH_ALUM_CAUTION",
                    "WARN",
                    f"alum_ratio={alum_ratio:.4f} exceeds archival 0.03 recommendation",
                )
            )

        subject_key = f"{restorer_id}:{folio_batch}:{paper_fiber}"
        profile = NormalizedConserveProfile(
            request_id=req_id,
            restorer_id=restorer_id,
            folio_batch=folio_batch,
            subject_key=subject_key,
            paper_fiber=paper_fiber,
            leaf_gsm=round(leaf_gsm, 4),
            starch_pct=round(starch_pct, 4),
            alum_ratio=round(alum_ratio, 6),
            ambient_rh_pct=round(ambient_rh, 4),
            sanitized_note=note_clean,
            dirty_fields=tuple(sorted(dirty_fields)),
        )

        layer_tokens: Dict[str, LayerHashToken] = {}
        for layer_cfg in layers or ({"layer_id": "paste_viscosity_layer", "salt": "viscosity-ortho-v1", "total_slots": self.default_total_slots},):
            lid = str(layer_cfg["layer_id"])
            salt = str(layer_cfg.get("salt", ""))
            slots = int(layer_cfg.get("total_slots", self.default_total_slots))
            layer_tokens[lid] = self.compute_layer_token(subject_key, lid, salt=salt, total_slots=slots)

        digest_src = f"{req_id}|{subject_key}|{profile.leaf_gsm}|{profile.starch_pct}|{profile.alum_ratio}".encode("utf-8")
        request_digest = hashlib.sha256(digest_src).hexdigest()
        return RoutingNormalizationResult(
            valid=True,
            profile=profile,
            issues=issues,
            layer_tokens=layer_tokens,
            request_digest=request_digest,
        )
