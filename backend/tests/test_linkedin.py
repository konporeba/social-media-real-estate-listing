"""Unit tests for the LinkedIn versioned REST publisher — no network."""

from __future__ import annotations

import json
from unittest.mock import patch

import httpx
import pytest
from tools.social import _escape_linkedin_commentary, live_post_linkedin

SUPABASE = "https://proj.supabase.co"
IMAGE_URL = f"{SUPABASE}/storage/v1/object/public/images/x.jpg"
UPLOAD_URL = "https://www.linkedin.com/dms-uploads/abc"


def test_escape_reserved_characters() -> None:
    assert _escape_linkedin_commentary("Dom (120 m²) *nowy*") == r"Dom \(120 m²\) \*nowy\*"


def test_escape_keeps_hashtags_linked() -> None:
    assert (
        _escape_linkedin_commentary("Hiszpania #Nieruchomości #DP_RealEstate")
        == r"Hiszpania {hashtag|\#|Nieruchomości} {hashtag|\#|DP\_RealEstate}"
    )


def test_escape_lone_hash_and_email() -> None:
    assert _escape_linkedin_commentary("nr # 5, a@b.pl") == r"nr \# 5, a\@b.pl"


@pytest.mark.asyncio
async def test_live_post_linkedin_uses_rest_posts_api() -> None:
    calls: list[httpx.Request] = []

    def handler(req: httpx.Request) -> httpx.Response:
        calls.append(req)
        url = str(req.url)
        if url.endswith("/rest/images?action=initializeUpload"):
            return httpx.Response(
                200,
                json={"value": {"uploadUrl": UPLOAD_URL, "image": "urn:li:image:IMG1"}},
            )
        if url == IMAGE_URL:
            return httpx.Response(200, content=b"jpegbytes")
        if url == UPLOAD_URL:
            return httpx.Response(201)
        if url.endswith("/rest/posts"):
            return httpx.Response(201, headers={"x-restli-id": "urn:li:share:999"})
        return httpx.Response(404)

    real_client = httpx.AsyncClient

    def client_factory(*args, **kwargs):
        return real_client(*args, transport=httpx.MockTransport(handler), **kwargs)

    with (
        patch("config.get_settings") as mock_settings,
        patch("httpx.AsyncClient", side_effect=client_factory),
    ):
        mock_settings.return_value.linkedin_token_expiry = ""
        mock_settings.return_value.linkedin_refresh_token = ""
        mock_settings.return_value.linkedin_api_version = "202610"
        mock_settings.return_value.supabase_url = SUPABASE
        post_id = await live_post_linkedin("Dom (nowy) #Alicante", IMAGE_URL, "123", "tok")

    assert post_id == "urn:li:share:999"
    download, init, upload, post = calls
    assert init.headers["LinkedIn-Version"] == "202610"
    assert init.headers["Authorization"] == "Bearer tok"
    assert json.loads(init.content) == {
        "initializeUploadRequest": {"owner": "urn:li:organization:123"}
    }
    assert upload.content == b"jpegbytes"
    body = json.loads(post.content)
    assert body["author"] == "urn:li:organization:123"
    assert body["commentary"] == r"Dom \(nowy\) {hashtag|\#|Alicante}"
    assert body["content"]["media"]["id"] == "urn:li:image:IMG1"
    assert body["lifecycleState"] == "PUBLISHED"
    assert post.headers["LinkedIn-Version"] == "202610"


@pytest.mark.asyncio
async def test_live_post_linkedin_raises_on_post_error() -> None:
    def handler(req: httpx.Request) -> httpx.Response:
        url = str(req.url)
        if "initializeUpload" in url:
            return httpx.Response(
                200, json={"value": {"uploadUrl": UPLOAD_URL, "image": "urn:li:image:I"}}
            )
        if url in (IMAGE_URL, UPLOAD_URL):
            return httpx.Response(200, content=b"x")
        return httpx.Response(403, json={"message": "ACCESS_DENIED"})

    real_client = httpx.AsyncClient

    def client_factory(*args, **kwargs):
        return real_client(*args, transport=httpx.MockTransport(handler), **kwargs)

    with (
        patch("config.get_settings") as mock_settings,
        patch("httpx.AsyncClient", side_effect=client_factory),
    ):
        mock_settings.return_value.linkedin_token_expiry = ""
        mock_settings.return_value.linkedin_refresh_token = ""
        mock_settings.return_value.linkedin_api_version = "202610"
        mock_settings.return_value.supabase_url = SUPABASE
        with pytest.raises(RuntimeError, match="LinkedIn post error 403"):
            await live_post_linkedin("x", IMAGE_URL, "123", "tok")
