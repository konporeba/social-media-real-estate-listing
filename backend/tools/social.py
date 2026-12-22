"""Social media platform posting wrappers.

shadow mode  (PUBLISH_MODE=shadow, default for local dev):
    Logs the post content and returns a deterministic fake post ID.
    Does NOT call any external API — safe to run anytime.

live mode    (PUBLISH_MODE=live):
    Calls the real platform APIs (Meta Graph API, LinkedIn versioned REST Posts API).
    Requires META_ACCESS_TOKEN, LINKEDIN_ACCESS_TOKEN etc. in .env.
"""

from __future__ import annotations

import re
from datetime import UTC, datetime
from urllib.parse import urlparse

import httpx
import structlog

log = structlog.get_logger()

PLATFORMS = ("facebook", "instagram", "linkedin")

GRAPH_BASE = "https://graph.facebook.com/v21.0"
# Versioned LinkedIn Marketing API (Community Management API product).  The legacy
# /v2/ugcPosts and /v2/assets endpoints are not granted to new Community Management apps.
LINKEDIN_BASE = "https://api.linkedin.com/rest"


def linkedin_headers(access_token: str, api_version: str) -> dict[str, str]:
    """Headers every versioned LinkedIn REST call needs."""
    return {
        "Authorization": f"Bearer {access_token}",
        "LinkedIn-Version": api_version,
        "X-Restli-Protocol-Version": "2.0.0",
    }


# ── Shadow helpers ─────────────────────────────────────────────────────────────


async def shadow_post(platform: str, run_id: str) -> str:
    """Return a fake post ID without touching any external API."""
    post_id = f"shadow_{platform}_{run_id[:8]}"
    log.info("shadow_post", platform=platform, run_id=run_id, post_id=post_id)
    return post_id


# ── Token expiry check ─────────────────────────────────────────────────────────

TOKEN_EXPIRY_WARN_DAYS = 3


def days_until_expiry(expiry_iso: str, platform: str) -> int | None:
    """Whole days remaining until the token expires; negative once it has lapsed.

    Compared as calendar dates, not instants: LINKEDIN_TOKEN_EXPIRY is a bare
    date ("2026-09-10") which parses to midnight, so subtracting a mid-afternoon
    `now` would floor to one day early and call a still-valid token expired.

    Returns None when no expiry is configured or the value cannot be parsed —
    callers treat that as "nothing to warn about".  Pure: the caller decides
    whether to log, email, or ignore.
    """
    if not expiry_iso:
        return None
    try:
        expiry = datetime.fromisoformat(expiry_iso)
    except ValueError:
        log.error("token_expiry_parse_error", platform=platform, value=expiry_iso)
        return None
    if expiry.tzinfo is None:
        expiry = expiry.replace(tzinfo=UTC)
    return (expiry.date() - datetime.now(UTC).date()).days


def linkedin_reminder_expiry(settings) -> str:
    """The LinkedIn date that needs human action: the refresh token's when refreshing."""
    from tools.linkedin_auth import refresh_configured

    if refresh_configured(settings):
        return settings.linkedin_refresh_token_expiry
    return settings.linkedin_token_expiry


# ── Live helpers ───────────────────────────────────────────────────────────────


async def _get_page_access_token(system_user_token: str, page_id: str) -> str:
    """Exchange a System User token for a Page Access Token.

    /{page_id}/photos and /{ig_account_id}/media both require a Page Access
    Token, not a raw System User token.  This call is lightweight and cached
    by Meta for the lifetime of the token.
    """
    async with httpx.AsyncClient(timeout=15.0) as client:
        resp = await client.get(
            f"{GRAPH_BASE}/{page_id}",
            params={"fields": "access_token", "access_token": system_user_token},
        )
    if resp.status_code != 200:
        raise RuntimeError(
            f"Failed to obtain Page Access Token: {resp.status_code}: {resp.text[:300]}"
        )
    token = resp.json().get("access_token")
    if not token:
        raise RuntimeError(
            "Page Access Token not returned — ensure the System User has the "
            "Facebook Page added as an asset with Full Control in Meta Business Manager."
        )
    return token


async def live_post_facebook(
    content: str,
    image_url: str,
    page_id: str,
    access_token: str,
) -> str:
    """POST /{page_id}/photos via Meta Graph API. Returns external post_id."""
    page_token = await _get_page_access_token(access_token, page_id)
    async with httpx.AsyncClient(timeout=30.0) as client:
        resp = await client.post(
            f"{GRAPH_BASE}/{page_id}/photos",
            params={"message": content, "url": image_url, "access_token": page_token},
        )
    if resp.status_code != 200:
        raise RuntimeError(f"Facebook API error {resp.status_code}: {resp.text[:500]}")
    data = resp.json()
    # Graph API returns both "id" (photo) and "post_id" (page post); prefer post_id
    return data.get("post_id") or data.get("id", "unknown")


async def _wait_for_ig_container(
    client: httpx.AsyncClient,
    creation_id: str,
    page_token: str,
    *,
    timeout_s: int = 90,
    poll_interval_s: float = 5.0,
) -> None:
    """Poll until the Instagram media container status is FINISHED.

    Instagram processes the image asynchronously after container creation.
    Publishing before status is FINISHED returns error_subcode 2207027.
    """
    import asyncio
    import time

    deadline = time.monotonic() + timeout_s
    while True:
        resp = await client.get(
            f"{GRAPH_BASE}/{creation_id}",
            params={"fields": "status_code", "access_token": page_token},
        )
        if resp.status_code == 200:
            status_code = resp.json().get("status_code", "")
            log.debug("ig_container_status", creation_id=creation_id, status=status_code)
            if status_code == "FINISHED":
                return
            if status_code == "ERROR":
                raise RuntimeError(
                    f"Instagram media container entered ERROR state: {resp.text[:300]}"
                )
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            last = resp.json().get("status_code", "unknown") if resp.status_code == 200 else "?"
            raise RuntimeError(
                f"Instagram media container not ready after {timeout_s}s (last status: {last!r})"
            )
        await asyncio.sleep(min(poll_interval_s, remaining))


async def live_post_instagram(
    content: str,
    image_url: str,
    ig_account_id: str,
    access_token: str,
    page_id: str,
) -> str:
    """Three-step media container creation + readiness poll + publish via Instagram Graph API."""
    page_token = await _get_page_access_token(access_token, page_id)
    meta_headers = {"Authorization": f"Bearer {page_token}"}
    async with httpx.AsyncClient(timeout=30.0) as client:
        # Resolve the Instagram Business Account ID from the connected Facebook Page.
        # The ID shown in Business Manager can differ from the one the Graph API uses.
        ig_resp = await client.get(
            f"{GRAPH_BASE}/{page_id}",
            params={"fields": "instagram_business_account", "access_token": page_token},
        )
        if ig_resp.status_code == 200:
            ig_data = ig_resp.json().get("instagram_business_account")
            if ig_data and ig_data.get("id"):
                resolved = ig_data["id"]
                if resolved != ig_account_id:
                    log.info("instagram_id_resolved", configured=ig_account_id, resolved=resolved)
                ig_account_id = resolved

        # Step 1: create media container
        r1 = await client.post(
            f"{GRAPH_BASE}/{ig_account_id}/media",
            headers=meta_headers,
            params={"image_url": image_url, "caption": content},
        )
        if r1.status_code != 200:
            raise RuntimeError(
                f"Instagram create container error {r1.status_code}: {r1.text[:500]}"
            )
        creation_id = r1.json()["id"]

        # Step 2: wait for Instagram to finish processing the image
        await _wait_for_ig_container(client, creation_id, page_token)

        # Step 3: publish the container
        r2 = await client.post(
            f"{GRAPH_BASE}/{ig_account_id}/media_publish",
            headers=meta_headers,
            params={"creation_id": creation_id},
        )
        if r2.status_code != 200:
            raise RuntimeError(f"Instagram publish error {r2.status_code}: {r2.text[:500]}")
        return r2.json()["id"]


def _assert_supabase_host(image_url: str, supabase_url: str) -> None:
    """Pin image downloads to the configured Supabase host (defence-in-depth SSRF guard)."""
    allowed = (urlparse(supabase_url).hostname or "").lower()
    actual = (urlparse(image_url).hostname or "").lower()
    if not allowed or actual != allowed:
        raise RuntimeError(
            f"Refusing to download image from disallowed host {actual!r} (expected {allowed!r})"
        )


async def live_post_linkedin(
    content: str,
    image_url: str,
    org_id: str,
    access_token: str,
) -> str:
    """Download the draft image from Supabase Storage and publish it to the org page."""
    from config import get_settings

    s = get_settings()
    days_left = days_until_expiry(linkedin_reminder_expiry(s), "linkedin")
    if days_left is not None and days_left <= TOKEN_EXPIRY_WARN_DAYS:
        # The scheduler owns the expiry email; publishing only records the fact.
        log.warning("token_expiry_warning", platform="linkedin", days_left=days_left)

    async with httpx.AsyncClient(timeout=60.0) as client:
        # Download from Supabase Storage first: no LinkedIn upload slot is wasted on failure
        _assert_supabase_host(image_url, s.supabase_url)
        img = await client.get(image_url, follow_redirects=False, timeout=30.0)
        if img.status_code != 200:
            raise RuntimeError(f"Failed to download image for LinkedIn: HTTP {img.status_code}")
        return await linkedin_publish(
            client, content, img.content, org_id, access_token, s.linkedin_api_version
        )


async def linkedin_publish(
    client: httpx.AsyncClient,
    content: str,
    image_bytes: bytes,
    org_id: str,
    access_token: str,
    api_version: str,
) -> str:
    """Upload image bytes via /rest/images, then POST /rest/posts as the organization."""
    author_urn = f"urn:li:organization:{org_id}"
    headers = {
        **linkedin_headers(access_token, api_version),
        "Content-Type": "application/json",
    }

    # Step 1: initialize the upload to get an upload URL + image URN
    r1 = await client.post(
        f"{LINKEDIN_BASE}/images?action=initializeUpload",
        headers=headers,
        json={"initializeUploadRequest": {"owner": author_urn}},
    )
    if r1.status_code != 200:
        raise RuntimeError(f"LinkedIn image init error {r1.status_code}: {r1.text[:500]}")
    upload_value = r1.json()["value"]
    upload_url: str = upload_value["uploadUrl"]
    image_urn: str = upload_value["image"]

    # Step 2: upload the image bytes
    r2 = await client.put(
        upload_url,
        content=image_bytes,
        headers={"Authorization": f"Bearer {access_token}"},
    )
    if r2.status_code not in (200, 201):
        raise RuntimeError(f"LinkedIn image upload error {r2.status_code}: {r2.text[:500]}")

    # Step 3: create the post referencing the uploaded image
    r3 = await client.post(
        f"{LINKEDIN_BASE}/posts",
        headers=headers,
        json={
            "author": author_urn,
            "commentary": _escape_linkedin_commentary(content),
            "visibility": "PUBLIC",
            "distribution": {
                "feedDistribution": "MAIN_FEED",
                "targetEntities": [],
                "thirdPartyDistributionChannels": [],
            },
            "content": {"media": {"id": image_urn, "altText": "Real estate listing"}},
            "lifecycleState": "PUBLISHED",
            "isReshareDisabledByAuthor": False,
        },
    )
    if r3.status_code not in (200, 201):
        raise RuntimeError(f"LinkedIn post error {r3.status_code}: {r3.text[:500]}")
    # LinkedIn returns the post URN (urn:li:share:… / urn:li:ugcPost:…) in x-restli-id
    return r3.headers.get("x-restli-id") or "unknown"


# Characters the Posts API "little text" format treats as markup.  Unescaped, they
# make LinkedIn truncate the commentary silently (e.g. at the first "(").
_LINKEDIN_RESERVED = re.compile(r"([\\|{}@\[\]()<>#*_~])")
_HASHTAG = re.compile(r"(?<!\w)#(\w+)")


def _escape_linkedin_commentary(text: str) -> str:
    r"""Escape reserved characters so the text renders verbatim; keep hashtags linked.

    "#Alicante" becomes LinkedIn's hashtag template {hashtag|\#|Alicante}; every
    other reserved character is backslash-escaped.
    """
    parts: list[str] = []
    last = 0
    for m in _HASHTAG.finditer(text):
        parts.append(_LINKEDIN_RESERVED.sub(r"\\\1", text[last : m.start()]))
        tag = _LINKEDIN_RESERVED.sub(r"\\\1", m.group(1))
        parts.append(f"{{hashtag|\\#|{tag}}}")
        last = m.end()
    parts.append(_LINKEDIN_RESERVED.sub(r"\\\1", text[last:]))
    return "".join(parts)


# ── Credential helpers ─────────────────────────────────────────────────────────


def get_configured_platforms(settings) -> list[str]:
    """Return platforms that have all required credentials set in settings."""
    configured = []
    if settings.meta_access_token and settings.meta_facebook_page_id:
        configured.append("facebook")
    if settings.meta_access_token and settings.meta_instagram_account_id:
        configured.append("instagram")
    from tools.linkedin_auth import has_linkedin_credentials

    if has_linkedin_credentials(settings) and settings.linkedin_organization_id:
        configured.append("linkedin")
    return configured


# ── Unified dispatcher ─────────────────────────────────────────────────────────


async def post_to_platform(
    platform: str,
    content: str,
    image_url: str | None,
    run_id: str,
    publish_mode: str,
) -> str:
    """Post to one platform. Returns external post_id.

    Raises:
        RuntimeError: on API-level failure in live mode.
        ValueError:   for unknown platform names.
    """
    if publish_mode == "shadow":
        return await shadow_post(platform, run_id)

    from config import get_settings

    s = get_settings()

    if platform == "facebook":
        return await live_post_facebook(
            content, image_url or "", s.meta_facebook_page_id, s.meta_access_token
        )
    if platform == "instagram":
        return await live_post_instagram(
            content,
            image_url or "",
            s.meta_instagram_account_id,
            s.meta_access_token,
            page_id=s.meta_facebook_page_id,
        )
    if platform == "linkedin":
        from tools.linkedin_auth import get_linkedin_access_token

        return await live_post_linkedin(
            content, image_url or "", s.linkedin_organization_id, await get_linkedin_access_token(s)
        )
    raise ValueError(f"Unknown platform: {platform!r}")
