"""A platform the reviewer left out must never be published, on any path.

Runs the real Orchestrator and PublisherAgent against a small in-memory stand-in
for Supabase. Only the final call to the social platform is replaced.
"""

from __future__ import annotations

import asyncio
from collections.abc import Iterator
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from agents.orchestrator import Orchestrator

RUN = "run-1"
ALL = ["facebook", "instagram", "linkedin"]
WITHOUT_IG = {"facebook": "approved fb", "instagram": "", "linkedin": "approved li"}


# ── In-memory Supabase ─────────────────────────────────────────────────────────


class FakeQuery:
    def __init__(self, rows: list[dict], is_drafts: bool) -> None:
        self.rows, self.is_drafts = rows, is_drafts
        self.filters: list[Any] = []
        self.op, self.data = "select", {}

    def select(self, *_: Any, **__: Any) -> FakeQuery:
        return self

    def limit(self, _: int) -> FakeQuery:
        return self

    def eq(self, key: str, value: Any) -> FakeQuery:
        self.filters.append(lambda r: r.get(key) == value)
        return self

    def in_(self, key: str, values: list) -> FakeQuery:
        self.filters.append(lambda r: r.get(key) in values)
        return self

    def update(self, data: dict) -> FakeQuery:
        self.op, self.data = "update", data
        return self

    def insert(self, data: dict) -> FakeQuery:
        self.op, self.data = "insert", data
        return self

    def execute(self) -> SimpleNamespace:
        if self.op == "insert":
            row = {"id": f"id-{len(self.rows)}", **self.data}
            self.rows.append(row)
            return SimpleNamespace(data=[row])
        hits = [r for r in self.rows if all(f(r) for f in self.filters)]
        if self.op == "update":
            for row in hits:
                row.update(self.data)
        if self.is_drafts:  # final_content is a generated column in Postgres
            hits = [
                {**r, "final_content": r.get("edited_content") or r["generated_content"]}
                for r in hits
            ]
        return SimpleNamespace(data=[dict(r) for r in hits])


class FakeDb:
    def __init__(self, status: str) -> None:
        self.tables: dict[str, list[dict]] = {
            "runs": [{"id": RUN, "status": status, "property_url": "https://example.com/p"}],
            "draft_posts": [
                {
                    "id": f"draft-{p}",
                    "run_id": RUN,
                    "platform": p,
                    "generated_content": f"generated {p}",
                    "edited_content": None,
                    "image_url": "https://example.com/i.jpg",
                    "approved_at": None,
                }
                for p in ALL
            ],
        }

    def table(self, name: str) -> FakeQuery:
        return FakeQuery(self.tables.setdefault(name, []), name == "draft_posts")

    @property
    def status(self) -> str:
        return self.tables["runs"][0]["status"]

    def events(self, event_type: str) -> list[dict]:
        return [
            e["payload"] for e in self.tables.get("run_events", []) if e["event_type"] == event_type
        ]


class World:
    """One run in the database, plus a record of what reached the platforms."""

    def __init__(self) -> None:
        self.db = FakeDb("awaiting_review")
        self.posted: dict[str, str] = {}
        self.broken: set[str] = set()
        self.configured = list(ALL)

    def orchestrator(self) -> Orchestrator:
        """A new one has no in-memory review state, like after a server restart."""
        return Orchestrator(SimpleNamespace(broadcast=AsyncMock()))

    async def post(self, platform: str, content: str, **_: Any) -> str:
        if platform in self.broken:
            raise RuntimeError("platform is down")
        assert platform not in self.posted, f"{platform} was posted twice"
        self.posted[platform] = content
        return f"post-{platform}"


@pytest.fixture
def world() -> Iterator[World]:
    w = World()
    alert = AsyncMock()
    with (
        patch("db.client.get_client", lambda: w.db),
        patch("tools.social.get_configured_platforms", lambda _: w.configured),
        patch("tools.social.post_to_platform", w.post),
        patch("agents.orchestrator._alert_failed", alert),
        patch("agents.orchestrator._alert_partial", alert),
        patch("agents.orchestrator._alert_review_ready", alert),
    ):
        yield w


async def settle() -> None:
    """Wait for the orchestrator's background tasks."""
    while pending := asyncio.all_tasks() - {asyncio.current_task()}:
        await asyncio.wait_for(asyncio.gather(*pending), timeout=5)


# ── First approval ─────────────────────────────────────────────────────────────


@pytest.mark.asyncio
@pytest.mark.parametrize("then_publish_scheduled", [False, True])
async def test_running_pipeline_leaves_platform_out(
    world: World, then_publish_scheduled: bool
) -> None:
    """The normal path: the pipeline is paused at the review gate."""
    world.db.tables["runs"][0]["status"] = "discovering"
    content = MagicMock()
    content.return_value.run = AsyncMock(
        return_value={"property_data": MagicMock(title="T"), "image_url": None, "drafts": {}}
    )
    validation = MagicMock()
    validation.return_value.run = AsyncMock(return_value=SimpleNamespace(passed=True, errors={}))

    orch = world.orchestrator()
    with (
        patch("agents.content.ContentAgent", content),
        patch("agents.validation.ValidationAgent", validation),
    ):
        pipeline = asyncio.create_task(orch._run_pipeline(RUN, "https://example.com/p"))
        async with asyncio.timeout(5):
            while RUN not in orch._review_events:
                await asyncio.sleep(0.01)
        if then_publish_scheduled:
            await orch.schedule_for_later(RUN, dict(WITHOUT_IG))
        else:
            await orch.resume(RUN, dict(WITHOUT_IG))
        await pipeline
    if then_publish_scheduled:
        assert world.db.status == "scheduled"
        assert world.posted == {}
        await orch.publish_scheduled_run(RUN)
    await settle()

    assert world.posted == {"facebook": "approved fb", "linkedin": "approved li"}
    assert world.db.status == "completed"


@pytest.mark.asyncio
async def test_approve_after_restart_leaves_platform_out(world: World) -> None:
    await world.orchestrator().resume(RUN, dict(WITHOUT_IG))
    await settle()

    assert world.posted == {"facebook": "approved fb", "linkedin": "approved li"}
    assert world.db.status == "completed"
    assert world.db.events("platform_failed") == []
    assert world.db.events("platform_left_out") == [{"platform": "instagram"}]
    assert world.db.events("publishing_done")[0]["left_out"] == ["instagram"]


# ── Scheduling ─────────────────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_choice_survives_restart_between_schedule_and_publish(world: World) -> None:
    await world.orchestrator().schedule_for_later(RUN, dict(WITHOUT_IG))
    await world.orchestrator().publish_scheduled_run(RUN)
    await settle()

    assert world.posted == {"facebook": "approved fb", "linkedin": "approved li"}
    assert world.db.status == "completed"


@pytest.mark.asyncio
async def test_cancel_then_approve_a_different_choice(world: World) -> None:
    orch = world.orchestrator()
    await orch.schedule_for_later(RUN, dict(WITHOUT_IG))
    await orch.cancel_schedule(RUN)
    await orch.schedule_for_later(RUN, {"facebook": "", "instagram": "approved ig", "linkedin": ""})
    await orch.publish_scheduled_run(RUN)
    await settle()

    assert world.posted == {"instagram": "approved ig"}


@pytest.mark.asyncio
async def test_email_approval_publishes_every_draft(world: World) -> None:
    orch = world.orchestrator()
    await orch.schedule_for_later(RUN)
    await orch.publish_scheduled_run(RUN)
    await settle()

    assert world.posted == {p: f"generated {p}" for p in ALL}


# ── Retry (the dashboard always asks for all three platforms) ──────────────────


@pytest.mark.asyncio
async def test_retry_skips_left_out_platform_and_completes(world: World) -> None:
    orch = world.orchestrator()
    world.broken = {"linkedin"}
    await orch.resume(RUN, dict(WITHOUT_IG))
    await settle()
    assert world.db.status == "partial"

    world.broken = set()
    await orch.retry_publish(RUN, ALL)
    await settle()

    assert world.posted == {"facebook": "approved fb", "linkedin": "approved li"}
    assert world.db.status == "completed"


@pytest.mark.asyncio
async def test_retry_stays_partial_while_an_approved_platform_fails(world: World) -> None:
    orch = world.orchestrator()
    world.broken = {"linkedin"}
    await orch.resume(RUN, dict(WITHOUT_IG))
    await settle()
    await orch.retry_publish(RUN, ALL)
    await settle()

    assert world.db.status == "partial"


@pytest.mark.asyncio
async def test_retry_never_publishes_a_run_nobody_approved(world: World) -> None:
    """A run can fail with drafts saved, before anyone has reviewed them."""
    world.db.tables["runs"][0]["status"] = "failed"
    await world.orchestrator().retry_publish(RUN, ALL)
    await settle()

    assert world.posted == {}
    assert world.db.status == "failed"
