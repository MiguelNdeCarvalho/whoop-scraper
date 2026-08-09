"""Resilient WHOOP API client."""

import logging
import math
import time
from collections.abc import Callable
from datetime import UTC, date, datetime, timedelta
from email.utils import parsedate_to_datetime
from typing import Any

import httpx

from whoop_scraper.auth import WhoopAuth

logger = logging.getLogger(__name__)
BASE_URL = "https://api.prod.whoop.com/developer/v2"


class WhoopProtocolError(RuntimeError):
    """WHOOP returned a response that does not match its documented contract."""


class WhoopAPIError(RuntimeError):
    """A sanitized WHOOP request failure."""


def get_date_range(days: int) -> tuple[str, str]:
    """Return an inclusive ISO date range ending today."""
    if days < 0:
        raise ValueError("days must not be negative")
    end_date = date.today()
    return (end_date - timedelta(days=days)).isoformat(), end_date.isoformat()


class WhoopAPIClient:
    """Reusable, bounded client for WHOOP API v2."""

    def __init__(
        self,
        auth: WhoopAuth,
        client: httpx.Client | None = None,
        *,
        max_attempts: int = 4,
        max_pages: int = 1000,
        sleep: Callable[[float], None] = time.sleep,
    ) -> None:
        self.auth = auth
        self._client = client or httpx.Client(
            base_url=BASE_URL,
            timeout=httpx.Timeout(30.0, connect=10.0, pool=10.0),
            limits=httpx.Limits(max_connections=10, max_keepalive_connections=5),
        )
        if max_attempts < 1 or max_pages < 1:
            raise ValueError("retry and pagination limits must be positive")
        self.max_attempts = max_attempts
        self.max_pages = max_pages
        self._sleep = sleep

    def close(self) -> None:
        """Close pooled HTTP connections."""
        self._client.close()

    def __enter__(self) -> "WhoopAPIClient":
        return self

    def __exit__(self, *_args: object) -> None:
        self.close()

    def _get_headers(self) -> dict[str, str]:
        return {
            "Authorization": f"Bearer {self.auth.get_valid_token()}",
            "Accept": "application/json",
        }

    @staticmethod
    def _nonnegative_seconds(value: str) -> float | None:
        try:
            seconds = float(value)
        except ValueError:
            return None
        if not math.isfinite(seconds):
            return None
        return seconds if seconds > 0 else 0.0

    @classmethod
    def _retry_delay(cls, response: httpx.Response | None, attempt: int) -> float:
        if response is not None:
            # Retry-After is accepted defensively when present. WHOOP's
            # documented X-RateLimit-Reset value is seconds until reset.
            retry_after = response.headers.get("Retry-After")
            if retry_after:
                seconds = cls._nonnegative_seconds(retry_after)
                if seconds is not None:
                    return seconds
                try:
                    retry_at = parsedate_to_datetime(retry_after)
                    if retry_at.tzinfo is None:
                        retry_at = retry_at.replace(tzinfo=UTC)
                    seconds = float((retry_at - datetime.now(UTC)).total_seconds())
                    if math.isfinite(seconds):
                        return seconds if seconds > 0 else 0.0
                except (TypeError, ValueError, OverflowError):
                    pass
            reset = response.headers.get("X-RateLimit-Reset")
            if reset:
                seconds = cls._nonnegative_seconds(reset)
                if seconds is not None:
                    return seconds
        delay = 2.0 ** (attempt - 1)
        return delay if delay < 30.0 else 30.0

    def _get(self, endpoint: str, params: dict[str, Any] | None = None) -> dict[str, Any]:
        response: httpx.Response | None = None
        for attempt in range(1, self.max_attempts + 1):
            try:
                response = self._client.get(endpoint, headers=self._get_headers(), params=params)
            except httpx.TransportError as exc:
                if attempt == self.max_attempts:
                    raise WhoopAPIError("WHOOP transport request failed after retries") from exc
                self._sleep(self._retry_delay(None, attempt))
                continue
            if response.status_code not in {408, 429} and response.status_code < 500:
                break
            if attempt == self.max_attempts:
                raise WhoopAPIError(
                    f"WHOOP request failed after retries (status {response.status_code})"
                )
            self._sleep(self._retry_delay(response, attempt))
        assert response is not None
        try:
            response.raise_for_status()
        except httpx.HTTPStatusError as exc:
            raise WhoopAPIError(f"WHOOP request rejected (status {response.status_code})") from exc
        try:
            payload = response.json()
        except ValueError as exc:
            raise WhoopProtocolError("WHOOP response was not valid JSON") from exc
        if not isinstance(payload, dict):
            raise WhoopProtocolError("WHOOP response must be a JSON object")
        return payload

    def _get_paginated(self, endpoint: str, start_date: str, end_date: str) -> list[dict[str, Any]]:
        records_out: list[dict[str, Any]] = []
        next_token: str | None = None
        seen_tokens: set[str] = set()
        for _page in range(self.max_pages):
            params: dict[str, Any] = {
                "start": f"{start_date}T00:00:00.000Z",
                "end": f"{end_date}T23:59:59.999Z",
            }
            if next_token is not None:
                params["nextToken"] = next_token
            data = self._get(endpoint, params)
            records = data.get("records")
            if not isinstance(records, list) or not all(isinstance(item, dict) for item in records):
                raise WhoopProtocolError("WHOOP paginated response has invalid records")
            records_out.extend(records)
            token = data.get("next_token")
            if token is None or token == "":
                return records_out
            if not isinstance(token, str):
                raise WhoopProtocolError("WHOOP pagination token must be a string or null")
            if token in seen_tokens:
                raise WhoopProtocolError("WHOOP pagination token repeated")
            seen_tokens.add(token)
            next_token = token
        raise WhoopProtocolError("WHOOP pagination exceeded maximum pages")

    def get_user_profile(self) -> dict[str, Any]:
        return self._get("/user/profile/basic")

    def get_body_measurement(self) -> dict[str, Any]:
        return self._get("/user/measurement/body")

    def get_cycles(self, start_date: str, end_date: str) -> list[dict[str, Any]]:
        return self._get_paginated("/cycle", start_date, end_date)

    def get_recovery(self, start_date: str, end_date: str) -> list[dict[str, Any]]:
        return self._get_paginated("/recovery", start_date, end_date)

    def get_sleep(self, start_date: str, end_date: str) -> list[dict[str, Any]]:
        return self._get_paginated("/activity/sleep", start_date, end_date)

    def get_workouts(self, start_date: str, end_date: str) -> list[dict[str, Any]]:
        return self._get_paginated("/activity/workout", start_date, end_date)
