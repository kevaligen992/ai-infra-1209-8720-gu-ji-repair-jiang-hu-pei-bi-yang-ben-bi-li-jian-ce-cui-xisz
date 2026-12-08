import argparse
import json
import sys
import tempfile
from dataclasses import asdict
from pathlib import Path
from typing import Any, List, Optional

from rarebook_paste_ab.exp_engine import PasteExperimentEngine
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

    sub.add_parser("demo", help="Run full normal + guardrail trip + post-trip assignment demo")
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

    return parser


def _load_json_arg(raw: str) -> Any:
    path = Path(raw)
    if path.is_file():
        return json.loads(path.read_text(encoding="utf-8-sig"))
    return json.loads(raw)


def main(argv: Optional[List[str]] = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)

    # Demo and degraded default to an isolated temp SQLite file when --db-path is omitted
    db_path = args.db_path
    temp_dir_obj = None
    if db_path is None and args.command in {"demo", "degraded"}:
        temp_dir_obj = tempfile.TemporaryDirectory(prefix="paste_cli_")
        db_path = str(Path(temp_dir_obj.name) / "paste_demo.sqlite")

    try:
        engine = PasteExperimentEngine(db_path=db_path, config_dir=args.config_dir)
        if args.command == "demo":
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
    except (OptimisticLockError, ReadOnlyStorageError, KeyError, ValueError, json.JSONDecodeError) as exc:
        _emit_json({"error": type(exc).__name__, "message": str(exc)})
        return 2
    finally:
        if temp_dir_obj is not None:
            temp_dir_obj.cleanup()
    return 1


if __name__ == "__main__":
    sys.exit(main())
