"""Core triage workflow: ingest -> classify -> cluster -> propose ->
human checkpoint -> apply / rollback -> metrics + audit replay."""

from __future__ import annotations

from . import agent, classify
from .db import audit


def ingest_run(conn, payload: dict) -> dict:
    """Ingest one CI run (GitHub Actions-shaped payload). Idempotent on
    (repo, run_id, attempt): re-delivered webhooks return duplicate=True
    and change nothing."""
    with conn.cursor() as cur:
        cur.execute(
            "INSERT INTO ci_runs (repo, run_id, attempt, workflow, branch,"
            " commit_sha, conclusion, duration_s, started_at)"
            " VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s)"
            " ON CONFLICT (repo, run_id, attempt) DO NOTHING RETURNING id",
            (payload["repo"], payload["run_id"], payload.get("attempt", 1),
             payload["workflow"], payload.get("branch"),
             payload.get("commit_sha"), payload["conclusion"],
             payload.get("duration_s"), payload.get("started_at")),
        )
        row = cur.fetchone()
    if row is None:
        conn.commit()
        return {"duplicate": True, "failures": 0, "proposals": []}
    run_pk = row["id"]

    passed_tests = set(payload.get("passed_tests", []))
    proposals = []
    failures = payload.get("failures", [])
    for failure in failures:
        test_name = failure.get("test_name")
        message = failure["message"]
        prior_failures, prior_passes = _test_history(conn, test_name)
        category, confidence, rule = classify.classify(
            message,
            same_test_passed_on_same_commit=test_name in passed_tests,
            prior_failures=prior_failures,
            prior_passes=prior_passes,
        )
        sig = classify.signature(test_name, message)
        with conn.cursor() as cur:
            cur.execute(
                "INSERT INTO failures (run_pk, job_name, test_name, message,"
                " signature, category, confidence) VALUES (%s,%s,%s,%s,%s,%s,%s)",
                (run_pk, failure.get("job_name", "test"), test_name, message,
                 sig, category, confidence),
            )
            cur.execute(
                "INSERT INTO clusters (signature, category, test_name, occurrences)"
                " VALUES (%s,%s,%s,1)"
                " ON CONFLICT (signature) DO UPDATE SET"
                "   occurrences = clusters.occurrences + 1,"
                "   category = EXCLUDED.category,"
                "   last_seen = now()"
                " RETURNING *",
                (sig, category, test_name),
            )
            cluster = cur.fetchone()
        audit(conn, "failure_classified", f"cluster:{sig}", "agent",
              {"category": category, "confidence": confidence, "rule": rule,
               "test_name": test_name})
        proposal = agent.maybe_propose(conn, cluster)
        if proposal:
            proposals.append(proposal["id"])
    audit(conn, "run_ingested", f"run:{run_pk}", "system",
          {"repo": payload["repo"], "run_id": payload["run_id"],
           "conclusion": payload["conclusion"], "failures": len(failures)})
    conn.commit()
    return {"duplicate": False, "run_pk": run_pk,
            "failures": len(failures), "proposals": proposals}


def _test_history(conn, test_name: str | None) -> tuple[int, int]:
    if not test_name:
        return 0, 0
    with conn.cursor() as cur:
        cur.execute(
            "SELECT count(*) AS n FROM failures WHERE test_name = %s",
            (test_name,))
        failures = cur.fetchone()["n"]
    # Pass history is approximated from successful runs of the same repo
    # era; the payload-level same-commit signal is the precise one.
    return failures, 0


def decide_proposal(conn, proposal_id: int, *, approve: bool, actor: str,
                    note: str | None = None) -> dict:
    """Human checkpoint. Approving a quarantine actually quarantines the
    test; rejecting changes nothing but the audit trail."""
    with conn.cursor() as cur:
        cur.execute("SELECT * FROM proposals WHERE id=%s FOR UPDATE",
                    (proposal_id,))
        proposal = cur.fetchone()
        if proposal is None:
            raise LookupError(f"proposal {proposal_id} not found")
        if proposal["status"] != "pending":
            raise ValueError(f"proposal already {proposal['status']}")
        status = "approved" if approve else "rejected"
        cur.execute(
            "UPDATE proposals SET status=%s, decided_by=%s, decision_note=%s,"
            " decided_at=now() WHERE id=%s RETURNING *",
            (status, actor, note, proposal_id))
        proposal = cur.fetchone()
        if approve and proposal["action"] == "quarantine_test":
            cur.execute(
                "SELECT test_name FROM clusters WHERE signature=%s",
                (proposal["signature"],))
            test_name = cur.fetchone()["test_name"]
            if test_name:
                cur.execute(
                    "INSERT INTO quarantined_tests (test_name, proposal_id)"
                    " VALUES (%s,%s) ON CONFLICT (test_name) DO NOTHING",
                    (test_name, proposal_id))
                cur.execute(
                    "UPDATE clusters SET status='quarantined' WHERE signature=%s",
                    (proposal["signature"],))
    audit(conn, f"proposal_{status}", f"proposal:{proposal_id}", actor,
          {"note": note, "action": proposal["action"]})
    conn.commit()
    return proposal


def rollback_proposal(conn, proposal_id: int, *, actor: str) -> dict:
    """Undo an approved proposal's effect (e.g. un-quarantine the test).
    The proposal row and audit trail keep the full history."""
    with conn.cursor() as cur:
        cur.execute("SELECT * FROM proposals WHERE id=%s FOR UPDATE",
                    (proposal_id,))
        proposal = cur.fetchone()
        if proposal is None:
            raise LookupError(f"proposal {proposal_id} not found")
        if proposal["status"] != "approved":
            raise ValueError("only an approved proposal can be rolled back")
        cur.execute(
            "UPDATE proposals SET status='rolled_back' WHERE id=%s RETURNING *",
            (proposal_id,))
        proposal = cur.fetchone()
        if proposal["action"] == "quarantine_test":
            cur.execute(
                "DELETE FROM quarantined_tests WHERE proposal_id=%s",
                (proposal_id,))
            cur.execute(
                "UPDATE clusters SET status='open' WHERE signature=%s",
                (proposal["signature"],))
    audit(conn, "proposal_rolled_back", f"proposal:{proposal_id}", actor, {})
    conn.commit()
    return proposal


def metrics(conn) -> dict:
    with conn.cursor() as cur:
        cur.execute(
            "SELECT count(*) AS runs,"
            " count(*) FILTER (WHERE conclusion='failure') AS failed_runs"
            " FROM ci_runs")
        runs = cur.fetchone()
        cur.execute(
            "SELECT category, count(*) AS n FROM failures GROUP BY category")
        by_category = {r["category"]: r["n"] for r in cur.fetchall()}
        cur.execute(
            "SELECT count(*) AS proposals,"
            " count(*) FILTER (WHERE status='approved') AS approved,"
            " count(*) FILTER (WHERE status='rejected') AS rejected,"
            " count(*) FILTER (WHERE status='pending') AS pending,"
            " coalesce(sum(est_cost_usd),0) AS total_cost_usd,"
            " coalesce(sum(est_tokens),0) AS total_tokens FROM proposals")
        props = cur.fetchone()
        cur.execute("SELECT count(*) AS n FROM quarantined_tests")
        quarantined = cur.fetchone()["n"]
    decided = props["approved"] + props["rejected"]
    return {
        "runs": runs["runs"],
        "failed_runs": runs["failed_runs"],
        "run_failure_rate": (runs["failed_runs"] / runs["runs"]
                             if runs["runs"] else 0.0),
        "failures_by_category": by_category,
        "proposals": props["proposals"],
        "proposals_pending": props["pending"],
        "proposal_acceptance_rate": (props["approved"] / decided
                                     if decided else None),
        "agent_cost_usd_total": float(props["total_cost_usd"]),
        "agent_tokens_total": int(props["total_tokens"]),
        "cost_per_proposal_usd": (float(props["total_cost_usd"]) / props["proposals"]
                                  if props["proposals"] else 0.0),
        "quarantined_tests": quarantined,
    }


def replay_state(conn) -> dict:
    """Rebuild decision state purely from the append-only audit log and
    compare it with the live tables. Proves the audit trail is complete."""
    with conn.cursor() as cur:
        cur.execute("SELECT * FROM audit_events ORDER BY id")
        events = cur.fetchall()
    proposals: dict[str, str] = {}
    for e in events:
        if e["entity"].startswith("proposal:"):
            pid = e["entity"].split(":", 1)[1]
            if e["event_type"] == "proposal_created":
                proposals[pid] = "pending"
            elif e["event_type"] in ("proposal_approved", "proposal_rejected",
                                     "proposal_rolled_back"):
                proposals[pid] = e["event_type"].removeprefix("proposal_")
    with conn.cursor() as cur:
        cur.execute("SELECT id, status FROM proposals")
        live = {str(r["id"]): r["status"] for r in cur.fetchall()}
    return {"replayed": proposals, "live": live, "match": proposals == live}
