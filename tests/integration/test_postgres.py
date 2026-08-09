"""Opt-in checks against a disposable real PostgreSQL database.

Set WHOOP_TEST_DATABASE_URL. Every test creates and drops an isolated schema.
"""

import os
import threading
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from uuid import uuid4

import psycopg
import pytest
from psycopg import sql
from psycopg.conninfo import make_conninfo

import whoop_scraper.auth as auth_module
import whoop_scraper.scraper as scraper_module
from whoop_scraper.auth import DatabaseTokenStorage, OAuthTokens, WhoopAuth
from whoop_scraper.db import operations
from whoop_scraper.db.schema import get_schema_sql, init_schema
from whoop_scraper.db.sync_runs import (
    SyncRunAlreadyFinalizedError,
    UnknownSyncRunError,
    fail_run,
    finish_run,
    start_run,
)
from whoop_scraper.scraper import WhoopScraper


@pytest.fixture
def postgres_schema():
    dsn = os.environ.get("WHOOP_TEST_DATABASE_URL")
    if not dsn:
        pytest.skip("set WHOOP_TEST_DATABASE_URL for PostgreSQL integration tests")
    schema = f"whoop_test_{uuid4().hex}"
    with psycopg.connect(dsn) as admin:
        admin.execute(sql.SQL("CREATE SCHEMA {}").format(sql.Identifier(schema)))
        admin.commit()
    schema_dsn = make_conninfo(dsn, options=f"-c search_path={schema}")
    conn = psycopg.connect(schema_dsn)
    try:
        yield conn, schema_dsn
    finally:
        conn.close()
        with psycopg.connect(dsn) as admin:
            admin.execute(sql.SQL("DROP SCHEMA {} CASCADE").format(sql.Identifier(schema)))
            admin.commit()


def _collection_cases():
    return [
        (
            operations.upsert_cycles,
            "whoop_cycle",
            "id",
            {"id": "c", "user_id": "u", "start": "2024-01-01T00:00:00Z", "score": {}},
            "end",
        ),
        (
            operations.upsert_recovery,
            "whoop_recovery",
            "cycle_id",
            {"cycle_id": "c", "user_id": "u", "score": {}},
            "sleep_id",
        ),
        (
            operations.upsert_sleep,
            "whoop_sleep",
            "id",
            {"id": "s", "user_id": "u", "start": "2024-01-01T00:00:00Z", "score": {}},
            "end",
        ),
        (
            operations.upsert_workouts,
            "whoop_workout",
            "id",
            {
                "id": "w",
                "user_id": "u",
                "start": "2024-01-01T00:00:00Z",
                "score": {"zone_durations": {"zone_one_milli": 42}},
            },
            "end",
        ),
    ]


def test_real_postgres_body_and_strict_source_timestamp_guards(postgres_schema) -> None:
    conn, _dsn = postgres_schema
    init_schema(conn)
    body = {"height_meter": 1.8, "weight_kilogram": 80, "max_heart_rate": 190}
    assert operations.upsert_body_measurement(conn, body, "profile-user") == 1
    assert operations.upsert_body_measurement(conn, body, "profile-user") == 0
    assert (
        operations.upsert_body_measurement(conn, {**body, "weight_kilogram": 79}, "profile-user")
        == 1
    )

    for upsert, table, key_column, record, correction_field in _collection_cases():
        current = {**record, "updated_at": "2024-01-02T00:00:00Z"}
        assert upsert(conn, [current]) == 1
        assert upsert(conn, [current]) == 0
        stale = {
            **record,
            correction_field: "2024-01-01T01:00:00Z",
            "updated_at": "2024-01-01T00:00:00Z",
        }
        equal = {
            **record,
            correction_field: "2024-01-02T01:00:00Z",
            "updated_at": "2024-01-02T00:00:00Z",
        }
        newer = {
            **record,
            correction_field: "2024-01-03T01:00:00Z",
            "updated_at": "2024-01-03T00:00:00Z",
        }
        assert upsert(conn, [stale]) == 0
        assert upsert(conn, [equal]) == 0
        stored = conn.execute(
            sql.SQL("SELECT raw_payload FROM {} WHERE {}=%s").format(
                sql.Identifier(table), sql.Identifier(key_column)
            ),
            (record[key_column],),
        ).fetchone()[0]
        assert stored == current
        assert upsert(conn, [newer]) == 1
        stored = conn.execute(
            sql.SQL("SELECT raw_payload FROM {} WHERE {}=%s").format(
                sql.Identifier(table), sql.Identifier(key_column)
            ),
            (record[key_column],),
        ).fetchone()[0]
        assert stored == newer

    user_id, raw = conn.execute(
        "SELECT user_id,raw_payload FROM whoop_body_measurement ORDER BY id LIMIT 1"
    ).fetchone()
    assert user_id == "profile-user"
    assert raw == body
    assert "user_id" not in raw


def test_concurrent_cycle_conflict_cannot_restore_stale_payload(postgres_schema) -> None:
    conn, dsn = postgres_schema
    init_schema(conn)
    stale = {
        "id": "race",
        "user_id": "u",
        "start": "2024-01-01T00:00:00Z",
        "updated_at": "2024-01-01T00:00:00Z",
        "score": {"strain": 1},
    }
    newer = {
        **stale,
        "updated_at": "2024-01-02T00:00:00Z",
        "score": {"strain": 2},
    }
    blocker = psycopg.connect(dsn)
    contender = psycopg.connect(dsn)
    errors: list[BaseException] = []
    try:
        blocker.execute(
            """INSERT INTO whoop_cycle
               (id,user_id,start_time,source_updated_at,raw_payload)
               VALUES (%s,%s,%s,%s,%s)""",
            (
                stale["id"],
                stale["user_id"],
                stale["start"],
                stale["updated_at"],
                psycopg.types.json.Jsonb(stale),
            ),
        )

        def write_newer() -> None:
            try:
                assert operations.upsert_cycles(contender, [newer]) == 1
            except BaseException as exc:  # pragma: no cover - surfaced below
                errors.append(exc)

        thread = threading.Thread(target=write_newer)
        thread.start()
        blocker.commit()
        thread.join(timeout=10)
        assert not thread.is_alive()
        assert errors == []
        assert conn.execute(
            "SELECT source_updated_at,raw_payload FROM whoop_cycle WHERE id='race'"
        ).fetchone() == (datetime(2024, 1, 2, tzinfo=UTC), newer)
    finally:
        blocker.close()
        contender.close()


def test_full_sync_advisory_lock_is_session_scoped_and_uses_reserved_id(postgres_schema) -> None:
    conn, dsn = postgres_schema
    other = psycopg.connect(dsn)
    lock_id = 8_972_004_213
    try:
        conn.execute("SELECT pg_advisory_lock(%s)", (lock_id,))
        conn.commit()
        assert other.execute("SELECT pg_try_advisory_lock(%s)", (lock_id,)).fetchone()[0] is False
        assert conn.execute("SELECT pg_advisory_unlock(%s)", (lock_id,)).fetchone()[0] is True
        conn.commit()
        assert other.execute("SELECT pg_try_advisory_lock(%s)", (lock_id,)).fetchone()[0] is True
        assert other.execute("SELECT pg_advisory_unlock(%s)", (lock_id,)).fetchone()[0] is True
        other.commit()
    finally:
        other.close()


def test_forward_migration_repairs_only_legacy_body_ingested_at(postgres_schema) -> None:
    conn, _dsn = postgres_schema
    migrations = get_schema_sql().split("-- migration: ")
    baseline = next(part.split("\n", 1)[1] for part in migrations if part.startswith("0001_"))
    conn.execute(baseline)
    conn.execute(
        """INSERT INTO whoop_body_measurement
           (user_id,height_meter,created_at,updated_at)
           VALUES ('legacy',1.8,'2020-01-01T00:00:00Z','2020-02-01T00:00:00Z')"""
    )
    conn.commit()
    init_schema(conn)
    observed_at, ingested_at, marker = conn.execute(
        """SELECT observed_at,ingested_at,
                  raw_payload @> '{"_whoop_scraper_legacy_reconstructed": true}'::jsonb
           FROM whoop_body_measurement WHERE user_id='legacy'"""
    ).fetchone()
    assert observed_at == datetime(2020, 2, 1, tzinfo=UTC)
    assert ingested_at == datetime(2020, 1, 1, tzinfo=UTC)
    assert marker is True


def test_run_transitions_reject_missing_and_preserve_terminal_row(postgres_schema) -> None:
    conn, _dsn = postgres_schema
    init_schema(conn)
    missing = uuid4()
    for finalizer in (finish_run, fail_run):
        with pytest.raises(UnknownSyncRunError):
            finalizer(conn, missing, {})

    run_id = start_run(conn, "2024-01-01", "2024-01-02")
    assert finish_run(conn, run_id, {"cycles": {"success": True, "records": 1}}) == "success"
    before = conn.execute("SELECT * FROM whoop_sync_runs WHERE id=%s", (run_id,)).fetchone()
    for finalizer in (finish_run, fail_run):
        with pytest.raises(SyncRunAlreadyFinalizedError):
            finalizer(conn, run_id, {})
        after = conn.execute("SELECT * FROM whoop_sync_runs WHERE id=%s", (run_id,)).fetchone()
        assert after == before


def test_concurrent_run_finalizers_allow_exactly_one_terminal_transition(
    postgres_schema,
) -> None:
    conn, dsn = postgres_schema
    init_schema(conn)
    run_id = start_run(conn, "2024-01-01", "2024-01-02")
    barrier = threading.Barrier(2)
    outcomes: list[str] = []
    errors: list[BaseException] = []
    outcome_lock = threading.Lock()

    def finalize(mode: str) -> None:
        worker = psycopg.connect(dsn)
        try:
            barrier.wait(timeout=5)
            if mode == "success":
                finish_run(worker, run_id, {"cycles": {"success": True}})
            else:
                fail_run(worker, run_id, {"cycles": {"success": False}})
            outcome = "transitioned"
        except SyncRunAlreadyFinalizedError:
            outcome = "terminal-error"
        except BaseException as exc:  # pragma: no cover - surfaced below
            with outcome_lock:
                errors.append(exc)
            return
        finally:
            worker.close()
        with outcome_lock:
            outcomes.append(outcome)

    threads = [
        threading.Thread(target=finalize, args=("success",)),
        threading.Thread(target=finalize, args=("failure",)),
    ]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=10)
        assert not thread.is_alive()
    assert errors == []
    assert sorted(outcomes) == ["terminal-error", "transitioned"]
    assert conn.execute("SELECT status FROM whoop_sync_runs WHERE id=%s", (run_id,)).fetchone()[
        0
    ] in {"success", "failed"}


def test_default_auth_and_scraper_share_database_token_backend(
    postgres_schema, monkeypatch: pytest.MonkeyPatch
) -> None:
    conn, dsn = postgres_schema
    init_schema(conn)
    settings = SimpleNamespace(
        database_url=dsn,
        encryption_key="",
        client_id="client-id",
        client_secret="client-secret",
    )
    monkeypatch.setattr(auth_module, "get_settings", lambda: settings)
    monkeypatch.setattr(scraper_module, "get_settings", lambda: settings)
    tokens = OAuthTokens("access", "refresh", datetime.now(UTC) + timedelta(hours=1))
    writer = WhoopAuth()
    scraper = WhoopScraper(days=1)
    try:
        assert isinstance(writer.storage, DatabaseTokenStorage)
        assert isinstance(scraper.auth.storage, DatabaseTokenStorage)
        writer.storage.save(tokens)
        assert scraper.auth.storage.load() == tokens
    finally:
        writer.close()
        scraper.client.close()
        scraper.auth.close()
