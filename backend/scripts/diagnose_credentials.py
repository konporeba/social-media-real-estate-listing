"""Diagnose live publishing credentials from *inside* the running container.

Run it where the app actually runs, so it reads the same process env the
publisher does — that is the whole point.  A token that works when you paste
it into a terminal on the host proves nothing if the container never picked
up the new .env:

    docker compose exec backend python scripts/diagnose_credentials.py

Read-only: it never posts.  It reports, per platform, whether the credential
currently loaded in memory can do what publishing needs.
"""

from __future__ import annotations

import asyncio
import os
import sys
import time
from datetime import UTC, datetime

import httpx

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from config import get_settings  # noqa: E402
from tools.linkedin_auth import refresh_access_token, refresh_configured  # noqa: E402
from tools.social import GRAPH_BASE, LINKEDIN_BASE, linkedin_headers  # noqa: E402

OK = "\033[32mOK  \033[0m"
BAD = "\033[31mFAIL\033[0m"
WARN = "\033[33mWARN\033[0m"


def fingerprint(secret: str) -> str:
    """Identify a token without printing it — enough to tell old from new."""
    if not secret:
        return "<empty>"
    return f"{secret[:6]}…{secret[-4:]} (len {len(secret)})"


async def check_meta(s) -> None:
    print("\n── Meta (Facebook + Instagram) " + "─" * 40)
    print(f"  token           : {fingerprint(s.meta_access_token)}")
    print(f"  page_id         : {s.meta_facebook_page_id or '<empty>'}")
    print(f"  ig_account_id   : {s.meta_instagram_account_id or '<empty>'}")

    if not s.meta_access_token:
        print(f"{BAD} META_ACCESS_TOKEN is empty in the running process.")
        return

    async with httpx.AsyncClient(timeout=20.0) as c:
        # 1. Is the token itself alive, and what is it?
        r = await c.get(
            f"{GRAPH_BASE}/debug_token",
            params={"input_token": s.meta_access_token, "access_token": s.meta_access_token},
        )
        if r.status_code != 200:
            print(f"{BAD} Token rejected outright: {r.status_code} {r.text[:200]}")
            print("     → The token is invalid or revoked. Generate a new System User token.")
            return
        d = r.json().get("data", {})
        if not d.get("is_valid"):
            print(f"{BAD} debug_token says is_valid=false: {d.get('error', {}).get('message')}")
            return
        expires = d.get("expires_at")
        print(
            f"{OK} Token valid. type={d.get('type')} app_id={d.get('app_id')} "
            f"expires_at={'never' if expires == 0 else expires}"
        )
        scopes = d.get("scopes", [])
        print(f"     scopes: {', '.join(scopes) or '<none>'}")
        for needed in (
            "pages_show_list",
            "pages_read_engagement",
            "pages_manage_posts",
            "instagram_basic",
            "instagram_content_publish",
        ):
            if needed not in scopes:
                print(f"{WARN} missing scope: {needed}")

        # 2. Which Pages can this token actually see? This is the crux of error #100.
        r = await c.get(
            f"{GRAPH_BASE}/me/accounts",
            params={"access_token": s.meta_access_token, "fields": "id,name"},
        )
        if r.status_code == 200:
            pages = r.json().get("data", [])
            if not pages:
                print(f"{BAD} Token can see ZERO Pages.")
                print("     → In Business Settings → Users → System Users → your user →")
                print("       Add Assets → Pages → select the Page → enable Full control.")
            else:
                print(f"{OK} Token can see {len(pages)} Page(s):")
                for p in pages:
                    hit = "  ← configured" if p["id"] == s.meta_facebook_page_id else ""
                    print(f"       {p['id']}  {p['name']}{hit}")
                if s.meta_facebook_page_id not in {p["id"] for p in pages}:
                    print(
                        f"{BAD} META_FACEBOOK_PAGE_ID={s.meta_facebook_page_id} is NOT in that "
                        "list — this is what causes error #100."
                    )
                    print(
                        "     → Either fix the ID (use one above) or assign that Page to the "
                        "System User."
                    )
        else:
            print(f"{WARN} /me/accounts failed: {r.status_code} {r.text[:200]}")

        # 3. The exact call the publisher makes.
        r = await c.get(
            f"{GRAPH_BASE}/{s.meta_facebook_page_id}",
            params={
                "fields": "access_token,name,instagram_business_account",
                "access_token": s.meta_access_token,
            },
        )
        if r.status_code != 200:
            print(
                f"{BAD} Page Access Token exchange (the failing call): "
                f"{r.status_code} {r.text[:250]}"
            )
            return
        body = r.json()
        if not body.get("access_token"):
            print(f"{BAD} Page node returned no access_token field.")
            return
        print(
            f"{OK} Page Access Token obtained for Page {body.get('name')!r} — "
            "Facebook publishing should work."
        )
        iba = body.get("instagram_business_account") or {}
        if iba.get("id"):
            print(f"{OK} Instagram Business Account linked: {iba['id']} — IG should work.")
        else:
            print(f"{BAD} No instagram_business_account on the Page.")
            print("     → Link the IG Business account to this Page; IG posts route through it.")


async def check_linkedin(s) -> None:
    print("\n── LinkedIn " + "─" * 55)
    print(f"  token           : {fingerprint(s.linkedin_access_token)}")
    print(f"  organization_id : {s.linkedin_organization_id or '<empty>'}")
    print(f"  token_expiry    : {s.linkedin_token_expiry or '<unset>'}")
    print(f"  refresh_token   : {fingerprint(s.linkedin_refresh_token)}")
    print(f"  client_id       : {s.linkedin_client_id or '<empty>'}")
    print(f"  client_secret   : {fingerprint(s.linkedin_client_secret)}")
    print(f"  refresh_expiry  : {s.linkedin_refresh_token_expiry or '<unset>'}")
    print(f"  api_version     : {s.linkedin_api_version}")

    token = s.linkedin_access_token
    if refresh_configured(s):
        # Read-only towards the page; it only mints a new access token.
        try:
            fresh = await refresh_access_token(s)
        except Exception as exc:
            print(f"{BAD} Automatic refresh failed: {exc}")
            print("     → Check LINKEDIN_CLIENT_ID / LINKEDIN_CLIENT_SECRET belong to the same")
            print("       app the refresh token was issued for, and that it has not expired.")
            if not token:
                return
            print(f"{WARN} Falling back to LINKEDIN_ACCESS_TOKEN for the checks below.")
        else:
            token = fresh.access_token
            days = (fresh.expires_at - time.time()) / 86400
            print(f"{OK} Automatic refresh works — new access token valid {days:.0f} days.")
            if fresh.refresh_token_expires_at:
                rt_date = datetime.fromtimestamp(fresh.refresh_token_expires_at, UTC).date()
                print(f"     LinkedIn says the refresh token expires on {rt_date.isoformat()}.")
                if s.linkedin_refresh_token_expiry != rt_date.isoformat():
                    print(
                        f"{WARN} Set LINKEDIN_REFRESH_TOKEN_EXPIRY={rt_date.isoformat()} "
                        "so the reminder email fires on time."
                    )
            elif not s.linkedin_refresh_token_expiry:
                print(
                    f"{WARN} LINKEDIN_REFRESH_TOKEN_EXPIRY is unset — no reminder email "
                    "will be sent before the refresh token lapses."
                )
    elif any((s.linkedin_refresh_token, s.linkedin_client_id, s.linkedin_client_secret)):
        print(
            f"{WARN} Automatic refresh needs all of LINKEDIN_REFRESH_TOKEN, "
            "LINKEDIN_CLIENT_ID and LINKEDIN_CLIENT_SECRET — using the static token."
        )

    if not token:
        print(f"{BAD} No LinkedIn token: set LINKEDIN_ACCESS_TOKEN or the refresh settings.")
        return

    headers = linkedin_headers(token, s.linkedin_api_version)
    org_urn = f"urn:li:organization:{s.linkedin_organization_id}"
    async with httpx.AsyncClient(timeout=20.0) as c:
        # Can the token act on behalf of the org?  This is the permission publishing
        # needs, and it doubles as the liveness check (401 = dead token).
        r = await c.get(
            f"{LINKEDIN_BASE}/organizationAcls",
            headers=headers,
            params={"q": "roleAssignee", "role": "ADMINISTRATOR", "state": "APPROVED"},
        )
        if r.status_code == 401:
            print(f"{BAD} 401 — token invalid/expired/revoked. {r.text[:200]}")
            print("     → Regenerate it for the app that has the Community Management API product:")
            print("       linkedin.com/developers/tools/oauth/token-generator, scopes")
            print("       w_organization_social + r_organization_social + rw_organization_admin.")
            print("       Tokens last 60 days — update LINKEDIN_TOKEN_EXPIRY too.")
            return
        if r.status_code == 426 or (r.status_code == 400 and "version" in r.text.lower()):
            print(
                f"{BAD} LinkedIn rejected LinkedIn-Version {s.linkedin_api_version!r}: "
                f"{r.text[:200]}"
            )
            print("     → Set LINKEDIN_API_VERSION to a recent YYYYMM value.")
            return
        if r.status_code == 403:
            print(
                f"{BAD} 403 — token lacks rw_organization_admin, or the app is not approved "
                f"for the Community Management API. {r.text[:200]}"
            )
            return
        if r.status_code != 200:
            print(f"{WARN} organizationAcls check inconclusive: {r.status_code} {r.text[:200]}")
            return

        orgs = [e.get("organization") for e in r.json().get("elements", [])]
        if not orgs:
            print(f"{BAD} Token is valid but administers no organizations — the member who")
            print("     generated it must be a Super admin or Content admin of the company page.")
        else:
            print(f"{OK} Token administers: {', '.join(orgs)}")
            if org_urn in orgs:
                print(f"{OK} Configured org {org_urn} found — LinkedIn publishing should work.")
            else:
                print(
                    f"{BAD} Configured org {org_urn} is not among them — "
                    "LINKEDIN_ORGANIZATION_ID is wrong."
                )


async def main() -> None:
    s = get_settings()
    print("=" * 78)
    print(f"Credential diagnosis — PUBLISH_MODE={s.publish_mode!r}")
    print("Values below are the ones the running process holds in memory.")
    print("=" * 78)
    if s.publish_mode != "live":
        print(f"{WARN} PUBLISH_MODE is not 'live' — publishing would be faked (shadow).")
    await check_meta(s)
    await check_linkedin(s)
    print()


if __name__ == "__main__":
    asyncio.run(main())
