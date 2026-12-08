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
- **CLI**:
  - `demo`, `degraded`, `assign`, `experiment (list|publish|rollback|trip)`, `probe`
