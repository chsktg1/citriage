-- citriage schema: CI runs, failures, clusters, agent proposals, audit.
CREATE TABLE IF NOT EXISTS ci_runs (
    id            BIGSERIAL PRIMARY KEY,
    repo          TEXT NOT NULL,
    run_id        BIGINT NOT NULL,
    attempt       INT NOT NULL DEFAULT 1,
    workflow      TEXT NOT NULL,
    branch        TEXT,
    commit_sha    TEXT,
    conclusion    TEXT NOT NULL,            -- success | failure | cancelled
    duration_s    DOUBLE PRECISION,
    started_at    TIMESTAMPTZ,
    ingested_at   TIMESTAMPTZ NOT NULL DEFAULT now(),
    UNIQUE (repo, run_id, attempt)
);

CREATE TABLE IF NOT EXISTS failures (
    id            BIGSERIAL PRIMARY KEY,
    run_pk        BIGINT NOT NULL REFERENCES ci_runs(id) ON DELETE CASCADE,
    job_name      TEXT NOT NULL,
    test_name     TEXT,                     -- NULL for job-level failures
    message       TEXT NOT NULL,
    signature     TEXT NOT NULL,            -- normalized fingerprint
    category      TEXT NOT NULL,            -- flaky | real | infra | dependency | unknown
    confidence    DOUBLE PRECISION NOT NULL,
    created_at    TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS failures_signature_idx ON failures (signature);
CREATE INDEX IF NOT EXISTS failures_test_idx ON failures (test_name);

-- One row per distinct failure signature: the cluster the agent reasons about.
CREATE TABLE IF NOT EXISTS clusters (
    signature     TEXT PRIMARY KEY,
    category      TEXT NOT NULL,
    test_name     TEXT,
    occurrences   INT NOT NULL DEFAULT 0,
    first_seen    TIMESTAMPTZ NOT NULL DEFAULT now(),
    last_seen     TIMESTAMPTZ NOT NULL DEFAULT now(),
    status        TEXT NOT NULL DEFAULT 'open'  -- open | quarantined | resolved
);

-- Agent proposals sit behind a human approval checkpoint. Nothing the
-- agent suggests takes effect until a human approves it.
CREATE TABLE IF NOT EXISTS proposals (
    id            BIGSERIAL PRIMARY KEY,
    signature     TEXT NOT NULL REFERENCES clusters(signature),
    action        TEXT NOT NULL,  -- quarantine_test | rerun_job | open_fix_task | investigate_infra
    rationale     TEXT NOT NULL,
    confidence    DOUBLE PRECISION NOT NULL,
    est_tokens    INT NOT NULL,             -- simulated model cost accounting
    est_cost_usd  DOUBLE PRECISION NOT NULL,
    status        TEXT NOT NULL DEFAULT 'pending',  -- pending|approved|rejected|rolled_back
    decided_by    TEXT,
    decision_note TEXT,
    created_at    TIMESTAMPTZ NOT NULL DEFAULT now(),
    decided_at    TIMESTAMPTZ
);
-- At most one pending proposal per cluster: the agent must not spam reviewers.
CREATE UNIQUE INDEX IF NOT EXISTS proposals_one_pending
    ON proposals (signature) WHERE status = 'pending';

CREATE TABLE IF NOT EXISTS quarantined_tests (
    test_name     TEXT PRIMARY KEY,
    proposal_id   BIGINT REFERENCES proposals(id),
    quarantined_at TIMESTAMPTZ NOT NULL DEFAULT now()
);

-- Append-only audit log. Current state can be replayed from these events.
CREATE TABLE IF NOT EXISTS audit_events (
    id            BIGSERIAL PRIMARY KEY,
    event_type    TEXT NOT NULL,
    entity        TEXT NOT NULL,            -- e.g. proposal:12, cluster:<sig>
    actor         TEXT NOT NULL,            -- agent | human name | system
    payload       JSONB NOT NULL DEFAULT '{}'::jsonb,
    created_at    TIMESTAMPTZ NOT NULL DEFAULT now()
);
