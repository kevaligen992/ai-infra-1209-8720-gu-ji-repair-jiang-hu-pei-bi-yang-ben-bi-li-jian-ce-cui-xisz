import json
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from pathlib import Path

from rarebook_paste_ab.cli import main as cli_main
from rarebook_paste_ab.exp_engine import PasteExperimentEngine
from rarebook_paste_ab.server import create_http_server


class TestEndToEndWorkflow(unittest.TestCase):
    def test_cli_demo_and_degraded_commands_exit_zero(self) -> None:
        self.assertEqual(cli_main(["demo"]), 0)
        self.assertEqual(cli_main(["degraded"]), 0)

    def test_dirty_request_assignment_guardrail_trip_and_post_trip_baseline(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db_path = str(Path(tmp) / "e2e.sqlite")
            engine = PasteExperimentEngine(db_path=db_path)

            dirty_req = {
                "request_id": "\ufeffREQ-E2E-01\u200b",
                "restorer_id": "LIN",
                "folio_batch": "MING-KE-09",
                "paper_fiber": "bamboo",
                "leaf_gsm": "２８.５",
                "starch_pct": "１０.５％",
                "alum_ratio": "0.015",
                "note": "📜 竹纸修补",
            }
            assigned = engine.assign_request(dirty_req)
            self.assertTrue(assigned["valid"])
            self.assertEqual(assigned["request_id"], "REQ-E2E-01")
            prev_hash = assigned["config_hash"]

            breach_obs = [
                {"arm": "control", "observed_utc": "2026-11-02T00:00:00Z", "curl_mm": 1.1, "brittle_rework": 0},
                {"arm": "control", "observed_utc": "2026-11-03T00:00:00Z", "curl_mm": 1.2, "brittle_rework": 0},
                {"arm": "treatment", "observed_utc": "2026-11-04T00:00:00Z", "curl_mm": 3.9, "brittle_rework": 1},
                {"arm": "treatment", "observed_utc": "2026-11-05T00:00:00Z", "curl_mm": 4.2, "brittle_rework": 1},
            ]
            guardrail = engine.check_guardrail(
                exp_id="exp_wheat_low_alum_2026q4",
                observations=breach_obs,
                start_utc="2026-11-01T00:00:00Z",
                end_utc="2026-12-01T00:00:00Z",
                auto_trip=True,
            )
            self.assertTrue(guardrail["verdict"]["should_trip"])
            self.assertIsNotNone(guardrail["trip_receipt"])
            self.assertNotEqual(guardrail["registry_config_hash"], prev_hash)
            self.assertEqual(engine.matrix.cache_state.config_hash, guardrail["registry_config_hash"])
            self.assertEqual(engine.breaker.cache_state.config_hash, guardrail["registry_config_hash"])
            self.assertEqual(engine.ledger.cache_state.config_hash, guardrail["registry_config_hash"])

            post_trip = engine.assign_request(dirty_req)
            self.assertEqual(post_trip["primary_recipe_id"], "WHEAT_BASELINE_12PCT")
            self.assertTrue(engine.ledger.verify_chain().valid)

    def test_http_server_roundtrip_routes_assign_publish_conflict_and_probe(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db_path = str(Path(tmp) / "http_e2e.sqlite")
            export_path = str(Path(tmp) / "ledger_export.json")
            server, _ = create_http_server(host="127.0.0.1", port=0, db_path=db_path)
            port = server.server_address[1]
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            try:
                base = f"http://127.0.0.1:{port}"
                with urllib.request.urlopen(f"{base}/healthz", timeout=3) as resp:
                    health = json.loads(resp.read().decode("utf-8"))
                self.assertEqual(health["status"], "ok")

                with urllib.request.urlopen(f"{base}/routes", timeout=3) as resp:
                    routes = json.loads(resp.read().decode("utf-8"))
                self.assertGreaterEqual(len(routes["routes"]), 9)

                assign_body = json.dumps(
                    {
                        "request_id": "HTTP-REQ-01",
                        "restorer_id": "ZHOU",
                        "folio_batch": "SONG-14",
                        "paper_fiber": "kozo",
                        "leaf_gsm": 22.0,
                        "starch_pct": 9.0,
                        "logits": [500.0, 498.0, -500.0],
                        "recipe_labels": ["WHEAT_BASELINE_12PCT", "WHEAT_LOW_ALUM_10PCT", "LOTUS_BLEND_09PCT"],
                    }
                ).encode("utf-8")
                req = urllib.request.Request(
                    f"{base}/api/paste/assign",
                    data=assign_body,
                    headers={"Content-Type": "application/json"},
                    method="POST",
                )
                with urllib.request.urlopen(req, timeout=3) as resp:
                    assigned = json.loads(resp.read().decode("utf-8"))
                self.assertTrue(assigned["valid"])

                stale_pub = json.dumps(
                    {
                        "expected_version": 99,
                        "spec": {
                            "exp_id": "exp_wheat_low_alum_2026q4",
                            "layer_id": "paste_viscosity_layer",
                            "mutex_group": "folio_adhesion_press",
                            "priority": 90,
                            "slot_start": 0,
                            "slot_end": 600,
                            "status": "ACTIVE",
                            "control_recipe": "WHEAT_BASELINE_12PCT",
                            "treatment_recipe": "WHEAT_LOW_ALUM_10PCT",
                            "traffic_split": {"control": 0.5, "treatment": 0.5},
                        },
                    }
                ).encode("utf-8")
                conflict_req = urllib.request.Request(
                    f"{base}/api/paste/experiments/publish",
                    data=stale_pub,
                    headers={"Content-Type": "application/json"},
                    method="POST",
                )
                with self.assertRaises(urllib.error.HTTPError) as ctx:
                    urllib.request.urlopen(conflict_req, timeout=3)
                self.assertEqual(ctx.exception.code, 409)

                with urllib.request.urlopen(f"{base}/api/paste/ledger?export_path={export_path}", timeout=3) as resp:
                    ledger_res = json.loads(resp.read().decode("utf-8"))
                self.assertTrue(ledger_res["export_receipt"]["chain_valid"])
                self.assertTrue(Path(export_path).is_file())
            finally:
                server.shutdown()
                server.server_close()

    def test_http_server_returns_503_on_mutation_under_blocker_read_only_fallback(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            blocker = Path(tmp) / "blocker"
            blocker.write_text("blocks sqlite dir", encoding="utf-8")
            db_path = str(blocker / "nested.sqlite")
            server, _ = create_http_server(host="127.0.0.1", port=0, db_path=db_path)
            port = server.server_address[1]
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            try:
                base = f"http://127.0.0.1:{port}"
                with urllib.request.urlopen(f"{base}/healthz", timeout=3) as resp:
                    health = json.loads(resp.read().decode("utf-8"))
                self.assertTrue(health["read_only_fallback"])

                rb_req = urllib.request.Request(
                    f"{base}/api/paste/experiments/rollback",
                    data=json.dumps({"exp_id": "exp_wheat_low_alum_2026q4"}).encode("utf-8"),
                    headers={"Content-Type": "application/json"},
                    method="POST",
                )
                with self.assertRaises(urllib.error.HTTPError) as ctx:
                    urllib.request.urlopen(rb_req, timeout=3)
                self.assertEqual(ctx.exception.code, 503)
            finally:
                server.shutdown()
                server.server_close()

    def test_cli_assign_and_probe_subcommands_roundtrip(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db_path = str(Path(tmp) / "cli_ops.sqlite")
            req_json = json.dumps(
                {
                    "request_id": "CLI-REQ-01",
                    "restorer_id": "CHEN",
                    "folio_batch": "TANG-03",
                    "paper_fiber": "hemp",
                    "leaf_gsm": 44.0,
                    "starch_pct": 12.0,
                }
            )
            self.assertEqual(cli_main(["--db-path", db_path, "assign", "--input-json", req_json]), 0)
            probe_json = json.dumps(
                {
                    "oos_buckets": [
                        {"bucket_id": "B1", "relevant_ids": [], "predicted_ids": ["A"]},
                        {"bucket_id": "B2", "relevant_ids": ["A"], "predicted_ids": ["A"]},
                    ]
                }
            )
            self.assertEqual(cli_main(["--db-path", db_path, "probe", "--input-json", probe_json, "--top-k", "3"]), 0)

    def test_degraded_pipeline_reports_all_three_oos_states_and_ood_rejection(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            engine = PasteExperimentEngine(db_path=str(Path(tmp) / "deg.sqlite"))
            res = engine.run_degraded_demo()
            self.assertEqual(res["mode"], "degraded")
            self.assertFalse(res["malformed_request_fallback"]["valid"])
            self.assertEqual(res["malformed_request_fallback"]["primary_recipe_id"], "WHEAT_BASELINE_12PCT")
            ood_flags = {item["profile_id"]: item["is_ood"] for item in res["uplift_extreme_and_ood"]}
            self.assertFalse(ood_flags["EXTREME-HIGH-01"])
            self.assertTrue(ood_flags["OOD-ANOMALOUS-02"])
            diags = res["oos_probe_report"]["diagnostic_counts"]
            self.assertEqual(diags["EMPTY_RELEVANT_SET"], 1)
            self.assertEqual(diags["EMPTY_PREDICTIONS"], 1)
            self.assertEqual(diags["ALL_NEGATIVE_BUCKET"], 1)
