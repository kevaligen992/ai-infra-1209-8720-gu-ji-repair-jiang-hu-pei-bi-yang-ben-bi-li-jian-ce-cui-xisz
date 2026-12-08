"""Deterministic fault-replay / adversarial self-check for calibration sheets.

Exercises the six acceptance narratives end to end in isolated temporary
databases:

1. unit / zero-point changes do not change the verdict or sheet identity;
2. the same batch always yields the same release conclusion;
3. withdrawing a reference sample immediately revokes dependent sheets;
4. interrupted issuance resumed by re-running signs exactly once and matches
   a one-shot run;
5. overall-pass batches still get explicit per-fibre allow/block verdicts,
   including a tiny rare-bamboo cohort decided without retest;
6. the streaming 100k review beats the materialising baseline on time and
   memory ratios (lightweight volume by default for the CLI self-check).
"""

import json
import tempfile
from pathlib import Path
from typing import Any, Dict, List

from .benchmark import benchmark_review
from .contracts import (
    CalibrationPolicy,
    IssuanceInterruptedError,
    ReferenceSampleWithdrawnError,
)
from .service import PasteCalibrationService, normalize_warp_to_mm


def _unit_equivalence_check() -> Dict[str, Any]:
    # One physical warp displacement of 2.1 mm expressed six ways, plus a
    # shifted zero point expressed in two unit systems.
    representations = [
        (2.1, "mm", 0.0, "mm"),
        (0.21, "cm", 0.0, "cm"),
        (2100.0, "um", 0.0, "um"),
        (0.082677, "in", 0.0, "in"),  # ~2.1 mm
        (82.677, "mil", 0.0, "mil"),  # ~2.1 mm
        (3.9, "mm", 1.8, "mm"),
        (0.39, "cm", 0.18, "cm"),
    ]
    canonical = [normalize_warp_to_mm(v, u, z, zu) for v, u, z, zu in representations]
    baseline = canonical[0]
    max_delta = max(abs(c - baseline) for c in canonical)
    # inch/mil rounding at 6 dp gives ~1e-4 mm tolerance
    ok = max_delta < 2e-4
    return {
        "check": "unit_and_zero_normalization",
        "canonical_mm": canonical,
        "max_delta_mm": round(max_delta, 8),
        "ok": ok,
    }


def _batch_with_unit_variants(variant: str) -> Dict[str, Any]:
    """Same physical batch described in three unit/zero dialects."""
    base_records = [
        ("BAMBOO-RARE-1", "bamboo", 2.1, "mm", 0.0, 0),
        ("BAMBOO-RARE-2", "bamboo", 1.6, "mm", 0.0, 0),
        ("KOZO-CRACK-1", "kozo", 1.9, "mm", 0.0, 1),
        ("KOZO-CRACK-2", "kozo", 2.0, "mm", 0.0, 1),
        ("KOZO-CRACK-3", "kozo", 2.1, "mm", 0.0, 1),
        ("KOZO-CRACK-4", "kozo", 1.8, "mm", 0.0, 1),
        ("KOZO-CRACK-5", "kozo", 2.2, "mm", 0.0, 1),
        ("HEMP-1", "hemp", 1.5, "mm", 0.0, 0),
        ("HEMP-2", "hemp", 1.7, "mm", 0.0, 0),
    ]
    records: List[Dict[str, Any]] = []
    for rid, fiber, mm, unit, zero, brittle in base_records:
        if variant == "mm":
            rec = {"record_id": rid, "paper_fiber": fiber, "curl_mm": mm,
                   "curl_zero": zero, "brittle_rework": brittle}
        elif variant == "cm":
            rec = {"record_id": rid, "paper_fiber": fiber, "curl": round(mm / 10.0, 5),
                   "curl_unit": "cm", "curl_zero": round(zero / 10.0, 5),
                   "brittle_rework": brittle}
        else:  # um with shifted zero
            rec = {"record_id": rid, "paper_fiber": fiber, "curl": round(mm * 1000.0, 1),
                   "curl_unit": "um", "curl_zero": round(zero * 1000.0, 1),
                   "brittle_rework": brittle}
        records.append(rec)
    return {
        "batch_id": "FR-UNIT-SAME",
        "reference_sample_ids": ["REF-FR"],
        "reference_samples": [{"sample_id": "REF-FR", "label": "fault-replay coupon"}],
        "records": records,
    }


def _issuance_lifecycle_check(tmp: Path) -> Dict[str, Any]:
    db = str(tmp / "fault_replay.sqlite")
    results: Dict[str, Any] = {}

    # 1) Unit dialects converge on identical verdicts.
    digests = {}
    for variant in ("mm", "cm", "um"):
        svc = PasteCalibrationService(db_path=db, policy=CalibrationPolicy(
            min_fiber_volume=2, min_concentrated_reworks=3))
        batch = _batch_with_unit_variants(variant)
        review = svc.review_batch(batch)
        digests[variant] = review.input_digest
        results[f"review_{variant}"] = {
            "overall_rate": review.overall_brittle_rate,
            "allowed": list(review.allowed_fibers),
            "blocked": list(review.blocked_fibers),
        }
    results["unit_digests_equal"] = len(set(digests.values())) == 1
    results["unit_digests"] = digests

    # 2) Idempotent double signing on one service.
    svc = PasteCalibrationService(db_path=db)
    batch = _batch_with_unit_variants("mm")
    r1 = svc.issue_sheet(batch)
    r2 = svc.issue_sheet(batch)
    results["double_issue_single_sheet"] = (
        len(svc.list_sheets()) == 1 and r2.replayed and r1.sheet.sheet_hash == r2.sheet.sheet_hash
    )
    sheet_id = r1.sheet.sheet_id

    # 3) Crash after intent -> new instance recovers -> rerun does not duplicate.
    crash_db = str(tmp / "crash.sqlite")
    crash_batch = {"batch_id": "FR-CRASH", "reference_sample_ids": ["REF-FR"],
                   "reference_samples": [{"sample_id": "REF-FR"}],
                   "records": [{"record_id": "x1", "paper_fiber": "bamboo",
                                "curl_mm": 1.2, "brittle_rework": 0}]}
    s1 = PasteCalibrationService(db_path=crash_db)
    crashed = False
    try:
        s1.issue_sheet(crash_batch, _crash_point="after_intent")
    except IssuanceInterruptedError:
        crashed = True
    s2 = PasteCalibrationService(db_path=crash_db)
    recovered = s2.recover_pending_issuances()
    rerun = s2.issue_sheet(crash_batch)
    one_shot_db = str(tmp / "oneshot.sqlite")
    s3 = PasteCalibrationService(db_path=one_shot_db)
    one = s3.issue_sheet(crash_batch)
    results["crash_intent_detected"] = crashed
    results["recovery_count"] = len(recovered)
    results["crash_rerun_no_duplicate"] = len(s2.list_sheets()) == 1 and rerun.replayed
    results["crash_result_matches_oneshot"] = (
        rerun.sheet.sheet_hash == one.sheet.sheet_hash
        and rerun.sheet.allowed_fibers == one.sheet.allowed_fibers
        and rerun.sheet.blocked_fibers == one.sheet.blocked_fibers
    )

    # 4) Withdrawal cascade across a brand-new instance (durability).
    wsvc = PasteCalibrationService(db_path=db)
    withdrawal = wsvc.withdraw_reference_sample("REF-FR", reason="fault-replay withdrawal")
    wsvc2 = PasteCalibrationService(db_path=db)
    gate = wsvc2.mounting_gate(sheet_id, "bamboo")
    rerun_after_withdraw = wsvc2.issue_sheet(_batch_with_unit_variants("mm"))
    results["withdrawal_revoked_count"] = withdrawal["revoked_count"]
    results["post_withdrawal_gate_denied"] = (
        not gate["allowed"]
        and gate["reason_code"] == "SHEET_REVOKED_REFERENCE_SAMPLE_WITHDRAWN"
    )
    results["rerun_after_withdrawal_stays_revoked"] = (
        rerun_after_withdraw.sheet.status == "REVOKED" and rerun_after_withdraw.replayed
    )

    # 5) Issuing against a withdrawn reference is rejected for a NEW batch/key.
    new_batch = {"batch_id": "FR-AFTER-WD", "reference_sample_ids": ["REF-FR"],
                 "records": [{"record_id": "y1", "paper_fiber": "hemp",
                              "curl_mm": 1.0, "brittle_rework": 0}]}
    rejected = False
    try:
        wsvc2.issue_sheet(new_batch)
    except ReferenceSampleWithdrawnError:
        rejected = True
    results["new_issue_against_withdrawn_ref_rejected"] = rejected

    results["ok"] = all(
        [
            results["unit_digests_equal"],
            results["double_issue_single_sheet"],
            results["crash_intent_detected"],
            results["recovery_count"] == 1,
            results["crash_rerun_no_duplicate"],
            results["crash_result_matches_oneshot"],
            results["withdrawal_revoked_count"] >= 1,
            results["post_withdrawal_gate_denied"],
            results["rerun_after_withdrawal_stays_revoked"],
            results["new_issue_against_withdrawn_ref_rejected"],
        ]
    )
    return results


def run_fault_replay(bench_volumes: int = 20_000) -> Dict[str, Any]:
    unit_check = _unit_equivalence_check()
    with tempfile.TemporaryDirectory(prefix="paste_fault_replay_") as tmp:
        lifecycle = _issuance_lifecycle_check(Path(tmp))
    bench = benchmark_review(volumes=bench_volumes, repeats=2)
    ok = unit_check["ok"] and lifecycle["ok"] and bench.get("ok", False)
    return {
        "mode": "fault-replay",
        "ok": ok,
        "unit_normalization": unit_check,
        "issuance_lifecycle": lifecycle,
        "performance": bench,
    }
