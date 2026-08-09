from datetime import UTC, datetime

import httpx
import pytest

from whoop_scraper.api_client import WhoopAPIClient, WhoopAPIError, WhoopProtocolError


class Auth:
    def get_valid_token(self) -> str:
        return "super-secret-token"


def make_client(handler, **kwargs):
    transport = httpx.MockTransport(handler)
    http = httpx.Client(base_url="https://example.test", transport=transport)
    return WhoopAPIClient(Auth(), client=http, **kwargs)  # type: ignore[arg-type]


def test_pagination_uses_next_token_and_collects_records() -> None:
    requests: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        if len(requests) == 1:
            return httpx.Response(200, json={"records": [{"id": "a"}], "next_token": "two"})
        return httpx.Response(200, json={"records": [{"id": "b"}], "next_token": None})

    client = make_client(handler)
    assert client.get_cycles("2024-01-01", "2024-01-02") == [{"id": "a"}, {"id": "b"}]
    assert "nextToken=two" in str(requests[1].url)
    assert requests[0].headers["authorization"] == "Bearer super-secret-token"
    client.close()


def test_repeated_pagination_token_is_rejected() -> None:
    client = make_client(
        lambda _request: httpx.Response(200, json={"records": [], "next_token": "same"})
    )
    with pytest.raises(WhoopProtocolError, match="repeated"):
        client.get_sleep("2024-01-01", "2024-01-02")


def test_retry_after_is_respected() -> None:
    attempts = 0
    sleeps: list[float] = []

    def handler(_request: httpx.Request) -> httpx.Response:
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            return httpx.Response(429, headers={"Retry-After": "3"})
        return httpx.Response(200, json={"user_id": "u"})

    client = make_client(handler, sleep=sleeps.append)
    assert client.get_user_profile() == {"user_id": "u"}
    assert attempts == 2
    assert sleeps == [3.0]


def test_official_rate_limit_reset_is_respected() -> None:
    attempts = 0
    sleeps: list[float] = []

    def handler(_request: httpx.Request) -> httpx.Response:
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            return httpx.Response(429, headers={"X-RateLimit-Reset": "7"})
        return httpx.Response(200, json={"user_id": "u"})

    client = make_client(handler, sleep=sleeps.append)
    assert client.get_user_profile() == {"user_id": "u"}
    assert sleeps == [7.0]


def test_invalid_retry_after_falls_back_to_official_reset() -> None:
    response = httpx.Response(429, headers={"Retry-After": "not-a-delay", "X-RateLimit-Reset": "9"})
    assert WhoopAPIClient._retry_delay(response, 1) == 9.0


def test_transport_errors_are_bounded_and_sanitized() -> None:
    request = httpx.Request("GET", "https://example.test/path?access_token=secret")

    def handler(_request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("secret network detail", request=request)

    client = make_client(handler, max_attempts=2, sleep=lambda _: None)
    with pytest.raises(WhoopAPIError) as caught:
        client.get_user_profile()
    assert "secret" not in str(caught.value)


def test_invalid_json_shapes_are_rejected() -> None:
    client = make_client(lambda _request: httpx.Response(200, json=[]))
    with pytest.raises(WhoopProtocolError, match="JSON object"):
        client.get_user_profile()

    client = make_client(lambda _request: httpx.Response(200, json={"records": {}}))
    with pytest.raises(WhoopProtocolError, match="records"):
        client.get_workouts("2024-01-01", "2024-01-02")


def test_retry_after_http_date_parser_accepts_past_date() -> None:
    response = httpx.Response(429, headers={"Retry-After": "Wed, 21 Oct 2015 07:28:00 GMT"})
    assert WhoopAPIClient._retry_delay(response, 1) == 0.0
    assert datetime.now(UTC).tzinfo is not None
