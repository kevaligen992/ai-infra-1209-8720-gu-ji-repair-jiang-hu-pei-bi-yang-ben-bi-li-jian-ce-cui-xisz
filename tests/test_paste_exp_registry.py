import tempfile
import unittest
from pathlib import Path

from rarebook_paste_ab.brittle_cap_breaker.service import BrittleCapBreakerService
from rarebook_paste_ab.folio_ab_ledger.service import FolioAbLedgerService
from rarebook_paste_ab.paste_exp_registry.service import PasteExpRegistryService
from rarebook_paste_ab.paste_wal_db import (
    OptimisticLockError,
    PasteWalDatabase,
    ReadOnlyStorageError,
)
from rarebook_paste_ab.starch_ortho_matrix.service import StarchOrthoMatrixService


def _seed_specs():
    return [
        {
            "exp_id": "exp_visc_01",
            "layer_id": "paste_viscosity_layer",
            "mutex_group": "folio_adhesion_press",
            "priority": 90,
            "slot_start": 0,
            "slot_end": 500,
            "status": "ACTIVE",
            "control_recipe": "WHEAT_BASELINE_12PCT",
            "treatment_recipe": "WHEAT_LOW_ALUM_10PCT",
            "traffic_split": {"control": 0.5, "treatment": 0.5},
            "version": 1,
        }
    ]


class TestPasteExpRegistry(unittest.TestCase):
    def test_optimistic_lock_publish_increments_version_and_rejects_stale_version(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db = PasteWalDatabase(str(Path(tmp) / "registry.sqlite"), seed_experiments=_seed_specs())
            reg = PasteExpRegistryService(db)
            updated_spec = dict(_seed_specs()[0])
            updated_spec["slot_end"] = 700
            receipt = reg.publish_experiment(updated_spec, expected_version=1, reason="expand_slots")
            self.assertEqual(receipt.new_version, 2)
            with self.assertRaises(OptimisticLockError):
                reg.publish_experiment(updated_spec, expected_version=1, reason="stale_write")

    def test_broadcasts_config_hash_invalidation_to_three_downstream_modules(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db = PasteWalDatabase(str(Path(tmp) / "broadcast.sqlite"), seed_experiments=_seed_specs())
            matrix = StarchOrthoMatrixService()
            breaker = BrittleCapBreakerService()
            ledger = FolioAbLedgerService()
            reg = PasteExpRegistryService(db, matrix_service=matrix, breaker_service=breaker, ledger_service=ledger)

            init_hash = reg.current_config_hash
            self.assertEqual(matrix.cache_state.config_hash, init_hash)
            self.assertEqual(breaker.cache_state.config_hash, init_hash)
            self.assertEqual(ledger.cache_state.config_hash, init_hash)

            receipt = reg.trip_experiment("exp_visc_01", expected_version=1, reason="curl_breach")
            self.assertEqual(receipt.status, "TRIPPED")
            self.assertNotEqual(receipt.config_hash, init_hash)
            self.assertIn("starch_ortho_matrix", receipt.invalidated_targets)
            self.assertIn("brittle_cap_breaker", receipt.invalidated_targets)
            self.assertIn("folio_ab_ledger", receipt.invalidated_targets)
            self.assertEqual(matrix.cache_state.config_hash, receipt.config_hash)
            self.assertEqual(breaker.cache_state.config_hash, receipt.config_hash)
            self.assertEqual(ledger.cache_state.config_hash, receipt.config_hash)

    def test_rollback_restores_control_recipe_and_updates_epoch(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db = PasteWalDatabase(str(Path(tmp) / "rollback.sqlite"), seed_experiments=_seed_specs())
            reg = PasteExpRegistryService(db)
            receipt = reg.rollback_experiment("exp_visc_01", expected_version=1, reason="rework_spike")
            self.assertEqual(receipt.status, "ROLLED_BACK")
            snap = [s for s in reg.list_snapshots() if s.exp_id == "exp_visc_01"][0]
            self.assertEqual(snap.treatment_recipe, "WHEAT_BASELINE_12PCT")
            self.assertEqual(snap.traffic_split["control"], 1.0)

    def test_blocker_file_triggers_read_only_fallback_and_preserves_reads(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            blocker = Path(tmp) / "blocker"
            blocker.write_text("regular file blocks subdir creation", encoding="utf-8")
            db_path = blocker / "nested.sqlite"
            db = PasteWalDatabase(str(db_path), seed_experiments=_seed_specs())
            reg = PasteExpRegistryService(db)
            summary = reg.status_summary()
            self.assertTrue(summary.read_only_fallback)
            self.assertTrue(bool(summary.fallback_reason))
            self.assertEqual(summary.experiment_count, 1)
            with self.assertRaises(ReadOnlyStorageError):
                reg.trip_experiment("exp_visc_01", expected_version=1)

    def test_publish_new_experiment_requires_expected_version_zero(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db = PasteWalDatabase(str(Path(tmp) / "new_exp.sqlite"), seed_experiments=_seed_specs())
            reg = PasteExpRegistryService(db)
            new_spec = {
                "exp_id": "exp_lotus_new",
                "layer_id": "alum_buffering_layer",
                "mutex_group": "alum_ph_stability",
                "priority": 75,
                "slot_start": 0,
                "slot_end": 250,
                "status": "ACTIVE",
                "control_recipe": "WHEAT_BASELINE_12PCT",
                "treatment_recipe": "LOTUS_BLEND_09PCT",
                "traffic_split": {"control": 0.5, "treatment": 0.5},
            }
            with self.assertRaises(OptimisticLockError):
                reg.publish_experiment(new_spec, expected_version=1)
            receipt = reg.publish_experiment(new_spec, expected_version=0, reason="launch")
            self.assertEqual(receipt.new_version, 1)

    def test_custom_listener_receives_invalidation_callback(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db = PasteWalDatabase(str(Path(tmp) / "listener.sqlite"), seed_experiments=_seed_specs())
            reg = PasteExpRegistryService(db)
            events = []
            reg.register_listener("custom_observer", lambda cfg_hash, ver: events.append((cfg_hash, ver)))
            receipt = reg.trip_experiment("exp_visc_01", expected_version=1)
            self.assertEqual(len(events), 1)
            self.assertEqual(events[0], (receipt.config_hash, receipt.epoch_version))
