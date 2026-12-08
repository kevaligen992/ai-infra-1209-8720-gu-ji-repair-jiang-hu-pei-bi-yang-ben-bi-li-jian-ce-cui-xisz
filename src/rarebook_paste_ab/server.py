import argparse
import json
import os
import sys
from dataclasses import asdict
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any, Dict, List, Optional, Tuple
from urllib.parse import parse_qs, urlparse

from rarebook_paste_ab.exp_engine import PasteExperimentEngine
from rarebook_paste_ab.paste_calibration.contracts import (
    CalibrationError,
    CalibrationSheetNotFoundError,
    CalibrationSheetRevokedError,
    ReferenceSampleWithdrawnError,
    UnknownReferenceSampleError,
)
from rarebook_paste_ab.paste_wal_db import OptimisticLockError, ReadOnlyStorageError

REGISTERED_ROUTES: List[Dict[str, str]] = [
    {"method": "GET", "path": "/healthz", "summary": "Liveness and DB fallback status"},
    {"method": "GET", "path": "/routes", "summary": "List registered HTTP endpoints"},
    {"method": "GET", "path": "/api/paste/experiments", "summary": "List experiments and config_hash"},
    {"method": "POST", "path": "/api/paste/experiments/publish", "summary": "Optimistic publish experiment"},
    {"method": "POST", "path": "/api/paste/experiments/rollback", "summary": "Rollback experiment to baseline"},
    {"method": "POST", "path": "/api/paste/assign", "summary": "Route conservation request through orthogonal matrix"},
    {"method": "POST", "path": "/api/paste/guardrail/check", "summary": "Evaluate 30-day curl/SRM guardrail"},
    {"method": "GET", "path": "/api/paste/ledger", "summary": "Inspect hash-chain ledger and optional export"},
    {"method": "POST", "path": "/api/paste/probe", "summary": "Evaluate OOS ranking buckets"},
    {"method": "POST", "path": "/api/paste/calibration/review", "summary": "Unit/zero-normalised per-fibre calibration review"},
    {"method": "POST", "path": "/api/paste/calibration/issue", "summary": "Sign idempotent paste calibration sheet for a batch"},
    {"method": "GET", "path": "/api/paste/calibration/sheets", "summary": "List calibration sheets"},
    {"method": "GET", "path": "/api/paste/calibration/sheet", "summary": "Fetch one calibration sheet by sheet_id"},
    {"method": "GET", "path": "/api/paste/calibration/references", "summary": "List reference/control samples and lifecycle status"},
    {"method": "POST", "path": "/api/paste/calibration/withdraw-reference", "summary": "Withdraw reference sample and revoke dependent sheets"},
    {"method": "GET", "path": "/api/paste/calibration/gate", "summary": "Per-fibre mounting gate under a calibration sheet"},
    {"method": "POST", "path": "/api/paste/calibration/recover", "summary": "Recover interrupted calibration issuance journal"},
    {"method": "GET", "path": "/api/paste/calibration/verify", "summary": "Verify calibration sheet hash integrity"},
    {"method": "POST", "path": "/api/paste/bench", "summary": "Benchmark 100k-volume streaming calibration review"},
]


def _make_handler(engine: PasteExperimentEngine):
    class PasteRequestHandler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, format: str, *args: Any) -> None:
            return

        def _send_json(self, status_code: int, payload: Any) -> None:
            body = json.dumps(payload, sort_keys=True, ensure_ascii=False).encode("utf-8")
            self.send_response(status_code)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def _read_json_body(self) -> Dict[str, Any]:
            length_raw = self.headers.get("Content-Length", "0")
            try:
                length = int(length_raw)
            except ValueError as exc:
                raise ValueError("Invalid Content-Length header") from exc
            if length <= 0:
                return {}
            raw = self.rfile.read(length)
            parsed = json.loads(raw.decode("utf-8"))
            if not isinstance(parsed, dict):
                raise ValueError("Request body must be a JSON object")
            return parsed

        def do_GET(self) -> None:
            parsed = urlparse(self.path)
            path = parsed.path
            query = parse_qs(parsed.query)
            try:
                self._route_get(path, query)
            except OptimisticLockError as exc:
                self._send_json(HTTPStatus.CONFLICT, {"error": "OPTIMISTIC_LOCK_CONFLICT", "message": str(exc)})
            except ReadOnlyStorageError as exc:
                self._send_json(HTTPStatus.SERVICE_UNAVAILABLE, {"error": "READ_ONLY_FALLBACK", "message": str(exc)})
            except (ReferenceSampleWithdrawnError, CalibrationSheetRevokedError) as exc:
                self._send_json(HTTPStatus.CONFLICT, {"error": type(exc).__name__, "message": str(exc)})
            except (CalibrationSheetNotFoundError, UnknownReferenceSampleError) as exc:
                self._send_json(HTTPStatus.NOT_FOUND, {"error": type(exc).__name__, "message": str(exc)})
            except CalibrationError as exc:
                self._send_json(HTTPStatus.BAD_REQUEST, {"error": type(exc).__name__, "message": str(exc)})
            except (KeyError, ValueError) as exc:
                self._send_json(HTTPStatus.BAD_REQUEST, {"error": type(exc).__name__, "message": str(exc)})

        def _route_get(self, path: str, query: Dict[str, List[str]]) -> None:
            if path == "/healthz":
                status = engine.registry.status_summary()
                self._send_json(
                    HTTPStatus.OK,
                    {
                        "status": "ok",
                        "config_hash": status.config_hash,
                        "epoch_version": status.epoch_version,
                        "read_only_fallback": status.read_only_fallback,
                    },
                )
                return
            if path == "/routes":
                self._send_json(HTTPStatus.OK, {"routes": REGISTERED_ROUTES})
                return
            if path == "/api/paste/experiments":
                self._send_json(HTTPStatus.OK, asdict(engine.registry.status_summary()))
                return
            if path == "/api/paste/ledger":
                export_path = query.get("export_path", [None])[0]
                self._send_json(HTTPStatus.OK, engine.ledger_snapshot(export_path=export_path))
                return
            if path == "/api/paste/calibration/sheets":
                status = query.get("status", [None])[0]
                self._send_json(HTTPStatus.OK, engine.list_calibration_sheets(status=status))
                return
            if path == "/api/paste/calibration/sheet":
                sheet_id = str(query.get("sheet_id", [""])[0])
                sheet = engine.get_calibration_sheet(sheet_id)
                export_path = query.get("export_path", [None])[0]
                if export_path:
                    sheet["export_receipt"] = engine.export_calibration_sheet(sheet_id, export_path)
                self._send_json(HTTPStatus.OK, sheet)
                return
            if path == "/api/paste/calibration/references":
                self._send_json(
                    HTTPStatus.OK, {"samples": engine.list_reference_samples()}
                )
                return
            if path == "/api/paste/calibration/gate":
                sheet_id = str(query.get("sheet_id", [""])[0])
                paper_fiber = str(query.get("paper_fiber", [""])[0])
                self._send_json(
                    HTTPStatus.OK, engine.calibration_mounting_gate(sheet_id, paper_fiber)
                )
                return
            if path == "/api/paste/calibration/verify":
                sheet_id = str(query.get("sheet_id", [""])[0])
                self._send_json(HTTPStatus.OK, engine.verify_calibration_sheet(sheet_id))
                return
            self._send_json(HTTPStatus.NOT_FOUND, {"error": "NOT_FOUND", "path": path})

        def do_POST(self) -> None:
            path = urlparse(self.path).path
            try:
                body = self._read_json_body()
                if path == "/api/paste/assign":
                    self._send_json(HTTPStatus.OK, engine.assign_request(body))
                    return
                if path == "/api/paste/experiments/publish":
                    spec = body.get("spec", body)
                    expected_version = int(body.get("expected_version", 0))
                    reason = str(body.get("reason", "http_publish"))
                    receipt = engine.registry.publish_experiment(
                        spec=spec,
                        expected_version=expected_version,
                        reason=reason,
                    )
                    self._send_json(HTTPStatus.OK, asdict(receipt))
                    return
                if path == "/api/paste/experiments/rollback":
                    exp_id = str(body["exp_id"])
                    expected_ver = body.get("expected_version")
                    reason = str(body.get("reason", "http_rollback"))
                    receipt = engine.registry.rollback_experiment(
                        exp_id=exp_id,
                        expected_version=int(expected_ver) if expected_ver is not None else None,
                        reason=reason,
                    )
                    self._send_json(HTTPStatus.OK, asdict(receipt))
                    return
                if path == "/api/paste/guardrail/check":
                    res = engine.check_guardrail(
                        exp_id=str(body["exp_id"]),
                        observations=body.get("observations", []),
                        start_utc=str(body["start_utc"]),
                        end_utc=str(body["end_utc"]),
                        auto_trip=bool(body.get("auto_trip", True)),
                    )
                    self._send_json(HTTPStatus.OK, res)
                    return
                if path == "/api/paste/probe":
                    buckets = body.get("buckets", body.get("oos_buckets", []))
                    top_k = int(body.get("top_k", 5))
                    self._send_json(HTTPStatus.OK, engine.probe_oos(buckets, top_k=top_k))
                    return
                if path == "/api/paste/calibration/review":
                    self._send_json(HTTPStatus.OK, engine.review_calibration_batch(body))
                    return
                if path == "/api/paste/calibration/issue":
                    idem = body.get("idempotency_key")
                    self._send_json(
                        HTTPStatus.OK,
                        engine.issue_calibration_sheet(body, idempotency_key=str(idem) if idem else None),
                    )
                    return
                if path == "/api/paste/calibration/withdraw-reference":
                    self._send_json(
                        HTTPStatus.OK,
                        engine.withdraw_reference_sample(
                            str(body["sample_id"]), reason=str(body.get("reason", "http_withdrawal"))
                        ),
                    )
                    return
                if path == "/api/paste/calibration/recover":
                    self._send_json(HTTPStatus.OK, engine.recover_calibration_issuances())
                    return
                if path == "/api/paste/bench":
                    self._send_json(
                        HTTPStatus.OK,
                        engine.calibration_bench(
                            volumes=int(body.get("volumes", 100_000)),
                            repeats=int(body.get("repeats", 3)),
                        ),
                    )
                    return
                self._send_json(HTTPStatus.NOT_FOUND, {"error": "NOT_FOUND", "path": path})
            except OptimisticLockError as exc:
                self._send_json(HTTPStatus.CONFLICT, {"error": "OPTIMISTIC_LOCK_CONFLICT", "message": str(exc)})
            except ReadOnlyStorageError as exc:
                self._send_json(HTTPStatus.SERVICE_UNAVAILABLE, {"error": "READ_ONLY_FALLBACK", "message": str(exc)})
            except (ReferenceSampleWithdrawnError, CalibrationSheetRevokedError) as exc:
                self._send_json(HTTPStatus.CONFLICT, {"error": type(exc).__name__, "message": str(exc)})
            except (CalibrationSheetNotFoundError, UnknownReferenceSampleError) as exc:
                self._send_json(HTTPStatus.NOT_FOUND, {"error": type(exc).__name__, "message": str(exc)})
            except CalibrationError as exc:
                self._send_json(HTTPStatus.BAD_REQUEST, {"error": type(exc).__name__, "message": str(exc)})
            except (KeyError, ValueError, json.JSONDecodeError) as exc:
                self._send_json(HTTPStatus.BAD_REQUEST, {"error": type(exc).__name__, "message": str(exc)})

    return PasteRequestHandler


def create_http_server(
    host: str = "127.0.0.1",
    port: int = 8000,
    db_path: Optional[str] = None,
    config_dir: Optional[str] = None,
) -> Tuple[ThreadingHTTPServer, PasteExperimentEngine]:
    engine = PasteExperimentEngine(db_path=db_path, config_dir=config_dir)
    handler = _make_handler(engine)
    server = ThreadingHTTPServer((host, port), handler)
    return server, engine


def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="Rare-book paste A/B experiment HTTP server")
    parser.add_argument("--host", default=os.environ.get("PASTE_HTTP_HOST", "0.0.0.0"))
    parser.add_argument("--port", type=int, default=int(os.environ.get("PASTE_HTTP_PORT", "8000")))
    parser.add_argument("--db-path", default=os.environ.get("PASTE_DB_PATH"))
    parser.add_argument("--config-dir", default=os.environ.get("PASTE_CONFIG_DIR"))
    args = parser.parse_args(argv)

    server, _ = create_http_server(
        host=args.host,
        port=args.port,
        db_path=args.db_path,
        config_dir=args.config_dir,
    )
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
