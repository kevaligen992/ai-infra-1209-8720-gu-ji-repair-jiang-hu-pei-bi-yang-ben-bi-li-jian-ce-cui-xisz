import argparse
import json
import sys
import tempfile
from dataclasses import asdict
from pathlib import Path
from typing import Any, List, Optional

from rarebook_paste_ab.exp_engine import PasteExperimentEngine
from rarebook_paste_ab.paste_calibration.contracts import CalibrationError
from rarebook_paste_ab.paste_calibration.fault_replay import run_fault_replay
from rarebook_paste_ab.paste_wal_db import OptimisticLockError, ReadOnlyStorageError


def _emit_json(data: Any) -> None:
    print(json.dumps(data, indent=2, sort_keys=True, ensure_ascii=False))


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="rarebook-paste-ab",
        description="Rare-book starch-paste orthogonal A/B router and brittleness circuit breaker CLI.",
    )
    parser.add_argument("--db-path", default=None, help="Path to SQLite WAL database file")
    parser.add_argument("--config-dir", default=None, help="Path to JSON configuration directory")

    sub = parser.add_subparsers(dest="command", required=True)

    sub.add_parser("demo", aliases=["run"], help="Run full normal + guardrail trip + post-trip assignment demo")
    sub.add_parser("degraded", help="Run degraded OOD, extreme logit, and OOS probe scenario")

    assign_p = sub.add_parser("assign", help="Route a conservation request JSON payload")
    assign_p.add_argument("--input-json", required=True, help="JSON string or path to request JSON file")

    exp_p = sub.add_parser("experiment", help="Manage experiment registry lifecycle")
    exp_sub = exp_p.add_subparsers(dest="exp_action", required=True)

    exp_sub.add_parser("list", help="List registered experiments")

    pub_p = exp_sub.add_parser("publish", help="Publish or update an experiment spec")
    pub_p.add_argument("--spec-json", required=True, help="JSON string or path to experiment spec")
    pub_p.add_argument("--expected-version", type=int, required=True, help="Optimistic lock expected version")
    pub_p.add_argument("--reason", default="cli_publish", help="Audit reason")

    rb_p = exp_sub.add_parser("rollback", help="Rollback an experiment to control baseline")
    rb_p.add_argument("--exp-id", required=True, help="Experiment ID")
    rb_p.add_argument("--expected-version", type=int, default=None, help="Optional expected version")
    rb_p.add_argument("--reason", default="cli_rollback", help="Audit reason")

    trip_p = exp_sub.add_parser("trip", help="Manually trip circuit breaker for an experiment")
    trip_p.add_argument("--exp-id", required=True, help="Experiment ID")
    trip_p.add_argument("--expected-version", type=int, default=None, help="Optional expected version")
    trip_p.add_argument("--reason", default="cli_manual_trip", help="Audit reason")

    probe_p = sub.add_parser("probe", help="Evaluate OOS ranking buckets from JSON")
    probe_p.add_argument("--input-json", required=True, help="JSON string or path to OOS buckets JSON")
    probe_p.add_argument("--top-k", type=int, default=5, help="Top-K cutoff")

    def _add_calibration_subparsers(cal_sub: argparse._SubParsersAction) -> None:
        issue_p = cal_sub.add_parser("issue", help="Review a rework batch and sign a paste calibration sheet")
        issue_p.add_argument("--input-json", required=True, help="JSON string or path to calibration batch JSON")
        issue_p.add_argument("--idempotency-key", default=None, help="Optional explicit issuance idempotency key")
        issue_p.add_argument("--export-path", default=None, help="Optional path to atomically write the sheet JSON document")

        review_p = cal_sub.add_parser("review", help="Run unit/zero-normalised per-fibre review without signing")
        review_p.add_argument("--input-json", required=True, help="JSON string or path to calibration batch JSON")

        get_p = cal_sub.add_parser("get", help="Fetch a calibration sheet by sheet id")
        get_p.add_argument("--sheet-id", required=True)
        get_p.add_argument("--export-path", default=None, help="Optional path to atomically write the sheet JSON document")

        list_p = cal_sub.add_parser("list", help="List calibration sheets")
        list_p.add_argument("--status", default=None, choices=["ISSUED", "REVOKED"])

        wd_p = cal_sub.add_parser("withdraw-reference", help="Withdraw a reference sample and revoke dependent sheets")
        wd_p.add_argument("--sample-id", required=True)
        wd_p.add_argument("--reason", default="cli_reference_withdrawal")

        gate_p = cal_sub.add_parser("gate", help="Check whether a paper fibre may be mounted under a sheet")
        gate_p.add_argument("--sheet-id", required=True)
        gate_p.add_argument("--paper-fiber", required=True)

        rec_p = cal_sub.add_parser("recover", help="Resume interrupted calibration issuance journal")
        rec_p.add_argument("--dry-run", action="store_true", help="Report pending intents without completing them")

        verify_p = cal_sub.add_parser("verify", help="Verify a sheet hash and lifecycle state")
        verify_p.add_argument("--sheet-id", required=True)

    cal_p = sub.add_parser("calibration", help="Paste calibration sheet (浆糊校准单) lifecycle")
    cal_sub = cal_p.add_subparsers(dest="cal_action", required=True)
    _add_calibration_subparsers(cal_sub)

    # Alias for the same workflow under the shorter verb.
    cal_alias_p = sub.add_parser("calibrate", help="Alias of 'calibration'")
    cal_alias_sub = cal_alias_p.add_subparsers(dest="cal_action", required=True)
    _add_calibration_subparsers(cal_alias_sub)

    bench_p = sub.add_parser("bench", help="Benchmark 100k-volume streaming calibration review vs baseline")
    bench_p.add_argument("--volumes", type=int, default=100_000)
    bench_p.add_argument("--repeats", type=int, default=3)
    bench_p.add_argument("--in-process", action="store_true", help="Use in-process best-of-3 timing instead of isolated fork children")

    fr_p = sub.add_parser("fault-replay", aliases=["fuzz"], help="Adversarial unit/zero, idempotency and recovery self-check")
    fr_p.add_argument("--volumes", type=int, default=20_000)

    return parser


def _load_json_arg(raw: str) -> Any:
    path = Path(raw)
    if path.is_file():
        return json.loads(path.read_text(encoding="utf-8-sig"))
    return json.loads(raw)


def _run_calibration_cli(engine: PasteExperimentEngine, args: argparse.Namespace) -> int:
    action = args.cal_action
    if action == "issue":
        batch = _load_json_arg(args.input_json)
        result = engine.issue_calibration_sheet(batch, idempotency_key=args.idempotency_key)
        if getattr(args, "export_path", None):
            result["export_receipt"] = engine.export_calibration_sheet(
                result["sheet_id"], args.export_path
            )
        _emit_json(result)
        return 0
    if action == "review":
        batch = _load_json_arg(args.input_json)
        _emit_json(engine.review_calibration_batch(batch))
        return 0
    if action == "get":
        result = engine.get_calibration_sheet(args.sheet_id)
        if getattr(args, "export_path", None):
            result["export_receipt"] = engine.export_calibration_sheet(
                args.sheet_id, args.export_path
            )
        _emit_json(result)
        return 0
    if action == "list":
        _emit_json(engine.list_calibration_sheets(status=args.status))
        return 0
    if action == "withdraw-reference":
        _emit_json(engine.withdraw_reference_sample(args.sample_id, reason=args.reason))
        return 0
    if action == "gate":
        _emit_json(engine.calibration_mounting_gate(args.sheet_id, args.paper_fiber))
        return 0
    if action == "recover":
        if args.dry_run:
            pending = engine.calibration.store.list_pending_intents()
            _emit_json({"pending_count": len(pending), "pending_intents": pending})
        else:
            _emit_json(engine.recover_calibration_issuances())
        return 0
    if action == "verify":
        _emit_json(engine.verify_calibration_sheet(args.sheet_id))
        return 0
    raise ValueError(f"Unknown calibration action: {action}")


def main(argv: Optional[List[str]] = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)

    # Demo and degraded default to an isolated temp SQLite file when --db-path is omitted
    db_path = args.db_path
    temp_dir_obj = None
    if db_path is None and args.command in {"demo", "run", "degraded"}:
        temp_dir_obj = tempfile.TemporaryDirectory(prefix="paste_cli_")
        db_path = str(Path(temp_dir_obj.name) / "paste_demo.sqlite")

    try:
        engine = PasteExperimentEngine(db_path=db_path, config_dir=args.config_dir)
        if args.command in {"demo", "run"}:
            _emit_json(engine.run_demo())
            return 0
        if args.command == "degraded":
            _emit_json(engine.run_degraded_demo())
            return 0
        if args.command == "assign":
            payload = _load_json_arg(args.input_json)
            _emit_json(engine.assign_request(payload))
            return 0
        if args.command == "probe":
            payload = _load_json_arg(args.input_json)
            buckets = payload.get("oos_buckets", payload) if isinstance(payload, dict) else payload
            _emit_json(engine.probe_oos(buckets, top_k=args.top_k))
            return 0
        if args.command in {"calibration", "calibrate"}:
            return _run_calibration_cli(engine, args)
        if args.command == "bench":
            if args.in_process:
                from rarebook_paste_ab.paste_calibration.benchmark import benchmark_review_in_process

                _emit_json(benchmark_review_in_process(volumes=args.volumes))
            else:
                _emit_json(engine.calibration_bench(volumes=args.volumes, repeats=args.repeats))
            return 0
        if args.command in {"fault-replay", "fuzz"}:
            _emit_json(run_fault_replay(bench_volumes=args.volumes))
            return 0
        if args.command == "experiment":
            if args.exp_action == "list":
                _emit_json(asdict(engine.registry.status_summary()))
                return 0
            if args.exp_action == "publish":
                spec = _load_json_arg(args.spec_json)
                receipt = engine.registry.publish_experiment(
                    spec=spec,
                    expected_version=args.expected_version,
                    reason=args.reason,
                )
                _emit_json(asdict(receipt))
                return 0
            if args.exp_action == "rollback":
                receipt = engine.registry.rollback_experiment(
                    exp_id=args.exp_id,
                    expected_version=args.expected_version,
                    reason=args.reason,
                )
                _emit_json(asdict(receipt))
                return 0
            if args.exp_action == "trip":
                receipt = engine.registry.trip_experiment(
                    exp_id=args.exp_id,
                    expected_version=args.expected_version,
                    reason=args.reason,
                )
                _emit_json(asdict(receipt))
                return 0
    except (
        OptimisticLockError,
        ReadOnlyStorageError,
        CalibrationError,
        KeyError,
        ValueError,
        json.JSONDecodeError,
    ) as exc:
        _emit_json({"error": type(exc).__name__, "message": str(exc)})
        return 2
    finally:
        if temp_dir_obj is not None:
            temp_dir_obj.cleanup()
    return 1


if __name__ == "__main__":
    sys.exit(main())
