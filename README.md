> 本地环境准备见 [RUNNING.md](RUNNING.md)。当前执行环境不提供 Docker，不要先尝试 `docker compose`。

# Rare-Book Conservation Starch-Paste Orthogonal A/B Router & Brittleness Guardrail

Pure Python 3.11 standard-library backend service for deterministic orthogonal experiment traffic allocation, 30-day leaf-curl/brittleness rework guardrail monitoring, Helmholtz free-energy out-of-distribution rejection, immutable hash-chain audit logging, and the **浆糊校准单 (starch-paste calibration sheet)** workflow that hands the restoration workshop a per-paper-fibre mounting verdict from rework inspection.

## Quick Start

Run the unit and end-to-end test suite:

```bash
PYTHONPATH=src python3 -m unittest discover -s tests -p "test_*.py" -v
```

Run the normal and degraded CLI demonstrations:

```bash
PYTHONPATH=src python3 -m rarebook_paste_ab.cli demo
PYTHONPATH=src python3 -m rarebook_paste_ab.cli degraded
```

Run the calibration fault-replay self-check (unit/zero equivalence, idempotent recovery, withdrawal cascade, benchmark):

```bash
PYTHONPATH=src python3 -m rarebook_paste_ab.cli fault-replay
# alias: fuzz
```

Benchmark the 100k-volume streaming rework review against the materialising baseline (time -20% target, peak RSS ≤ 1.5x):

```bash
PYTHONPATH=src python3 -m rarebook_paste_ab.cli bench --volumes 100000 --repeats 3
```

Start the HTTP API server:

```bash
PYTHONPATH=src python3 -m rarebook_paste_ab.server --host 0.0.0.0 --port 8000
```

## 浆糊校准单 / Paste Calibration Sheet

The `paste_calibration` subpackage turns a rework batch of folio measurements into a signed, durable calibration sheet that the workshop can use for 托裱. It implements the rework-inspection acceptance rules:

- **Unit & zero canonicalisation** — warp readings may arrive in `mm/cm/um/mil/in/m` with an instrument zero offset (`curl`/`curl_mm` + `curl_unit` + `curl_zero`); every reading is converted to canonical mm as `(value - zero) * factor` and rounded to 6 dp before any threshold is evaluated. The same physical batch expressed in different units/zeros yields the same verdict and the same `input_digest`/`sheet_id`, so a unit or zero change can never produce a false over-limit alarm.
- **One consistent batch conclusion** — the batch fingerprint is a SHA-256 over the canonicalised record stream; review is a deterministic single-pass aggregation. Re-running or shuffling records preserves the release conclusion.
- **Reference-sample withdrawal cascade** — sheets cite control/reference samples (`reference_sample_ids`). `withdraw-reference` marks the sample `WITHDRAWN` and immediately flips every dependent `ISSUED` sheet to `REVOKED` (durable in SQLite + hash-chain `CALIBRATION_SHEET_REVOKED` events); the per-fibre mounting gate then denies every fibre. Re-running the same batch replays the revoked sheet instead of re-signing; a new batch citing the withdrawn sample is rejected.
- **Interruption-safe issuance** — signing writes an idempotent intent journal (`calibration_intents`) and the sheet row atomically with `idempotency_key = CALKEY-<input_digest>`. A crash after intent or after commit is resumed by `calibration recover` / a plain re-run: exactly one sheet exists and its hash/verdicts equal a one-shot run.
- **Per-fibre brittleness verdicts** — even when the aggregate batch rate is within `0.045`, each fibre (`bamboo/kozo/hemp`, Chinese aliases and NFKC normalised) gets its own rate/curl stats plus concentration rules (`FIBER_CONCENTRATED_CRACKING` when a fibre holds a large share of brittle reworks and/or a rate ratio ≥ policy). Each fibre is explicitly `MOUNT_ALLOWED` or `MOUNT_BLOCKED` with reason codes; rare cohorts (e.g. 孤本竹纸) are decided from the available evidence immediately (`LOW_VOLUME_EVIDENCE_DECIDED_WITHOUT_RETEST`), never parked for supplementary testing.
- **100k-volume performance** — the hot review core is a single streaming pass with one accumulator per fibre (no per-record normalised dicts or per-fibre value lists). `bench` runs the materialising baseline and the streaming core in isolated fork children and reports time ratio, improvement %, and peak RSS ratio; the delivered core is typically ~30% faster with far lower peak memory.

Try the curated scenario (overall 4.10% pass; 皮纸/kozo concentrated cracking blocked; 竹纸/bamboo and 麻纸/hemp cleared):

```bash
PYTHONPATH=src python3 -m rarebook_paste_ab.cli --db-path /tmp/cal.sqlite calibration \
  issue --input-json sample_data/calibration_batch.json \
  --export-path /tmp/calibration_sheet.json
PYTHONPATH=src python3 -m rarebook_paste_ab.cli --db-path /tmp/cal.sqlite calibration gate \
  --sheet-id CS-RW-BAMBOO-SOLO-20261208-01-<digest12> --paper-fiber bamboo
PYTHONPATH=src python3 -m rarebook_paste_ab.cli --db-path /tmp/cal.sqlite calibration \
  withdraw-reference --sample-id REF-PASTE-COUPON-2026Q4 --reason "对照样本撤回"
```

## CLI Subcommands

- `demo` (alias `run`): Normalizes conservation requests, performs orthogonal mutex arbitration, triggers a 30-day curl/brittleness circuit trip, and verifies post-trip baseline fallback.
- `degraded`: Exercises malformed input rejection, `±500` extreme logit Softmax stability, Helmholtz OOD fallback, and empty/all-negative OOS probe diagnostics.
- `assign --input-json <json-or-file>`: Routes a single conservation request.
- `experiment list|publish|rollback|trip`: Manages versioned experiment specs in SQLite WAL with optimistic locking and cache invalidation.
- `probe --input-json <json-or-file> --top-k <k>`: Evaluates out-of-sample ranking buckets.
- `calibration|calibrate issue|review|get|list|withdraw-reference|gate|recover|verify`: Paste calibration sheet lifecycle (see above); `issue`/`get` support `--export-path`.
- `bench [--volumes 100000] [--repeats 3] [--in-process]`: 100k-volume review performance comparison with RSS ratios.
- `fault-replay` (alias `fuzz`) `[--volumes 20000]`: Deterministic adversarial self-check of unit/zero equivalence, idempotent crash recovery and withdrawal cascade plus a mini benchmark.

## HTTP Endpoints

- `GET /healthz`
- `GET /routes`
- `GET /api/paste/experiments`
- `POST /api/paste/experiments/publish`
- `POST /api/paste/experiments/rollback`
- `POST /api/paste/assign`
- `POST /api/paste/guardrail/check`
- `GET /api/paste/ledger`
- `POST /api/paste/probe`
- `POST /api/paste/calibration/review` — unit/zero-normalised per-fibre review (no persistence)
- `POST /api/paste/calibration/issue` — idempotent sheet signing
- `GET /api/paste/calibration/sheets?status=ISSUED|REVOKED`
- `GET /api/paste/calibration/sheet?sheet_id=...[&export_path=...]`
- `GET /api/paste/calibration/references`
- `POST /api/paste/calibration/withdraw-reference`
- `GET /api/paste/calibration/gate?sheet_id=...&paper_fiber=bamboo`
- `POST /api/paste/calibration/recover`
- `GET /api/paste/calibration/verify?sheet_id=...`
- `POST /api/paste/bench` — `{volumes, repeats}` performance report
