import json
import os
from dataclasses import asdict
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional

from rarebook_paste_ab.archival_oos_probe.contracts import OosBucketSample
from rarebook_paste_ab.archival_oos_probe.service import ArchivalOosProbeService
from rarebook_paste_ab.archival_uplift_eval.contracts import (
    ArchivalLogitProfile,
    HelmholtzOodConfig,
)
from rarebook_paste_ab.archival_uplift_eval.service import ArchivalUpliftEvalService
from rarebook_paste_ab.brittle_cap_breaker.contracts import (
    GuardrailThresholds,
    UtcObservationWindow,
)
from rarebook_paste_ab.brittle_cap_breaker.service import BrittleCapBreakerService
from rarebook_paste_ab.folio_ab_ledger.service import FolioAbLedgerService
from rarebook_paste_ab.folio_req_router.contracts import ConserveRequest
from rarebook_paste_ab.folio_req_router.service import FolioReqRouterService
from rarebook_paste_ab.paste_calibration.benchmark import benchmark_review
from rarebook_paste_ab.paste_calibration.contracts import CalibrationPolicy
from rarebook_paste_ab.paste_calibration.service import PasteCalibrationService
from rarebook_paste_ab.paste_exp_registry.service import PasteExpRegistryService
from rarebook_paste_ab.paste_wal_db import PasteWalDatabase
from rarebook_paste_ab.starch_ortho_matrix.service import StarchOrthoMatrixService
from rarebook_paste_ab.warp_srm_monitor.contracts import FolioCurlObservation


def resolve_project_root() -> Path:
    return Path(__file__).resolve().parents[2]


def _load_json(path: Path) -> Dict[str, Any]:
    return json.loads(path.read_text(encoding="utf-8-sig"))


class PasteExperimentEngine:
    """Coordinates routing, orthogonal allocation, guardrail circuit-breaking, and ledger."""

    def __init__(
        self,
        db_path: Optional[str] = None,
        config_dir: Optional[str] = None,
    ) -> None:
        root = resolve_project_root()
        cfg_dir = Path(config_dir or os.environ.get("PASTE_CONFIG_DIR") or (root / "configs"))
        self.project_root = root
        self.config_dir = cfg_dir
        self.recipes_cfg = _load_json(cfg_dir / "paste_recipes.json")
        self.policy_cfg = _load_json(cfg_dir / "guardrail_policy.json")

        resolved_db = db_path or os.environ.get("PASTE_DB_PATH") or "/tmp/rarebook_paste_ab.sqlite"
        self.baseline_recipe_id = str(self.recipes_cfg.get("baseline_recipe_id", "WHEAT_BASELINE_12PCT"))
        self.layers = list(self.recipes_cfg.get("orthogonal_layers", []))
        self.db = PasteWalDatabase(resolved_db, seed_experiments=self.recipes_cfg.get("seed_experiments", []))

        self.router = FolioReqRouterService()
        self.matrix = StarchOrthoMatrixService(baseline_recipe_id=self.baseline_recipe_id)
        thresholds = GuardrailThresholds(
            max_curl_mm=float(self.policy_cfg.get("max_curl_mm", 2.4)),
            max_brittleness_rework_rate=float(self.policy_cfg.get("max_brittleness_rework_rate", 0.045)),
            srm_chi2_critical=float(self.policy_cfg.get("srm_chi2_critical", 6.6349)),
            min_sample_size=int(self.policy_cfg.get("min_sample_size", 20)),
            baseline_recipe_id=self.baseline_recipe_id,
        )
        self.breaker = BrittleCapBreakerService(thresholds=thresholds)
        self.ledger = FolioAbLedgerService()
        self.registry = PasteExpRegistryService(
            db=self.db,
            matrix_service=self.matrix,
            breaker_service=self.breaker,
            ledger_service=self.ledger,
        )
        self.uplift_eval = ArchivalUpliftEvalService(
            config=HelmholtzOodConfig(
                temperature=float(self.policy_cfg.get("helmholtz_temperature", 1.0)),
                energy_threshold=float(self.policy_cfg.get("helmholtz_energy_threshold", -1.2)),
            )
        )
        self.oos_probe = ArchivalOosProbeService(uplift_service=self.uplift_eval)

        calib_cfg_path = cfg_dir / "calibration_policy.json"
        self.calibration_cfg = _load_json(calib_cfg_path) if calib_cfg_path.is_file() else {}
        calibration_policy = CalibrationPolicy(
            max_curl_mm=float(self.calibration_cfg.get("max_curl_mm", thresholds.max_curl_mm)),
            max_brittleness_rework_rate=float(
                self.calibration_cfg.get(
                    "max_brittleness_rework_rate", thresholds.max_brittleness_rework_rate
                )
            ),
            min_fiber_volume=int(self.calibration_cfg.get("min_fiber_volume", 20)),
            min_concentrated_reworks=int(self.calibration_cfg.get("min_concentrated_reworks", 8)),
            concentration_share_threshold=float(
                self.calibration_cfg.get("concentration_share_threshold", 0.4)
            ),
            rate_ratio_vs_overall=float(self.calibration_cfg.get("rate_ratio_vs_overall", 1.8)),
            fiber_rate_caps=dict(
                self.calibration_cfg.get(
                    "fiber_rate_caps",
                    {"bamboo": thresholds.max_brittleness_rework_rate,
                     "kozo": thresholds.max_brittleness_rework_rate,
                     "hemp": thresholds.max_brittleness_rework_rate},
                )
            ),
            fiber_curl_caps_mm=dict(
                self.calibration_cfg.get(
                    "fiber_curl_caps_mm",
                    {"bamboo": thresholds.max_curl_mm, "kozo": thresholds.max_curl_mm,
                     "hemp": thresholds.max_curl_mm},
                )
            ),
            never_require_retest=bool(self.calibration_cfg.get("never_require_retest", True)),
            default_recipe_id=str(
                self.calibration_cfg.get("default_recipe_id", self.baseline_recipe_id)
            ),
            policy_version=str(self.calibration_cfg.get("policy_version", "cal-policy-v1")),
        )
        self.calibration = PasteCalibrationService(
            db_path=resolved_db,
            ledger=self.ledger,
            policy=calibration_policy,
        )
        if self.calibration_cfg.get("seed_reference_samples"):
            self.calibration.seed_reference_samples(self.calibration_cfg["seed_reference_samples"])

    # ------------------------------------------------------- calibration sheets
    def review_calibration_batch(self, batch: Dict[str, Any]) -> Dict[str, Any]:
        """Run unit/zero-normalised per-fibre review for a rework batch."""
        review = self.calibration.review_batch(batch)
        return asdict(review)

    def issue_calibration_sheet(
        self,
        batch: Dict[str, Any],
        idempotency_key: Optional[str] = None,
    ) -> Dict[str, Any]:
        """Sign a paste calibration sheet; re-runs are idempotent replays."""
        receipt = self.calibration.issue_sheet(batch, idempotency_key=idempotency_key)
        result = asdict(receipt)
        sheet = result["sheet"]
        # Flatten the most operationally important fields for CLI/HTTP callers.
        result.update(
            {
                "ok": True,
                "sheet_id": sheet["sheet_id"],
                "idempotency_key": sheet["idempotency_key"],
                "status": sheet["status"],
                "release_decision": sheet["release_decision"],
                "usable_for_mounting": sheet["usable_for_mounting"],
                "recipe_id": sheet["recipe_id"],
                "sheet_hash": sheet["sheet_hash"],
                "allowed_fibers": sheet["allowed_fibers"],
                "blocked_fibers": sheet["blocked_fibers"],
                "issued_utc": sheet["issued_utc"],
                "replayed": receipt.replayed,
                "deduplicated": receipt.deduplicated,
                "recovered": receipt.recovered,
            }
        )
        return result

    def withdraw_reference_sample(self, sample_id: str, reason: str = "") -> Dict[str, Any]:
        """Withdraw a control sample and immediately revoke dependent sheets."""
        return self.calibration.withdraw_reference_sample(sample_id, reason=reason)

    def register_reference_sample(
        self, sample_id: str, label: str = "", **metadata: Any
    ) -> Dict[str, Any]:
        sample = self.calibration.register_reference_sample(
            sample_id=sample_id, label=label, metadata=metadata or None
        )
        return asdict(sample)

    def list_reference_samples(self) -> List[Dict[str, Any]]:
        return [asdict(s) for s in self.calibration.list_reference_samples()]

    def get_calibration_sheet(self, sheet_id: str) -> Dict[str, Any]:
        return asdict(self.calibration.get_sheet(sheet_id))

    def get_calibration_sheet_by_key(self, key: str) -> Dict[str, Any]:
        return asdict(self.calibration.get_sheet_by_key(key))

    def list_calibration_sheets(self, status: Optional[str] = None) -> Dict[str, Any]:
        sheets = [asdict(s) for s in self.calibration.list_sheets(status=status)]
        return {"count": len(sheets), "sheets": sheets}

    def calibration_mounting_gate(self, sheet_id: str, paper_fiber: str) -> Dict[str, Any]:
        return self.calibration.mounting_gate(sheet_id, paper_fiber)

    def recover_calibration_issuances(self) -> Dict[str, Any]:
        receipts = self.calibration.recover_pending_issuances()
        return {"recovered_count": len(receipts), "receipts": [asdict(r) for r in receipts]}

    def verify_calibration_sheet(self, sheet_id: str) -> Dict[str, Any]:
        return self.calibration.verify_sheet_integrity(sheet_id)

    def export_calibration_sheet(self, sheet_id: str, output_path: str) -> Dict[str, Any]:
        return self.calibration.export_sheet_atomic(sheet_id, output_path)

    def calibration_bench(self, volumes: int = 100_000, repeats: int = 3) -> Dict[str, Any]:
        return benchmark_review(volumes=volumes, repeats=repeats)

    def assign_request(self, payload: Dict[str, Any]) -> Dict[str, Any]:
        req = ConserveRequest(
            request_id=payload.get("request_id", ""),
            restorer_id=payload.get("restorer_id", ""),
            folio_batch=payload.get("folio_batch", ""),
            paper_fiber=payload.get("paper_fiber", ""),
            leaf_gsm=payload.get("leaf_gsm"),
            starch_pct=payload.get("starch_pct"),
            alum_ratio=payload.get("alum_ratio", 0.0),
            ambient_rh_pct=payload.get("ambient_rh_pct", 50.0),
            note=payload.get("note", ""),
        )
        norm = self.router.normalize_and_hash(req, layers=self.layers)
        if not norm.valid or norm.profile is None:
            return {
                "valid": False,
                "primary_recipe_id": self.baseline_recipe_id,
                "fallback_reason": "REQUEST_VALIDATION_FAILED",
                "issues": [asdict(i) for i in norm.issues],
                "config_hash": self.registry.current_config_hash,
            }

        specs = self.registry.list_ortho_specs()
        verdict = self.matrix.allocate_slots(
            profile=norm.profile,
            layer_tokens=norm.layer_tokens,
            experiments=specs,
            config_hash=self.registry.current_config_hash,
            version=self.registry.epoch_version,
        )

        ood_result = None
        final_recipe = verdict.primary_recipe_id
        if payload.get("logits") and payload.get("recipe_labels"):
            logit_profile = ArchivalLogitProfile(
                profile_id=norm.profile.request_id,
                logits=tuple(float(x) for x in payload["logits"]),
                recipe_labels=tuple(str(x) for x in payload["recipe_labels"]),
                baseline_recipe_id=self.baseline_recipe_id,
            )
            uplift = self.uplift_eval.evaluate_profile(logit_profile)
            ood_result = asdict(uplift)
            if uplift.is_ood:
                final_recipe = self.baseline_recipe_id

        entry = self.ledger.record_assignment(norm.profile, verdict)
        if not self.db.read_only_fallback:
            self.db.append_ledger_entry(
                {
                    "seq_no": entry.seq_no,
                    "request_id": entry.request_id,
                    "subject_key": entry.subject_key,
                    "config_hash": entry.config_hash,
                    "primary_recipe_id": final_recipe,
                    "decision_json": json.dumps(entry.payload, sort_keys=True, ensure_ascii=False),
                    "prev_hash": entry.prev_hash,
                    "entry_hash": entry.entry_hash,
                    "recorded_utc": entry.recorded_utc,
                }
            )

        return {
            "valid": True,
            "request_id": norm.profile.request_id,
            "subject_key": norm.profile.subject_key,
            "paper_fiber": norm.profile.paper_fiber,
            "dirty_fields": list(norm.profile.dirty_fields),
            "issues": [asdict(i) for i in norm.issues],
            "config_hash": verdict.config_hash,
            "epoch_version": self.registry.epoch_version,
            "primary_recipe_id": final_recipe,
            "recipe_detail": self.recipes_cfg.get("recipes", {}).get(final_recipe, {}),
            "assigned_decisions": [asdict(d) for d in verdict.assigned_decisions],
            "arbitration_records": [asdict(a) for a in verdict.arbitration_records],
            "uplift_eval": ood_result,
            "ledger_entry_hash": entry.entry_hash,
            "ledger_seq_no": entry.seq_no,
        }

    def check_guardrail(
        self,
        exp_id: str,
        observations: Iterable[Dict[str, Any]],
        start_utc: str,
        end_utc: str,
        auto_trip: bool = True,
    ) -> Dict[str, Any]:
        exp_row = self.db.get_experiment(exp_id)
        if exp_row is None:
            raise KeyError(f"Unknown experiment: {exp_id}")
        expected_split = json.loads(exp_row["traffic_split_json"])
        obs_objs = [
            FolioCurlObservation(
                arm=str(item["arm"]),
                observed_utc=str(item["observed_utc"]),
                curl_mm=float(item["curl_mm"]),
                brittle_rework=int(item.get("brittle_rework", 0)),
            )
            for item in observations
        ]
        window = UtcObservationWindow(start_utc=start_utc, end_utc=end_utc)
        verdict = self.breaker.evaluate_guardrail(
            exp_id=exp_id,
            observations=obs_objs,
            expected_split=expected_split,
            window=window,
            config_hash=self.registry.current_config_hash,
            version=self.registry.epoch_version,
        )

        trip_receipt = None
        trip_cert_hash = None
        if verdict.should_trip and auto_trip and exp_row["status"] == "ACTIVE" and not self.db.read_only_fallback:
            trip_receipt = asdict(
                self.registry.trip_experiment(
                    exp_id=exp_id,
                    expected_version=int(exp_row["version"]),
                    reason=";".join(verdict.breach_reasons),
                )
            )
            cert_entry = self.ledger.record_circuit_trip(verdict)
            trip_cert_hash = cert_entry.entry_hash

        return {
            "verdict": asdict(verdict),
            "trip_receipt": trip_receipt,
            "trip_cert_hash": trip_cert_hash,
            "registry_config_hash": self.registry.current_config_hash,
            "registry_epoch_version": self.registry.epoch_version,
        }

    def probe_oos(self, buckets: Iterable[Dict[str, Any]], top_k: int = 5) -> Dict[str, Any]:
        samples = [
            OosBucketSample(
                bucket_id=str(b["bucket_id"]),
                relevant_ids=tuple(str(x) for x in b.get("relevant_ids", [])),
                predicted_ids=tuple(str(x) for x in b.get("predicted_ids", [])),
                scores=tuple(float(s) for s in b.get("scores", [])),
            )
            for b in buckets
        ]
        report = self.oos_probe.evaluate_batch(samples, top_k=top_k)
        return asdict(report)

    def ledger_snapshot(self, export_path: Optional[str] = None) -> Dict[str, Any]:
        summary = self.ledger.summarize()
        receipt = None
        if export_path:
            receipt = asdict(self.ledger.export_atomic_json(export_path))
        return {
            "summary": summary,
            "entries": [asdict(e) for e in self.ledger.entries],
            "export_receipt": receipt,
        }

    def run_demo(self) -> Dict[str, Any]:
        dirty_path = self.project_root / "sample_data" / "conservation_requests_dirty.json"
        telemetry_path = self.project_root / "sample_data" / "rework_telemetry_30d.json"
        dirty_data = _load_json(dirty_path)
        telemetry_data = _load_json(telemetry_path)

        assignments = [self.assign_request(req) for req in dirty_data.get("requests", [])]
        win_cfg = telemetry_data["windows"][0]
        guardrail_res = self.check_guardrail(
            exp_id=win_cfg["exp_id"],
            observations=win_cfg["observations"],
            start_utc=win_cfg["start_utc"],
            end_utc=win_cfg["end_utc"],
            auto_trip=True,
        )
        post_trip_req = self.assign_request(dirty_data["requests"][0])
        return {
            "mode": "demo",
            "assignments": assignments,
            "guardrail": guardrail_res,
            "post_trip_assignment": post_trip_req,
            "registry_status": asdict(self.registry.status_summary()),
            "ledger_summary": self.ledger.summarize(),
        }

    def run_degraded_demo(self) -> Dict[str, Any]:
        oos_path = self.project_root / "sample_data" / "uplift_oos_probes.json"
        oos_data = _load_json(oos_path)
        uplift_results = []
        for item in oos_data.get("extreme_logit_cases", []):
            verdict = self.uplift_eval.evaluate_profile(
                ArchivalLogitProfile(
                    profile_id=str(item["profile_id"]),
                    logits=tuple(float(x) for x in item["logits"]),
                    recipe_labels=tuple(str(x) for x in item["labels"]),
                    baseline_recipe_id=self.baseline_recipe_id,
                )
            )
            uplift_results.append(asdict(verdict))
        oos_report = self.probe_oos(oos_data.get("oos_buckets", []), top_k=3)
        dirty_path = self.project_root / "sample_data" / "conservation_requests_dirty.json"
        dirty_data = _load_json(dirty_path)
        malformed_assignment = self.assign_request(dirty_data["requests"][-1])
        return {
            "mode": "degraded",
            "malformed_request_fallback": malformed_assignment,
            "uplift_extreme_and_ood": uplift_results,
            "oos_probe_report": oos_report,
            "read_only_fallback": self.db.read_only_fallback,
        }
