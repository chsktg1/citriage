"""Seed a demo database with realistic CI failures and print the
agent's proposals + metrics. Usage: python scripts/demo_seed.py"""

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from citriage import db, service

FLAKY = {"job_name": "test", "test_name": "test_checkout_total",
         "message": "AssertionError: expected 42 but got 41 at line 118"}
INFRA = {"job_name": "build", "test_name": None,
         "message": "The runner lost communication with the server"}
REAL = {"job_name": "test", "test_name": "test_tax_rounding",
        "message": "AssertionError: expected 10.00 to equal 9.99"}


def main() -> None:
    conn = db.connect()
    db.init_schema(conn)
    runs = [
        (1, [FLAKY], ["test_checkout_total"]),
        (2, [FLAKY], ["test_checkout_total"]),
        (3, [INFRA], []),
        (4, [INFRA], []),
        (5, [INFRA], []),
        (6, [REAL], []),
    ]
    for run_id, failures, passed in runs:
        result = service.ingest_run(conn, {
            "repo": "acme/widgets", "run_id": run_id, "workflow": "CI",
            "branch": "main", "commit_sha": "abc1234",
            "conclusion": "failure", "passed_tests": passed,
            "failures": failures,
        })
        print(f"run {run_id}: {result}")
    print("\nmetrics:", service.metrics(conn))


if __name__ == "__main__":
    main()
