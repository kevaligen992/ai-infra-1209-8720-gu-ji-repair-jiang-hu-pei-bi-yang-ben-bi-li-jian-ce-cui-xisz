"""Acceptance tests for the paste calibration sheet (浆糊校准单) workflow.

Covers the six rework-inspection requirements:

1. warp unit / zero-point changes never cause false over-limit alarms;
2. one batch has one consistent release conclusion;
3. withdrawing a reference sample immediately revokes dependent sheets;
4. interrupted issuance resumed by re-running signs exactly once and matches
   a one-shot run;
5. overall-pass batches still get explicit per-fibre allow/block verdicts,
   with rare bamboo stock decided without retest;
6. the 100k-volume streaming review is materially faster and within the
   memory ratio target.
"""

import json
import tempfile
import unittest
from pathlib import Path

from rarebook_paste_ab.cli import main as cli_main
from rarebook_paste_ab.exp_engine import PasteExperimentEngine
from rarebook_paste_ab.folio_ab_ledger.service import FolioAbLedgerService
from rarebook_paste_ab.paste_calibration.benchmark import (
    benchmark_review_in_process,
    generate_review_records,
    review_naive,
    stream_review_fast,
)
from rarebook_paste_ab.paste_calibration.contracts import (
    CalibrationPolicy,
    IssuanceInterruptedError,
    ReferenceSampleWithdrawnError,
    UnknownReferenceSampleError,
)
from rarebook_paste_ab.paste_calibration.service import (
    PasteCalibrationService,
    normalize_warp_to_mm,
)

PROJECT_ROOT = Path(__file__).resolve().parents[1]
SAMPLE_BATCH = PROJECT_ROOT / "sample_data" / "calibration_batch.json"


def load_sample_batch() -> dict:
    return json.loads(SAMPLE_BATCH.read_text(encoding="utf-8"))


def make_batch(batch_id: str = "B-TEST", ref: str = "REF-TEST", records=None) -> dict:
    return {
        "batch_id": batch_id,
        "reference_sample_ids": [ref],
        "reference_samples": [{"sample_id": ref, "label": "test control coupon", "status": "ACTIVE"}],
        "records": records if records is not None else [
            {"record_id": "r1", "paper_fiber": "bamboo", "curl_mm": 1.2, "brittle_rework": 0},
            {"record_id": "r2", "paper_fiber": "kozo", "curl_mm": 1.5, "brittle_rework": 0},
        ],
    }


class TestWarpUnitAndZeroNormalization(unittest.TestCase):
    def test_equivalent_unit_and_zero_representations_canonicalise_identically(self) -> None:
        cases = [
            (2.1, "mm", 0.0, None),
            (0.21, "cm", 0.0, None),
            (2100.0, "um", 0.0, None),
            (0.082677, "in", 0.0, None),
            (82.677, "mil", 0.0, None),
            (3.9, "mm", 1.8, None),
            (0.39, "cm", 0.18, "cm"),
            (3900.0, "um", 1800.0, "um"),
            (2.1, "毫米", 0.0, None),
        ]
        canonical = [normalize_warp_to_mm(v, u, z, zu) for v, u, z, zu in cases]
        for value in canonical:
            self.assertAlmostEqual(value, 2.1, places=4)

    def test_unsupported_unit_and_non_finite_values_rejected(self) -> None:
        with self.assertRaises(Exception):
            normalize_warp_to_mm(1.0, unit="furlong")
        with self.assertRaises(ValueError):
            normalize_warp_to_mm(float("nan"))
        with self.assertRaises(ValueError):
            normalize_warp_to_mm(float("inf"))

    def test_unit_swap_does_not_trigger_false_curl_breach(self) -> None:
        # 0.21 cm is physically 2.1 mm -- safely under the 2.4 mm cap.
        # A naive reader treating the numeric value as mm would see 0.21? No:
        # the trap is the inverse direction (a cm-labelled 2.1 would be 21 mm);
        # here we assert the review verdict is PASS across dialects.
        policy = CalibrationPolicy(min_fiber_volume=1, min_concentrated_reworks=1)
        mm_batch = {
            "batch_id": "UNIT-SAME",
            "records": [
                {"record_id": "u1", "paper_fiber": "bamboo", "curl_mm": 2.1, "brittle_rework": 0},
                {"record_id": "u2", "paper_fiber": "bamboo", "curl_mm": 2.0, "brittle_rework": 0},
            ],
        }
        cm_batch = {
            "batch_id": "UNIT-SAME",
            "records": [
                {"record_id": "u1", "paper_fiber": "bamboo", "curl": 0.21, "curl_unit": "cm", "brittle_rework": 0},
                {"record_id": "u2", "paper_fiber": "bamboo", "curl": 0.20, "curl_unit": "cm", "brittle_rework": 0},
            ],
        }
        zero_batch = {
            "batch_id": "UNIT-SAME",
            "records": [
                {"record_id": "u1", "paper_fiber": "bamboo", "curl_mm": 4.5, "curl_zero": 2.4, "brittle_rework": 0},
                {"record_id": "u2", "paper_fiber": "bamboo", "curl_mm": 4.4, "curl_zero": 2.4, "brittle_rework": 0},
            ],
        }
        with tempfile.TemporaryDirectory() as tmp:
            digests = set()
            for batch in (mm_batch, cm_batch, zero_batch):
                svc = PasteCalibrationService(db_path=str(Path(tmp) / f"{batch['records'][0]['record_id']}.sqlite"),
                                              policy=policy)
                review = svc.review_batch(batch)
                self.assertTrue(review.overall_within_limits, msg=batch)
                self.assertIn("bamboo", review.allowed_fibers)
                digests.add(review.input_digest)
            self.assertEqual(len(digests), 1)

    def test_misread_unit_would_false_alarm_but_normalised_sheet_releases(self) -> None:
        # Raw reading 2.1 declared in cm: correct canonical = 21.0 mm -> real
        # breach; but a payload that correctly declares cm with value 0.21 is
        # 2.1 mm and must release. The normaliser is the guard against the
        # dimension/zero confusion described in the task.
        batch = {
            "batch_id": "UNIT-GUARD",
            "reference_sample_ids": ["REF-U"],
            "reference_samples": [{"sample_id": "REF-U"}],
            "records": [
                {"record_id": "g1", "paper_fiber": "kozo", "curl": 0.23, "curl_unit": "cm", "brittle_rework": 0},
                {"record_id": "g2", "paper_fiber": "kozo", "curl": 0.22, "curl_unit": "cm", "brittle_rework": 0},
            ],
        }
        with tempfile.TemporaryDirectory() as tmp:
            svc = PasteCalibrationService(db_path=str(Path(tmp) / "u.sqlite"))
            receipt = svc.issue_sheet(batch)
            self.assertEqual(receipt.sheet.release_decision, "RELEASE_FOR_MOUNTING")
            self.assertTrue(receipt.sheet.usable_for_mounting)
            self.assertTrue(svc.mounting_gate(receipt.sheet.sheet_id, "kozo")["allowed"])


class TestBatchConclusionConsistency(unittest.TestCase):
    def test_repeated_review_is_deterministic(self) -> None:
        batch = load_sample_batch()
        with tempfile.TemporaryDirectory() as tmp:
            svc = PasteCalibrationService(db_path=str(Path(tmp) / "c.sqlite"))
            r1 = svc.review_batch(batch)
            r2 = svc.review_batch(batch)
            self.assertEqual(json.dumps(r1.fiber_verdicts, sort_keys=True, default=asdict_safe),
                             json.dumps(r2.fiber_verdicts, sort_keys=True, default=asdict_safe))
            self.assertEqual(r1.input_digest, r2.input_digest)

    def test_shuffled_records_keep_same_release_conclusion(self) -> None:
        batch = load_sample_batch()
        shuffled = dict(batch)
        records = list(batch["records"])
        import random
        random.Random(42).shuffle(records)
        shuffled["records"] = records
        with tempfile.TemporaryDirectory() as tmp:
            svc = PasteCalibrationService(db_path=str(Path(tmp) / "s.sqlite"))
            a = svc.review_batch(batch)
            b = svc.review_batch(shuffled)
            self.assertEqual(a.allowed_fibers, b.allowed_fibers)
            self.assertEqual(a.blocked_fibers, b.blocked_fibers)
            for fiber in a.fiber_verdicts:
                va, vb = a.fiber_verdicts[fiber], b.fiber_verdicts[fiber]
                self.assertEqual((va.volume, va.brittle_count, va.mountable),
                                 (vb.volume, vb.brittle_count, vb.mountable))

    def test_double_issue_signs_once_with_identical_sheet(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            svc = PasteCalibrationService(db_path=str(Path(tmp) / "d.sqlite"),
                                         ledger=FolioAbLedgerService())
            batch = make_batch()
            r1 = svc.issue_sheet(batch)
            r2 = svc.issue_sheet(batch)
            self.assertFalse(r1.replayed)
            self.assertTrue(r2.replayed and r2.deduplicated)
            self.assertEqual(len(svc.list_sheets()), 1)
            self.assertEqual(r1.sheet.sheet_id, r2.sheet.sheet_id)
            self.assertEqual(r1.sheet.sheet_hash, r2.sheet.sheet_hash)
            issued_events = [e for e in svc.store.list_events() if e["event_type"] == "CALIBRATION_SHEET_ISSUED"]
            self.assertEqual(len(issued_events), 1)
            chain = svc.ledger.verify_chain()
            self.assertTrue(chain.valid)
            self.assertIn("CALIBRATION_SHEET_ISSUED", [e.event_type for e in svc.ledger.entries])


class TestReferenceWithdrawalCascade(unittest.TestCase):
    def test_withdraw_reference_revokes_sheet_immediately_and_durably(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db = str(Path(tmp) / "w.sqlite")
            ledger = FolioAbLedgerService()
            svc = PasteCalibrationService(db_path=db, ledger=ledger)
            batch = make_batch(ref="REF-WD")
            receipt = svc.issue_sheet(batch)
            sheet_id = receipt.sheet.sheet_id

            gate_before = svc.mounting_gate(sheet_id, "bamboo")
            self.assertTrue(gate_before["allowed"])

            cascade = svc.withdraw_reference_sample("REF-WD", reason="对照样本撤回")
            self.assertEqual(cascade["revoked_count"], 1)
            self.assertEqual(cascade["revoked_sheet_ids"], [sheet_id])

            sheet = svc.get_sheet(sheet_id)
            self.assertEqual(sheet.status, "REVOKED")
            self.assertFalse(sheet.usable_for_mounting)
            gate_after = svc.mounting_gate(sheet_id, "bamboo")
            self.assertFalse(gate_after["allowed"])
            self.assertEqual(gate_after["reason_code"],
                             "SHEET_REVOKED_REFERENCE_SAMPLE_WITHDRAWN")
            with self.assertRaises(Exception):
                svc.require_mountable(sheet_id, "bamboo")

            # A fresh service instance (process restart) sees the same revocation.
            svc2 = PasteCalibrationService(db_path=db, ledger=FolioAbLedgerService())
            self.assertEqual(svc2.get_sheet(sheet_id).status, "REVOKED")
            self.assertFalse(svc2.mounting_gate(sheet_id, "kozo")["allowed"])

            # Re-running the same batch must not resurrect the sheet.
            replay = svc2.issue_sheet(batch)
            self.assertTrue(replay.replayed)
            self.assertEqual(replay.sheet.status, "REVOKED")
            self.assertEqual(len(svc2.list_sheets()), 1)

            # A brand-new batch citing the withdrawn sample is refused.
            new_batch = make_batch(batch_id="B-NEW", ref="REF-WD")
            with self.assertRaises(ReferenceSampleWithdrawnError):
                svc2.issue_sheet(new_batch)

            # Hash chain records issuance + revocation and stays intact.
            self.assertTrue(ledger.verify_chain().valid)
            event_types = [e.event_type for e in ledger.entries]
            self.assertIn("CALIBRATION_SHEET_ISSUED", event_types)
            self.assertIn("CALIBRATION_SHEET_REVOKED", event_types)

            # Withdrawal is idempotent.
            again = svc.withdraw_reference_sample("REF-WD", reason="repeat")
            self.assertTrue(again["already_withdrawn"])

    def test_unknown_reference_sample_rejected(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            svc = PasteCalibrationService(db_path=str(Path(tmp) / "u.sqlite"))
            # Only an id is cited; no inline declaration is allowed to auto-register.
            ghost_batch = {
                "batch_id": "B-GHOST",
                "reference_sample_ids": ["REF-GHOST"],
                "records": [{"record_id": "g1", "paper_fiber": "bamboo", "curl_mm": 1.0}],
            }
            with self.assertRaises(UnknownReferenceSampleError):
                svc.issue_sheet(ghost_batch)

    def test_withdraw_unknown_sample_raises_key_error(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            svc = PasteCalibrationService(db_path=str(Path(tmp) / "u.sqlite"))
            with self.assertRaises(KeyError):
                svc.withdraw_reference_sample("NOPE")


class TestIssuanceRecovery(unittest.TestCase):
    def _one_shot_hash(self, batch: dict, db: str) -> str:
        svc = PasteCalibrationService(db_path=db)
        return svc.issue_sheet(batch).sheet.sheet_hash

    def test_crash_after_intent_recovers_with_single_sheet_matching_oneshot(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            db = str(tmp_path / "crash.sqlite")
            batch = make_batch(batch_id="B-CRASH-INTENT", ref="REF-R")

            svc1 = PasteCalibrationService(db_path=db)
            with self.assertRaises(IssuanceInterruptedError):
                svc1.issue_sheet(batch, _crash_point="after_intent")
            self.assertEqual(len(svc1.store.list_sheet_rows()), 0)
            self.assertEqual(len(svc1.store.list_pending_intents()), 1)

            # Recovery in a fresh instance, then a normal re-run.
            svc2 = PasteCalibrationService(db_path=db)
            recovered = svc2.recover_pending_issuances()
            self.assertEqual(len(recovered), 1)
            rerun = svc2.issue_sheet(batch)
            self.assertTrue(rerun.replayed)
            self.assertEqual(len(svc2.list_sheets()), 1)

            one_shot_hash = self._one_shot_hash(
                make_batch(batch_id="B-CRASH-INTENT", ref="REF-R"),
                str(tmp_path / "oneshot.sqlite"),
            )
            self.assertEqual(rerun.sheet.sheet_hash, one_shot_hash)
            self.assertEqual(rerun.sheet.allowed_fibers, ("bamboo", "kozo"))

    def test_crash_after_commit_rerun_replays_without_duplicate(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            db = str(tmp_path / "crash2.sqlite")
            batch = make_batch(batch_id="B-CRASH-COMMIT", ref="REF-R2")

            svc1 = PasteCalibrationService(db_path=db)
            with self.assertRaises(IssuanceInterruptedError):
                svc1.issue_sheet(batch, _crash_point="after_commit")

            svc2 = PasteCalibrationService(db_path=db)
            self.assertEqual(len(svc2.recover_pending_issuances()), 0)
            receipt = svc2.issue_sheet(batch)
            self.assertTrue(receipt.replayed)
            self.assertEqual(len(svc2.list_sheets()), 1)

            one_shot_hash = self._one_shot_hash(
                make_batch(batch_id="B-CRASH-COMMIT", ref="REF-R2"),
                str(tmp_path / "oneshot2.sqlite"),
            )
            self.assertEqual(receipt.sheet.sheet_hash, one_shot_hash)

    def test_engine_level_idempotent_issuance_and_chain(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db = str(Path(tmp) / "engine_cal.sqlite")
            engine = PasteExperimentEngine(db_path=db)
            batch = load_sample_batch()
            r1 = engine.issue_calibration_sheet(batch)
            r2 = engine.issue_calibration_sheet(batch)
            self.assertFalse(r1["replayed"])
            self.assertTrue(r2["replayed"])
            listing = engine.list_calibration_sheets()
            self.assertEqual(listing["count"], 1)
            self.assertTrue(engine.ledger.verify_chain().valid)
            types_ = [e.event_type for e in engine.ledger.entries]
            self.assertIn("CALIBRATION_SHEET_ISSUED", types_)
            # Engine recovery endpoint is callable and returns no duplicates.
            rec = engine.recover_calibration_issuances()
            self.assertEqual(rec["recovered_count"], 0)


class TestPerFiberBrittlenessVerdicts(unittest.TestCase):
    def test_sample_batch_overall_pass_but_kozo_concentrated_blocked(self) -> None:
        batch = load_sample_batch()
        with tempfile.TemporaryDirectory() as tmp:
            engine = PasteExperimentEngine(db_path=str(Path(tmp) / "fiber.sqlite"))
            review = engine.review_calibration_batch(batch)
            self.assertTrue(review["overall_within_limits"])
            self.assertLessEqual(review["overall_brittle_rate"], 0.045)
            self.assertIn("bamboo", review["allowed_fibers"])
            self.assertIn("hemp", review["allowed_fibers"])
            self.assertIn("kozo", review["blocked_fibers"])

            kozo = review["fiber_verdicts"]["kozo"]
            self.assertEqual(kozo["decision"], "MOUNT_BLOCKED")
            self.assertTrue(any("FIBER_CONCENTRATED_CRACKING" in c for c in kozo["reason_codes"]))
            self.assertTrue(any("FIBER_BRITTLE_RATE_BREACH" in c for c in kozo["reason_codes"]))
            bamboo = review["fiber_verdicts"]["bamboo"]
            self.assertEqual(bamboo["decision"], "MOUNT_ALLOWED")
            self.assertEqual(bamboo["brittle_count"], 0)

            issued = engine.issue_calibration_sheet(batch)
            self.assertEqual(issued["release_decision"], "RELEASE_FOR_MOUNTING")
            self.assertTrue(issued["usable_for_mounting"])
            bamboo_gate = engine.calibration_mounting_gate(issued["sheet_id"], "竹纸")
            self.assertTrue(bamboo_gate["allowed"])
            kozo_gate = engine.calibration_mounting_gate(issued["sheet_id"], "kozo")
            self.assertFalse(kozo_gate["allowed"])
            self.assertEqual(kozo_gate["reason_code"], "FIBER_GUARDRAIL_BLOCK")

    def test_rare_bamboo_small_cohort_is_decided_without_retest(self) -> None:
        # 孤本竹纸: only four unique folios, all clean -- the system must give
        # a definitive mount verdict instead of demanding supplementary tests.
        batch = {
            "batch_id": "RARE-BAMBOO-001",
            "reference_sample_ids": ["REF-RARE"],
            "reference_samples": [{"sample_id": "REF-RARE"}],
            "records": [
                {"record_id": "ZB-1", "paper_fiber": "竹纸", "curl_mm": 1.1, "brittle_rework": 0},
                {"record_id": "ZB-2", "paper_fiber": "bamboo", "curl_mm": 1.4, "brittle_rework": 0},
                {"record_id": "ZB-3", "paper_fiber": "BAMBOO", "curl": 0.12, "curl_unit": "cm", "brittle_rework": 0},
                {"record_id": "ZB-4", "paper_fiber": "bamboo", "curl_mm": 3.4, "curl_zero": 2.0, "brittle_rework": 0},
            ],
        }
        with tempfile.TemporaryDirectory() as tmp:
            svc = PasteCalibrationService(
                db_path=str(Path(tmp) / "rare.sqlite"),
                policy=CalibrationPolicy(min_fiber_volume=20),
            )
            review = svc.review_batch(batch)
            bamboo = review.fiber_verdicts["bamboo"]
            self.assertTrue(bamboo.mountable)
            self.assertEqual(bamboo.decision, "MOUNT_ALLOWED")
            self.assertIn("LOW_VOLUME_EVIDENCE_DECIDED_WITHOUT_RETEST", bamboo.evidence_note)
            receipt = svc.issue_sheet(batch)
            gate = svc.mounting_gate(receipt.sheet.sheet_id, "bamboo")
            self.assertTrue(gate["allowed"])

    def test_small_rare_bamboo_with_cracks_is_blocked_decisively(self) -> None:
        batch = {
            "batch_id": "RARE-BAMBOO-CRACK",
            "reference_sample_ids": ["REF-R2"],
            "reference_samples": [{"sample_id": "REF-R2"}],
            "records": [
                {"record_id": "ZC-1", "paper_fiber": "bamboo", "curl_mm": 2.0, "brittle_rework": 1},
                {"record_id": "ZC-2", "paper_fiber": "bamboo", "curl_mm": 2.1, "brittle_rework": 1},
                {"record_id": "ZC-3", "paper_fiber": "bamboo", "curl_mm": 1.5, "brittle_rework": 0},
            ],
        }
        with tempfile.TemporaryDirectory() as tmp:
            svc = PasteCalibrationService(db_path=str(Path(tmp) / "rc.sqlite"))
            review = svc.review_batch(batch)
            self.assertFalse(review.fiber_verdicts["bamboo"].mountable)
            receipt = svc.issue_sheet(batch)
            self.assertFalse(svc.mounting_gate(receipt.sheet.sheet_id, "bamboo")["allowed"])

    def test_overall_breach_holds_the_sheet(self) -> None:
        batch = make_batch(batch_id="B-HOLD", records=[
            {"record_id": "h1", "paper_fiber": "kozo", "curl_mm": 4.0, "brittle_rework": 1},
            {"record_id": "h2", "paper_fiber": "kozo", "curl_mm": 4.2, "brittle_rework": 1},
            {"record_id": "h3", "paper_fiber": "kozo", "curl_mm": 3.9, "brittle_rework": 1},
        ])
        with tempfile.TemporaryDirectory() as tmp:
            svc = PasteCalibrationService(db_path=str(Path(tmp) / "hold.sqlite"))
            receipt = svc.issue_sheet(batch)
            self.assertEqual(receipt.sheet.release_decision, "BATCH_HOLD")
            self.assertFalse(receipt.sheet.usable_for_mounting)
            gate = svc.mounting_gate(receipt.sheet.sheet_id, "kozo")
            self.assertFalse(gate["allowed"])
            self.assertEqual(gate["reason_code"], "BATCH_OVERALL_HOLD")

    def test_unsupported_fiber_is_blocked(self) -> None:
        batch = make_batch(batch_id="B-UNKNOWN-FIBER", records=[
            {"record_id": "u1", "paper_fiber": "unknown_pulp", "curl_mm": 1.0, "brittle_rework": 0},
        ])
        with tempfile.TemporaryDirectory() as tmp:
            svc = PasteCalibrationService(db_path=str(Path(tmp) / "uf.sqlite"))
            review = svc.review_batch(batch)
            self.assertIn("unknown_pulp", review.blocked_fibers)


class TestPerformanceTarget(unittest.TestCase):
    def test_streaming_core_is_at_least_20pct_faster_and_agrees(self) -> None:
        records = generate_review_records(100_000, seed=20261208)
        # warm caches
        review_naive(records)
        stream_review_fast(records)
        import time
        naive_best = float("inf")
        fast_best = float("inf")
        for _ in range(3):
            t0 = time.perf_counter()
            naive = review_naive(records)
            naive_best = min(naive_best, time.perf_counter() - t0)
            t0 = time.perf_counter()
            fast = stream_review_fast(records)
            fast_best = min(fast_best, time.perf_counter() - t0)
        self.assertEqual(naive["_digest"], fast["_digest"])
        ratio = fast_best / naive_best
        self.assertLessEqual(ratio, 0.8, msg=f"streaming ratio {ratio:.3f} did not hit 20% improvement")

    def test_in_process_benchmark_report_shape_and_consistency(self) -> None:
        report = benchmark_review_in_process(volumes=20_000)
        self.assertIn("naive", report)
        self.assertIn("optimized", report)
        self.assertTrue(report["result_consistent"])
        self.assertGreater(report["naive"]["best_elapsed_s"], 0.0)
        self.assertGreater(report["optimized"]["best_elapsed_s"], 0.0)
        self.assertIn("time_at_least_20pct_faster", report["checks"])


class TestCalibrationCli(unittest.TestCase):
    def test_cli_review_and_issue_list_gate_with_temp_db(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db = str(Path(tmp) / "cli_cal.sqlite")
            sample = str(SAMPLE_BATCH)

            import contextlib
            import io
            buf = io.StringIO()
            with contextlib.redirect_stdout(buf):
                rc = cli_main(["--db-path", db, "calibration", "review", "--input-json", sample])
            self.assertEqual(rc, 0)
            review_out = json.loads(buf.getvalue())
            self.assertIn("kozo", review_out["blocked_fibers"])

            buf = io.StringIO()
            with contextlib.redirect_stdout(buf):
                rc = cli_main(["--db-path", db, "calibrate", "issue", "--input-json", sample])
            self.assertEqual(rc, 0)
            issued = json.loads(buf.getvalue())
            self.assertTrue(issued["ok"])
            sheet_id = issued["sheet_id"]

            buf = io.StringIO()
            with contextlib.redirect_stdout(buf):
                rc = cli_main(["--db-path", db, "calibration", "list"])
            self.assertEqual(rc, 0)
            listing = json.loads(buf.getvalue())
            self.assertEqual(listing["count"], 1)

            buf = io.StringIO()
            with contextlib.redirect_stdout(buf):
                rc = cli_main(["--db-path", db, "calibration", "gate",
                               "--sheet-id", sheet_id, "--paper-fiber", "bamboo"])
            self.assertEqual(rc, 0)
            gate = json.loads(buf.getvalue())
            self.assertTrue(gate["allowed"])

            buf = io.StringIO()
            with contextlib.redirect_stdout(buf):
                rc = cli_main(["--db-path", db, "calibration", "withdraw-reference",
                               "--sample-id", "REF-PASTE-COUPON-2026Q4",
                               "--reason", "cli test withdrawal"])
            self.assertEqual(rc, 0)
            cascade = json.loads(buf.getvalue())
            self.assertEqual(cascade["revoked_count"], 1)


class TestCalibrationHttp(unittest.TestCase):
    def test_http_issue_gate_withdraw_roundtrip(self) -> None:
        import threading
        import urllib.request
        from rarebook_paste_ab.server import create_http_server

        with tempfile.TemporaryDirectory() as tmp:
            db = str(Path(tmp) / "http_cal.sqlite")
            server, _ = create_http_server(host="127.0.0.1", port=0, db_path=db)
            port = server.server_address[1]
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            try:
                base = f"http://127.0.0.1:{port}"

                def post(path: str, payload: dict):
                    req = urllib.request.Request(
                        f"{base}{path}",
                        data=json.dumps(payload).encode("utf-8"),
                        headers={"Content-Type": "application/json"},
                        method="POST",
                    )
                    with urllib.request.urlopen(req, timeout=5) as resp:
                        return json.loads(resp.read().decode("utf-8"))

                def get(path: str):
                    with urllib.request.urlopen(f"{base}{path}", timeout=5) as resp:
                        return json.loads(resp.read().decode("utf-8"))

                batch = load_sample_batch()
                issued = post("/api/paste/calibration/issue", batch)
                self.assertTrue(issued["ok"])
                sheet_id = issued["sheet_id"]

                gate = get(f"/api/paste/calibration/gate?sheet_id={sheet_id}&paper_fiber=bamboo")
                self.assertTrue(gate["allowed"])
                gate_kozo = get(f"/api/paste/calibration/gate?sheet_id={sheet_id}&paper_fiber=kozo")
                self.assertFalse(gate_kozo["allowed"])

                sheets = get("/api/paste/calibration/sheets")
                self.assertEqual(sheets["count"], 1)

                cascade = post("/api/paste/calibration/withdraw-reference",
                               {"sample_id": "REF-PASTE-COUPON-2026Q4", "reason": "http withdraw"})
                self.assertEqual(cascade["revoked_count"], 1)

                gate_after = get(f"/api/paste/calibration/gate?sheet_id={sheet_id}&paper_fiber=bamboo")
                self.assertFalse(gate_after["allowed"])
                self.assertEqual(gate_after["reason_code"],
                                 "SHEET_REVOKED_REFERENCE_SAMPLE_WITHDRAWN")

                verify = get(f"/api/paste/calibration/verify?sheet_id={sheet_id}")
                self.assertTrue(verify["valid"])

                import urllib.error
                try:
                    get("/api/paste/calibration/sheet?sheet_id=CS-DOES-NOT-EXIST")
                    self.fail("expected 404 for unknown sheet")
                except urllib.error.HTTPError as ctx:
                    self.assertEqual(ctx.code, 404)

                routes = get("/routes")
                self.assertGreaterEqual(len(routes["routes"]), 18)
            finally:
                server.shutdown()
                server.server_close()


def asdict_safe(obj):
    if hasattr(obj, "__dataclass_fields__"):
        from dataclasses import asdict
        return asdict(obj)
    return str(obj)


if __name__ == "__main__":
    unittest.main(verbosity=2)
