"""Unit tests for LinkedIn automatic token refresh — no network."""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import patch
from urllib.parse import parse_qs

import httpx
import pytest
from tools import linkedin_auth
from tools.linkedin_auth import TOKEN_URL, get_linkedin_access_token, has_linkedin_credentials
from tools.social import get_configured_platforms, linkedin_reminder_expiry


def settings(**kw) -> SimpleNamespace:
    base = {
        "linkedin_access_token": "",
        "linkedin_refresh_token": "",
        "linkedin_client_id": "",
        "linkedin_client_secret": "",
        "linkedin_organization_id": "101",
        "linkedin_token_expiry": "2027-02-19",
        "linkedin_refresh_token_expiry": "2027-12-21",
        "meta_access_token": "",
        "meta_facebook_page_id": "",
        "meta_instagram_account_id": "",
    }
    base.update(kw)
    return SimpleNamespace(**base)


REFRESH = {
    "linkedin_refresh_token": "rt",
    "linkedin_client_id": "cid",
    "linkedin_client_secret": "cs",
}


@pytest.fixture(autouse=True)
def _clear_cache():
    linkedin_auth._reset_cache()
    yield
    linkedin_auth._reset_cache()


def mock_token_endpoint(handler):
    real_client = httpx.AsyncClient

    def factory(*args, **kwargs):
        return real_client(*args, transport=httpx.MockTransport(handler), **kwargs)

    return patch("httpx.AsyncClient", side_effect=factory)


async def test_static_token_used_without_refresh_settings() -> None:
    assert await get_linkedin_access_token(settings(linkedin_access_token="static")) == "static"


async def test_refreshes_and_caches() -> None:
    requests: list[httpx.Request] = []

    def handler(req: httpx.Request) -> httpx.Response:
        requests.append(req)
        return httpx.Response(
            200,
            json={
                "access_token": "fresh",
                "expires_in": 5184000,
                "refresh_token": "rt",
                "refresh_token_expires_in": 31536000,
            },
        )

    s = settings(linkedin_access_token="static", **REFRESH)
    with mock_token_endpoint(handler):
        assert await get_linkedin_access_token(s) == "fresh"
        assert await get_linkedin_access_token(s) == "fresh"

    assert len(requests) == 1  # second call served from cache
    assert str(requests[0].url) == TOKEN_URL
    form = parse_qs(requests[0].content.decode())
    assert form == {
        "grant_type": ["refresh_token"],
        "refresh_token": ["rt"],
        "client_id": ["cid"],
        "client_secret": ["cs"],
    }


async def test_refreshes_again_when_cached_token_near_expiry() -> None:
    calls = 0

    def handler(req: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        # expires within the refresh margin → never cached as usable
        return httpx.Response(200, json={"access_token": f"t{calls}", "expires_in": 3600})

    s = settings(**REFRESH)
    with mock_token_endpoint(handler):
        assert await get_linkedin_access_token(s) == "t1"
        assert await get_linkedin_access_token(s) == "t2"


async def test_falls_back_to_static_token_when_refresh_fails() -> None:
    def handler(req: httpx.Request) -> httpx.Response:
        return httpx.Response(400, json={"error": "invalid_grant"})

    s = settings(linkedin_access_token="static", **REFRESH)
    with mock_token_endpoint(handler):
        assert await get_linkedin_access_token(s) == "static"


async def test_raises_when_refresh_fails_and_no_static_token() -> None:
    def handler(req: httpx.Request) -> httpx.Response:
        return httpx.Response(401, json={"error": "invalid_client"})

    with mock_token_endpoint(handler), pytest.raises(RuntimeError, match="refresh failed 401"):
        await get_linkedin_access_token(settings(**REFRESH))


def test_linkedin_configured_with_refresh_only() -> None:
    s = settings(**REFRESH)
    assert has_linkedin_credentials(s)
    assert get_configured_platforms(s) == ["linkedin"]


def test_partial_refresh_settings_do_not_count() -> None:
    s = settings(linkedin_refresh_token="rt")
    assert not has_linkedin_credentials(s)
    assert get_configured_platforms(s) == []


def test_reminder_follows_refresh_token_when_refreshing() -> None:
    assert linkedin_reminder_expiry(settings(**REFRESH)) == "2027-12-21"
    assert linkedin_reminder_expiry(settings(linkedin_access_token="x")) == "2027-02-19"
