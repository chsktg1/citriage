# citriage

Agent-driven CI failure triage with a human approval checkpoint.

CI goes red for very different reasons: a flaky test, a real regression, a
dead runner, a registry outage. Humans burn time telling them apart, and
flaky tests quietly train teams to ignore red builds. citriage ingests CI
run results, classifies and clusters every failure, and lets an agent
*propose* the fix — quarantine the flaky test, rerun the dependency
failure, open a fix task for the real bug — but nothing takes effect
until a human approves it. Approved actions can be rolled back, every
decision lands in an append-only audit log, and the agent's cost and
acceptance rate are tracked as first-class metrics.

## How it works

```
CI webhook / payload ──► ingest (idempotent on repo+run_id+attempt)
                              │
                              ▼
                     classify each failure
                     flaky | real | infra | dependency | unknown
                     (history beats text: same test passing and
                      failing on one commit is flaky by definition)
                              │
                              ▼
                     cluster by normalized signature
                     (line numbers, paths, hashes, durations stripped)
                              │
                              ▼
                     agent proposes an action per policy
                     quarantine_test | rerun_job | open_fix_task |
                     investigate_infra   (+ rationale, confidence,
                     simulated token/$ cost per proposal)
                              │
                              ▼
                     HUMAN CHECKPOINT: approve / reject
                     approve ──► effect applied (e.g. test quarantined)
                     rollback ──► effect undone, history kept
                              │
                              ▼
                     metrics + audit replay
                     acceptance rate, cost/proposal, failure mix;
                     state rebuilt from audit log == live state
```

Design choices worth noting:

- **The agent never acts alone.** Proposals sit in `pending` behind a
  partial unique index (at most one pending proposal per cluster, so the
  agent cannot spam reviewers). A human decision is required, and the
  decider + note are recorded.
- **Classification is deterministic and explainable today.** Every label
  carries the rule that fired (`runner lost`, `same test passed and
  failed on same commit`, …) so a reviewer sees *why* before approving.
  An LLM can sit behind the same interface later; the checkpoint,
  rollback, and cost accounting do not change.
- **Cost/quality controls.** Each proposal records estimated tokens and
  USD cost; `/metrics` reports total spend, cost per proposal, and the
  human acceptance rate — the two numbers that decide whether an agent
  in your pipeline is earning its keep.
- **Audit + replay.** Every classification, proposal, decision, and
  rollback is an append-only event. `GET /audit/replay` rebuilds
  proposal state from the log alone and compares it with the live
  tables; a mismatch would mean the trail is incomplete.
- **Idempotent ingestion.** Re-delivered webhooks (same repo, run_id,
  attempt) are detected and ignored.

## This repo's own CI

The project practices what it triages — see `.github/workflows/ci.yml`:

- **lint** job (ruff) with pip caching
- **test** job: Python 3.11/3.12 matrix against a real PostgreSQL 16
  service container with health checks, `fail-fast: false` so one
  version's failure doesn't hide the other's result
- **docker** job gated on lint+test, Buildx layer cache via the GitHub
  Actions cache
- concurrency group cancels superseded runs on the same ref, so stale
  commits don't burn runner minutes or leave misleading green checks

## Run it

```bash
docker compose up --build        # app on :8000, Postgres 16 alongside
python scripts/demo_seed.py      # seed flaky/infra/real failures
curl localhost:8000/proposals?status=pending
curl -X POST localhost:8000/proposals/1/approve \
  -H 'content-type: application/json' -d '{"actor":"you","note":"known flake"}'
curl localhost:8000/metrics
curl localhost:8000/audit/replay
```

Local dev without Docker: point `CITRIAGE_DSN` at any PostgreSQL 16,
`pip install -r requirements-dev.txt`, then
`uvicorn citriage.api:app` and `python -m pytest -q`
(19 integration tests against a real test database).

## API

| Endpoint | Purpose |
|---|---|
| `POST /runs` | Ingest one CI run (GitHub Actions-shaped payload) |
| `GET /clusters` | Failure clusters by signature, most frequent first |
| `GET /proposals?status=pending` | Agent proposals awaiting a human |
| `POST /proposals/{id}/approve` · `/reject` | Human checkpoint decision |
| `POST /proposals/{id}/rollback` | Undo an approved proposal's effect |
| `GET /metrics` | Failure mix, acceptance rate, agent cost |
| `GET /audit/replay` | Rebuild state from audit log, compare with live |
| `GET /health` | Liveness |

## Honest limits

- The "agent" is a deterministic policy + rule classifier, not an LLM;
  token/$ figures are simulated accounting at a blended price, meant to
  prove the cost-tracking plumbing, not real model spend.
- Payloads are GitHub Actions-*shaped*, not a verified webhook receiver:
  no signature verification, no auth on the API, no live GitHub API calls
  (a "rerun" proposal records intent; it does not call GitHub).
- Pass history is approximated from the payload's same-commit signal;
  a production version would ingest per-test results from every run.
- Single-service, single-database design; no queue, no multi-tenancy.
  Built and verified at demo scale, not at monorepo-CI scale.
