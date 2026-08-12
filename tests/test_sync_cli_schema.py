import argparse
import logging
from datetime import UTC, datetime
from importlib.metadata import version as package_version
from typing import Any
from uuid import UUID, uuid4

import pytest

from whoop_scraper import __version__, cmd_auth, cmd_scrape
from whoop_scraper.auth import OAuthRefreshRejectedError, OAuthTokens
from whoop_scraper.db.schema import get_schema_sql
from whoop_scraper.db.sync_runs import (
    SyncRunAlreadyFinalizedError,
    UnknownSyncRunError,
    fail_run,
    finish_run,
)


def test_cli_version_matches_package_metadata() -> None:
    assert __version__ == package_version("whoop-scraper")


class Cursor:
    def __init__(self, conn: "Connection") -> None:
        self.conn = conn
        self.result: tuple[str] | None = None

    def __enter__(self) -> "Cursor":
        return self

    def __exit__(self, *_args: object) -> None:
        return None

    def execute(self, sql: str, params: Any = None) -> None:
        self.conn.calls.append((sql, params))
        if sql.startswith("SELECT status"):
            self.result = (self.conn.status,) if self.conn.status is not None else None
        elif sql.startswith("UPDATE whoop_sync_runs") and self.conn.status == "running":
            assert params is not None
            self.conn.status = "failed" if "status='failed'" in sql else params[0]
            self.result = (self.conn.status,)

    def fetchone(self) -> tuple[str] | None:
        return self.result


class Connection:
    def __init__(self, status: str | None = "running") -> None:
        self.calls: list[tuple[str, Any]] = []
        self.status = status
        self.rollbacks = 0

    def cursor(self) -> Cursor:
        return Cursor(self)

    def commit(self) -> None:
        pass

    def rollback(self) -> None:
        self.rollbacks += 1


def test_sync_run_statuses_and_sanitized_counts() -> None:
    cases = [
        ({"a": {"success": True, "records": 2}}, "success"),
        (
            {
                "a": {"success": True, "records": 2},
                "b": {"success": False, "error": "ValueError: endpoint failed"},
            },
            "partial",
        ),
        ({"a": {"success": False, "error": "ValueError: endpoint failed"}}, "failed"),
    ]
    for endpoints, expected in cases:
        conn = Connection()
        assert finish_run(conn, uuid4(), endpoints) == expected  # type: ignore[arg-type]
        update = next(call for call in conn.calls if call[0].startswith("UPDATE"))
        params = update[1]
        assert params[0] == expected
        if expected != "success":
            assert params[6].obj[0]["error"] == "ValueError: endpoint failed"


def test_cli_partial_returns_nonzero(monkeypatch, capsys) -> None:
    class FakeScraper:
        start_date = "2024-01-01"
        end_date = "2024-01-02"

        def __init__(self, **_kwargs: Any) -> None:
            pass

        def scrape_all(self) -> dict[str, Any]:
            return {
                "run_id": str(UUID(int=0)),
                "status": "partial",
                "endpoints": {
                    "cycles": {"success": True, "records": 2},
                    "sleep": {"success": False, "error": "secret-token"},
                },
            }

    monkeypatch.setattr("whoop_scraper.scraper.WhoopScraper", FakeScraper)
    args = argparse.Namespace(days=7, start_date=None, end_date=None)
    assert cmd_scrape(args) == 2
    output = capsys.readouterr().out
    assert "FAILED" in output
    assert "secret-token" not in output


def test_auth_refresh_logs_only_safe_actionable_category(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    class Auth:
        def refresh_tokens(self) -> OAuthTokens:
            raise OAuthRefreshRejectedError("invalid_grant")

        def close(self) -> None:
            pass

    monkeypatch.setattr("whoop_scraper.WhoopAuth", Auth)
    monkeypatch.setattr(
        "whoop_scraper.get_settings",
        lambda: argparse.Namespace(client_id="id", client_secret="secret"),
    )
    args = argparse.Namespace(status=False, refresh=True, port=8080)
    with caplog.at_level(logging.ERROR):
        assert cmd_auth(args) == 1

    output = caplog.text
    assert "refresh_invalid_grant" in output
    assert "whoop-scraper auth" in output
    assert "refresh-secret" not in output
    assert "client-secret" not in output


def test_auth_status_never_prints_token(monkeypatch, capsys) -> None:
    token = "token-that-must-never-be-printed"

    class Storage:
        def load(self) -> OAuthTokens:
            return OAuthTokens(token, "refresh", datetime.now(UTC))

    class Auth:
        storage = Storage()

        def close(self) -> None:
            pass

    monkeypatch.setattr("whoop_scraper.WhoopAuth", Auth)
    args = argparse.Namespace(status=True, refresh=False, port=8080)
    assert cmd_auth(args) == 0
    output = capsys.readouterr().out
    assert token not in output
    assert "stored" in output


def test_migration_bundle_contains_upgrade_contract() -> None:
    sql = get_schema_sql()
    assert "0001_legacy_baseline" in sql
    assert "0002_p0_hardening" in sql
    assert "0003_fix_legacy_ingested_at" in sql
    assert "raw_payload JSONB" in sql
    assert "whoop_sync_runs" in sql
    assert "observed_at" in sql
    assert "_whoop_scraper_legacy_reconstructed" in sql
    assert "'zone_durations'" in sql
    assert "SET raw_payload = '{}'::jsonb" not in sql


def test_fatal_run_is_forced_to_failed() -> None:
    conn = Connection()
    fail_run(conn, uuid4(), {"cycles": {"success": True, "records": 2, "written": 1}})  # type: ignore[arg-type]
    sql, params = next(call for call in conn.calls if call[0].startswith("UPDATE"))
    assert "status='failed'" in sql
    assert params[1] == 1
    assert params[2] == 0
    assert params[3:5] == (2, 1)
    assert params[5].obj[-1] == {"endpoint": "run", "error": "fatal run error"}


def test_run_finalization_rejects_missing_and_terminal_runs_before_update() -> None:
    run_id = uuid4()
    for finalizer in (finish_run, fail_run):
        missing = Connection(status=None)
        with pytest.raises(UnknownSyncRunError):
            finalizer(missing, run_id, {})  # type: ignore[arg-type]
        assert not any(sql.startswith("UPDATE") for sql, _ in missing.calls)
        assert missing.rollbacks == 1

        terminal = Connection(status="success")
        with pytest.raises(SyncRunAlreadyFinalizedError):
            finalizer(terminal, run_id, {})  # type: ignore[arg-type]
        assert not any(sql.startswith("UPDATE") for sql, _ in terminal.calls)
        assert terminal.rollbacks == 1
