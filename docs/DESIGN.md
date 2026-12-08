# Engineering Design: Rare-Book Paste Orthogonal A/B & Brittleness Guardrail

## 1. System Architecture & Acyclic Subpackage Layout

The backend is structured as nine physically isolated subpackages under `src/rarebook_paste_ab/` orchestrated by `exp_engine.py` and backed by `paste_wal_db.py`:

- `folio_req_router`: Input normalization (BOM, zero-width, control, emoji stripping, NFKC conversion) and SHA-256 orthogonal layer hashing.
- `starch_ortho_matrix`: Orthogonal layer slot assignment and mutual-exclusion group priority arbitration.
- `warp_srm_monitor`: Pearson chi-square Sample Ratio Mismatch (SRM) evaluation and Welford single-pass online variance for 30-day leaf curl.
- `brittle_cap_breaker`: Half-open UTC `[start_utc, end_utc)` window filtering and automatic trip evaluation toward `WHEAT_BASELINE_12PCT`.
- `archival_uplift_eval`: Max-shifted LogSumExp/Softmax posterior scoring and Helmholtz free-energy out-of-distribution rejection.
- `paste_exp_registry`: Optimistic-locked experiment registry backed by SQLite WAL with cross-module `config_hash` cache invalidation broadcast.
- `folio_ab_ledger`: SHA-256 hash-chain ledger for routing verdicts and circuit-trip certificates with atomic JSON export.
- `archival_oos_probe`: Out-of-sample ranking evaluator surfacing explicit empty-relevant, empty-prediction, and all-negative states.
- `paste_calibration`: Starch-paste calibration sheet (浆糊校准单) issuance — unit/zero canonicalisation, deterministic batch fingerprint, per-fibre brittleness concentration verdicts, idempotent journaled signing with crash recovery, reference-sample withdrawal cascade revocation, atomic sheet export, and the 100k-volume streaming review benchmark. A flat compatibility facade lives at `rarebook_paste_ab/calibration_sheet.py`.

Dependency edges form a strict DAG (`paste_exp_registry` -> `{starch_ortho_matrix, brittle_cap_breaker, folio_ab_ledger}`; `folio_ab_ledger` -> `{folio_req_router, starch_ortho_matrix, brittle_cap_breaker}`; `brittle_cap_breaker` -> `warp_srm_monitor`; `starch_ortho_matrix` -> `folio_req_router`; `archival_oos_probe` -> `archival_uplift_eval`; `paste_calibration` -> `folio_req_router` (fibre aliases) and optionally writes `CALIBRATION_SHEET_*` events into `folio_ab_ledger` via injected facade methods; `exp_engine` wires all services). Cross-module imports target public `contracts` and `service` facades only.

## 2. Orthogonal Layer Hashing & Mutual-Exclusion Arbitration

Each conservation request is mapped to a canonical `subject_key = "{restorer_id}:{folio_batch}:{paper_fiber}"`. For every configured layer (`paste_viscosity_layer`, `drying_press_layer`, `alum_buffering_layer`), SHA-256 hashing of `"{layer_id}|{salt}|{subject_key}"` produces a deterministic `slot_index` in `[0, 1000)` and `arm_fraction` in `[0, 1)`.

When two active experiments share a `mutex_group` (such as `folio_adhesion_press`, preventing paste-viscosity and drying-press interventions from interfering on the same folio batch) and both match the request's layer slots, `starch_ortho_matrix` sorts candidates by `(-priority, exp_id)`. Only the highest-priority candidate is assigned; lower-priority candidates are marked `MUTEX_PREEMPTED` and recorded in `arbitration_records`.

## 3. Statistical Guardrails & Numerical Stability

Thirty-day post-restoration telemetry is filtered against strict half-open UTC observation windows `[start_utc, end_utc)`. Timestamps lacking explicit `Z` or UTC offset are rejected, and boundary events at `end_utc` are excluded from the closing window.

Inside `warp_srm_monitor`, leaf-curl measurements (`curl_mm`) are aggregated using Welford's single-pass recurrence to prevent catastrophic cancellation on tight clusters with non-zero offsets. SRM checks compare observed arm counts against expected traffic splits via Pearson chi-square when volume meets `min_sample_size`. Any breach of curl cap, brittleness rework rate, or SRM chi-square critical threshold triggers `should_trip=True`, switching the experiment to `TRIPPED` and routing traffic to `WHEAT_BASELINE_12PCT`.

Recipe posterior evaluation in `archival_uplift_eval` shifts logits by `max(logits)` before exponentiation so extreme logits (`±500`) remain finite, and evaluates Helmholtz free energy `-T * logsumexp(z / T)` to reject anomalous profiles above the energy threshold.

## 4. Registry Optimistic Locking & Cross-Module Cache Invalidation

Experiment mutations (`publish`, `rollback`, `trip`) execute inside SQLite `BEGIN IMMEDIATE` transactions guarded by `WHERE exp_id = ? AND version = ?`. Concurrent updates with a stale version raise `OptimisticLockError` (mapped to HTTP `409 Conflict`).

Every committed mutation recomputes the canonical SHA-256 `config_hash`, increments `epoch_version`, and broadcasts `invalidate_cache(config_hash, epoch_version)` to `starch_ortho_matrix`, `brittle_cap_breaker`, and `folio_ab_ledger`. Downstream decision caches and policy snapshots are cleared synchronously before returning the mutation receipt.

## 5. Persistence, Hash-Chain Audit & Read-Only Degradation

If the target SQLite directory cannot be created or opened (for example, a regular file occupies a parent path segment or the mount is read-only), `PasteWalDatabase` sets `read_only_fallback=True`, records the exception reason, and serves reads from a seeded in-memory snapshot while rejecting mutations with `ReadOnlyStorageError` (HTTP `503`).

All routing verdicts and circuit-trip certificates are chained in `folio_ab_ledger` via `SHA256(seq_no, event_type, request_id, subject_key, config_hash, primary_recipe_id, payload, prev_hash, recorded_utc)` and written atomically via `tempfile.mkstemp` + `os.fsync` + `os.replace`.

## 6. Calibration Sheet Lifecycle (浆糊校准单)

The rework inspection produces a `CalibrationSheet` per rework batch through `paste_calibration.PasteCalibrationService`, wired into `PasteExperimentEngine.calibration` and exposed by the `calibration` CLI family, `/api/paste/calibration/*` HTTP routes, the `bench` command and the `fault-replay`/`fuzz` self-check.

**Canonical measurement layer.** Every warp observation is reduced to millimetres with an explicit unit factor and zero correction before any threshold compares it. Unit/name resolution is memoised (`lru_cache`) and the common `mm` + zero case takes a direct round fast path; the general `extract_warp_reading`/`resolve_warp_fast` path accepts the full legacy key vocabulary and batch-level defaults. The batch digest is computed over canonicalised tokens in the same streaming pass when signing, so a batch expressed in `cm`/`µm`/`mil` or against a shifted instrument zero is byte-identical in verdict and identity to the `mm`/zero representation.

**Per-fibre guardrail.** The streaming reviewer keeps one `_FiberAccumulator` per normalised fibre (bamboo/kozo/hemp plus unknown keys) and derives rate, curl mean/max, brittle concentration share and rate ratio. Aggregate pass/fail decides `RELEASE_FOR_MOUNTING` vs `BATCH_HOLD`; independent fibre rules decide `MOUNT_ALLOWED`/`MOUNT_BLOCKED` with machine-readable reason codes. Low-volume rare fibres receive a decisive verdict plus a `LOW_VOLUME_EVIDENCE_DECIDED_WITHOUT_RETEST` note — there is no retest-pending state.

**Durable idempotent issuance.** Four SQLite tables live in the same WAL database as the experiment registry. Signing first looks up `calibration_sheets.idempotency_key` (default `CALKEY-<input_digest>`); a hit returns the stored sheet with `replayed=True` and never touches the hash chain again. Otherwise an `INTENDED` journal row is upserted and the sheet row + intent commit are written in one `BEGIN IMMEDIATE` transaction (`commit_sheet_issuance`); audit and hash-chain events follow. `recover_pending_issuances` resumes `INTENDED` rows whether the sheet row exists (crash after commit) or not (crash before commit), so an interrupted signing followed by a same-batch re-run yields exactly one sheet whose hash/verdicts equal a one-shot run. Fault injection hooks (`_crash_point="after_intent"|"after_commit"`) and the `fault-replay` command exercise this deterministically.

**Withdrawal cascade.** Reference samples are first-class lifecycle rows. `withdraw_reference_sample` flips the sample to `WITHDRAWN` and, in the same call, rewrites every dependent `ISSUED` sheet to `REVOKED` with `usable_for_mounting=false`, appends per-sheet revocation audit events and `CALIBRATION_SHEET_REVOKED` hash-chain entries. The mounting gate denies revoked sheets with `SHEET_REVOKED_REFERENCE_SAMPLE_WITHDRAWN`; replay of the old batch returns the revoked sheet, and new batches citing the sample fail with `ReferenceSampleWithdrawnError` (HTTP 409). The signed `sheet_hash` covers only immutable decision content (the lifecycle usability flag and status/timestamps are excluded), so revocation is verifiable without rewriting history.

**Performance.** The 100k review hot core (`stream_review_fast`/`review_records`) is a single pass with constant per-fibre state; `benchmark_review` compares it against the materialising `review_naive` pipeline in isolated fork children with best-of-3/5 timing and `ru_maxrss` measurements, and enforces the acceptance ratios (time ≤ 0.8× baseline, RSS ≤ 1.5×) plus aggregate-digest equality. The curated `sample_data/calibration_batch.json` exercises the narrative end-to-end: an overall 4.10% pass with concentrated kozo cracking blocked while the 18 rare bamboo folios and hemp are cleared for mounting.
