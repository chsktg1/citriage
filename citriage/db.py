from __future__ import annotations

import os
from pathlib import Path

import psycopg
from psycopg.rows import dict_row


def connect(dsn: str | None = None) -> psycopg.Connection:
    dsn = dsn or os.environ.get(
        "CITRIAGE_DSN", "host=/var/run/postgresql dbname=citriage user=root")
    return psycopg.connect(dsn, row_factory=dict_row)


def init_schema(conn: psycopg.Connection) -> None:
    sql = Path(__file__).with_name("schema.sql").read_text()
    with conn.cursor() as cur:
        cur.execute(sql)
    conn.commit()


def audit(conn, event_type: str, entity: str, actor: str, payload: dict) -> None:
    import json

    with conn.cursor() as cur:
        cur.execute(
            "INSERT INTO audit_events (event_type, entity, actor, payload)"
            " VALUES (%s, %s, %s, %s::jsonb)",
            (event_type, entity, actor, json.dumps(payload)),
        )
