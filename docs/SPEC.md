# Technical Specification: Rare-Book Paste A/B & Guardrail Contracts

## 1. Domain Entities & Physical Units

| Field | Type | Unit / Domain | Valid Range / Tolerance |
| --- | --- | --- | --- |
| `paper_fiber` | `str` | `{bamboo, kozo, hemp}` | Aliases normalized via NFKC |
| `leaf_gsm` | `float` | `g/m^2` | `[5.0, 300.0]` |
| `starch_pct` | `float` | `%` (w/w concentration) | `[1.0, 40.0]` |
| `alum_ratio` | `float` | dimensionless ratio | `[0.0, 0.25]` (caution > `0.03`) |
| `ambient_rh_pct` | `float` | `%` relative humidity | `[10.0, 95.0]` |
| `curl_mm` | `float` | `mm` (30-day leaf warp) | Default guardrail cap `2.4 mm` |
| `brittle_rework` | `int` | `{0, 1}` indicator | Default rework rate cap `0.045` |

## 2. Mathematical Formulas

1. **Orthogonal Layer Hashing**:
   - `digest = SHA256(f"{layer_id}|{salt}|{subject_key}")`
   - `slot_index = int(digest[:16], 16) % total_slots`
   - `arm_fraction = (int(digest[16:32], 16) % 10000) / 10000.0`

2. **Pearson Chi-Square SRM**:
   - `E_i = N * p_i`, where `sum(p_i) = 1.0`
   - `chi2 = sum_{i} ((O_i - E_i)^2 / E_i)`, `df = k - 1`
   - Breached when `N >= min_sample_size` and `chi2 >= chi2_critical` (`6.6349` for `alpha = 0.01, df = 1`).

3. **Welford Single-Pass Mean & Variance**:
   - `delta = x_n - mean_{n-1}`
   - `mean_n = mean_{n-1} + delta / n`
   - `M2_n = M2_{n-1} + delta * (x_n - mean_n)`
   - `sample_variance = M2_n / (n - 1)` for `n > 1`, `0.0` otherwise.

4. **UTC Half-Open Window Filtering**:
   - Event `t` is in window iff `start_utc <= t < end_utc` in UTC (`Z` or explicit `+00:00`).

5. **Shifted LogSumExp, Softmax & Helmholtz Free Energy**:
   - `m = max(z_i)`
   - `logsumexp(z) = m + ln(sum_i exp(z_i - m))`
   - `softmax(z; T)_i = exp(z_i / T - logsumexp(z / T))`
   - `E_helmholtz(z; T) = -T * logsumexp(z / T)`; OOD rejected if `E_helmholtz > energy_threshold`.

6. **Out-of-Sample Ranking Metrics**:
   - `Precision@K = |TopK(pred) & rel| / min(K, |pred|)`
   - `Recall@K = |TopK(pred) & rel| / |rel|`
   - `NDCG@K = DCG@K / IDCG@K`
   - Empty `relevant_ids` yields `EMPTY_RELEVANT_SET` (`valid=False, status="DEGRADED"`).
   - Empty `predicted_ids` yields `EMPTY_PREDICTIONS` (`valid=False, status="DEGRADED"`).
   - Zero hits with non-empty sets yields `ALL_NEGATIVE_BUCKET` (`status="DEGRADED"`, metrics `0.0`).

## 3. Persistence & Ledger Contracts

- **SQLite WAL Tables** (`paste_wal_db.py`):
  - `paste_experiment_registry(exp_id PK, layer_id, mutex_group, priority, slot_start, slot_end, status, control_recipe, treatment_recipe, traffic_split_json, version, config_hash, updated_utc)`
  - `paste_registry_audit(audit_id PK, exp_id, action, prev_version, new_version, config_hash, reason, created_utc)`
  - `folio_assignment_ledger(seq_no PK, request_id, subject_key, config_hash, primary_recipe_id, decision_json, prev_hash, entry_hash, recorded_utc)`
- **Hash Chain**:
  - Genesis `prev_hash = "0" * 64`.
  - Atomic JSON export writes to temporary file in target directory, flushes, calls `os.fsync`, and atomically swaps via `os.replace`.

## 4. HTTP & CLI Interfaces

- **HTTP (`ThreadingHTTPServer`)**:
  - `GET /healthz`: service & `read_only_fallback` state
  - `GET /routes`: registered endpoint manifest
  - `GET /api/paste/experiments`: active experiment matrix & `config_hash`
  - `POST /api/paste/experiments/publish`: optimistic-locked publish (`409` on stale version)
  - `POST /api/paste/experiments/rollback`: baseline rollback (`409` on stale version)
  - `POST /api/paste/assign`: normalize, hash, arbitrate, and record assignment
  - `POST /api/paste/guardrail/check`: check 30-day window & auto-trip on breach
  - `GET /api/paste/ledger`: return hash-chain entries and optional `?export_path=...`
  - `POST /api/paste/probe`: evaluate OOS buckets
  - Calibration sheet: `POST /api/paste/calibration/review|issue|recover`, `GET /api/paste/calibration/sheets|sheet|references|gate|verify`, `POST /api/paste/calibration/withdraw-reference`, `POST /api/paste/bench`
- **CLI**:
  - `demo` (alias `run`), `degraded`, `assign`, `experiment (list|publish|rollback|trip)`, `probe`
  - `calibration|calibrate (issue|review|get|list|withdraw-reference|gate|recover|verify)` (`issue`/`get` support `--export-path`)
  - `bench [--volumes N] [--repeats R] [--in-process]`
  - `fault-replay` (alias `fuzz`)

## 5. Paste Calibration Sheet (浆糊校准单) Contracts

### 5.1 Warp Unit & Zero Canonicalisation

- Unit factors into canonical millimetres (`WARP_UNIT_FACTORS_MM`): `mm=1`, `cm=10`, `m=1000`, `um/μm/µm/micron/微米=0.001`, `in/inch/英寸=25.4`, `mil/thou=0.0254` (Chinese aliases and NFKC-normalised names accepted).
- Zero-corrected canonical warp: `curl_mm = round(value * factor(unit) - zero_value * factor(zero_unit), 6)`, default `zero_unit = unit`, default zero `0`. Non-finite values or unknown units raise `InvalidCalibrationBatchError` (a `ValueError`).
- Record key resolution accepts `curl_mm|curl_value|curl|warp_mm|warp_value|warp` for the value, `curl_unit|warp_unit|unit` for the unit, `curl_zero|zero_value|zero_offset|warp_zero|instrument_zero` for the zero, and the same keys at batch level as defaults.
- The canonical batch digest streams `record_id|normalized_fiber|curl_mm:.6f|brittle` lines (header `cal-batch-v1`, `batch_id`, sorted reference ids) through SHA-256; equivalent unit/zero dialects of the same physical batch produce the identical digest, sheet id (`CS-{batch_id}-{digest[:12]}`) and sheet hash.

### 5.2 Per-Fibre Review & Verdicts

- One streaming pass keeps one accumulator per fibre (`volume`, `brittle_count`, `curl_count/sum/max`); overall and per-fibre rates use the same counters.
- Fibre names normalise via NFKC + lower + `FIBER_ALIASES` (`竹纸→bamboo`, `皮纸/楮皮→kozo`, `麻纸→hemp`); unknown fibres are aggregated under their raw key with `supported_fiber=False` and blocked.
- Blocking reason codes (any → `MOUNT_BLOCKED`, otherwise `MOUNT_ALLOWED`):
  - `FIBER_BRITTLE_RATE_BREACH(fiber:rate>cap,n=...)` when `brittle_count/volume > fiber_rate_caps[fiber]` (default `0.045`);
  - `FIBER_CONCENTRATED_CRACKING(fiber:share=...,rate_ratio=...,brittle=...)` when `brittle_count >= min_concentrated_reworks` (default 8), rate > global cap, and (`brittle_fiber / total_brittle >= concentration_share_threshold` (0.4) or `fiber_rate / overall_rate >= rate_ratio_vs_overall` (1.8));
  - `FIBER_CURL_MM_BREACH(fiber:mean>cap)` when the fibre mean canonical curl exceeds `fiber_curl_caps_mm` (default `2.4`);
  - `UNSUPPORTED_PAPER_FIBER(...)`.
- Low-volume fibres (`volume < min_fiber_volume=20`) still receive a decisive verdict with note `LOW_VOLUME_EVIDENCE_DECIDED_WITHOUT_RETEST`; the system never emits a retest-pending state (`never_require_retest=true`), so rare 孤本竹纸 cohorts are cleared or blocked from the evidence at hand.
- Sheet-level `release_decision = RELEASE_FOR_MOUNTING` iff overall brittle rate ≤ `max_brittleness_rework_rate` and overall mean canonical curl ≤ `max_curl_mm`; otherwise `BATCH_HOLD`. The sheet always carries `allowed_fibers`/`blocked_fibers` and full per-fibre verdicts; the operational gate `mounting_gate(sheet_id, fiber)` returns `allowed` with `reason_code` `FIBER_WITHIN_CALIBRATED_LIMITS` / `FIBER_GUARDRAIL_BLOCK` / `FIBER_NOT_COVERED_BY_SHEET` / `BATCH_OVERALL_HOLD` / `SHEET_REVOKED_REFERENCE_SAMPLE_WITHDRAWN`.

### 5.3 Persistence, Idempotent Issuance & Withdrawal Cascade

- SQLite tables in the shared WAL database: `calibration_reference_samples(sample_id PK, label, status, withdrawn_utc, withdraw_reason, metadata_json, updated_utc)`, `calibration_sheets(sheet_id PK, idempotency_key UNIQUE, batch_id, input_digest, sheet_hash, status, release_decision, sheet_json, created_utc, issued_utc, revoked_utc, revoke_reason)`, `calibration_intents(idempotency_key PK, batch_id, batch_json, state INTENDED|COMMITTED, sheet_id, attempts, created_utc, updated_utc)`, `calibration_audit_events(event_id PK AUTOINCREMENT, event_type, sheet_id, idempotency_key, payload_json, created_utc)`.
- Issuance key defaults to `CALKEY-{input_digest}`. The intent upsert and the sheet insert + intent commit are transactional (`commit_sheet_issuance`). A repeated run with an existing key returns the stored sheet with `replayed=true, deduplicated=true` and appends no second sheet/issuance event — including when the stored sheet is `REVOKED`.
- `recover_pending_issuances()` completes `INTENDED` journals: if the sheet row already exists it links/commits the intent and records `CALIBRATION_ISSUANCE_RECOVERED`; otherwise it rebuilds and commits the deterministic sheet from the stored batch JSON. Recovered/replayed content has the same `sheet_hash` as a one-shot run.
- `withdraw_reference_sample(sample_id, reason)` is transactional w.r.t. the sample row and cascades to every `ISSUED` sheet whose `reference_sample_ids` contains the sample: sheet status → `REVOKED`, current `usable_for_mounting=false`, `revoked_utc/revoke_reason` set, `CALIBRATION_SHEET_REVOKED` audit event and hash-chain entry appended per sheet; a `CALIBRATION_REFERENCE_WITHDRAWN` event lists all revoked sheet ids. The cascade is durable across process restarts; issuing a *new* batch against a withdrawn sample raises `ReferenceSampleWithdrawnError` (HTTP `409`).
- The signed `sheet_hash = SHA256(canonical_json(sheet_content_dict))` covers batch/input/policy digests, recipe, reference ids, release decision, aggregate metrics and all fibre verdicts/unit variants — but excludes the mutable lifecycle flag `usable_for_mounting` and status/timestamps, so a revocation leaves `verify_sheet_integrity` valid while the hash chain records the transition.
- Sheet documents export atomically (mkstemp + `os.fsync` + `os.replace`) via `export_sheet_atomic` / CLI `--export-path` / HTTP `?export_path=`.

### 5.4 Performance Contract (100k Volumes)

- The review hot core is a single streaming pass with constant per-fibre accumulator state (`stream_review_fast` / `review_records`); the materialising baseline (`review_naive`) normalises every record into a list, groups per fibre into value lists and makes multiple aggregation passes.
- `benchmark_review(volumes=100000, repeats=3)` runs each variant in an isolated `fork` child, reports best-of-repeats wall time and `ru_maxrss` peak RSS per variant, and asserts `time_ratio = opt/naive ≤ 0.8` (≥20% time reduction), `memory_ratio = opt_rss/naive_rss ≤ 1.5`, and identical aggregate summary digests. The in-process fallback `benchmark_review_in_process` provides best-of-3 timing without subprocesses.
