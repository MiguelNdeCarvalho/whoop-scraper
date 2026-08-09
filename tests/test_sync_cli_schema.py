import argparse
from datetime import UTC, datetime
from typing import Any
from uuid import UUID, uuid4

from whoop_scraper import cmd_auth, cmd_scrape
from whoop_scraper.auth import OAuthTokens
from whoop_scraper.db.schema import get_schema_sql
from whoop_scraper.db.sync_runs import fail_run, finish_run


class Cursor:
    def __init__(self, conn: "Connection") -> None:
        self.conn = conn
        self.rowcount = 1

    def __enter__(self) -> "Cursor":
        return self

    def __exit__(self, *_args: object) -> None:
        return None

    def execute(self, sql: str, params: Any = None) -> None:
        self.conn.calls.append((sql, params))


class Connection:
    def __init__(self) -> None:
        self.calls: list[tuple[str, Any]] = []

    def cursor(self) -> Cursor:
        return Cursor(self)

    def commit(self) -> None:
        pass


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
        params = conn.calls[0][1]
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
    assert "raw_payload JSONB" in sql
    assert "whoop_sync_runs" in sql
    assert "observed_at" in sql
    assert "_whoop_scraper_legacy_reconstructed" in sql
    assert "'zone_durations'" in sql
    assert "SET raw_payload = '{}'::jsonb" not in sql


def test_fatal_run_is_forced_to_failed() -> None:
    conn = Connection()
    fail_run(conn, uuid4(), {"cycles": {"success": True, "records": 2, "written": 1}})  # type: ignore[arg-type]
    sql, params = conn.calls[0]
    assert "status='failed'" in sql
    assert params[1] == 1
    assert params[2] == 0
    assert params[3:5] == (2, 1)
    assert params[5].obj[-1] == {"endpoint": "run", "error": "fatal run error"}
