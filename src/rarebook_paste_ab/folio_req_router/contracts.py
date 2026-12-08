from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional, Tuple

ALLOWED_FIBERS = ("bamboo", "kozo", "hemp")

FIBER_ALIASES: Dict[str, str] = {
    "bamboo": "bamboo",
    "zhu": "bamboo",
    "竹纸": "bamboo",
    "kozo": "kozo",
    "mulberry": "kozo",
    "皮纸": "kozo",
    "楮皮": "kozo",
    "hemp": "hemp",
    "ma": "hemp",
    "麻纸": "hemp",
}


@dataclass(frozen=True)
class ConserveRequest:
    request_id: Any
    restorer_id: Any
    folio_batch: Any
    paper_fiber: Any
    leaf_gsm: Any
    starch_pct: Any
    alum_ratio: Any = 0.0
    ambient_rh_pct: Any = 50.0
    note: Any = ""


@dataclass(frozen=True)
class RequestValidationIssue:
    field_name: str
    code: str
    severity: str
    detail: str


@dataclass(frozen=True)
class LayerHashToken:
    layer_id: str
    subject_key: str
    slot_index: int
    total_slots: int
    arm_fraction: float
    digest_hex: str


@dataclass(frozen=True)
class NormalizedConserveProfile:
    request_id: str
    restorer_id: str
    folio_batch: str
    subject_key: str
    paper_fiber: str
    leaf_gsm: float
    starch_pct: float
    alum_ratio: float
    ambient_rh_pct: float
    sanitized_note: str
    dirty_fields: Tuple[str, ...] = ()


@dataclass(frozen=True)
class RoutingNormalizationResult:
    valid: bool
    profile: Optional[NormalizedConserveProfile]
    issues: List[RequestValidationIssue] = field(default_factory=list)
    layer_tokens: Dict[str, LayerHashToken] = field(default_factory=dict)
    request_digest: str = ""
