"""LinkedIn access token provider with automatic refresh.

With LINKEDIN_CLIENT_ID, LINKEDIN_CLIENT_SECRET and LINKEDIN_REFRESH_TOKEN set,
a fresh 60-day access token is obtained from LinkedIn's OAuth endpoint and kept
in memory until shortly before it expires.  Nothing is persisted: the refresh
token can be exchanged repeatedly until its own (365-day, non-extendable)
lifetime ends, so a restart simply refreshes again.

Without a refresh token, the static LINKEDIN_ACCESS_TOKEN is used as before.
"""

from __future__ import annotations

import asyncio
import time
from dataclasses import dataclass

import httpx
import structlog

log = structlog.get_logger()

TOKEN_URL = "https://www.linkedin.com/oauth/v2/accessToken"
# Refresh this long before the cached access token's expiry.
REFRESH_MARGIN_S = 24 * 3600


@dataclass
class RefreshedToken:
    access_token: str
    expires_at: float  # unix time
    refresh_token_expires_at: float | None  # unix time, when LinkedIn reports it


_cached: RefreshedToken | None = None
_lock = asyncio.Lock()


def refresh_configured(settings) -> bool:
    return bool(
        settings.linkedin_refresh_token
        and settings.linkedin_client_id
        and settings.linkedin_client_secret
    )


def has_linkedin_credentials(settings) -> bool:
    """True when some way to obtain a LinkedIn access token is configured."""
    return bool(settings.linkedin_access_token) or refresh_configured(settings)


async def refresh_access_token(settings, client: httpx.AsyncClient | None = None) -> RefreshedToken:
    """Exchange the refresh token for a new access token.  Raises RuntimeError on failure."""
    data = {
        "grant_type": "refresh_token",
        "refresh_token": settings.linkedin_refresh_token,
        "client_id": settings.linkedin_client_id,
        "client_secret": settings.linkedin_client_secret,
    }
    if client is None:
        async with httpx.AsyncClient(timeout=30.0) as c:
            r = await c.post(TOKEN_URL, data=data)
    else:
        r = await client.post(TOKEN_URL, data=data)
    if r.status_code != 200:
        # Never echo the request; LinkedIn's error body does not contain secrets.
        raise RuntimeError(f"LinkedIn token refresh failed {r.status_code}: {r.text[:300]}")
    body = r.json()
    now = time.time()
    rt_expires_in = body.get("refresh_token_expires_in")
    return RefreshedToken(
        access_token=body["access_token"],
        expires_at=now + int(body.get("expires_in", 0)),
        refresh_token_expires_at=now + int(rt_expires_in) if rt_expires_in else None,
    )


async def get_linkedin_access_token(settings) -> str:
    """Return a usable access token, refreshing it when a refresh token is configured.

    If the refresh call fails but a static LINKEDIN_ACCESS_TOKEN is set, that one
    is returned (it may still be valid) and the failure is logged; the publish
    attempt will then surface any 401 as usual.
    """
    global _cached
    if not refresh_configured(settings):
        return settings.linkedin_access_token

    async with _lock:
        if _cached and _cached.expires_at - REFRESH_MARGIN_S > time.time():
            return _cached.access_token
        try:
            _cached = await refresh_access_token(settings)
        except Exception as exc:
            log.error("linkedin_token_refresh_failed", error=str(exc))
            if settings.linkedin_access_token:
                return settings.linkedin_access_token
            raise
        log.info(
            "linkedin_token_refreshed",
            expires_in_days=round((_cached.expires_at - time.time()) / 86400, 1),
        )
        return _cached.access_token


def _reset_cache() -> None:
    """Test hook."""
    global _cached
    _cached = None
