# Engineering Design: Rare-Book Paste Orthogonal A/B & Brittleness Guardrail

## 1. System Architecture & Acyclic Subpackage Layout

The backend is structured as eight physically isolated subpackages under `src/rarebook_paste_ab/` orchestrated by `exp_engine.py` and backed by `paste_wal_db.py`:

- `folio_req_router`: Input normalization (BOM, zero-width, control, emoji stripping, NFKC conversion) and SHA-256 orthogonal layer hashing.
- `starch_ortho_matrix`: Orthogonal layer slot assignment and mutual-exclusion group priority arbitration.
- `warp_srm_monitor`: Pearson chi-square Sample Ratio Mismatch (SRM) evaluation and Welford single-pass online variance for 30-day leaf curl.
- `brittle_cap_breaker`: Half-open UTC `[start_utc, end_utc)` window filtering and automatic trip evaluation toward `WHEAT_BASELINE_12PCT`.
- `archival_uplift_eval`: Max-shifted LogSumExp/Softmax posterior scoring and Helmholtz free-energy out-of-distribution rejection.
- `paste_exp_registry`: Optimistic-locked experiment registry backed by SQLite WAL with cross-module `config_hash` cache invalidation broadcast.
- `folio_ab_ledger`: SHA-256 hash-chain ledger for routing verdicts and circuit-trip certificates with atomic JSON export.
- `archival_oos_probe`: Out-of-sample ranking evaluator surfacing explicit empty-relevant, empty-prediction, and all-negative states.

Dependency edges form a strict DAG (`paste_exp_registry` -> `{starch_ortho_matrix, brittle_cap_breaker, folio_ab_ledger}`; `folio_ab_ledger` -> `{folio_req_router, starch_ortho_matrix, brittle_cap_breaker}`; `brittle_cap_breaker` -> `warp_srm_monitor`; `starch_ortho_matrix` -> `folio_req_router`; `archival_oos_probe` -> `archival_uplift_eval`). Cross-module imports target public `contracts` and `service` facades only.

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
