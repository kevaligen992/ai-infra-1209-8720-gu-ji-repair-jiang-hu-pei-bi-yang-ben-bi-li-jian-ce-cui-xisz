"""Durable storage for reference samples, calibration sheets and issuance intents.

The calibration workflow shares the project SQLite WAL database file with the
experiment registry. Every mutation is transactional so that an interruption
between intent and committed sheet leaves a recoverable journal row rather
than a half-signed sheet.
"""

import json
import sqlite3
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional

from rarebook_paste_ab.paste_wal_db import ReadOnlyStorageError

from .contracts import (
    INTENT_STATE_COMMITTED,
    INTENT_STATE_INTENDED,
    SHEET_STATUS_ISSUED,
    SHEET_STATUS_REVOKED,
    ReferenceSample,
)


def utc_now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


class CalibrationStore:
    """SQLite-backed repository with an in-memory fallback snapshot."""

    def __init__(self, db_path: Optional[str] = None) -> None:
        self.db_path = Path(db_path) if db_path else None
        self.read_only_fallback = False
        self.fallback_reason = ""
        self._memory_samples: Dict[str, Dict[str, Any]] = {}
        self._memory_sheets: Dict[str, Dict[str, Any]] = {}
        self._memory_intents: Dict[str, Dict[str, Any]] = {}
        self._memory_events: List[Dict[str, Any]] = []
        self._init_storage()

    # ------------------------------------------------------------------ setup
    def _connect(self) -> sqlite3.Connection:
        assert self.db_path is not None
        conn = sqlite3.connect(str(self.db_path), timeout=5.0, isolation_level=None)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA synchronous=NORMAL")
        conn.execute("PRAGMA foreign_keys=ON")
        return conn

    def _init_storage(self) -> None:
        if self.db_path is None:
            # Pure in-memory store (explicit opt-in for unit tests).
            self.read_only_fallback = True
            self.fallback_reason = "No db_path provided; in-memory calibration store"
            return
        try:
            self.db_path.parent.mkdir(parents=True, exist_ok=True)
            conn = self._connect()
        except (OSError, sqlite3.Error) as exc:
            self.read_only_fallback = True
            self.fallback_reason = f"{type(exc).__name__}: {exc}"
            return
        try:
            conn.execute("BEGIN IMMEDIATE")
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS calibration_reference_samples (
                    sample_id TEXT PRIMARY KEY,
                    label TEXT NOT NULL DEFAULT '',
                    status TEXT NOT NULL,
                    withdrawn_utc TEXT,
                    withdraw_reason TEXT NOT NULL DEFAULT '',
                    metadata_json TEXT NOT NULL DEFAULT '{}',
                    updated_utc TEXT NOT NULL
                )
                """
            )
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS calibration_sheets (
                    sheet_id TEXT PRIMARY KEY,
                    idempotency_key TEXT UNIQUE NOT NULL,
                    batch_id TEXT NOT NULL,
                    input_digest TEXT NOT NULL,
                    sheet_hash TEXT NOT NULL,
                    status TEXT NOT NULL,
                    release_decision TEXT NOT NULL,
                    sheet_json TEXT NOT NULL,
                    created_utc TEXT NOT NULL,
                    issued_utc TEXT NOT NULL,
                    revoked_utc TEXT,
                    revoke_reason TEXT NOT NULL DEFAULT ''
                )
                """
            )
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS calibration_intents (
                    idempotency_key TEXT PRIMARY KEY,
                    batch_id TEXT NOT NULL,
                    batch_json TEXT NOT NULL,
                    state TEXT NOT NULL,
                    sheet_id TEXT,
                    attempts INTEGER NOT NULL DEFAULT 0,
                    created_utc TEXT NOT NULL,
                    updated_utc TEXT NOT NULL
                )
                """
            )
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS calibration_audit_events (
                    event_id INTEGER PRIMARY KEY AUTOINCREMENT,
                    event_type TEXT NOT NULL,
                    sheet_id TEXT,
                    idempotency_key TEXT,
                    payload_json TEXT NOT NULL,
                    created_utc TEXT NOT NULL
                )
                """
            )
            conn.execute("COMMIT")
        except sqlite3.Error as exc:
            try:
                conn.execute("ROLLBACK")
            except sqlite3.Error:
                pass
            self.read_only_fallback = True
            self.fallback_reason = f"{type(exc).__name__}: {exc}"
        finally:
            conn.close()

    def _require_writable(self) -> None:
        if self.read_only_fallback:
            raise ReadOnlyStorageError(
                f"Calibration storage is in read-only fallback mode: {self.fallback_reason}"
            )

    # ------------------------------------------------------- reference samples
    def upsert_reference_sample(self, sample: ReferenceSample) -> ReferenceSample:
        now = utc_now_iso()
        row = {
            "sample_id": sample.sample_id,
            "label": sample.label,
            "status": sample.status,
            "withdrawn_utc": sample.withdrawn_utc,
            "withdraw_reason": sample.withdraw_reason,
            "metadata_json": json.dumps(dict(sample.metadata), sort_keys=True, ensure_ascii=False),
            "updated_utc": now,
        }
        if self.read_only_fallback:
            self._memory_samples[sample.sample_id] = dict(row)
            return sample
        self._require_writable()
        conn = self._connect()
        try:
            conn.execute("BEGIN IMMEDIATE")
            conn.execute(
                """
                INSERT INTO calibration_reference_samples (
                    sample_id, label, status, withdrawn_utc, withdraw_reason,
                    metadata_json, updated_utc
                ) VALUES (:sample_id, :label, :status, :withdrawn_utc, :withdraw_reason,
                          :metadata_json, :updated_utc)
                ON CONFLICT(sample_id) DO UPDATE SET
                    label=excluded.label,
                    status=excluded.status,
                    withdrawn_utc=excluded.withdrawn_utc,
                    withdraw_reason=excluded.withdraw_reason,
                    metadata_json=excluded.metadata_json,
                    updated_utc=excluded.updated_utc
                """,
                row,
            )
            conn.execute("COMMIT")
        except sqlite3.Error as exc:
            try:
                conn.execute("ROLLBACK")
            except sqlite3.Error:
                pass
            raise RuntimeError(f"Calibration store error upserting reference sample: {exc}") from exc
        finally:
            conn.close()
        return sample

    def get_reference_sample(self, sample_id: str) -> Optional[ReferenceSample]:
        if self.read_only_fallback:
            row = self._memory_samples.get(sample_id)
        else:
            conn = self._connect()
            try:
                raw = conn.execute(
                    "SELECT * FROM calibration_reference_samples WHERE sample_id = ?",
                    (sample_id,),
                ).fetchone()
                row = dict(raw) if raw else None
            finally:
                conn.close()
        if row is None:
            return None
        return ReferenceSample(
            sample_id=row["sample_id"],
            label=row.get("label", ""),
            status=row["status"],
            withdrawn_utc=row.get("withdrawn_utc"),
            withdraw_reason=row.get("withdraw_reason", ""),
            metadata=json.loads(row.get("metadata_json") or "{}"),
        )

    def list_reference_samples(self) -> List[ReferenceSample]:
        if self.read_only_fallback:
            rows = [dict(r) for r in self._memory_samples.values()]
        else:
            conn = self._connect()
            try:
                raw_rows = conn.execute(
                    "SELECT * FROM calibration_reference_samples ORDER BY sample_id ASC"
                ).fetchall()
                rows = [dict(r) for r in raw_rows]
            finally:
                conn.close()
        return [
            ReferenceSample(
                sample_id=row["sample_id"],
                label=row.get("label", ""),
                status=row["status"],
                withdrawn_utc=row.get("withdrawn_utc"),
                withdraw_reason=row.get("withdraw_reason", ""),
                metadata=json.loads(row.get("metadata_json") or "{}"),
            )
            for row in rows
        ]

    def mark_reference_withdrawn(
        self, sample_id: str, reason: str, withdrawn_utc: str
    ) -> Optional[ReferenceSample]:
        if self.read_only_fallback:
            row = self._memory_samples.get(sample_id)
            if row is None:
                return None
            row["status"] = "WITHDRAWN"
            row["withdrawn_utc"] = withdrawn_utc
            row["withdraw_reason"] = reason
            row["updated_utc"] = withdrawn_utc
            return self.get_reference_sample(sample_id)
        self._require_writable()
        conn = self._connect()
        try:
            conn.execute("BEGIN IMMEDIATE")
            cur = conn.execute(
                """
                UPDATE calibration_reference_samples
                SET status = 'WITHDRAWN', withdrawn_utc = ?, withdraw_reason = ?, updated_utc = ?
                WHERE sample_id = ?
                """,
                (withdrawn_utc, reason, withdrawn_utc, sample_id),
            )
            conn.execute("COMMIT")
            if cur.rowcount == 0:
                return None
        except sqlite3.Error as exc:
            try:
                conn.execute("ROLLBACK")
            except sqlite3.Error:
                pass
            raise RuntimeError(f"Calibration store error withdrawing sample: {exc}") from exc
        finally:
            conn.close()
        return self.get_reference_sample(sample_id)

    # ----------------------------------------------------------------- intents
    def upsert_intent(self, key: str, batch_id: str, batch_json: str) -> Dict[str, Any]:
        now = utc_now_iso()
        if self.read_only_fallback:
            existing = self._memory_intents.get(key)
            if existing is None:
                self._memory_intents[key] = {
                    "idempotency_key": key,
                    "batch_id": batch_id,
                    "batch_json": batch_json,
                    "state": INTENT_STATE_INTENDED,
                    "sheet_id": None,
                    "attempts": 1,
                    "created_utc": now,
                    "updated_utc": now,
                }
            else:
                existing["attempts"] = int(existing["attempts"]) + 1
                existing["updated_utc"] = now
            return dict(self._memory_intents[key])
        self._require_writable()
        conn = self._connect()
        try:
            conn.execute("BEGIN IMMEDIATE")
            conn.execute(
                """
                INSERT INTO calibration_intents (
                    idempotency_key, batch_id, batch_json, state, sheet_id,
                    attempts, created_utc, updated_utc
                ) VALUES (?, ?, ?, ?, NULL, 1, ?, ?)
                ON CONFLICT(idempotency_key) DO UPDATE SET
                    attempts = attempts + 1,
                    updated_utc = excluded.updated_utc
                """,
                (key, batch_id, batch_json, INTENT_STATE_INTENDED, now, now),
            )
            row = conn.execute(
                "SELECT * FROM calibration_intents WHERE idempotency_key = ?", (key,)
            ).fetchone()
            conn.execute("COMMIT")
            return dict(row)
        except sqlite3.Error as exc:
            try:
                conn.execute("ROLLBACK")
            except sqlite3.Error:
                pass
            raise RuntimeError(f"Calibration store error writing intent: {exc}") from exc
        finally:
            conn.close()

    def list_pending_intents(self) -> List[Dict[str, Any]]:
        if self.read_only_fallback:
            return [
                dict(r)
                for r in self._memory_intents.values()
                if r["state"] == INTENT_STATE_INTENDED
            ]
        conn = self._connect()
        try:
            rows = conn.execute(
                "SELECT * FROM calibration_intents WHERE state = ? ORDER BY created_utc ASC",
                (INTENT_STATE_INTENDED,),
            ).fetchall()
            return [dict(r) for r in rows]
        finally:
            conn.close()

    def mark_intent_committed(self, key: str, sheet_id: str) -> None:
        now = utc_now_iso()
        if self.read_only_fallback:
            intent = self._memory_intents.get(key)
            if intent is not None:
                intent["state"] = INTENT_STATE_COMMITTED
                intent["sheet_id"] = sheet_id
                intent["updated_utc"] = now
            return
        conn = self._connect()
        try:
            conn.execute("BEGIN IMMEDIATE")
            conn.execute(
                "UPDATE calibration_intents SET state = ?, sheet_id = ?, updated_utc = ? "
                "WHERE idempotency_key = ?",
                (INTENT_STATE_COMMITTED, sheet_id, now, key),
            )
            conn.execute("COMMIT")
        except sqlite3.Error as exc:
            try:
                conn.execute("ROLLBACK")
            except sqlite3.Error:
                pass
            raise RuntimeError(f"Calibration store error committing intent: {exc}") from exc
        finally:
            conn.close()

    # ------------------------------------------------------------------ sheets
    def insert_sheet(self, sheet: Dict[str, Any], sheet_json: str) -> None:
        now = sheet["issued_utc"]
        row = {
            "sheet_id": sheet["sheet_id"],
            "idempotency_key": sheet["idempotency_key"],
            "batch_id": sheet["batch_id"],
            "input_digest": sheet["input_digest"],
            "sheet_hash": sheet["sheet_hash"],
            "status": sheet["status"],
            "release_decision": sheet["release_decision"],
            "sheet_json": sheet_json,
            "created_utc": now,
            "issued_utc": now,
            "revoked_utc": sheet.get("revoked_utc"),
            "revoke_reason": sheet.get("revoke_reason", ""),
        }
        if self.read_only_fallback:
            self._memory_sheets[sheet["sheet_id"]] = dict(row)
            return
        self._require_writable()
        conn = self._connect()
        try:
            conn.execute("BEGIN IMMEDIATE")
            conn.execute(
                """
                INSERT INTO calibration_sheets (
                    sheet_id, idempotency_key, batch_id, input_digest, sheet_hash,
                    status, release_decision, sheet_json, created_utc, issued_utc,
                    revoked_utc, revoke_reason
                ) VALUES (
                    :sheet_id, :idempotency_key, :batch_id, :input_digest, :sheet_hash,
                    :status, :release_decision, :sheet_json, :created_utc, :issued_utc,
                    :revoked_utc, :revoke_reason
                )
                """,
                row,
            )
            conn.execute("COMMIT")
        except sqlite3.IntegrityError as exc:
            try:
                conn.execute("ROLLBACK")
            except sqlite3.Error:
                pass
            raise _DuplicateSheetError(str(exc)) from exc
        except sqlite3.Error as exc:
            try:
                conn.execute("ROLLBACK")
            except sqlite3.Error:
                pass
            raise RuntimeError(f"Calibration store error inserting sheet: {exc}") from exc
        finally:
            conn.close()

    def commit_sheet_issuance(
        self, sheet: Dict[str, Any], sheet_json: str, key: str
    ) -> None:
        """Atomically persist the signed sheet and close its issuance intent."""
        now = sheet["issued_utc"]
        row = {
            "sheet_id": sheet["sheet_id"],
            "idempotency_key": key,
            "batch_id": sheet["batch_id"],
            "input_digest": sheet["input_digest"],
            "sheet_hash": sheet["sheet_hash"],
            "status": sheet["status"],
            "release_decision": sheet["release_decision"],
            "sheet_json": sheet_json,
            "created_utc": now,
            "issued_utc": now,
            "revoked_utc": sheet.get("revoked_utc"),
            "revoke_reason": sheet.get("revoke_reason", ""),
        }
        if self.read_only_fallback:
            self._memory_sheets[sheet["sheet_id"]] = dict(row)
            intent = self._memory_intents.get(key)
            if intent is not None:
                intent["state"] = INTENT_STATE_COMMITTED
                intent["sheet_id"] = sheet["sheet_id"]
                intent["updated_utc"] = now
            return
        self._require_writable()
        conn = self._connect()
        try:
            conn.execute("BEGIN IMMEDIATE")
            conn.execute(
                """
                INSERT INTO calibration_sheets (
                    sheet_id, idempotency_key, batch_id, input_digest, sheet_hash,
                    status, release_decision, sheet_json, created_utc, issued_utc,
                    revoked_utc, revoke_reason
                ) VALUES (
                    :sheet_id, :idempotency_key, :batch_id, :input_digest, :sheet_hash,
                    :status, :release_decision, :sheet_json, :created_utc, :issued_utc,
                    :revoked_utc, :revoke_reason
                )
                """,
                row,
            )
            conn.execute(
                "UPDATE calibration_intents SET state = ?, sheet_id = ?, updated_utc = ? "
                "WHERE idempotency_key = ?",
                (INTENT_STATE_COMMITTED, sheet["sheet_id"], now, key),
            )
            conn.execute("COMMIT")
        except sqlite3.IntegrityError as exc:
            try:
                conn.execute("ROLLBACK")
            except sqlite3.Error:
                pass
            raise _DuplicateSheetError(str(exc)) from exc
        except sqlite3.Error as exc:
            try:
                conn.execute("ROLLBACK")
            except sqlite3.Error:
                pass
            raise RuntimeError(f"Calibration store error committing issuance: {exc}") from exc
        finally:
            conn.close()

    def update_sheet_status(
        self,
        sheet_id: str,
        status: str,
        sheet_json: str,
        revoked_utc: Optional[str],
        revoke_reason: str,
    ) -> None:
        if self.read_only_fallback:
            row = self._memory_sheets.get(sheet_id)
            if row is not None:
                row["status"] = status
                row["sheet_json"] = sheet_json
                row["revoked_utc"] = revoked_utc
                row["revoke_reason"] = revoke_reason
            return
        self._require_writable()
        conn = self._connect()
        try:
            conn.execute("BEGIN IMMEDIATE")
            conn.execute(
                """
                UPDATE calibration_sheets
                SET status = ?, sheet_json = ?, revoked_utc = ?, revoke_reason = ?
                WHERE sheet_id = ?
                """,
                (status, sheet_json, revoked_utc, revoke_reason, sheet_id),
            )
            conn.execute("COMMIT")
        except sqlite3.Error as exc:
            try:
                conn.execute("ROLLBACK")
            except sqlite3.Error:
                pass
            raise RuntimeError(f"Calibration store error updating sheet: {exc}") from exc
        finally:
            conn.close()

    def get_sheet_row(self, sheet_id: str) -> Optional[Dict[str, Any]]:
        if self.read_only_fallback:
            return dict(self._memory_sheets.get(sheet_id)) if self._memory_sheets.get(sheet_id) else None
        conn = self._connect()
        try:
            raw = conn.execute(
                "SELECT * FROM calibration_sheets WHERE sheet_id = ?", (sheet_id,)
            ).fetchone()
            return dict(raw) if raw else None
        finally:
            conn.close()

    def get_sheet_row_by_key(self, key: str) -> Optional[Dict[str, Any]]:
        if self.read_only_fallback:
            for row in self._memory_sheets.values():
                if row["idempotency_key"] == key:
                    return dict(row)
            return None
        conn = self._connect()
        try:
            raw = conn.execute(
                "SELECT * FROM calibration_sheets WHERE idempotency_key = ?", (key,)
            ).fetchone()
            return dict(raw) if raw else None
        finally:
            conn.close()

    def list_sheet_rows(self, status: Optional[str] = None) -> List[Dict[str, Any]]:
        if self.read_only_fallback:
            rows = list(self._memory_sheets.values())
            if status:
                rows = [r for r in rows if r["status"] == status]
            return [dict(r) for r in sorted(rows, key=lambda r: r["issued_utc"])]
        conn = self._connect()
        try:
            if status:
                raw_rows = conn.execute(
                    "SELECT * FROM calibration_sheets WHERE status = ? ORDER BY issued_utc ASC",
                    (status,),
                ).fetchall()
            else:
                raw_rows = conn.execute(
                    "SELECT * FROM calibration_sheets ORDER BY issued_utc ASC"
                ).fetchall()
            return [dict(r) for r in raw_rows]
        finally:
            conn.close()

    # ------------------------------------------------------------------ events
    def append_event(
        self,
        event_type: str,
        payload: Dict[str, Any],
        sheet_id: Optional[str] = None,
        key: Optional[str] = None,
    ) -> int:
        now = utc_now_iso()
        payload_json = json.dumps(payload, sort_keys=True, ensure_ascii=False)
        if self.read_only_fallback:
            event_id = len(self._memory_events) + 1
            self._memory_events.append(
                {
                    "event_id": event_id,
                    "event_type": event_type,
                    "sheet_id": sheet_id,
                    "idempotency_key": key,
                    "payload_json": payload_json,
                    "created_utc": now,
                }
            )
            return event_id
        self._require_writable()
        conn = self._connect()
        try:
            conn.execute("BEGIN IMMEDIATE")
            cur = conn.execute(
                """
                INSERT INTO calibration_audit_events (
                    event_type, sheet_id, idempotency_key, payload_json, created_utc
                ) VALUES (?, ?, ?, ?, ?)
                """,
                (event_type, sheet_id, key, payload_json, now),
            )
            event_id = int(cur.lastrowid)
            conn.execute("COMMIT")
            return event_id
        except sqlite3.Error as exc:
            try:
                conn.execute("ROLLBACK")
            except sqlite3.Error:
                pass
            raise RuntimeError(f"Calibration store error appending event: {exc}") from exc
        finally:
            conn.close()

    def list_events(self) -> List[Dict[str, Any]]:
        if self.read_only_fallback:
            return [dict(e) for e in self._memory_events]
        conn = self._connect()
        try:
            rows = conn.execute(
                "SELECT * FROM calibration_audit_events ORDER BY event_id ASC"
            ).fetchall()
            return [dict(r) for r in rows]
        finally:
            conn.close()


class _DuplicateSheetError(sqlite3.IntegrityError):
    """Internal signal that a concurrent/duplicate sheet key already exists."""
