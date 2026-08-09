import signal
from types import SimpleNamespace
from typing import Any

import pytest

from whoop_scraper import _exit_on_sigterm
from whoop_scraper.scraper import WhoopScraper


class Cursor:
    def __init__(self, conn: "Connection") -> None:
        self.conn = conn
        self.rowcount = 1
        self.result: tuple[str] | None = None

    def __enter__(self) -> "Cursor":
        return self

    def __exit__(self, *_args: object) -> None:
        return None

    def execute(self, sql: str, params: Any = None) -> None:
        self.conn.calls.append((sql, params))
        if "INSERT INTO whoop_sync_runs" in sql:
            self.conn.run_status = "running"
        elif sql.startswith("SELECT status"):
            self.result = (self.conn.run_status,) if self.conn.run_status is not None else None
        elif sql.startswith("UPDATE whoop_sync_runs") and self.conn.run_status == "running":
            self.conn.run_status = "failed" if "status='failed'" in sql else params[0]
            self.result = (self.conn.run_status,)

    def fetchone(self) -> tuple[str] | None:
        return self.result

    def fetchall(self) -> list[tuple[str]]:
        return self.conn.profile_rows


class Connection:
    def __init__(self, profile_rows: list[tuple[str]] | None = None) -> None:
        self.profile_rows = profile_rows or []
        self.calls: list[tuple[str, Any]] = []
        self.commits = 0
        self.rollbacks = 0
        self.run_status: str | None = None

    def __enter__(self) -> "Connection":
        return self

    def __exit__(self, *_args: object) -> None:
        return None

    def cursor(self) -> Cursor:
        return Cursor(self)

    def commit(self) -> None:
        self.commits += 1

    def rollback(self) -> None:
        self.rollbacks += 1


def bare_scraper() -> WhoopScraper:
    scraper = object.__new__(WhoopScraper)
    scraper.stats = {}
    return scraper


def test_endpoint_preserves_fetched_count_when_persist_fails() -> None:
    scraper = bare_scraper()
    conn = Connection()

    def persist(_conn: Connection, _payload: dict[str, Any]) -> int:
        raise RuntimeError("database failed")

    scraper._endpoint(conn, "body", lambda: {"weight_kilogram": 80}, persist)  # type: ignore[arg-type]
    assert scraper.stats["body"] == {
        "success": False,
        "records": 1,
        "written": 0,
        "error": "RuntimeError: endpoint failed",
    }


def test_body_profile_resolution_requires_profile_from_current_sync() -> None:
    assert WhoopScraper._profile_user_id({"user_id": 123}) == "123"
    with pytest.raises(ValueError, match="current sync"):
        WhoopScraper._profile_user_id(None)
    with pytest.raises(ValueError, match="current sync"):
        WhoopScraper._profile_user_id({})


def test_body_is_not_persisted_when_current_profile_endpoint_fails() -> None:
    scraper = bare_scraper()
    conn = Connection([("historical-user",)])
    persisted = False

    profile = scraper._endpoint(  # type: ignore[arg-type]
        conn,
        "user_profile",
        lambda: (_ for _ in ()).throw(RuntimeError("profile failed")),
        lambda _conn, _payload: 1,
    )

    def persist_body(_conn: Connection, _payload: dict[str, Any]) -> int:
        nonlocal persisted
        WhoopScraper._profile_user_id(profile)
        persisted = True
        return 1

    scraper._endpoint(  # type: ignore[arg-type]
        conn,
        "body_measurement",
        lambda: {"weight_kilogram": 80, "user_id": "untrusted-body-user"},
        persist_body,
    )

    assert not persisted
    assert not scraper.stats["body_measurement"]["success"]
    assert conn.calls == []


@pytest.mark.parametrize("interruption", [KeyboardInterrupt(), SystemExit(143)])
def test_base_exception_after_start_marks_run_failed_and_cleans_up(
    monkeypatch: pytest.MonkeyPatch, interruption: BaseException
) -> None:
    conn = Connection()
    scraper = bare_scraper()
    scraper.start_date = "2024-01-01"
    scraper.end_date = "2024-01-02"
    scraper.settings = SimpleNamespace(database_url="postgresql://unused")

    class Client:
        closed = False

        def get_user_profile(self) -> dict[str, Any]:
            raise interruption

        def close(self) -> None:
            self.closed = True

    class Auth:
        closed = False

        def close(self) -> None:
            self.closed = True

    scraper.client = Client()  # type: ignore[assignment]
    scraper.auth = Auth()  # type: ignore[assignment]
    monkeypatch.setattr("whoop_scraper.scraper.psycopg.connect", lambda _url: conn)

    with pytest.raises(type(interruption)) as caught:
        scraper.scrape_all()
    if isinstance(interruption, SystemExit):
        assert caught.value.code == 143

    sql_calls = [sql for sql, _params in conn.calls]
    assert any("status='failed'" in sql for sql in sql_calls)
    lock_index = next(i for i, sql in enumerate(sql_calls) if "pg_advisory_lock" in sql)
    start_index = next(i for i, sql in enumerate(sql_calls) if "INSERT INTO whoop_sync_runs" in sql)
    assert lock_index < start_index
    assert any("pg_advisory_unlock" in sql for sql in sql_calls)
    lock_params = next(params for sql, params in conn.calls if "pg_advisory_lock" in sql)
    assert lock_params == (8_972_004_213,)
    assert scraper.client.closed
    assert scraper.auth.closed


def test_sigterm_handler_exits_143_and_is_restored(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[tuple[signal.Signals, Any]] = []
    previous = object()

    def fake_signal(signum: signal.Signals, handler: Any) -> Any:
        calls.append((signum, handler))
        return previous

    monkeypatch.setattr(signal, "signal", fake_signal)
    with pytest.raises(SystemExit) as caught, _exit_on_sigterm():
        calls[0][1](signal.SIGTERM, None)

    assert caught.value.code == 143
    assert calls[0][0] == signal.SIGTERM
    assert calls[-1] == (signal.SIGTERM, previous)
