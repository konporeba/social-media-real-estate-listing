"""Guards on the approval endpoints: email link secret and empty approvals."""

from __future__ import annotations

from collections.abc import Iterator
from unittest.mock import AsyncMock, MagicMock

import main
import pytest
from auth import limiter, verify_session
from config import MIN_APPROVAL_SECRET_LENGTH, Settings
from fastapi.testclient import TestClient
from tools.gmail import build_approval_token

GOOD_SECRET = "s" * MIN_APPROVAL_SECRET_LENGTH


@pytest.fixture
def orchestrator() -> MagicMock:
    return MagicMock(resume=AsyncMock(), schedule_for_later=AsyncMock())


@pytest.fixture
def client(orchestrator: MagicMock, monkeypatch: pytest.MonkeyPatch) -> Iterator[TestClient]:
    # No "with TestClient(...)": that would run startup and begin the scheduler.
    monkeypatch.setattr(main.app.state, "orchestrator", orchestrator, raising=False)
    monkeypatch.setattr(limiter, "enabled", False)
    monkeypatch.setitem(main.app.dependency_overrides, verify_session, lambda: {"role": "reviewer"})
    yield TestClient(main.app)


def use_secret(monkeypatch: pytest.MonkeyPatch, secret: str) -> None:
    settings = Settings(_env_file=None, email_approval_secret=secret)
    monkeypatch.setattr(main, "get_settings", lambda: settings)


@pytest.mark.parametrize("secret", ["", "7", "s" * (MIN_APPROVAL_SECRET_LENGTH - 1)])
def test_email_link_is_off_without_a_strong_secret(
    client: TestClient, orchestrator: MagicMock, monkeypatch: pytest.MonkeyPatch, secret: str
) -> None:
    """Even a token correctly signed with a weak secret must not approve anything."""
    use_secret(monkeypatch, secret)
    token = build_approval_token("run-1", secret)
    res = client.get("/approve", params={"run_id": "run-1", "token": token})
    assert res.status_code == 404
    orchestrator.schedule_for_later.assert_not_called()


def test_email_link_works_with_a_strong_secret(
    client: TestClient, orchestrator: MagicMock, monkeypatch: pytest.MonkeyPatch
) -> None:
    use_secret(monkeypatch, GOOD_SECRET)
    token = build_approval_token("run-1", GOOD_SECRET)
    res = client.get("/approve", params={"run_id": "run-1", "token": token})
    assert res.status_code == 200
    orchestrator.schedule_for_later.assert_awaited_once_with("run-1")


def test_email_link_rejects_a_wrong_token(
    client: TestClient, orchestrator: MagicMock, monkeypatch: pytest.MonkeyPatch
) -> None:
    use_secret(monkeypatch, GOOD_SECRET)
    res = client.get("/approve", params={"run_id": "run-1", "token": "nope"})
    assert res.status_code == 403
    orchestrator.schedule_for_later.assert_not_called()


@pytest.mark.parametrize("action", ["approve", "schedule"])
def test_approving_no_platform_is_refused(
    client: TestClient, orchestrator: MagicMock, action: str
) -> None:
    body = {"facebook": "", "instagram": "", "linkedin": ""}
    res = client.patch(f"/runs/run-1/{action}", json=body)
    assert res.status_code == 422
    orchestrator.resume.assert_not_called()
    orchestrator.schedule_for_later.assert_not_called()


def test_partial_approval_is_passed_on(client: TestClient, orchestrator: MagicMock) -> None:
    body = {"facebook": "fb", "instagram": "", "linkedin": ""}
    assert client.patch("/runs/run-1/approve", json=body).status_code == 202
    orchestrator.resume.assert_awaited_once_with("run-1", body)
