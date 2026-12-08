from dataclasses import dataclass, field
from typing import Dict, List, Optional, Tuple

EMPTY_RELEVANT_SET = "EMPTY_RELEVANT_SET"
EMPTY_PREDICTIONS = "EMPTY_PREDICTIONS"
ALL_NEGATIVE_BUCKET = "ALL_NEGATIVE_BUCKET"


@dataclass(frozen=True)
class OosBucketSample:
    bucket_id: str
    relevant_ids: Tuple[str, ...]
    predicted_ids: Tuple[str, ...]
    scores: Tuple[float, ...] = ()


@dataclass(frozen=True)
class OosProbeVerdict:
    bucket_id: str
    valid: bool
    status: str
    diagnostic_code: str
    precision_at_k: Optional[float]
    recall_at_k: Optional[float]
    ndcg_at_k: Optional[float]
    mrr: Optional[float]
    hit_count: int
    k_used: int
    is_ood_logits: bool = False


@dataclass(frozen=True)
class OosProbeBatchReport:
    total_buckets: int
    valid_buckets: int
    degraded_buckets: int
    diagnostic_counts: Dict[str, int] = field(default_factory=dict)
    mean_precision_at_k: Optional[float] = None
    mean_recall_at_k: Optional[float] = None
    mean_ndcg_at_k: Optional[float] = None
    mean_mrr: Optional[float] = None
    verdicts: List[OosProbeVerdict] = field(default_factory=list)
