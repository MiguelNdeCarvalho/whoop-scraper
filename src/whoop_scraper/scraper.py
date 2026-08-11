"""Audited orchestration across all WHOOP endpoints."""

import logging
from collections.abc import Callable
from datetime import date
from typing import Any

import psycopg

from whoop_scraper.api_client import WhoopAPIClient, get_date_range
from whoop_scraper.auth import OAuthRefreshError, WhoopAuth
from whoop_scraper.config import get_settings
from whoop_scraper.db import operations as ops
from whoop_scraper.db.sync_runs import fail_run, finish_run, start_run

logger = logging.getLogger(__name__)
Connection = psycopg.Connection[tuple[object, ...]]
_SYNC_LOCK_ID = 8_972_004_213


class WhoopScraper:
    """Fetch every supported endpoint while preserving auditable partial progress."""

    def __init__(
        self, days: int = 7, start_date: str | None = None, end_date: str | None = None
    ) -> None:
        if bool(start_date) != bool(end_date):
            raise ValueError("start-date and end-date must be provided together")
        if start_date is not None and end_date is not None:
            start = date.fromisoformat(start_date)
            end = date.fromisoformat(end_date)
            if start > end:
                raise ValueError("start-date must not be after end-date")
            self.start_date, self.end_date = start.isoformat(), end.isoformat()
        else:
            self.start_date, self.end_date = get_date_range(days)
        self.days = days
        self.settings = get_settings()
        self.auth = WhoopAuth()
        self.client = WhoopAPIClient(self.auth)
        self.stats: dict[str, Any] = {}

    @staticmethod
    def _safe_error(exc: Exception) -> str:
        """Return useful error metadata without exception text, URLs, or credentials."""
        return f"{type(exc).__name__}: endpoint failed"

    def _authentication_failure(self, exc: Exception) -> None:
        """Record one secret-safe shared authentication failure."""
        if isinstance(exc, OAuthRefreshError):
            category = exc.category
            logger.error("Authentication preflight failed (%s): %s", category, exc.guidance)
        else:
            category = "authentication_failed"
            logger.error("Authentication preflight failed (%s)", type(exc).__name__)
        self.stats["authentication"] = {
            "success": False,
            "records": 0,
            "written": 0,
            "error": category,
        }

    def _endpoint(
        self,
        conn: Connection,
        name: str,
        fetch: Callable[[], Any],
        persist: Callable[[Connection, Any], int],
    ) -> Any | None:
        fetched = 0
        try:
            payload = fetch()
            fetched = len(payload) if isinstance(payload, list) else 1
            written = persist(conn, payload)
            self.stats[name] = {"success": True, "records": fetched, "written": written}
            return payload
        except OAuthRefreshError:
            # Authentication is shared state, not an endpoint-local failure. Let
            # scrape_all stop the run before another endpoint can replay a token.
            conn.rollback()
            raise
        except Exception as exc:
            conn.rollback()
            error = self._safe_error(exc)
            logger.error("Endpoint %s failed (%s)", name, type(exc).__name__)
            self.stats[name] = {
                "success": False,
                "records": fetched,
                "written": 0,
                "error": error,
            }
            return None

    @staticmethod
    def _profile_user_id(current_profile: Any | None) -> str:
        """Resolve body ownership only from the profile confirmed by this sync."""
        if isinstance(current_profile, dict):
            user_id = current_profile.get("user_id")
            if user_id not in (None, ""):
                return str(user_id)
        raise ValueError("Body measurement requires a profile confirmed by the current sync")

    def scrape_all(self) -> dict[str, Any]:
        """Serialize and scrape all endpoints while preserving partial commits."""
        try:
            with psycopg.connect(self.settings.database_url) as conn:
                lock_acquired = False
                try:
                    # This session lock must precede start_run and every fetch. Endpoint
                    # commits do not release it, so profile/body snapshots are protected too.
                    with conn.cursor() as cur:
                        cur.execute("SELECT pg_advisory_lock(%s)", (_SYNC_LOCK_ID,))
                        lock_acquired = True
                    conn.commit()
                    run_id = start_run(conn, self.start_date, self.end_date)
                    try:
                        try:
                            # Authentication is shared by every endpoint. Resolve it once
                            # outside endpoint isolation so a failed rotating refresh is
                            # never replayed for each endpoint in the same scrape.
                            self.auth.get_valid_token()
                        except Exception as exc:
                            conn.rollback()
                            self._authentication_failure(exc)
                            status = finish_run(conn, run_id, self.stats)
                            return {
                                "run_id": str(run_id),
                                "status": status,
                                "endpoints": self.stats,
                            }

                        profile = self._endpoint(
                            conn,
                            "user_profile",
                            self.client.get_user_profile,
                            ops.upsert_user_profile,
                        )
                        self._endpoint(
                            conn,
                            "body_measurement",
                            self.client.get_body_measurement,
                            lambda db, body: ops.upsert_body_measurement(
                                db, body, self._profile_user_id(profile)
                            ),
                        )
                        self._endpoint(
                            conn,
                            "cycles",
                            lambda: self.client.get_cycles(self.start_date, self.end_date),
                            ops.upsert_cycles,
                        )
                        self._endpoint(
                            conn,
                            "recovery",
                            lambda: self.client.get_recovery(self.start_date, self.end_date),
                            ops.upsert_recovery,
                        )
                        self._endpoint(
                            conn,
                            "sleep",
                            lambda: self.client.get_sleep(self.start_date, self.end_date),
                            ops.upsert_sleep,
                        )
                        self._endpoint(
                            conn,
                            "workouts",
                            lambda: self.client.get_workouts(self.start_date, self.end_date),
                            ops.upsert_workouts,
                        )
                        status = finish_run(conn, run_id, self.stats)
                        return {"run_id": str(run_id), "status": status, "endpoints": self.stats}
                    except OAuthRefreshError as exc:
                        conn.rollback()
                        self._authentication_failure(exc)
                        fail_run(conn, run_id, self.stats)
                        return {
                            "run_id": str(run_id),
                            "status": "failed",
                            "endpoints": self.stats,
                        }
                    except BaseException:
                        conn.rollback()
                        try:
                            fail_run(conn, run_id, self.stats)
                        except Exception:
                            conn.rollback()
                            logger.error("Failed to finalize interrupted sync run")
                        raise
                finally:
                    if lock_acquired:
                        conn.rollback()
                        with conn.cursor() as cur:
                            cur.execute("SELECT pg_advisory_unlock(%s)", (_SYNC_LOCK_ID,))
                        conn.commit()
        finally:
            self.client.close()
            self.auth.close()
