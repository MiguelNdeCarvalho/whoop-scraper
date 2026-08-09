"""Opt-in PostgreSQL integration checks.

Set WHOOP_TEST_DATABASE_URL to a disposable PostgreSQL database. Each test uses
and drops its own schema; the database itself is not dropped.
"""

import os
from uuid import uuid4

import psycopg
import pytest
from psycopg import sql

from whoop_scraper.db import operations
from whoop_scraper.db.schema import init_schema


@pytest.fixture
def postgres_schema():
    dsn = os.environ.get("WHOOP_TEST_DATABASE_URL")
    if not dsn:
        pytest.skip("set WHOOP_TEST_DATABASE_URL for PostgreSQL integration tests")
    schema = f"whoop_test_{uuid4().hex}"
    with psycopg.connect(dsn) as admin:
        admin.execute(sql.SQL("CREATE SCHEMA {}").format(sql.Identifier(schema)))
        admin.commit()
    conn = psycopg.connect(dsn)
    conn.execute(sql.SQL("SET search_path TO {}").format(sql.Identifier(schema)))
    conn.commit()
    try:
        yield conn
    finally:
        conn.close()
        with psycopg.connect(dsn) as admin:
            admin.execute(sql.SQL("DROP SCHEMA {} CASCADE").format(sql.Identifier(schema)))
            admin.commit()


def test_real_postgres_body_sql_and_collection_rowcounts(postgres_schema) -> None:
    conn = postgres_schema
    init_schema(conn)
    body = {"height_meter": 1.8, "weight_kilogram": 80, "max_heart_rate": 190}
    assert operations.upsert_body_measurement(conn, body, "profile-user") == 1
    assert operations.upsert_body_measurement(conn, body, "profile-user") == 0
    corrected_body = {**body, "weight_kilogram": 79}
    assert operations.upsert_body_measurement(conn, corrected_body, "profile-user") == 1

    cases = [
        (
            operations.upsert_cycles,
            {"id": "c", "user_id": "u", "start": "2024-01-01T00:00:00Z", "score": {}},
            "end",
        ),
        (
            operations.upsert_recovery,
            {"cycle_id": "c", "user_id": "u", "score": {}},
            "sleep_id",
        ),
        (
            operations.upsert_sleep,
            {"id": "s", "user_id": "u", "start": "2024-01-01T00:00:00Z", "score": {}},
            "end",
        ),
        (
            operations.upsert_workouts,
            {
                "id": "w",
                "user_id": "u",
                "start": "2024-01-01T00:00:00Z",
                "score": {"zone_durations": {"zone_one_milli": 42}},
            },
            "end",
        ),
    ]
    for upsert, record, correction_field in cases:
        assert upsert(conn, [record]) == 1
        assert upsert(conn, [record]) == 0
        assert upsert(conn, [{**record, correction_field: "2024-01-02T00:00:00Z"}]) == 1

    user_id, raw = conn.execute(
        "SELECT user_id, raw_payload FROM whoop_body_measurement ORDER BY id LIMIT 1"
    ).fetchone()
    assert user_id == "profile-user"
    assert raw == body
    assert "user_id" not in raw
    zone_one = conn.execute(
        "SELECT score_zone_duration_zone_one_milli FROM whoop_workout WHERE id = 'w'"
    ).fetchone()[0]
    assert zone_one == 42
