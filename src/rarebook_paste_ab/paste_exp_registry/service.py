import hashlib
import json
from typing import Any, Callable, Dict, List, Optional, Tuple

from rarebook_paste_ab.brittle_cap_breaker.service import BrittleCapBreakerService
from rarebook_paste_ab.folio_ab_ledger.service import FolioAbLedgerService
from rarebook_paste_ab.paste_wal_db import PasteWalDatabase
from rarebook_paste_ab.starch_ortho_matrix.contracts import OrthoExperimentSpec
from rarebook_paste_ab.starch_ortho_matrix.service import StarchOrthoMatrixService

from .contracts import (
    ExperimentSnapshot,
    RegistryMutationReceipt,
    RegistryStatusSummary,
)


def compute_config_hash(experiments: List[Dict[str, Any]]) -> str:
    canonical_rows = []
    for row in sorted(experiments, key=lambda item: str(item["exp_id"])):
        split = row.get("traffic_split")
        if split is None and "traffic_split_json" in row:
            split = json.loads(row["traffic_split_json"])
        canonical_rows.append(
            {
                "exp_id": str(row["exp_id"]),
                "layer_id": str(row["layer_id"]),
                "mutex_group": str(row["mutex_group"]),
                "priority": int(row["priority"]),
                "slot_start": int(row["slot_start"]),
                "slot_end": int(row["slot_end"]),
                "status": str(row["status"]),
                "control_recipe": str(row["control_recipe"]),
                "treatment_recipe": str(row["treatment_recipe"]),
                "traffic_split": split or {"control": 0.5, "treatment": 0.5},
                "version": int(row.get("version", 1)),
            }
        )
    encoded = json.dumps(canonical_rows, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return hashlib.sha256(encoded.encode("utf-8")).hexdigest()


class PasteExpRegistryService:
    """Manages versioned experiment specs in SQLite WAL and broadcasts cache invalidation."""

    def __init__(
        self,
        db: PasteWalDatabase,
        matrix_service: Optional[StarchOrthoMatrixService] = None,
        breaker_service: Optional[BrittleCapBreakerService] = None,
        ledger_service: Optional[FolioAbLedgerService] = None,
    ) -> None:
        self.db = db
        self._matrix_service = matrix_service
        self._breaker_service = breaker_service
        self._ledger_service = ledger_service
        self._listeners: List[Tuple[str, Callable[[str, int], None]]] = []
        self._epoch_version = 1
        self._current_config_hash = compute_config_hash(self.db.list_experiments())
        self._broadcast_invalidation()

    def attach_downstream_services(
        self,
        matrix_service: StarchOrthoMatrixService,
        breaker_service: BrittleCapBreakerService,
        ledger_service: FolioAbLedgerService,
    ) -> None:
        self._matrix_service = matrix_service
        self._breaker_service = breaker_service
        self._ledger_service = ledger_service
        self._broadcast_invalidation()

    def register_listener(self, name: str, callback: Callable[[str, int], None]) -> None:
        self._listeners.append((name, callback))

    def _broadcast_invalidation(self) -> Tuple[str, ...]:
        notified: List[str] = []
        if self._matrix_service is not None:
            self._matrix_service.invalidate_cache(self._current_config_hash, self._epoch_version)
            notified.append("starch_ortho_matrix")
        if self._breaker_service is not None:
            self._breaker_service.invalidate_cache(self._current_config_hash, self._epoch_version)
            notified.append("brittle_cap_breaker")
        if self._ledger_service is not None:
            self._ledger_service.invalidate_cache(self._current_config_hash, self._epoch_version)
            notified.append("folio_ab_ledger")
        for name, cb in self._listeners:
            cb(self._current_config_hash, self._epoch_version)
            notified.append(name)
        return tuple(notified)

    @property
    def current_config_hash(self) -> str:
        return self._current_config_hash

    @property
    def epoch_version(self) -> int:
        return self._epoch_version

    def _row_to_snapshot(self, row: Dict[str, Any]) -> ExperimentSnapshot:
        split = json.loads(row["traffic_split_json"]) if "traffic_split_json" in row else row.get("traffic_split", {})
        return ExperimentSnapshot(
            exp_id=str(row["exp_id"]),
            layer_id=str(row["layer_id"]),
            mutex_group=str(row["mutex_group"]),
            priority=int(row["priority"]),
            slot_start=int(row["slot_start"]),
            slot_end=int(row["slot_end"]),
            status=str(row["status"]),
            control_recipe=str(row["control_recipe"]),
            treatment_recipe=str(row["treatment_recipe"]),
            traffic_split={k: float(v) for k, v in split.items()},
            version=int(row["version"]),
            config_hash=str(row.get("config_hash") or self._current_config_hash),
            updated_utc=str(row["updated_utc"]),
        )

    def list_snapshots(self) -> List[ExperimentSnapshot]:
        return [self._row_to_snapshot(row) for row in self.db.list_experiments()]

    def list_ortho_specs(self) -> List[OrthoExperimentSpec]:
        specs: List[OrthoExperimentSpec] = []
        for snap in self.list_snapshots():
            specs.append(
                OrthoExperimentSpec(
                    exp_id=snap.exp_id,
                    layer_id=snap.layer_id,
                    mutex_group=snap.mutex_group,
                    priority=snap.priority,
                    slot_start=snap.slot_start,
                    slot_end=snap.slot_end,
                    status=snap.status,
                    control_recipe=snap.control_recipe,
                    treatment_recipe=snap.treatment_recipe,
                    traffic_split=snap.traffic_split,
                    version=snap.version,
                )
            )
        return specs

    def status_summary(self) -> RegistryStatusSummary:
        snaps = self.list_snapshots()
        active_cnt = sum(1 for s in snaps if s.status == "ACTIVE")
        tripped_cnt = sum(1 for s in snaps if s.status == "TRIPPED")
        return RegistryStatusSummary(
            config_hash=self._current_config_hash,
            epoch_version=self._epoch_version,
            experiment_count=len(snaps),
            active_count=active_cnt,
            tripped_count=tripped_cnt,
            read_only_fallback=self.db.read_only_fallback,
            fallback_reason=self.db.fallback_reason,
            experiments=snaps,
        )

    def _mutate_with_broadcast(
        self,
        spec: Dict[str, Any],
        expected_version: int,
        action: str,
        reason: str,
    ) -> RegistryMutationReceipt:
        current_rows = self.db.list_experiments()
        projected: List[Dict[str, Any]] = []
        found = False
        next_ver = 1 if expected_version == 0 else expected_version + 1
        for row in current_rows:
            if row["exp_id"] == spec["exp_id"]:
                found = True
                merged = dict(spec)
                merged["version"] = next_ver
                projected.append(merged)
            else:
                projected.append(row)
        if not found:
            merged = dict(spec)
            merged["version"] = 1
            projected.append(merged)

        new_hash = compute_config_hash(projected)
        updated = self.db.upsert_experiment_optimistic(
            spec=spec,
            expected_version=expected_version,
            action=action,
            reason=reason,
            config_hash=new_hash,
        )
        self._current_config_hash = compute_config_hash(self.db.list_experiments())
        self._epoch_version += 1
        targets = self._broadcast_invalidation()
        return RegistryMutationReceipt(
            exp_id=str(updated["exp_id"]),
            action=action,
            prev_version=expected_version,
            new_version=int(updated["version"]),
            status=str(updated["status"]),
            config_hash=self._current_config_hash,
            epoch_version=self._epoch_version,
            invalidated_targets=targets,
            reason=reason,
        )

    def publish_experiment(
        self,
        spec: Dict[str, Any],
        expected_version: int,
        reason: str = "publish",
    ) -> RegistryMutationReceipt:
        payload = dict(spec)
        payload.setdefault("status", "ACTIVE")
        return self._mutate_with_broadcast(payload, expected_version, action="PUBLISH", reason=reason)

    def rollback_experiment(
        self,
        exp_id: str,
        expected_version: Optional[int] = None,
        reason: str = "manual_rollback",
    ) -> RegistryMutationReceipt:
        existing = self.db.get_experiment(exp_id)
        if existing is None:
            raise KeyError(f"Unknown experiment: {exp_id}")
        exp_ver = int(existing["version"]) if expected_version is None else expected_version
        spec = {
            "exp_id": existing["exp_id"],
            "layer_id": existing["layer_id"],
            "mutex_group": existing["mutex_group"],
            "priority": existing["priority"],
            "slot_start": existing["slot_start"],
            "slot_end": existing["slot_end"],
            "status": "ROLLED_BACK",
            "control_recipe": existing["control_recipe"],
            "treatment_recipe": existing["control_recipe"],
            "traffic_split": {"control": 1.0, "treatment": 0.0},
        }
        return self._mutate_with_broadcast(spec, exp_ver, action="ROLLBACK", reason=reason)

    def trip_experiment(
        self,
        exp_id: str,
        expected_version: Optional[int] = None,
        reason: str = "guardrail_auto_trip",
    ) -> RegistryMutationReceipt:
        existing = self.db.get_experiment(exp_id)
        if existing is None:
            raise KeyError(f"Unknown experiment: {exp_id}")
        exp_ver = int(existing["version"]) if expected_version is None else expected_version
        spec = {
            "exp_id": existing["exp_id"],
            "layer_id": existing["layer_id"],
            "mutex_group": existing["mutex_group"],
            "priority": existing["priority"],
            "slot_start": existing["slot_start"],
            "slot_end": existing["slot_end"],
            "status": "TRIPPED",
            "control_recipe": existing["control_recipe"],
            "treatment_recipe": existing["control_recipe"],
            "traffic_split": {"control": 1.0, "treatment": 0.0},
        }
        return self._mutate_with_broadcast(spec, exp_ver, action="AUTO_TRIP", reason=reason)
