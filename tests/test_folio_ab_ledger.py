import json
import tempfile
import unittest
from pathlib import Path

from rarebook_paste_ab.brittle_cap_breaker.contracts import (
    GuardrailBreakerVerdict,
    UtcObservationWindow,
)
from rarebook_paste_ab.folio_ab_ledger.contracts import GENESIS_CHAIN_HASH
from rarebook_paste_ab.folio_ab_ledger.service import FolioAbLedgerService
from rarebook_paste_ab.folio_req_router.contracts import NormalizedConserveProfile
from rarebook_paste_ab.starch_ortho_matrix.contracts import (
    SlotAllocationDecision,
    SlotAllocationVerdict,
)


def _make_profile(req_id: str) -> NormalizedConserveProfile:
    return NormalizedConserveProfile(
        request_id=req_id,
        restorer_id="LIN",
        folio_batch="MING-01",
        subject_key="LIN:MING-01:bamboo",
        paper_fiber="bamboo",
        leaf_gsm=28.0,
        starch_pct=10.5,
        alum_ratio=0.01,
        ambient_rh_pct=55.0,
        sanitized_note="",
    )


def _make_verdict(req_id: str, recipe_id: str) -> SlotAllocationVerdict:
    return SlotAllocationVerdict(
        request_id=req_id,
        subject_key="LIN:MING-01:bamboo",
        config_hash="cfg-hash-1",
        assigned_decisions=[
            SlotAllocationDecision(
                exp_id="exp_1",
                layer_id="paste_viscosity_layer",
                mutex_group="folio_adhesion_press",
                slot_index=120,
                arm="treatment",
                recipe_id=recipe_id,
                outcome="ASSIGNED",
                priority=90,
            )
        ],
        primary_recipe_id=recipe_id,
    )


class TestFolioAbLedger(unittest.TestCase):
    def setUp(self) -> None:
        self.ledger = FolioAbLedgerService()

    def test_hash_chain_links_assignments_and_circuit_trips(self) -> None:
        e1 = self.ledger.record_assignment(_make_profile("R1"), _make_verdict("R1", "WHEAT_LOW_ALUM_10PCT"))
        self.assertEqual(e1.prev_hash, GENESIS_CHAIN_HASH)
        trip = GuardrailBreakerVerdict(
            exp_id="exp_1",
            window=UtcObservationWindow("2026-11-01T00:00:00Z", "2026-12-01T00:00:00Z"),
            config_hash="cfg-hash-1",
            should_trip=True,
            recommended_status="TRIPPED",
            fallback_recipe_id="WHEAT_BASELINE_12PCT",
            breach_reasons=("CURL_MM_BREACH",),
        )
        e2 = self.ledger.record_circuit_trip(trip)
        self.assertEqual(e2.prev_hash, e1.entry_hash)
        check = self.ledger.verify_chain()
        self.assertTrue(check.valid)
        self.assertEqual(check.entry_count, 2)
        self.assertEqual(check.head_hash, e2.entry_hash)

    def test_verify_chain_detects_tampered_recipe_entry(self) -> None:
        self.ledger.record_assignment(_make_profile("R1"), _make_verdict("R1", "WHEAT_LOW_ALUM_10PCT"))
        self.ledger.record_assignment(_make_profile("R2"), _make_verdict("R2", "LOTUS_BLEND_09PCT"))
        self.ledger.tamper_entry_for_audit_test(0, "TAMPERED_RECIPE")
        check = self.ledger.verify_chain()
        self.assertFalse(check.valid)
        self.assertEqual(check.broken_seq_no, 1)

    def test_atomic_json_export_writes_valid_payload_without_leftover_tmp(self) -> None:
        self.ledger.record_assignment(_make_profile("R1"), _make_verdict("R1", "WHEAT_LOW_ALUM_10PCT"))
        self.ledger.invalidate_cache("cfg-export", version=3)
        with tempfile.TemporaryDirectory() as tmp:
            out_path = Path(tmp) / "exports" / "ledger.json"
            receipt = self.ledger.export_atomic_json(str(out_path))
            self.assertTrue(out_path.is_file())
            self.assertTrue(receipt.chain_valid)
            self.assertEqual(receipt.config_hash, "cfg-export")
            leftovers = [p for p in out_path.parent.iterdir() if p.name.startswith(".ledger-")]
            self.assertEqual(leftovers, [])
            parsed = json.loads(out_path.read_text(encoding="utf-8"))
            self.assertEqual(parsed["epoch_version"], 3)
            self.assertEqual(len(parsed["entries"]), 1)

    def test_invalidate_cache_resets_cached_summary_and_tracks_epoch(self) -> None:
        s1 = self.ledger.summarize()
        self.assertEqual(s1["epoch_version"], 0)
        self.ledger.invalidate_cache("cfg-epoch-2", version=2)
        s2 = self.ledger.summarize()
        self.assertEqual(s2["config_hash"], "cfg-epoch-2")
        self.assertEqual(s2["epoch_version"], 2)
        self.assertEqual(s2["invalidations"], 1)

    def test_empty_ledger_verifies_valid_with_genesis_hash(self) -> None:
        check = self.ledger.verify_chain()
        self.assertTrue(check.valid)
        self.assertEqual(check.entry_count, 0)
        self.assertEqual(check.head_hash, GENESIS_CHAIN_HASH)

    def test_summarize_caches_until_new_entry_appended(self) -> None:
        s1 = self.ledger.summarize()
        self.assertEqual(s1["entry_count"], 0)
        self.ledger.record_assignment(_make_profile("R1"), _make_verdict("R1", "WHEAT_BASELINE_12PCT"))
        s2 = self.ledger.summarize()
        self.assertEqual(s2["entry_count"], 1)
