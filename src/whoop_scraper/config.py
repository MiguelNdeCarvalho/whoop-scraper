"""Validated, secret-safe configuration management."""

from pathlib import Path
from typing import Literal, Self
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from psycopg.conninfo import make_conninfo
from pydantic import model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


def get_default_token_path() -> str:
    """Get the default token path in ~/.config/whoop-scraper/tokens.json."""
    return str(Path.home() / ".config" / "whoop-scraper" / "tokens.json")


class Settings(BaseSettings):
    """Application settings loaded from ``WHOOP_*`` environment variables."""

    db_host: str = "localhost"
    db_port: int = 5432
    db_name: str = "health"
    db_user: str = "health"
    db_password: str = ""
    client_id: str = ""
    client_secret: str = ""
    access_token: str = ""
    refresh_token: str = ""
    token_path: str = ""
    encryption_key: str = ""
    environment: Literal["local", "production"] = "local"
    scrape_days: int = 7
    cron_schedule: str = ""
    timezone: str = "UTC"

    model_config = SettingsConfigDict(
        env_prefix="WHOOP_", env_file=".env", env_file_encoding="utf-8", extra="ignore"
    )

    @model_validator(mode="after")
    def validate_security(self) -> Self:
        if self.environment == "production" and not self.encryption_key:
            raise ValueError("WHOOP_ENCRYPTION_KEY is required in production")
        if bool(self.access_token) != bool(self.refresh_token):
            raise ValueError("WHOOP_ACCESS_TOKEN and WHOOP_REFRESH_TOKEN must be set together")
        if self.scrape_days < 0:
            raise ValueError("WHOOP_SCRAPE_DAYS must not be negative")
        if not 1 <= self.db_port <= 65535:
            raise ValueError("WHOOP_DB_PORT is invalid")
        try:
            ZoneInfo(self.timezone)
        except (ZoneInfoNotFoundError, ValueError) as exc:
            raise ValueError("WHOOP_TIMEZONE must be a valid IANA timezone") from exc
        return self

    @property
    def database_url(self) -> str:
        """Build a libpq conninfo without unsafe URI interpolation."""
        return make_conninfo(
            host=self.db_host,
            port=self.db_port,
            dbname=self.db_name,
            user=self.db_user,
            password=self.db_password,
            application_name="whoop-scraper",
            connect_timeout=10,
        )


def get_settings() -> Settings:
    """Load application settings."""
    return Settings()
