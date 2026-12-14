"""The triage agent: proposes actions, never executes them alone.

Every proposal carries a rationale, a confidence, and simulated model
cost accounting (tokens + USD) so the team can track cost per triage and
proposal acceptance rate -- the cost/quality controls the JD asks for.
A human approves or rejects; approved quarantines can be rolled back.
"""

from __future__ import annotations

# Simulated per-proposal model cost: prompt+completion tokens priced at a
# blended $3 / 1M tokens. Deterministic today; swap in real usage later.
TOKEN_PRICE_USD = 3.0 / 1_000_000

POLICY = {
    # category -> (action, min occurrences before proposing)
    "flaky": ("quarantine_test", 2),
    "infra": ("investigate_infra", 3),
    "dependency": ("rerun_job", 1),
    "real": ("open_fix_task", 1),
    "unknown": ("open_fix_task", 3),
}


def estimate_cost(rationale: str) -> tuple[int, float]:
    tokens = 400 + len(rationale) // 4  # fixed context + rationale size
    return tokens, round(tokens * TOKEN_PRICE_USD, 6)


def maybe_propose(conn, cluster: dict) -> dict | None:
    """Create a pending proposal for a cluster if policy says so.

    Returns the proposal row, or None when below threshold or when a
    pending proposal already exists (enforced by a partial unique index).
    """
    from .db import audit

    action, threshold = POLICY[cluster["category"]]
    if cluster["occurrences"] < threshold:
        return None
    if cluster["status"] == "quarantined":
        return None
    rationale = (
        f"{cluster['category']} failure seen {cluster['occurrences']}x "
        f"(test={cluster['test_name'] or 'job-level'}); policy action: {action}"
    )
    tokens, cost = estimate_cost(rationale)
    confidence = min(0.95, 0.55 + 0.1 * cluster["occurrences"])
    with conn.cursor() as cur:
        cur.execute(
            "INSERT INTO proposals (signature, action, rationale, confidence,"
            " est_tokens, est_cost_usd) VALUES (%s,%s,%s,%s,%s,%s)"
            " ON CONFLICT (signature) WHERE status='pending' DO NOTHING"
            " RETURNING *",
            (cluster["signature"], action, rationale, confidence, tokens, cost),
        )
        row = cur.fetchone()
    if row is None:
        return None
    audit(conn, "proposal_created", f"proposal:{row['id']}", "agent",
          {"action": action, "signature": cluster["signature"],
           "confidence": confidence, "est_cost_usd": cost})
    return row
