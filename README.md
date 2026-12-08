> 本地环境准备见 [RUNNING.md](RUNNING.md)。当前执行环境不提供 Docker，不要先尝试 `docker compose`。

# Rare-Book Conservation Starch-Paste Orthogonal A/B Router & Brittleness Guardrail

Pure Python 3.11 standard-library backend service for deterministic orthogonal experiment traffic allocation, 30-day leaf-curl/brittleness rework guardrail monitoring, Helmholtz free-energy out-of-distribution rejection, and immutable hash-chain audit logging for rare-book starch-paste conservation recommendations.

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

Start the HTTP API server:

```bash
PYTHONPATH=src python3 -m rarebook_paste_ab.server --host 0.0.0.0 --port 8000
```

## CLI Subcommands

- `demo`: Normalizes conservation requests, performs orthogonal mutex arbitration, triggers a 30-day curl/brittleness circuit trip, and verifies post-trip baseline fallback.
- `degraded`: Exercises malformed input rejection, `±500` extreme logit Softmax stability, Helmholtz OOD fallback, and empty/all-negative OOS probe diagnostics.
- `assign --input-json <json-or-file>`: Routes a single conservation request.
- `experiment list|publish|rollback|trip`: Manages versioned experiment specs in SQLite WAL with optimistic locking and cache invalidation.
- `probe --input-json <json-or-file> --top-k <k>`: Evaluates out-of-sample ranking buckets.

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
