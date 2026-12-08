import json
import sqlite3
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional


class OptimisticLockError(RuntimeError):
    """Raised when an experiment mutation encounters a stale version."""


class ReadOnlyStorageError(RuntimeError):
    """Raised when mutating operations run under read-only fallback mode."""


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


class PasteWalDatabase:
    """SQLite WAL storage with BEGIN IMMEDIATE optimistic locking and read-only fallback."""

    def __init__(self, db_path: str, seed_experiments: Optional[List[Dict[str, Any]]] = None) -> None:
        self.db_path = Path(db_path)
        self.read_only_fallback: bool = False
        self.fallback_reason: str = ""
        self._memory_experiments: Dict[str, Dict[str, Any]] = {}
        self._memory_audit: List[Dict[str, Any]] = []
        self._memory_ledger: List[Dict[str, Any]] = []
        self._init_storage(seed_experiments or [])

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(str(self.db_path), timeout=5.0, isolation_level=None)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA synchronous=NORMAL")
        conn.execute("PRAGMA foreign_keys=ON")
        return conn

    def _seed_memory_snapshot(self, seed_experiments: List[Dict[str, Any]]) -> None:
        now = _utc_now_iso()
        for item in seed_experiments:
            exp_id = str(item["exp_id"])
            self._memory_experiments[exp_id] = {
                "exp_id": exp_id,
                "layer_id": str(item["layer_id"]),
                "mutex_group": str(item["mutex_group"]),
                "priority": int(item["priority"]),
                "slot_start": int(item["slot_start"]),
                "slot_end": int(item["slot_end"]),
                "status": str(item.get("status", "ACTIVE")),
                "control_recipe": str(item["control_recipe"]),
                "treatment_recipe": str(item["treatment_recipe"]),
                "traffic_split_json": json.dumps(item.get("traffic_split", {"control": 0.5, "treatment": 0.5}), sort_keys=True),
                "version": int(item.get("version", 1)),
                "config_hash": str(item.get("config_hash", "")),
                "updated_utc": now,
            }

    def _init_storage(self, seed_experiments: List[Dict[str, Any]]) -> None:
        try:
            self.db_path.parent.mkdir(parents=True, exist_ok=True)
            conn = self._connect()
        except (OSError, sqlite3.Error) as exc:
            self.read_only_fallback = True
            self.fallback_reason = f"{type(exc).__name__}: {exc}"
            self._seed_memory_snapshot(seed_experiments)
            return

        try:
            conn.execute("BEGIN IMMEDIATE")
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS paste_experiment_registry (
                    exp_id TEXT PRIMARY KEY,
                    layer_id TEXT NOT NULL,
                    mutex_group TEXT NOT NULL,
                    priority INTEGER NOT NULL,
                    slot_start INTEGER NOT NULL,
                    slot_end INTEGER NOT NULL,
                    status TEXT NOT NULL,
                    control_recipe TEXT NOT NULL,
                    treatment_recipe TEXT NOT NULL,
                    traffic_split_json TEXT NOT NULL,
                    version INTEGER NOT NULL,
                    config_hash TEXT NOT NULL,
                    updated_utc TEXT NOT NULL
                )
                """
            )
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS paste_registry_audit (
                    audit_id INTEGER PRIMARY KEY AUTOINCREMENT,
                    exp_id TEXT NOT NULL,
                    action TEXT NOT NULL,
                    prev_version INTEGER NOT NULL,
                    new_version INTEGER NOT NULL,
                    config_hash TEXT NOT NULL,
                    reason TEXT NOT NULL,
                    created_utc TEXT NOT NULL
                )
                """
            )
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS folio_assignment_ledger (
                    seq_no INTEGER PRIMARY KEY,
                    request_id TEXT NOT NULL,
                    subject_key TEXT NOT NULL,
                    config_hash TEXT NOT NULL,
                    primary_recipe_id TEXT NOT NULL,
                    decision_json TEXT NOT NULL,
                    prev_hash TEXT NOT NULL,
                    entry_hash TEXT NOT NULL,
                    recorded_utc TEXT NOT NULL
                )
                """
            )
            existing = conn.execute("SELECT COUNT(*) AS cnt FROM paste_experiment_registry").fetchone()["cnt"]
            if existing == 0 and seed_experiments:
                now = _utc_now_iso()
                for item in seed_experiments:
                    conn.execute(
                        """
                        INSERT INTO paste_experiment_registry (
                            exp_id, layer_id, mutex_group, priority, slot_start, slot_end,
                            status, control_recipe, treatment_recipe, traffic_split_json,
                            version, config_hash, updated_utc
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                        """,
                        (
                            str(item["exp_id"]),
                            str(item["layer_id"]),
                            str(item["mutex_group"]),
                            int(item["priority"]),
                            int(item["slot_start"]),
                            int(item["slot_end"]),
                            str(item.get("status", "ACTIVE")),
                            str(item["control_recipe"]),
                            str(item["treatment_recipe"]),
                            json.dumps(item.get("traffic_split", {"control": 0.5, "treatment": 0.5}), sort_keys=True),
                            int(item.get("version", 1)),
                            str(item.get("config_hash", "")),
                            now,
                        ),
                    )
            conn.execute("COMMIT")
        except sqlite3.Error as exc:
            try:
                conn.execute("ROLLBACK")
            except sqlite3.Error:
                pass
            self.read_only_fallback = True
            self.fallback_reason = f"{type(exc).__name__}: {exc}"
            self._seed_memory_snapshot(seed_experiments)
        finally:
            conn.close()

    def list_experiments(self) -> List[Dict[str, Any]]:
        if self.read_only_fallback:
            return [dict(self._memory_experiments[k]) for k in sorted(self._memory_experiments)]
        conn = self._connect()
        try:
            rows = conn.execute(
                "SELECT * FROM paste_experiment_registry ORDER BY priority DESC, exp_id ASC"
            ).fetchall()
            return [dict(r) for r in rows]
        finally:
            conn.close()

    def get_experiment(self, exp_id: str) -> Optional[Dict[str, Any]]:
        if self.read_only_fallback:
            row = self._memory_experiments.get(exp_id)
            return dict(row) if row else None
        conn = self._connect()
        try:
            row = conn.execute(
                "SELECT * FROM paste_experiment_registry WHERE exp_id = ?",
                (exp_id,),
            ).fetchone()
            return dict(row) if row else None
        finally:
            conn.close()

    def upsert_experiment_optimistic(
        self,
        spec: Dict[str, Any],
        expected_version: int,
        action: str,
        reason: str,
        config_hash: str,
    ) -> Dict[str, Any]:
        if self.read_only_fallback:
            raise ReadOnlyStorageError(f"Storage is in read-only fallback mode: {self.fallback_reason}")

        now = _utc_now_iso()
        exp_id = str(spec["exp_id"])
        new_version = expected_version + 1
        split_json = json.dumps(spec.get("traffic_split", {"control": 0.5, "treatment": 0.5}), sort_keys=True)

        conn = self._connect()
        try:
            conn.execute("BEGIN IMMEDIATE")
            existing = conn.execute(
                "SELECT version FROM paste_experiment_registry WHERE exp_id = ?",
                (exp_id,),
            ).fetchone()
            if existing is None:
                if expected_version != 0:
                    conn.execute("ROLLBACK")
                    raise OptimisticLockError(
                        f"Experiment {exp_id} does not exist; expected_version={expected_version} must be 0"
                    )
                conn.execute(
                    """
                    INSERT INTO paste_experiment_registry (
                        exp_id, layer_id, mutex_group, priority, slot_start, slot_end,
                        status, control_recipe, treatment_recipe, traffic_split_json,
                        version, config_hash, updated_utc
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        exp_id,
                        str(spec["layer_id"]),
                        str(spec["mutex_group"]),
                        int(spec["priority"]),
                        int(spec["slot_start"]),
                        int(spec["slot_end"]),
                        str(spec["status"]),
                        str(spec["control_recipe"]),
                        str(spec["treatment_recipe"]),
                        split_json,
                        1,
                        config_hash,
                        now,
                    ),
                )
                new_version = 1
            else:
                cur = conn.execute(
                    """
                    UPDATE paste_experiment_registry
                    SET layer_id = ?, mutex_group = ?, priority = ?, slot_start = ?, slot_end = ?,
                        status = ?, control_recipe = ?, treatment_recipe = ?, traffic_split_json = ?,
                        version = ?, config_hash = ?, updated_utc = ?
                    WHERE exp_id = ? AND version = ?
                    """,
                    (
                        str(spec["layer_id"]),
                        str(spec["mutex_group"]),
                        int(spec["priority"]),
                        int(spec["slot_start"]),
                        int(spec["slot_end"]),
                        str(spec["status"]),
                        str(spec["control_recipe"]),
                        str(spec["treatment_recipe"]),
                        split_json,
                        new_version,
                        config_hash,
                        now,
                        exp_id,
                        expected_version,
                    ),
                )
                if cur.rowcount == 0:
                    actual = int(existing["version"])
                    conn.execute("ROLLBACK")
                    raise OptimisticLockError(
                        f"Optimistic lock conflict on {exp_id}: expected v{expected_version}, actual v{actual}"
                    )

            conn.execute(
                """
                INSERT INTO paste_registry_audit (
                    exp_id, action, prev_version, new_version, config_hash, reason, created_utc
                ) VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                (exp_id, action, expected_version, new_version, config_hash, reason, now),
            )
            conn.execute(
                "UPDATE paste_experiment_registry SET config_hash = ? WHERE exp_id != ?",
                (config_hash, exp_id),
            )
            conn.execute("COMMIT")
            updated = conn.execute(
                "SELECT * FROM paste_experiment_registry WHERE exp_id = ?",
                (exp_id,),
            ).fetchone()
            return dict(updated)
        except sqlite3.Error as exc:
            try:
                conn.execute("ROLLBACK")
            except sqlite3.Error:
                pass
            raise RuntimeError(f"SQLite WAL error during optimistic mutation: {exc}") from exc
        finally:
            conn.close()

    def append_ledger_entry(self, entry: Dict[str, Any]) -> None:
        if self.read_only_fallback:
            self._memory_ledger.append(dict(entry))
            return
        conn = self._connect()
        try:
            conn.execute("BEGIN IMMEDIATE")
            conn.execute(
                """
                INSERT INTO folio_assignment_ledger (
                    seq_no, request_id, subject_key, config_hash, primary_recipe_id,
                    decision_json, prev_hash, entry_hash, recorded_utc
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    int(entry["seq_no"]),
                    str(entry["request_id"]),
                    str(entry["subject_key"]),
                    str(entry["config_hash"]),
                    str(entry["primary_recipe_id"]),
                    str(entry["decision_json"]),
                    str(entry["prev_hash"]),
                    str(entry["entry_hash"]),
                    str(entry["recorded_utc"]),
                ),
            )
            conn.execute("COMMIT")
        finally:
            conn.close()

    def list_ledger_entries(self) -> List[Dict[str, Any]]:
        if self.read_only_fallback:
            return [dict(item) for item in self._memory_ledger]
        conn = self._connect()
        try:
            rows = conn.execute("SELECT * FROM folio_assignment_ledger ORDER BY seq_no ASC").fetchall()
            return [dict(r) for r in rows]
        finally:
            conn.close()

    def list_audit_events(self) -> List[Dict[str, Any]]:
        if self.read_only_fallback:
            return [dict(item) for item in self._memory_audit]
        conn = self._connect()
        try:
            rows = conn.execute("SELECT * FROM paste_registry_audit ORDER BY audit_id ASC").fetchall()
            return [dict(r) for r in rows]
        finally:
            conn.close()
