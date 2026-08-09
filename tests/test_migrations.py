from typing import Any

import pytest

from whoop_scraper.db.schema import init_schema


class Cursor:
    def __init__(self, conn: "Connection") -> None:
        self.conn = conn
        self.result: tuple[str] | None = None

    def __enter__(self) -> "Cursor":
        return self

    def __exit__(self, *_args: object) -> None:
        return None

    def execute(self, sql: str, params: Any = None) -> None:
        self.conn.calls.append(sql)
        if sql.startswith("SELECT checksum"):
            assert params is not None
            checksum = self.conn.applied.get(params[0])
            self.result = (checksum,) if checksum is not None else None
        elif sql.startswith("INSERT INTO whoop_schema_migrations"):
            assert params is not None
            self.conn.applied[params[0]] = params[1]
        elif sql.lstrip().startswith(("-- Baseline", "-- Additive", "-- Correct")):
            self.conn.migrations_executed += 1

    def fetchone(self) -> tuple[str] | None:
        return self.result


class Connection:
    def __init__(self) -> None:
        self.applied: dict[str, str] = {}
        self.migrations_executed = 0
        self.commits = 0
        self.rollbacks = 0
        self.calls: list[str] = []

    def cursor(self) -> Cursor:
        return Cursor(self)

    def commit(self) -> None:
        self.commits += 1

    def rollback(self) -> None:
        self.rollbacks += 1


def test_migrations_are_versioned_and_idempotent() -> None:
    conn = Connection()
    init_schema(conn)  # type: ignore[arg-type]
    assert sorted(conn.applied) == [
        "0001_legacy_baseline",
        "0002_p0_hardening",
        "0003_fix_legacy_ingested_at",
    ]
    assert conn.migrations_executed == 3
    first_lock = next(i for i, sql in enumerate(conn.calls) if "pg_advisory_lock" in sql)
    bootstrap = next(i for i, sql in enumerate(conn.calls) if "CREATE TABLE IF NOT EXISTS" in sql)
    unlock = next(i for i, sql in enumerate(conn.calls) if "pg_advisory_unlock" in sql)
    assert first_lock < bootstrap < unlock
    assert not any("pg_advisory_xact_lock" in sql for sql in conn.calls)
    init_schema(conn)  # type: ignore[arg-type]
    assert conn.migrations_executed == 3


def test_modified_applied_migration_is_rejected() -> None:
    conn = Connection()
    conn.applied["0001_legacy_baseline"] = "invalid-checksum"
    with pytest.raises(RuntimeError, match="checksum mismatch"):
        init_schema(conn)  # type: ignore[arg-type]
    assert conn.rollbacks == 2
    assert any("pg_advisory_unlock" in sql for sql in conn.calls)
