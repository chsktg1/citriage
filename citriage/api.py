from __future__ import annotations

from fastapi import FastAPI, HTTPException
from pydantic import BaseModel, Field

from . import db, service

app = FastAPI(title="citriage", version="0.1.0")


def _conn():
    conn = db.connect()
    db.init_schema(conn)
    return conn


class FailureIn(BaseModel):
    job_name: str = "test"
    test_name: str | None = None
    message: str


class RunIn(BaseModel):
    repo: str
    run_id: int
    attempt: int = 1
    workflow: str
    branch: str | None = None
    commit_sha: str | None = None
    conclusion: str = Field(pattern="^(success|failure|cancelled)$")
    duration_s: float | None = None
    started_at: str | None = None
    passed_tests: list[str] = []
    failures: list[FailureIn] = []


class DecisionIn(BaseModel):
    actor: str
    note: str | None = None


@app.get("/health")
def health():
    return {"status": "ok"}


@app.post("/runs", status_code=201)
def ingest(run: RunIn):
    with _conn() as conn:
        return service.ingest_run(conn, run.model_dump())


@app.get("/clusters")
def clusters():
    with _conn() as conn, conn.cursor() as cur:
        cur.execute("SELECT * FROM clusters ORDER BY occurrences DESC")
        return cur.fetchall()


@app.get("/proposals")
def proposals(status: str | None = None):
    with _conn() as conn, conn.cursor() as cur:
        if status:
            cur.execute("SELECT * FROM proposals WHERE status=%s ORDER BY id",
                        (status,))
        else:
            cur.execute("SELECT * FROM proposals ORDER BY id")
        return cur.fetchall()


@app.post("/proposals/{proposal_id}/approve")
def approve(proposal_id: int, body: DecisionIn):
    return _decide(proposal_id, True, body)


@app.post("/proposals/{proposal_id}/reject")
def reject(proposal_id: int, body: DecisionIn):
    return _decide(proposal_id, False, body)


def _decide(proposal_id: int, approve: bool, body: DecisionIn):
    with _conn() as conn:
        try:
            return service.decide_proposal(
                conn, proposal_id, approve=approve,
                actor=body.actor, note=body.note)
        except LookupError as e:
            raise HTTPException(404, str(e)) from e
        except ValueError as e:
            raise HTTPException(409, str(e)) from e


@app.post("/proposals/{proposal_id}/rollback")
def rollback(proposal_id: int, body: DecisionIn):
    with _conn() as conn:
        try:
            return service.rollback_proposal(conn, proposal_id, actor=body.actor)
        except LookupError as e:
            raise HTTPException(404, str(e)) from e
        except ValueError as e:
            raise HTTPException(409, str(e)) from e


@app.get("/metrics")
def metrics():
    with _conn() as conn:
        return service.metrics(conn)


@app.get("/audit/replay")
def replay():
    with _conn() as conn:
        return service.replay_state(conn)
