import hashlib
import json
import os
import tempfile
from dataclasses import asdict
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional

from rarebook_paste_ab.brittle_cap_breaker.contracts import GuardrailBreakerVerdict
from rarebook_paste_ab.folio_req_router.contracts import NormalizedConserveProfile
from rarebook_paste_ab.starch_ortho_matrix.contracts import SlotAllocationVerdict

from .contracts import (
    GENESIS_CHAIN_HASH,
    ChainVerificationResult,
    LedgerCacheEpoch,
    LedgerChainEntry,
    LedgerExportReceipt,
)


def _utc_now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _compute_entry_hash(
    seq_no: int,
    event_type: str,
    request_id: str,
    subject_key: str,
    config_hash: str,
    primary_recipe_id: str,
    payload: Dict[str, Any],
    prev_hash: str,
    recorded_utc: str,
) -> str:
    canonical = json.dumps(
        {
            "seq_no": seq_no,
            "event_type": event_type,
            "request_id": request_id,
            "subject_key": subject_key,
            "config_hash": config_hash,
            "primary_recipe_id": primary_recipe_id,
            "payload": payload,
            "prev_hash": prev_hash,
            "recorded_utc": recorded_utc,
        },
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
    )
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


class FolioAbLedgerService:
    """Append-only SHA-256 hash-chain ledger for assignments and circuit-breaker trips."""

    def __init__(self) -> None:
        self._entries: List[LedgerChainEntry] = []
        self._epoch = LedgerCacheEpoch()

    @property
    def cache_state(self) -> LedgerCacheEpoch:
        return self._epoch

    @property
    def entries(self) -> List[LedgerChainEntry]:
        return list(self._entries)

    def invalidate_cache(self, config_hash: str, version: int) -> None:
        if config_hash != self._epoch.config_hash or version != self._epoch.version:
            self._epoch.cached_summary = None
            self._epoch.config_hash = config_hash
            self._epoch.version = version
            self._epoch.invalidations += 1

    def _append(
        self,
        event_type: str,
        request_id: str,
        subject_key: str,
        config_hash: str,
        primary_recipe_id: str,
        payload: Dict[str, Any],
        recorded_utc: Optional[str] = None,
    ) -> LedgerChainEntry:
        seq_no = len(self._entries) + 1
        prev_hash = self._entries[-1].entry_hash if self._entries else GENESIS_CHAIN_HASH
        ts = recorded_utc or _utc_now()
        entry_hash = _compute_entry_hash(
            seq_no=seq_no,
            event_type=event_type,
            request_id=request_id,
            subject_key=subject_key,
            config_hash=config_hash,
            primary_recipe_id=primary_recipe_id,
            payload=payload,
            prev_hash=prev_hash,
            recorded_utc=ts,
        )
        entry = LedgerChainEntry(
            seq_no=seq_no,
            event_type=event_type,
            request_id=request_id,
            subject_key=subject_key,
            config_hash=config_hash,
            primary_recipe_id=primary_recipe_id,
            payload=payload,
            prev_hash=prev_hash,
            entry_hash=entry_hash,
            recorded_utc=ts,
        )
        self._entries.append(entry)
        self._epoch.cached_summary = None
        return entry

    def record_assignment(
        self,
        profile: NormalizedConserveProfile,
        verdict: SlotAllocationVerdict,
        recorded_utc: Optional[str] = None,
    ) -> LedgerChainEntry:
        payload = {
            "paper_fiber": profile.paper_fiber,
            "leaf_gsm": profile.leaf_gsm,
            "starch_pct": profile.starch_pct,
            "alum_ratio": profile.alum_ratio,
            "decisions": [
                {
                    "exp_id": d.exp_id,
                    "layer_id": d.layer_id,
                    "mutex_group": d.mutex_group,
                    "slot_index": d.slot_index,
                    "arm": d.arm,
                    "recipe_id": d.recipe_id,
                    "outcome": d.outcome,
                }
                for d in verdict.assigned_decisions
            ],
            "arbitrations": [asdict(a) for a in verdict.arbitration_records],
        }
        return self._append(
            event_type="ASSIGNMENT_VERDICT",
            request_id=profile.request_id,
            subject_key=profile.subject_key,
            config_hash=verdict.config_hash,
            primary_recipe_id=verdict.primary_recipe_id,
            payload=payload,
            recorded_utc=recorded_utc,
        )

    def record_circuit_trip(
        self,
        breaker_verdict: GuardrailBreakerVerdict,
        recorded_utc: Optional[str] = None,
    ) -> LedgerChainEntry:
        payload = {
            "exp_id": breaker_verdict.exp_id,
            "window_start_utc": breaker_verdict.window.start_utc,
            "window_end_utc": breaker_verdict.window.end_utc,
            "breach_reasons": list(breaker_verdict.breach_reasons),
            "treatment_curl_mean": breaker_verdict.treatment_curl_mean,
            "treatment_rework_rate": breaker_verdict.treatment_rework_rate,
            "srm_chi_square": breaker_verdict.srm_chi_square,
            "recommended_status": breaker_verdict.recommended_status,
        }
        return self._append(
            event_type="CIRCUIT_TRIP_CERT",
            request_id=f"TRIP-{breaker_verdict.exp_id}",
            subject_key=breaker_verdict.exp_id,
            config_hash=breaker_verdict.config_hash,
            primary_recipe_id=breaker_verdict.fallback_recipe_id,
            payload=payload,
            recorded_utc=recorded_utc,
        )

    def record_calibration_sheet_issued(
        self,
        sheet: Dict[str, Any],
        recorded_utc: Optional[str] = None,
    ) -> LedgerChainEntry:
        """Chain a signed paste calibration sheet (浆糊校准单签发)."""
        payload = {
            "sheet_id": sheet["sheet_id"],
            "idempotency_key": sheet["idempotency_key"],
            "batch_id": sheet["batch_id"],
            "input_digest": sheet["input_digest"],
            "sheet_hash": sheet["sheet_hash"],
            "status": sheet["status"],
            "release_decision": sheet["release_decision"],
            "usable_for_mounting": sheet["usable_for_mounting"],
            "recipe_id": sheet["recipe_id"],
            "reference_sample_ids": list(sheet.get("reference_sample_ids", [])),
            "overall_volume": sheet["overall_volume"],
            "overall_brittle_count": sheet["overall_brittle_count"],
            "overall_brittle_rate": sheet["overall_brittle_rate"],
            "overall_curl_mean_mm": sheet["overall_curl_mean_mm"],
            "allowed_fibers": list(sheet.get("allowed_fibers", [])),
            "blocked_fibers": list(sheet.get("blocked_fibers", [])),
            "fiber_verdicts": sheet.get("fiber_verdicts", {}),
            "unit_variants": sheet.get("unit_variants", {}),
        }
        return self._append(
            event_type="CALIBRATION_SHEET_ISSUED",
            request_id=sheet["sheet_id"],
            subject_key=f"CAL:{sheet['batch_id']}",
            config_hash=sheet.get("policy_digest", ""),
            primary_recipe_id=sheet["recipe_id"],
            payload=payload,
            recorded_utc=recorded_utc or sheet.get("issued_utc"),
        )

    def record_calibration_sheet_revoked(
        self,
        sheet: Dict[str, Any],
        reason: str,
        recorded_utc: Optional[str] = None,
    ) -> LedgerChainEntry:
        """Chain the immediate deactivation of a calibration sheet."""
        payload = {
            "sheet_id": sheet["sheet_id"],
            "batch_id": sheet["batch_id"],
            "sheet_hash": sheet["sheet_hash"],
            "status": sheet["status"],
            "revoked_utc": sheet.get("revoked_utc"),
            "revoke_reason": sheet.get("revoke_reason") or reason,
            "reason": reason,
            "allowed_fibers": list(sheet.get("allowed_fibers", [])),
            "blocked_fibers": list(sheet.get("blocked_fibers", [])),
        }
        return self._append(
            event_type="CALIBRATION_SHEET_REVOKED",
            request_id=f"REVOKE-{sheet['sheet_id']}",
            subject_key=f"CAL:{sheet['batch_id']}",
            config_hash=sheet.get("policy_digest", ""),
            primary_recipe_id=sheet["recipe_id"],
            payload=payload,
            recorded_utc=recorded_utc or sheet.get("revoked_utc"),
        )

    def verify_chain(self) -> ChainVerificationResult:
        if not self._entries:
            return ChainVerificationResult(valid=True, entry_count=0, head_hash=GENESIS_CHAIN_HASH)
        expected_prev = GENESIS_CHAIN_HASH
        for idx, entry in enumerate(self._entries, start=1):
            if entry.seq_no != idx:
                return ChainVerificationResult(
                    valid=False,
                    entry_count=len(self._entries),
                    head_hash=self._entries[-1].entry_hash,
                    broken_seq_no=entry.seq_no,
                    reason=f"Sequence gap at seq_no={entry.seq_no}, expected={idx}",
                )
            if entry.prev_hash != expected_prev:
                return ChainVerificationResult(
                    valid=False,
                    entry_count=len(self._entries),
                    head_hash=self._entries[-1].entry_hash,
                    broken_seq_no=entry.seq_no,
                    reason=f"Broken prev_hash link at seq_no={entry.seq_no}",
                )
            recomputed = _compute_entry_hash(
                seq_no=entry.seq_no,
                event_type=entry.event_type,
                request_id=entry.request_id,
                subject_key=entry.subject_key,
                config_hash=entry.config_hash,
                primary_recipe_id=entry.primary_recipe_id,
                payload=entry.payload,
                prev_hash=entry.prev_hash,
                recorded_utc=entry.recorded_utc,
            )
            if recomputed != entry.entry_hash:
                return ChainVerificationResult(
                    valid=False,
                    entry_count=len(self._entries),
                    head_hash=self._entries[-1].entry_hash,
                    broken_seq_no=entry.seq_no,
                    reason=f"Entry hash mismatch at seq_no={entry.seq_no}",
                )
            expected_prev = entry.entry_hash
        return ChainVerificationResult(
            valid=True,
            entry_count=len(self._entries),
            head_hash=self._entries[-1].entry_hash,
        )

    def tamper_entry_for_audit_test(self, index: int, new_recipe_id: str) -> None:
        target = self._entries[index]
        self._entries[index] = LedgerChainEntry(
            seq_no=target.seq_no,
            event_type=target.event_type,
            request_id=target.request_id,
            subject_key=target.subject_key,
            config_hash=target.config_hash,
            primary_recipe_id=new_recipe_id,
            payload=target.payload,
            prev_hash=target.prev_hash,
            entry_hash=target.entry_hash,
            recorded_utc=target.recorded_utc,
        )

    def summarize(self) -> Dict[str, Any]:
        if self._epoch.cached_summary is not None:
            return dict(self._epoch.cached_summary)
        verification = self.verify_chain()
        summary = {
            "config_hash": self._epoch.config_hash,
            "epoch_version": self._epoch.version,
            "invalidations": self._epoch.invalidations,
            "entry_count": verification.entry_count,
            "chain_valid": verification.valid,
            "head_hash": verification.head_hash,
        }
        self._epoch.cached_summary = summary
        return dict(summary)

    def export_atomic_json(self, output_path: str) -> LedgerExportReceipt:
        target = Path(output_path)
        target.parent.mkdir(parents=True, exist_ok=True)
        verification = self.verify_chain()
        doc = {
            "config_hash": self._epoch.config_hash,
            "epoch_version": self._epoch.version,
            "verification": asdict(verification),
            "entries": [asdict(e) for e in self._entries],
        }
        encoded = json.dumps(doc, indent=2, sort_keys=True, ensure_ascii=False).encode("utf-8")
        fd, tmp_name = tempfile.mkstemp(prefix=".ledger-", suffix=".tmp", dir=str(target.parent))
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
        return LedgerExportReceipt(
            export_path=str(target),
            bytes_written=len(encoded),
            entry_count=verification.entry_count,
            head_hash=verification.head_hash,
            config_hash=self._epoch.config_hash,
            chain_valid=verification.valid,
        )
