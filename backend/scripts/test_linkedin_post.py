"""Publish one real test post to the LinkedIn company page, then delete it.

Exercises the exact code path the publisher uses (image upload + /rest/posts),
with a generated image instead of one from Supabase Storage, so it needs only
the LINKEDIN_* values in .env:

    # inside the running container
    docker compose exec backend python scripts/test_linkedin_post.py

    # or with just a .env, no stack running (from the repo root)
    docker run --rm -v "$PWD":/app -w /app/backend --env-file .env python:3.12-slim \
        sh -c "pip install -q -r requirements.txt && python scripts/test_linkedin_post.py"

Flags:
    --keep   leave the post up instead of deleting it (check it on the page)

THIS POSTS PUBLICLY to the configured organization page for a few seconds.
Run scripts/diagnose_credentials.py first.
"""

from __future__ import annotations

import argparse
import asyncio
import io
import os
import sys
from datetime import UTC, datetime
from urllib.parse import quote

import httpx

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from config import get_settings  # noqa: E402
from PIL import Image, ImageDraw  # noqa: E402
from tools.linkedin_auth import get_linkedin_access_token, has_linkedin_credentials  # noqa: E402
from tools.social import LINKEDIN_BASE, linkedin_headers, linkedin_publish  # noqa: E402


def make_test_image() -> bytes:
    img = Image.new("RGB", (1200, 627), (24, 64, 112))
    ImageDraw.Draw(img).text((40, 40), "LinkedIn API test", fill=(255, 255, 255))
    buf = io.BytesIO()
    img.save(buf, format="JPEG", quality=85)
    return buf.getvalue()


async def main(keep: bool) -> int:
    s = get_settings()
    if not (has_linkedin_credentials(s) and s.linkedin_organization_id):
        print("FAIL: set LINKEDIN_ORGANIZATION_ID and LINKEDIN_ACCESS_TOKEN (or refresh settings)")
        return 1
    try:
        token = await get_linkedin_access_token(s)  # same path the publisher uses
    except Exception as e:
        print(f"FAIL: could not obtain a LinkedIn access token: {e}")
        return 1

    stamp = datetime.now(UTC).strftime("%Y-%m-%d %H:%M UTC")
    text = f"Test publikacji (API) — {stamp}. Ten post zostanie usunięty. #test"
    print(
        f"Posting to urn:li:organization:{s.linkedin_organization_id} "
        f"(LinkedIn-Version {s.linkedin_api_version}) …"
    )

    async with httpx.AsyncClient(timeout=60.0) as client:
        try:
            post_urn = await linkedin_publish(
                client,
                text,
                make_test_image(),
                s.linkedin_organization_id,
                token,
                s.linkedin_api_version,
            )
        except RuntimeError as e:
            print(f"FAIL: {e}")
            return 1
        print(f"OK: published {post_urn}")
        print(f"    https://www.linkedin.com/feed/update/{post_urn}/")

        if keep:
            print("--keep given: post left up. Delete it from the company page when done.")
            return 0

        r = await client.delete(
            f"{LINKEDIN_BASE}/posts/{quote(post_urn, safe='')}",
            headers={
                **linkedin_headers(token, s.linkedin_api_version),
                "X-RestLi-Method": "DELETE",
            },
        )
        if r.status_code in (200, 204):
            print("OK: test post deleted.")
            return 0
        print(f"WARN: could not delete the test post ({r.status_code} {r.text[:200]}).")
        print("      Delete it manually from the company page.")
        return 0


if __name__ == "__main__":
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--keep", action="store_true", help="do not delete the test post")
    sys.exit(asyncio.run(main(ap.parse_args().keep)))
