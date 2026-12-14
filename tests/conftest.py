"""Real PostgreSQL test database, dropped/recreated per session,
tables truncated between tests. DSN overridable for CI service containers."""

import os

import psycopg
import pytest

ADMIN_DSN = os.environ.get(
    "CITRIAGE_ADMIN_DSN", "host=/var/run/postgresql dbname=postgres user=root")
TEST_DSN = os.environ.get(
    "CITRIAGE_TEST_DSN", "host=/var/run/postgresql dbname=citriage_test user=root")


@pytest.fixture(scope="session", autouse=True)
def _test_database():
    with psycopg.connect(ADMIN_DSN, autocommit=True) as admin:
        admin.execute("DROP DATABASE IF EXISTS citriage_test")
        admin.execute("CREATE DATABASE citriage_test")
    os.environ["CITRIAGE_DSN"] = TEST_DSN
    yield TEST_DSN
    with psycopg.connect(ADMIN_DSN, autocommit=True) as admin:
        admin.execute("DROP DATABASE IF EXISTS citriage_test")


@pytest.fixture()
def conn(_test_database):
    from citriage import db

    c = db.connect(TEST_DSN)
    db.init_schema(c)
    with c.cursor() as cur:
        cur.execute(
            "TRUNCATE audit_events, quarantined_tests, proposals, clusters,"
            " failures, ci_runs RESTART IDENTITY CASCADE")
    c.commit()
    yield c
    c.close()


@pytest.fixture()
def client(conn):
    from fastapi.testclient import TestClient

    from citriage.api import app

    return TestClient(app)
