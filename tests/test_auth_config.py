import stat
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from http.server import HTTPServer
from pathlib import Path
from time import monotonic

import httpx
import pytest
from psycopg.conninfo import conninfo_to_dict
from pydantic import ValidationError

import whoop_scraper.auth as auth_module
from whoop_scraper.auth import OAuthTokens, TokenStorage, WhoopAuth
from whoop_scraper.config import Settings


class MemoryStorage:
    def __init__(self, tokens: OAuthTokens | None = None) -> None:
        self.tokens = tokens
        self.events: list[str] = []
        self.on_lock = None

    def save(self, tokens: OAuthTokens) -> None:
        self.events.append("save")
        self.tokens = tokens

    def load(self) -> OAuthTokens | None:
        self.events.append("load")
        return self.tokens

    def clear(self) -> None:
        self.tokens = None

    @contextmanager
    def refresh_lock(self) -> Iterator[None]:
        self.events.append("lock")
        if self.on_lock is not None:
            self.on_lock()
        try:
            yield
        finally:
            self.events.append("unlock")


def test_expired_token_refresh_requires_and_saves_rotated_refresh_token() -> None:
    old = OAuthTokens("expired-access", "refresh-secret", datetime.now(UTC) - timedelta(hours=1))
    storage = MemoryStorage(old)

    def handler(request: httpx.Request) -> httpx.Response:
        storage.events.append("http")
        assert request.url.path.endswith("/token")
        assert b"refresh-secret" in request.content
        return httpx.Response(
            200,
            json={"access_token": "new-access", "refresh_token": "rotated", "expires_in": 3600},
        )

    http = httpx.Client(transport=httpx.MockTransport(handler))
    auth = WhoopAuth("id", "client-secret", storage, http_client=http)
    assert auth.get_valid_token() == "new-access"
    assert storage.tokens is not None
    assert storage.tokens.refresh_token == "rotated"
    assert storage.events[-5:] == ["lock", "load", "http", "save", "unlock"]
    auth.close()


def test_refresh_response_without_rotated_refresh_token_is_rejected() -> None:
    old = OAuthTokens("expired", "refresh-secret", datetime.now(UTC) - timedelta(hours=1))
    storage = MemoryStorage(old)
    http = httpx.Client(
        transport=httpx.MockTransport(
            lambda _request: httpx.Response(
                200, json={"access_token": "new-access", "expires_in": 3600}
            )
        )
    )
    auth = WhoopAuth("id", "client-secret", storage, http_client=http)
    with pytest.raises(ValueError, match="refresh token"):
        auth.get_valid_token()
    assert storage.tokens is old
    auth.close()


def test_get_valid_token_reloads_under_lock_and_avoids_redundant_refresh() -> None:
    expired = OAuthTokens("expired", "old-refresh", datetime.now(UTC) - timedelta(hours=1))
    renewed = OAuthTokens("winner-access", "winner-refresh", datetime.now(UTC) + timedelta(hours=1))
    storage = MemoryStorage(expired)
    storage.on_lock = lambda: setattr(storage, "tokens", renewed)
    http_calls = 0

    def handler(_request: httpx.Request) -> httpx.Response:
        nonlocal http_calls
        http_calls += 1
        return httpx.Response(500)

    auth = WhoopAuth(
        "id",
        "client-secret",
        storage,
        http_client=httpx.Client(transport=httpx.MockTransport(handler)),
    )
    assert auth.get_valid_token() == "winner-access"
    assert http_calls == 0
    assert storage.events[-4:] == ["load", "lock", "load", "unlock"]
    auth.close()


def test_file_token_save_is_atomic_and_private_from_creation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = tmp_path / "config" / "tokens.json"
    storage = TokenStorage(path)
    tokens = OAuthTokens("access", "refresh", datetime.now(UTC) + timedelta(hours=1))
    real_replace = __import__("os").replace
    observed_modes: list[int] = []

    def checked_replace(source: str, destination: str | Path) -> None:
        observed_modes.append(stat.S_IMODE(Path(source).stat().st_mode))
        real_replace(source, destination)

    monkeypatch.setattr("whoop_scraper.auth.os.replace", checked_replace)
    storage.save(tokens)
    assert observed_modes == [0o600]
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    assert storage.load() == tokens


def test_interactive_auth_timeout_is_effective_and_closes_server(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class TrackingHTTPServer(HTTPServer):
        def server_close(self) -> None:
            servers.append(self)
            super().server_close()

    servers: list[TrackingHTTPServer] = []
    monkeypatch.setattr(auth_module, "HTTPServer", TrackingHTTPServer)
    monkeypatch.setattr(auth_module, "OAUTH_CALLBACK_TIMEOUT_SECONDS", 0.01)
    auth = WhoopAuth(
        "id",
        "client-secret",
        MemoryStorage(),
        http_client=httpx.Client(
            transport=httpx.MockTransport(lambda _request: httpx.Response(500))
        ),
    )

    started = monotonic()
    with pytest.raises(ValueError, match="timed out"):
        auth.authorize_interactive(port=0, open_browser=False)
    elapsed = monotonic() - started

    assert elapsed < 1
    assert len(servers) == 1
    assert servers[0].timeout == 0.01
    assert servers[0].socket.fileno() == -1
    auth.close()


def test_production_requires_encryption_key() -> None:
    with pytest.raises(ValidationError, match="ENCRYPTION_KEY"):
        Settings(environment="production", encryption_key="", _env_file=None)
    settings = Settings(environment="production", encryption_key="valid", _env_file=None)
    assert settings.environment == "production"


def test_environment_rejects_typo() -> None:
    with pytest.raises(ValidationError, match="local.*production"):
        Settings(environment="prodution", _env_file=None)


def test_conninfo_handles_special_password_without_uri_interpolation() -> None:
    settings = Settings(
        db_user="user@host",
        db_password="p@ss:/%# word",
        db_name="health db",
        _env_file=None,
    )
    parsed = conninfo_to_dict(settings.database_url)
    assert parsed["user"] == "user@host"
    assert parsed["password"] == "p@ss:/%# word"
    assert parsed["dbname"] == "health db"


def test_bootstrap_tokens_must_be_paired() -> None:
    with pytest.raises(ValidationError, match="must be set together"):
        Settings(access_token="secret", refresh_token="", _env_file=None)
