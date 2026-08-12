"""Whoop API scraper - collects health metrics and stores them in PostgreSQL."""

import argparse
import logging
import signal
import subprocess
import sys
from collections.abc import Generator
from contextlib import contextmanager
from importlib.metadata import version as package_version
from types import FrameType

import httpx
import psycopg

from whoop_scraper.auth import OAuthRefreshError, WhoopAuth
from whoop_scraper.config import get_settings
from whoop_scraper.db.schema import get_schema_sql, init_schema

__version__ = package_version("whoop-scraper")

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s - %(name)s - %(levelname)s - %(message)s",
)
logger = logging.getLogger(__name__)


def cmd_init_db(args: argparse.Namespace) -> int:
    """Initialize the database schema."""
    settings = get_settings()

    if args.print_sql:
        print(get_schema_sql())
        return 0

    logger.info(
        "Connecting to database at %s:%d/%s", settings.db_host, settings.db_port, settings.db_name
    )

    try:
        with psycopg.connect(settings.database_url) as conn:
            init_schema(conn)
        logger.info("Schema initialization complete")
        return 0
    except psycopg.Error:
        logger.error("Database initialization failed")
        return 1


def cmd_auth(args: argparse.Namespace) -> int:
    """Run OAuth2 authorization flow."""
    settings = get_settings()

    if (not settings.client_id or not settings.client_secret) and not args.status:
        logger.error("WHOOP_CLIENT_ID and WHOOP_CLIENT_SECRET must be set")
        print("\nTo get OAuth credentials:")
        print("1. Go to https://developer.whoop.com/")
        print("2. Create a new application")
        print("3. Set redirect URI to: http://localhost:8080/callback")
        print("4. Copy Client ID and Client Secret")
        print("5. Set environment variables:")
        print("   export WHOOP_CLIENT_ID='your-client-id'")
        print("   export WHOOP_CLIENT_SECRET='your-client-secret'")
        return 1

    auth = WhoopAuth()
    try:
        if args.status:
            tokens = auth.storage.load()
            if tokens is None:
                print("No tokens stored. Run 'whoop-scraper auth' to authorize.")
                return 1
            print("Access token: stored")
            print(f"Expires at: {tokens.expires_at}")
            print(f"Expired: {tokens.is_expired()}")
            return 0

        if args.refresh:
            try:
                tokens = auth.refresh_tokens()
                print("Tokens refreshed successfully!")
                print(f"Expires at: {tokens.expires_at}")
                return 0
            except OAuthRefreshError as exc:
                logger.error("Failed to refresh tokens (%s): %s", exc.category, exc.guidance)
                return 1
            except (ValueError, httpx.HTTPError):
                logger.error("Failed to refresh tokens")
                return 1

        print("Starting OAuth2 authorization flow...")
        print("Using configured OAuth client.")
        print("\nA browser window will open for you to authorize the application.")
        print("After authorization, you'll be redirected to localhost.\n")

        try:
            tokens = auth.authorize_interactive(port=args.port)
            print("\nAuthorization successful!")
            print(f"Token expires at: {tokens.expires_at}")
            if hasattr(auth.storage, "path"):
                print(f"Tokens saved to: {auth.storage.path}")
            else:
                print("Tokens saved to storage")
            return 0
        except ValueError:
            logger.error("Authorization failed")
            return 1
        except Exception:
            logger.error("Unexpected authorization error")
            return 1
    finally:
        auth.close()


def cmd_test_api(args: argparse.Namespace) -> int:
    """Test API connection with current tokens."""
    auth = WhoopAuth()
    try:
        try:
            token = auth.get_valid_token()
        except OAuthRefreshError as exc:
            logger.error("No valid token (%s): %s", exc.category, exc.guidance)
            return 1
        except ValueError as e:
            logger.error("No valid token: %s", e)
            print("Run 'whoop-scraper auth' first to authorize.")
            return 1

        url = "https://api.prod.whoop.com/developer/v2/user/profile/basic"
        headers = {"Authorization": f"Bearer {token}"}
        try:
            with httpx.Client(timeout=httpx.Timeout(30.0, connect=10.0)) as client:
                response = client.get(url, headers=headers)
                response.raise_for_status()
            data = response.json()
            print("API connection successful!")
            print(f"User ID: {data.get('user_id', 'N/A')}")
            print(f"Email: {data.get('email', 'N/A')}")
            print(f"First name: {data.get('first_name', 'N/A')}")
            return 0
        except httpx.HTTPError:
            logger.error("API request failed")
            return 1
    finally:
        auth.close()


def cmd_schedule(args: argparse.Namespace) -> int:
    """Validate configuration and start the persistent scheduler."""
    from whoop_scraper.scheduler import run_scheduler

    try:
        settings = get_settings()
        if not settings.cron_schedule:
            raise ValueError("WHOOP_CRON_SCHEDULE is required for the schedule command")
        return run_scheduler(
            settings.cron_schedule,
            settings.timezone,
            check=args.check,
        )
    except subprocess.CalledProcessError as exc:
        logger.error("Scheduler configuration was rejected (exit code %d)", exc.returncode)
        return 1
    except ValueError:
        logger.error("Scheduler configuration is invalid")
        return 1
    except OSError as exc:
        logger.error("Scheduler startup failed (%s)", type(exc).__name__)
        return 1


@contextmanager
def _exit_on_sigterm() -> Generator[None, None, None]:
    """Turn container termination into a cleanup-safe, traceback-free exit."""

    def terminate(signum: int, _frame: FrameType | None) -> None:
        raise SystemExit(128 + signum)

    previous = signal.signal(signal.SIGTERM, terminate)
    try:
        yield
    finally:
        signal.signal(signal.SIGTERM, previous)


def cmd_scrape(args: argparse.Namespace) -> int:
    """Run the scraper."""
    from whoop_scraper.scraper import WhoopScraper

    settings = get_settings()
    days = args.days if args.days is not None else settings.scrape_days

    with _exit_on_sigterm():
        try:
            scraper = WhoopScraper(
                days=days,
                start_date=args.start_date,
                end_date=args.end_date,
            )
            result = scraper.scrape_all()
            endpoints = result["endpoints"]
            status = result["status"]

            print(f"\nScrape {status} ({scraper.start_date} to {scraper.end_date})")
            print(f"Run ID: {result['run_id']}")
            total_records = 0
            for endpoint, endpoint_result in endpoints.items():
                if endpoint_result.get("success"):
                    count = int(endpoint_result.get("records", 0))
                    total_records += count
                    print(f"  {endpoint}: {count} records")
                else:
                    print(f"  {endpoint}: FAILED")
            print(f"Total: {total_records} records")
            return 0 if status == "success" else (2 if status == "partial" else 1)
        except Exception:
            logger.error("Scrape failed")
            return 1


def main() -> None:
    """Main entry point for the CLI."""
    parser = argparse.ArgumentParser(
        prog="whoop-scraper",
        description="Scrape Whoop API health metrics and store in PostgreSQL",
    )
    parser.add_argument("--version", action="version", version=f"%(prog)s {__version__}")

    subparsers = parser.add_subparsers(dest="command", help="Available commands")

    # auth command
    auth_parser = subparsers.add_parser("auth", help="OAuth2 authorization")
    auth_parser.add_argument(
        "--status",
        action="store_true",
        help="Show current token status",
    )
    auth_parser.add_argument(
        "--refresh",
        action="store_true",
        help="Force refresh tokens",
    )
    auth_parser.add_argument(
        "--port",
        type=int,
        default=8080,
        help="Local port for OAuth callback (default: 8080)",
    )
    auth_parser.set_defaults(func=cmd_auth)

    # test-api command
    test_parser = subparsers.add_parser("test-api", help="Test API connection")
    test_parser.set_defaults(func=cmd_test_api)

    # init-db command
    init_parser = subparsers.add_parser("init-db", help="Initialize database schema")
    init_parser.add_argument(
        "--print-sql",
        action="store_true",
        help="Print SQL schema without executing",
    )
    init_parser.set_defaults(func=cmd_init_db)

    # scrape command
    scrape_parser = subparsers.add_parser("scrape", help="Run the scraper")
    scrape_parser.add_argument(
        "--days",
        type=int,
        default=None,
        help="Number of days to scrape (default: WHOOP_SCRAPE_DAYS or 7)",
    )
    scrape_parser.add_argument(
        "--start-date",
        type=str,
        default=None,
        help="Start date (YYYY-MM-DD) - overrides --days",
    )
    scrape_parser.add_argument(
        "--end-date",
        type=str,
        default=None,
        help="End date (YYYY-MM-DD) - overrides --days",
    )
    scrape_parser.set_defaults(func=cmd_scrape)

    # schedule command (explicit opt-in; an environment variable alone never selects it)
    schedule_parser = subparsers.add_parser(
        "schedule", help="Run scrapes persistently using WHOOP_CRON_SCHEDULE"
    )
    schedule_parser.add_argument(
        "--check",
        action="store_true",
        help="Validate scheduler configuration and exit without starting the daemon",
    )
    schedule_parser.set_defaults(func=cmd_schedule)

    args = parser.parse_args()

    if args.command is None:
        parser.print_help()
        sys.exit(0)

    sys.exit(args.func(args))
