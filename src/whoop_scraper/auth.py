"""OAuth2 authentication for Whoop API.

Handles the OAuth2 authorization flow, token exchange, and refresh.
Whoop requires the 'offline' scope to receive refresh tokens.
"""

import json
import logging
import os
import secrets
import tempfile
import urllib.parse
import webbrowser
from collections.abc import Iterator
from contextlib import AbstractContextManager, contextmanager, suppress
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from typing import TYPE_CHECKING, Any, Protocol

import httpx

from whoop_scraper.config import get_default_token_path, get_settings

if TYPE_CHECKING:
    from cryptography.fernet import Fernet

logger = logging.getLogger(__name__)


class TokenStorageProtocol(Protocol):
    """Protocol for token storage backends."""

    def save(self, tokens: "OAuthTokens") -> None:
        """Save tokens to storage."""
        ...

    def load(self) -> "OAuthTokens | None":
        """Load tokens from storage."""
        ...

    def clear(self) -> None:
        """Clear stored tokens."""
        ...

    def refresh_lock(self) -> AbstractContextManager[None]:
        """Serialize a token refresh across cooperating processes."""
        ...


AUTHORIZE_URL = "https://api.prod.whoop.com/oauth/oauth2/auth"
TOKEN_URL = "https://api.prod.whoop.com/oauth/oauth2/token"
OAUTH_CALLBACK_TIMEOUT_SECONDS = 300.0
_SAFE_OAUTH_ERROR_CODES = frozenset(
    {
        "invalid_request",
        "invalid_client",
        "invalid_grant",
        "unauthorized_client",
        "unsupported_grant_type",
        "invalid_scope",
    }
)


class OAuthRefreshError(RuntimeError):
    """Secret-safe base error for a failed rotating-token refresh."""

    category = "refresh_failed"

    def __init__(self, guidance: str) -> None:
        self.guidance = guidance
        super().__init__(guidance)


class OAuthRefreshOutcomeUnknownError(OAuthRefreshError):
    """The refresh may have rotated remotely, so replay is unsafe."""

    category = "refresh_outcome_unknown"

    def __init__(self) -> None:
        super().__init__(
            "WHOOP refresh outcome is unknown; the rotating refresh token was not retried. "
            "Do not replay it automatically; check for a newer stored token or reauthorize"
        )


class OAuthRefreshPersistenceError(OAuthRefreshError):
    """WHOOP rotated the token pair but durable storage failed."""

    category = "refresh_persistence_failed"

    def __init__(self) -> None:
        super().__init__(
            "WHOOP returned a rotated token pair but it could not be stored; "
            "do not refresh again with the previously stored token"
        )


class OAuthRefreshRejectedError(OAuthRefreshError):
    """WHOOP definitively rejected the refresh request."""

    def __init__(self, oauth_error: str | None = None) -> None:
        self.oauth_error = oauth_error
        if oauth_error == "invalid_grant":
            self.category = "refresh_invalid_grant"
            guidance = (
                "WHOOP rejected the stored refresh token (invalid_grant); "
                "run 'whoop-scraper auth' to reauthorize"
            )
        else:
            self.category = "refresh_rejected"
            suffix = f" ({oauth_error})" if oauth_error is not None else ""
            guidance = (
                f"WHOOP rejected the refresh request{suffix}; "
                "check OAuth configuration or retry later"
            )
        super().__init__(guidance)


# Whoop API scopes - 'offline' is required for refresh tokens
ALL_SCOPES = [
    "offline",
    "read:profile",
    "read:body_measurement",
    "read:cycles",
    "read:recovery",
    "read:sleep",
    "read:workout",
]


@dataclass
class OAuthTokens:
    """OAuth2 token data."""

    access_token: str
    refresh_token: str
    expires_at: datetime
    token_type: str = "bearer"

    def is_expired(self) -> bool:
        """Check if access token is expired (with 5 min buffer)."""
        return datetime.now(UTC) >= (self.expires_at - timedelta(minutes=5))

    def to_dict(self) -> dict[str, Any]:
        """Convert to dictionary for JSON serialization."""
        return {
            "access_token": self.access_token,
            "refresh_token": self.refresh_token,
            "expires_at": self.expires_at.isoformat(),
            "token_type": self.token_type,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "OAuthTokens":
        """Create from dictionary."""
        return cls(
            access_token=data["access_token"],
            refresh_token=data["refresh_token"],
            expires_at=datetime.fromisoformat(data["expires_at"]),
            token_type=data.get("token_type", "bearer"),
        )

    @classmethod
    def from_token_response(cls, response: dict[str, Any]) -> "OAuthTokens":
        """Validate and convert an OAuth token response, including rotation."""
        access_token = response.get("access_token")
        refresh_token = response.get("refresh_token")
        expires_in = response.get("expires_in", 3600)
        if not isinstance(access_token, str) or not access_token:
            raise ValueError("OAuth response did not contain an access token")
        if not isinstance(refresh_token, str) or not refresh_token:
            raise ValueError("OAuth response did not contain a refresh token")
        if not isinstance(expires_in, (int, float)) or expires_in <= 0:
            raise ValueError("OAuth response contained an invalid expiry")
        expires_at = datetime.now(UTC) + timedelta(seconds=expires_in)
        return cls(
            access_token=access_token,
            refresh_token=refresh_token,
            expires_at=expires_at,
            token_type=str(response.get("token_type", "bearer")),
        )


class TokenStorage:
    """File-based token storage.

    Stores tokens in a JSON file. For production, consider using
    a secrets manager like Azure Key Vault.
    """

    def __init__(self, path: Path | None = None) -> None:
        """Initialize token storage.

        Args:
            path: Path to token file. Defaults to ~/.config/whoop-scraper/tokens.json.
        """
        if path is None:
            settings = get_settings()
            # Use setting if provided, otherwise use default config path
            token_path = settings.token_path if settings.token_path else get_default_token_path()
            self.path = Path(token_path)
        else:
            self.path = path

    def save(self, tokens: OAuthTokens) -> None:
        """Atomically save tokens with restrictive permissions from creation."""
        self.path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        self.path.parent.chmod(0o700)
        fd, temporary_name = tempfile.mkstemp(prefix=f".{self.path.name}.", dir=self.path.parent)
        try:
            os.fchmod(fd, 0o600)
            with os.fdopen(fd, "w", encoding="utf-8") as temporary:
                json.dump(tokens.to_dict(), temporary, indent=2)
                temporary.flush()
                os.fsync(temporary.fileno())
            os.replace(temporary_name, self.path)
        except BaseException:
            with suppress(OSError):
                os.close(fd)
            with suppress(FileNotFoundError):
                os.unlink(temporary_name)
            raise
        logger.info("Tokens saved to %s", self.path)

    def load(self) -> OAuthTokens | None:
        """Load tokens from env vars or file.

        Priority: env vars > file
        """
        # First try env vars (for containerized deployments)
        settings = get_settings()
        if settings.access_token and settings.refresh_token:
            logger.debug("Loading tokens from environment variables")
            return OAuthTokens(
                access_token=settings.access_token,
                refresh_token=settings.refresh_token,
                expires_at=datetime.now(UTC) + timedelta(days=365),  # Assume valid
                token_type="bearer",
            )

        # Fall back to file
        if not self.path.exists():
            return None
        try:
            data = json.loads(self.path.read_text())
            return OAuthTokens.from_dict(data)
        except (json.JSONDecodeError, KeyError) as e:
            logger.warning("Failed to load tokens: %s", e)
            return None

    def clear(self) -> None:
        """Delete stored tokens."""
        if self.path.exists():
            self.path.unlink()
            logger.info("Tokens cleared")

    @contextmanager
    def refresh_lock(self) -> Iterator[None]:
        """File storage is intended for one local process, so no lock is needed."""
        yield


class DatabaseTokenStorage:
    """Database-backed token storage for stateless container deployments.

    Stores tokens in PostgreSQL with encryption, ensuring they persist across
    container restarts and token refreshes. This follows 12-factor app principles
    by treating the database as a backing service for state persistence.
    """

    def __init__(self, database_url: str, encryption_key: str | None = None) -> None:
        """Initialize database token storage.

        Args:
            database_url: PostgreSQL connection URL
            encryption_key: Fernet encryption key for encrypting tokens at rest
        """
        self.database_url = database_url
        self._cipher: Fernet | None = None

        if encryption_key:
            from cryptography.fernet import Fernet as FernetCipher

            self._cipher = FernetCipher(encryption_key.encode())
            logger.debug("Token encryption enabled")

    def _encrypt(self, value: str) -> str:
        """Encrypt a string value."""
        if self._cipher is None:
            return value
        return self._cipher.encrypt(value.encode()).decode()

    def _decrypt(self, value: str) -> str:
        """Decrypt a string value."""
        if self._cipher is None:
            return value
        return self._cipher.decrypt(value.encode()).decode()

    def save(self, tokens: OAuthTokens) -> None:
        """Save encrypted tokens to database using upsert."""
        import psycopg

        with psycopg.connect(self.database_url) as conn, conn.cursor() as cur:
            cur.execute(
                """
                INSERT INTO whoop_oauth_tokens
                    (id, access_token, refresh_token, expires_at, token_type, updated_at)
                VALUES (1, %(access_token)s, %(refresh_token)s, %(expires_at)s,
                        %(token_type)s, NOW())
                ON CONFLICT (id) DO UPDATE SET
                    access_token = EXCLUDED.access_token,
                    refresh_token = EXCLUDED.refresh_token,
                    expires_at = EXCLUDED.expires_at,
                    token_type = EXCLUDED.token_type,
                    updated_at = NOW()
                """,
                {
                    "access_token": self._encrypt(tokens.access_token),
                    "refresh_token": self._encrypt(tokens.refresh_token),
                    "expires_at": tokens.expires_at,
                    "token_type": tokens.token_type,
                },
            )
            conn.commit()
        logger.info("Tokens saved to database")

    def load(self) -> OAuthTokens | None:
        """Load tokens from database, falling back to env vars for bootstrap.

        Priority: database > env vars (env vars are just for initial bootstrap)
        """
        import psycopg

        # First try database (has refreshed tokens)
        try:
            with psycopg.connect(self.database_url) as conn, conn.cursor() as cur:
                cur.execute(
                    """
                    SELECT access_token, refresh_token, expires_at, token_type
                    FROM whoop_oauth_tokens
                    WHERE id = 1
                    """
                )
                row = cur.fetchone()
                if row:
                    logger.debug("Loading tokens from database (decrypting)")
                    return OAuthTokens(
                        access_token=self._decrypt(row[0]),
                        refresh_token=self._decrypt(row[1]),
                        expires_at=row[2],
                        token_type=row[3] or "bearer",
                    )
        except psycopg.Error:
            logger.warning("Failed to load tokens from database")

        # Fall back to env vars (initial bootstrap only)
        settings = get_settings()
        if settings.access_token and settings.refresh_token:
            logger.debug("Loading tokens from environment variables (bootstrap)")
            # Set expires_at to now so it triggers immediate refresh and saves to DB
            return OAuthTokens(
                access_token=settings.access_token,
                refresh_token=settings.refresh_token,
                expires_at=datetime.now(UTC),  # Expired = triggers refresh
                token_type="bearer",
            )

        return None

    def clear(self) -> None:
        """Delete stored tokens from database."""
        import psycopg

        with psycopg.connect(self.database_url) as conn, conn.cursor() as cur:
            cur.execute("DELETE FROM whoop_oauth_tokens WHERE id = 1")
            conn.commit()
        logger.info("Tokens cleared from database")

    @contextmanager
    def refresh_lock(self) -> Iterator[None]:
        """Hold a PostgreSQL session lock across reload, HTTP refresh, and save."""
        import psycopg

        lock_id = 8_972_004_212
        with psycopg.connect(self.database_url) as conn:
            with conn.cursor() as cur:
                cur.execute("SELECT pg_advisory_lock(%s)", (lock_id,))
            conn.commit()
            try:
                yield
            finally:
                conn.rollback()
                with conn.cursor() as cur:
                    cur.execute("SELECT pg_advisory_unlock(%s)", (lock_id,))
                conn.commit()


def create_token_storage() -> DatabaseTokenStorage:
    """Create the canonical PostgreSQL token backend from application settings."""
    settings = get_settings()
    return DatabaseTokenStorage(
        settings.database_url, encryption_key=settings.encryption_key or None
    )


class OAuthCallbackHandler(BaseHTTPRequestHandler):
    """HTTP handler to capture OAuth callback."""

    authorization_code: str | None = None
    state: str | None = None
    error: str | None = None

    def do_GET(self) -> None:
        """Handle GET request from OAuth redirect."""
        parsed = urllib.parse.urlparse(self.path)
        params = urllib.parse.parse_qs(parsed.query)

        if "error" in params:
            OAuthCallbackHandler.error = params["error"][0]
            self._send_response("Authorization denied. You can close this window.")
        elif "code" in params:
            OAuthCallbackHandler.authorization_code = params["code"][0]
            OAuthCallbackHandler.state = params.get("state", [None])[0]
            self._send_response("Authorization successful! You can close this window.")
        else:
            self._send_response("Invalid callback. Missing code parameter.", status=400)

    def _send_response(self, message: str, status: int = 200) -> None:
        """Send HTTP response."""
        self.send_response(status)
        self.send_header("Content-type", "text/html")
        self.end_headers()
        html = f"<html><body><h1>{message}</h1></body></html>"
        self.wfile.write(html.encode())

    def log_message(self, format: str, *args: Any) -> None:
        """Suppress default logging."""
        pass


class WhoopAuth:
    """Whoop OAuth2 authentication handler."""

    def __init__(
        self,
        client_id: str | None = None,
        client_secret: str | None = None,
        token_storage: TokenStorageProtocol | None = None,
        http_client: httpx.Client | None = None,
    ) -> None:
        """Initialize OAuth handler.

        Args:
            client_id: Whoop OAuth client ID. Defaults to WHOOP_CLIENT_ID env var.
            client_secret: Whoop OAuth client secret. Defaults to WHOOP_CLIENT_SECRET env var.
            token_storage: Explicit token backend. Defaults to canonical PostgreSQL storage.
        """
        settings = get_settings()
        self.client_id = client_id or settings.client_id
        self.client_secret = client_secret or settings.client_secret
        self.storage: TokenStorageProtocol = (
            token_storage if token_storage is not None else create_token_storage()
        )
        self._tokens: OAuthTokens | None = None
        self._http_client = http_client or httpx.Client(timeout=httpx.Timeout(30.0, connect=10.0))

    def close(self) -> None:
        """Close OAuth HTTP connections."""
        self._http_client.close()

    def get_authorization_url(
        self,
        redirect_uri: str = "http://localhost:8080/callback",
        scopes: list[str] | None = None,
    ) -> tuple[str, str]:
        """Generate authorization URL.

        Args:
            redirect_uri: Callback URL for authorization
            scopes: List of scopes to request. Defaults to all scopes.

        Returns:
            Tuple of (authorization_url, state)
        """
        state = secrets.token_urlsafe(32)
        scope_str = " ".join(scopes or ALL_SCOPES)

        params = {
            "response_type": "code",
            "client_id": self.client_id,
            "redirect_uri": redirect_uri,
            "scope": scope_str,
            "state": state,
        }

        url = f"{AUTHORIZE_URL}?{urllib.parse.urlencode(params)}"
        return url, state

    def exchange_code(
        self,
        code: str,
        redirect_uri: str = "http://localhost:8080/callback",
    ) -> OAuthTokens:
        """Exchange authorization code for tokens.

        Args:
            code: Authorization code from callback
            redirect_uri: Must match the redirect_uri used in authorization

        Returns:
            OAuth tokens
        """
        data = {
            "grant_type": "authorization_code",
            "code": code,
            "redirect_uri": redirect_uri,
            "client_id": self.client_id,
            "client_secret": self.client_secret,
        }

        response = self._http_client.post(
            TOKEN_URL, data=data, headers={"Content-Type": "application/x-www-form-urlencoded"}
        )
        response.raise_for_status()
        try:
            payload = response.json()
        except ValueError as exc:
            raise ValueError("OAuth response was not valid JSON") from exc
        if not isinstance(payload, dict):
            raise ValueError("OAuth response must be a JSON object")
        tokens = OAuthTokens.from_token_response(payload)
        self.storage.save(tokens)
        self._tokens = tokens
        logger.info("Authorization successful, tokens stored")
        return tokens

    @staticmethod
    def _safe_oauth_error(response: httpx.Response) -> str | None:
        """Return only a recognized OAuth error identifier from a response."""
        try:
            payload = response.json()
        except ValueError:
            return None
        if not isinstance(payload, dict):
            return None
        error = payload.get("error")
        return error if isinstance(error, str) and error in _SAFE_OAUTH_ERROR_CODES else None

    def refresh_tokens(
        self, refresh_token: str | None = None, *, only_if_expired: bool = False
    ) -> OAuthTokens:
        """Refresh and atomically rotate the stored token pair.

        Database storage holds a cross-process advisory lock over the fresh
        reload, remote refresh, and save. ``only_if_expired`` lets
        :meth:`get_valid_token` avoid refreshing after another process won the
        race and already stored a valid pair.
        """
        with self.storage.refresh_lock():
            stored = self.storage.load()
            if only_if_expired and stored is not None and not stored.is_expired():
                self._tokens = stored
                return stored

            if only_if_expired:
                token_to_refresh = stored.refresh_token if stored is not None else None
            else:
                token_to_refresh = refresh_token
                if token_to_refresh is None and stored is not None:
                    token_to_refresh = stored.refresh_token
            if token_to_refresh is None:
                raise ValueError("No stored tokens and no refresh_token provided")

            data = {
                "grant_type": "refresh_token",
                "refresh_token": token_to_refresh,
                "client_id": self.client_id,
                "client_secret": self.client_secret,
                "scope": "offline",
            }
            try:
                response = self._http_client.post(
                    TOKEN_URL,
                    data=data,
                    headers={"Content-Type": "application/x-www-form-urlencoded"},
                )
            except httpx.TransportError as exc:
                raise OAuthRefreshOutcomeUnknownError() from exc

            if response.status_code >= 500 or response.status_code == 408:
                raise OAuthRefreshOutcomeUnknownError()
            if response.is_error:
                raise OAuthRefreshRejectedError(self._safe_oauth_error(response))

            try:
                payload = response.json()
                if not isinstance(payload, dict):
                    raise ValueError("OAuth response must be a JSON object")
                tokens = OAuthTokens.from_token_response(payload)
            except ValueError as exc:
                # A successful status with an unusable response may already have
                # consumed the rotating token. Replaying it is not safe.
                raise OAuthRefreshOutcomeUnknownError() from exc
            # Cache the confirmed replacement before persistence so callers in this
            # process cannot replay the old rotating token if durable storage fails.
            self._tokens = tokens
            try:
                self.storage.save(tokens)
            except Exception as exc:
                raise OAuthRefreshPersistenceError() from exc
            logger.info("Tokens refreshed successfully")
            return tokens

    def get_valid_token(self) -> str:
        """Get a valid access token, refreshing if necessary.

        Returns:
            Valid access token
        """
        # Try cached tokens first
        if self._tokens and not self._tokens.is_expired():
            return self._tokens.access_token

        # Try loading from storage
        tokens = self.storage.load()
        if tokens is None:
            raise ValueError("No tokens available. Run 'whoop-scraper auth' first.")

        # Refresh if expired
        if tokens.is_expired():
            logger.info("Access token expired, refreshing...")
            tokens = self.refresh_tokens(only_if_expired=True)

        self._tokens = tokens
        return tokens.access_token

    def authorize_interactive(
        self,
        port: int = 8080,
        open_browser: bool = True,
    ) -> OAuthTokens:
        """Run interactive authorization flow.

        Starts a local HTTP server to capture the OAuth callback,
        opens the browser for user authorization, and exchanges
        the code for tokens.

        Args:
            port: Local port for callback server
            open_browser: Whether to automatically open browser

        Returns:
            OAuth tokens
        """
        redirect_uri = f"http://localhost:{port}/callback"
        auth_url, expected_state = self.get_authorization_url(redirect_uri)

        # Reset handler state
        OAuthCallbackHandler.authorization_code = None
        OAuthCallbackHandler.state = None
        OAuthCallbackHandler.error = None

        server = HTTPServer(("localhost", port), OAuthCallbackHandler)
        server.timeout = OAUTH_CALLBACK_TIMEOUT_SECONDS
        try:
            logger.info("Opening browser for authorization...")
            logger.info("If browser doesn't open, visit: %s", auth_url)

            if open_browser:
                webbrowser.open(auth_url)

            # Synchronous request handling honors HTTPServer.timeout and cannot
            # leave a callback thread blocked after this method returns.
            server.handle_request()

            if OAuthCallbackHandler.error:
                raise ValueError(f"Authorization failed: {OAuthCallbackHandler.error}")

            if OAuthCallbackHandler.authorization_code is None:
                raise ValueError("Authorization timed out or failed")

            if OAuthCallbackHandler.state != expected_state:
                raise ValueError("State mismatch - possible CSRF attack")

            return self.exchange_code(OAuthCallbackHandler.authorization_code, redirect_uri)
        finally:
            server.server_close()
