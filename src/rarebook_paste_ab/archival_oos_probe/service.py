import math
from typing import Dict, Iterable, List, Optional, Sequence

from rarebook_paste_ab.archival_uplift_eval.contracts import ArchivalLogitProfile
from rarebook_paste_ab.archival_uplift_eval.service import ArchivalUpliftEvalService

from .contracts import (
    ALL_NEGATIVE_BUCKET,
    EMPTY_PREDICTIONS,
    EMPTY_RELEVANT_SET,
    OosBucketSample,
    OosProbeBatchReport,
    OosProbeVerdict,
)


class ArchivalOosProbeService:
    """Evaluates out-of-sample paste ranking buckets with explicit empty/negative states."""

    def __init__(self, uplift_service: Optional[ArchivalUpliftEvalService] = None) -> None:
        self.uplift_service = uplift_service or ArchivalUpliftEvalService()

    def _compute_ndcg(self, ranked_preds: Sequence[str], rel_set: set, k: int) -> float:
        dcg = 0.0
        for idx, item in enumerate(ranked_preds[:k]):
            if item in rel_set:
                dcg += 1.0 / math.log2(idx + 2)
        ideal_hits = min(len(rel_set), k)
        if ideal_hits == 0:
            return 0.0
        idcg = sum(1.0 / math.log2(idx + 2) for idx in range(ideal_hits))
        return dcg / idcg if idcg > 0.0 else 0.0

    def evaluate_bucket(self, sample: OosBucketSample, top_k: int = 5) -> OosProbeVerdict:
        if top_k <= 0:
            raise ValueError("top_k must be positive")
        rel_unique = list(dict.fromkeys(str(x).strip() for x in sample.relevant_ids if str(x).strip()))
        preds_unique = list(dict.fromkeys(str(x).strip() for x in sample.predicted_ids if str(x).strip()))

        is_ood_logits = False
        if sample.scores and len(sample.scores) == len(sample.predicted_ids):
            logit_profile = ArchivalLogitProfile(
                profile_id=sample.bucket_id,
                logits=tuple(float(s) for s in sample.scores),
                recipe_labels=tuple(str(p) for p in sample.predicted_ids),
            )
            uplift_verdict = self.uplift_service.evaluate_profile(logit_profile)
            is_ood_logits = uplift_verdict.is_ood

        if not rel_unique:
            return OosProbeVerdict(
                bucket_id=sample.bucket_id,
                valid=False,
                status="DEGRADED",
                diagnostic_code=EMPTY_RELEVANT_SET,
                precision_at_k=None,
                recall_at_k=None,
                ndcg_at_k=None,
                mrr=None,
                hit_count=0,
                k_used=min(top_k, len(preds_unique)),
                is_ood_logits=is_ood_logits,
            )

        if not preds_unique:
            return OosProbeVerdict(
                bucket_id=sample.bucket_id,
                valid=False,
                status="DEGRADED",
                diagnostic_code=EMPTY_PREDICTIONS,
                precision_at_k=None,
                recall_at_k=None,
                ndcg_at_k=None,
                mrr=None,
                hit_count=0,
                k_used=0,
                is_ood_logits=is_ood_logits,
            )

        rel_set = set(rel_unique)
        k_eff = min(top_k, len(preds_unique))
        top_preds = preds_unique[:k_eff]
        hits = [item for item in top_preds if item in rel_set]
        hit_count = len(hits)

        if hit_count == 0:
            return OosProbeVerdict(
                bucket_id=sample.bucket_id,
                valid=True,
                status="DEGRADED",
                diagnostic_code=ALL_NEGATIVE_BUCKET,
                precision_at_k=0.0,
                recall_at_k=0.0,
                ndcg_at_k=0.0,
                mrr=0.0,
                hit_count=0,
                k_used=k_eff,
                is_ood_logits=is_ood_logits,
            )

        precision = hit_count / k_eff
        recall = hit_count / len(rel_set)
        ndcg = self._compute_ndcg(top_preds, rel_set, k_eff)
        first_rank = next((idx + 1 for idx, item in enumerate(top_preds) if item in rel_set), None)
        mrr = (1.0 / first_rank) if first_rank is not None else 0.0

        return OosProbeVerdict(
            bucket_id=sample.bucket_id,
            valid=True,
            status="OK",
            diagnostic_code="HIT_POSITIVE",
            precision_at_k=round(precision, 6),
            recall_at_k=round(recall, 6),
            ndcg_at_k=round(ndcg, 6),
            mrr=round(mrr, 6),
            hit_count=hit_count,
            k_used=k_eff,
            is_ood_logits=is_ood_logits,
        )

    def evaluate_batch(self, samples: Iterable[OosBucketSample], top_k: int = 5) -> OosProbeBatchReport:
        verdicts = [self.evaluate_bucket(s, top_k=top_k) for s in samples]
        diag_counts: Dict[str, int] = {}
        valid_items: List[OosProbeVerdict] = []
        degraded_count = 0

        for v in verdicts:
            diag_counts[v.diagnostic_code] = diag_counts.get(v.diagnostic_code, 0) + 1
            if v.valid:
                valid_items.append(v)
            if v.status == "DEGRADED":
                degraded_count += 1

        if not valid_items:
            return OosProbeBatchReport(
                total_buckets=len(verdicts),
                valid_buckets=0,
                degraded_buckets=degraded_count,
                diagnostic_counts=diag_counts,
                mean_precision_at_k=None,
                mean_recall_at_k=None,
                mean_ndcg_at_k=None,
                mean_mrr=None,
                verdicts=verdicts,
            )

        n = len(valid_items)
        mean_p = sum(v.precision_at_k or 0.0 for v in valid_items) / n
        mean_r = sum(v.recall_at_k or 0.0 for v in valid_items) / n
        mean_ndcg = sum(v.ndcg_at_k or 0.0 for v in valid_items) / n
        mean_mrr = sum(v.mrr or 0.0 for v in valid_items) / n

        return OosProbeBatchReport(
            total_buckets=len(verdicts),
            valid_buckets=n,
            degraded_buckets=degraded_count,
            diagnostic_counts=diag_counts,
            mean_precision_at_k=round(mean_p, 6),
            mean_recall_at_k=round(mean_r, 6),
            mean_ndcg_at_k=round(mean_ndcg, 6),
            mean_mrr=round(mean_mrr, 6),
            verdicts=verdicts,
        )
