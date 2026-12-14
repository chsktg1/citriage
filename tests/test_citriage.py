import pytest

from citriage import classify, service


def run_payload(run_id=1, failures=None, passed=None, conclusion="failure"):
    return {
        "repo": "acme/widgets", "run_id": run_id, "workflow": "CI",
        "branch": "main", "commit_sha": "abc1234", "conclusion": conclusion,
        "passed_tests": passed or [], "failures": failures or [],
    }


FLAKY = {"job_name": "test", "test_name": "test_checkout_total",
         "message": "AssertionError: expected 42 but got 41 at line 118"}
INFRA = {"job_name": "build", "test_name": None,
         "message": "The runner lost communication with the server"}
REAL = {"job_name": "test", "test_name": "test_tax_rounding",
        "message": "AssertionError: expected 10.00 to equal 9.99"}


# --- classification -------------------------------------------------------

def test_same_commit_pass_and_fail_is_flaky():
    cat, conf, _ = classify.classify(FLAKY["message"],
                                     same_test_passed_on_same_commit=True)
    assert cat == "flaky" and conf > 0.9


def test_runner_lost_is_infra():
    cat, _, rule = classify.classify(INFRA["message"])
    assert cat == "infra" and "runner" in rule


def test_oom_and_timeout_are_infra():
    assert classify.classify("container OOMKilled exit code 137")[0] == "infra"
    assert classify.classify("job timed out after 360 minutes")[0] == "infra"


def test_dependency_failure_classified():
    cat, _, _ = classify.classify("No matching distribution found for torch==9.9")
    assert cat == "dependency"


def test_plain_assertion_is_real():
    assert classify.classify(REAL["message"])[0] == "real"


def test_signature_ignores_volatile_numbers_and_paths():
    a = classify.signature("t", "AssertionError at /home/runner/work/x.py line 118: got 41")
    b = classify.signature("t", "AssertionError at /tmp/build/y.py line 902: got 7")
    assert a == b


# --- ingestion ------------------------------------------------------------

def test_ingest_is_idempotent(conn):
    first = service.ingest_run(conn, run_payload(failures=[REAL]))
    second = service.ingest_run(conn, run_payload(failures=[REAL]))
    assert first["duplicate"] is False and second["duplicate"] is True
    with conn.cursor() as cur:
        cur.execute("SELECT count(*) AS n FROM failures")
        assert cur.fetchone()["n"] == 1


def test_failures_cluster_by_signature(conn):
    for i in range(3):
        service.ingest_run(conn, run_payload(run_id=i + 1, failures=[INFRA]))
    with conn.cursor() as cur:
        cur.execute("SELECT * FROM clusters")
        rows = cur.fetchall()
    assert len(rows) == 1 and rows[0]["occurrences"] == 3


def test_successful_run_records_no_failures(conn):
    result = service.ingest_run(
        conn, run_payload(conclusion="success", passed=["test_a"]))
    assert result["failures"] == 0 and result["proposals"] == []


# --- agent proposals + human checkpoint -----------------------------------

def _seed_flaky(conn, times=2):
    for i in range(times):
        service.ingest_run(conn, run_payload(
            run_id=100 + i, failures=[FLAKY], passed=["test_checkout_total"]))


def test_flaky_cluster_proposes_quarantine_after_threshold(conn):
    _seed_flaky(conn, times=1)
    with conn.cursor() as cur:
        cur.execute("SELECT count(*) AS n FROM proposals")
        assert cur.fetchone()["n"] == 0  # below threshold: no spam
    _seed_flaky(conn, times=0)
    service.ingest_run(conn, run_payload(
        run_id=200, failures=[FLAKY], passed=["test_checkout_total"]))
    with conn.cursor() as cur:
        cur.execute("SELECT * FROM proposals WHERE status='pending'")
        rows = cur.fetchall()
    assert len(rows) == 1
    assert rows[0]["action"] == "quarantine_test"
    assert rows[0]["est_cost_usd"] > 0 and rows[0]["est_tokens"] > 0


def test_no_duplicate_pending_proposal(conn):
    _seed_flaky(conn, times=2)
    service.ingest_run(conn, run_payload(
        run_id=300, failures=[FLAKY], passed=["test_checkout_total"]))
    with conn.cursor() as cur:
        cur.execute("SELECT count(*) AS n FROM proposals WHERE status='pending'")
        assert cur.fetchone()["n"] == 1


def test_approve_quarantines_then_rollback_restores(conn):
    _seed_flaky(conn, times=2)
    with conn.cursor() as cur:
        cur.execute("SELECT id FROM proposals WHERE status='pending'")
        pid = cur.fetchone()["id"]
    service.decide_proposal(conn, pid, approve=True, actor="sumanth")
    with conn.cursor() as cur:
        cur.execute("SELECT * FROM quarantined_tests")
        assert [r["test_name"] for r in cur.fetchall()] == ["test_checkout_total"]
    service.rollback_proposal(conn, pid, actor="sumanth")
    with conn.cursor() as cur:
        cur.execute("SELECT count(*) AS n FROM quarantined_tests")
        assert cur.fetchone()["n"] == 0
        cur.execute("SELECT status FROM clusters")
        assert cur.fetchone()["status"] == "open"


def test_reject_changes_nothing(conn):
    _seed_flaky(conn, times=2)
    with conn.cursor() as cur:
        cur.execute("SELECT id FROM proposals WHERE status='pending'")
        pid = cur.fetchone()["id"]
    service.decide_proposal(conn, pid, approve=False, actor="sumanth",
                            note="fixing this week")
    with conn.cursor() as cur:
        cur.execute("SELECT count(*) AS n FROM quarantined_tests")
        assert cur.fetchone()["n"] == 0


def test_double_decision_rejected(conn):
    _seed_flaky(conn, times=2)
    with conn.cursor() as cur:
        cur.execute("SELECT id FROM proposals WHERE status='pending'")
        pid = cur.fetchone()["id"]
    service.decide_proposal(conn, pid, approve=True, actor="a")
    with pytest.raises(ValueError):
        service.decide_proposal(conn, pid, approve=True, actor="a")


def test_real_failure_proposes_fix_task_immediately(conn):
    service.ingest_run(conn, run_payload(failures=[REAL]))
    with conn.cursor() as cur:
        cur.execute("SELECT action FROM proposals")
        assert cur.fetchone()["action"] == "open_fix_task"


# --- metrics + audit replay ------------------------------------------------

def test_metrics_cost_and_acceptance(conn):
    _seed_flaky(conn, times=2)
    service.ingest_run(conn, run_payload(run_id=400, failures=[REAL]))
    with conn.cursor() as cur:
        cur.execute("SELECT id, action FROM proposals ORDER BY id")
        rows = cur.fetchall()
    service.decide_proposal(conn, rows[0]["id"], approve=True, actor="a")
    service.decide_proposal(conn, rows[1]["id"], approve=False, actor="a")
    m = service.metrics(conn)
    assert m["proposals"] == 2
    assert m["proposal_acceptance_rate"] == 0.5
    assert m["agent_cost_usd_total"] > 0
    assert m["failures_by_category"]["flaky"] == 2
    assert m["quarantined_tests"] == 1


def test_audit_replay_matches_live_state(conn):
    _seed_flaky(conn, times=2)
    with conn.cursor() as cur:
        cur.execute("SELECT id FROM proposals")
        pid = cur.fetchone()["id"]
    service.decide_proposal(conn, pid, approve=True, actor="a")
    service.rollback_proposal(conn, pid, actor="a")
    replay = service.replay_state(conn)
    assert replay["match"] is True
    assert replay["live"][str(pid)] == "rolled_back"


# --- API -------------------------------------------------------------------

def test_api_end_to_end(client):
    r = client.post("/runs", json=run_payload(
        failures=[FLAKY], passed=["test_checkout_total"]))
    assert r.status_code == 201
    r = client.post("/runs", json=run_payload(
        run_id=2, failures=[FLAKY], passed=["test_checkout_total"]))
    assert r.status_code == 201 and len(r.json()["proposals"]) == 1
    pending = client.get("/proposals", params={"status": "pending"}).json()
    pid = pending[0]["id"]
    r = client.post(f"/proposals/{pid}/approve", json={"actor": "sumanth"})
    assert r.status_code == 200 and r.json()["status"] == "approved"
    assert client.get("/metrics").json()["quarantined_tests"] == 1
    assert client.get("/audit/replay").json()["match"] is True
    assert client.get("/health").json() == {"status": "ok"}


def test_api_unknown_proposal_404(client):
    r = client.post("/proposals/9999/approve", json={"actor": "a"})
    assert r.status_code == 404
