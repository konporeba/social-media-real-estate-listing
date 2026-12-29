"""What Langfuse receives from a run, above all when something goes wrong.

Uses the real Langfuse SDK with an in-memory exporter, so only observations that
were actually ended count. Nothing is sent over the network.
"""

from __future__ import annotations

import asyncio
import json
from collections.abc import Iterator
from types import SimpleNamespace
from typing import Any
from unittest.mock import MagicMock, patch
from uuid import uuid4

import pytest
from agents.content import ContentAgent
from langfuse import Langfuse
from models import PropertyData
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter
from test_platform_choice import ALL, RUN, World, settle, world  # noqa: F401
from tracing import child, trace_id_for

APPROVED = {p: f"approved {p}" for p in ALL}
DRAFTS = {p: f"draft {p}" for p in ALL}


class Sent:
    """The observations and scores Langfuse was given."""

    def __init__(self) -> None:
        self._exporter = InMemorySpanExporter()
        self.client = Langfuse(
            public_key=f"pk-{uuid4()}",
            secret_key="sk-test",
            base_url="http://127.0.0.1:9",
            tracer_provider=TracerProvider(),
            span_exporter=self._exporter,
        )
        self.client.create_score = MagicMock()  # type: ignore[method-assign]

    def spans(self, name: str) -> list[Any]:
        self.client._resources.tracer_provider.force_flush()
        return [s for s in self._exporter.get_finished_spans() if s.name == name]

    def one(self, name: str) -> dict[str, Any]:
        (span,) = self.spans(name)
        prefix = "langfuse.observation."
        found = {k.removeprefix(prefix): v for k, v in span.attributes.items()}
        return {**found, "trace_id": format(span.context.trace_id, "032x")}

    @property
    def scores(self) -> list[dict[str, Any]]:
        return [c.kwargs for c in self.client.create_score.call_args_list]


@pytest.fixture
def sent() -> Iterator[Sent]:
    s = Sent()
    with patch("log_setup._langfuse", s.client):
        yield s


class FakeClaude:
    """Stands in for anthropic.Anthropic."""

    def __init__(self) -> None:
        self.error: Exception | None = None
        self.drafts: dict[str, str] = dict(DRAFTS)

    def __call__(self, **_: Any) -> SimpleNamespace:
        return SimpleNamespace(messages=SimpleNamespace(create=self._create))

    def _create(self, **_: Any) -> SimpleNamespace:
        if self.error:
            raise self.error
        return SimpleNamespace(
            content=[SimpleNamespace(type="tool_use", input=self.drafts)],
            stop_reason="tool_use",
            model="claude-sonnet-4-6",
            usage=SimpleNamespace(
                input_tokens=400,
                output_tokens=1200,
                cache_read_input_tokens=None,  # the API may send null
                cache_creation_input_tokens=1500,
            ),
        )


@pytest.fixture
def claude() -> Iterator[FakeClaude]:
    fake = FakeClaude()

    async def extract(url: str) -> PropertyData:
        return PropertyData(url=url, title="Flat")

    with (
        patch("anthropic.Anthropic", fake),
        patch("tools.browser_client.extract_property", extract),
        patch.object(ContentAgent, "_load_prompt", lambda *_: ("system", "v1")),
        patch.object(ContentAgent, "_save_drafts", lambda *_: None),
        patch("agents.orchestrator.Orchestrator._db_set_property_title", lambda *_: None),
        patch("agents.orchestrator.Orchestrator._db_create_run", lambda *_: RUN),
        patch("agents.orchestrator.check_daily_budget", lambda: (True, 0.0, 5.0)),
        patch("agents.orchestrator.Orchestrator._db_fail", lambda *_: None),
        patch("agents.validation._validate_post", lambda *_: ([], [])),
    ):
        yield fake


async def start_and_reach_review(world: World) -> Any:  # noqa: F811
    world.db.tables["runs"][0]["status"] = "discovering"
    orch = world.orchestrator()
    await orch.start("manual", "https://example.com/p")
    async with asyncio.timeout(5):
        while RUN not in orch._review_events:
            await asyncio.sleep(0.01)
    return orch


# ── Waiting for review ─────────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_writing_phase_is_sent_before_the_review(
    world: World,  # noqa: F811
    sent: Sent,
    claude: FakeClaude,
) -> None:
    orch = await start_and_reach_review(world)

    phase = sent.one("write_posts")
    assert json.loads(phase["output"])["status"] == "awaiting_review"
    assert phase["trace_id"] == trace_id_for(RUN)
    assert orch._traces == {}

    await orch.reject(RUN)
    await settle()
    assert [(s["value"], s["trace_id"]) for s in sent.scores] == [(0.0, trace_id_for(RUN))]


@pytest.mark.asyncio
async def test_wednesday_and_thursday_share_a_trace_across_a_restart(
    world: World,  # noqa: F811
    sent: Sent,
    claude: FakeClaude,
) -> None:
    orch = await start_and_reach_review(world)
    await orch.schedule_for_later(RUN, dict(APPROVED))
    await settle()
    await world.orchestrator().publish_scheduled_run(RUN)
    await settle()

    assert world.db.status == "completed"
    assert json.loads(sent.one("publish_posts")["output"])["status"] == "completed"
    names = ("write_posts", "claude_generate_posts", "publish_posts", "publishing")
    assert {sent.one(n)["trace_id"] for n in names} == {trace_id_for(RUN)}


@pytest.mark.asyncio
async def test_direct_approval_traces_publishing(
    world: World,  # noqa: F811
    sent: Sent,
    claude: FakeClaude,
) -> None:
    orch = await start_and_reach_review(world)
    await orch.resume(RUN, dict(APPROVED))
    await settle()

    assert json.loads(sent.one("publish_posts")["output"])["status"] == "completed"
    assert [s["value"] for s in sent.scores] == [1.0]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("action", "value"), [("resume", 1.0), ("schedule_for_later", 1.0), ("reject", 0.0)]
)
async def test_decision_after_a_restart_is_scored(
    world: World,  # noqa: F811
    sent: Sent,
    action: str,
    value: float,
) -> None:
    args = [] if action == "reject" else [dict(APPROVED)]
    await getattr(world.orchestrator(), action)(RUN, *args)
    await settle()

    assert [(s["value"], s["trace_id"]) for s in sent.scores] == [(value, trace_id_for(RUN))]


@pytest.mark.asyncio
async def test_later_decision_replaces_the_earlier_score(
    world: World,  # noqa: F811
    sent: Sent,
) -> None:
    orch = world.orchestrator()
    await orch.schedule_for_later(RUN, dict(APPROVED))
    await orch.cancel_schedule(RUN)
    await orch.reject(RUN)

    assert [s["value"] for s in sent.scores] == [1.0, 0.0]
    assert len({s["score_id"] for s in sent.scores}) == 1


@pytest.mark.asyncio
async def test_failed_publish_and_its_retry_are_both_traced(
    world: World,  # noqa: F811
    sent: Sent,
) -> None:
    world.broken = {"linkedin"}
    orch = world.orchestrator()
    await orch.resume(RUN, dict(APPROVED))
    await settle()
    world.broken = set()
    await orch.retry_publish(RUN, ["linkedin"])
    await settle()

    phases = sent.spans("publish_posts")
    outputs = [json.loads(p.attributes["langfuse.observation.output"]) for p in phases]
    assert [o["status"] for o in outputs] == ["partial", "completed"]
    assert outputs[0]["failed"] == ["linkedin"]
    assert len({p.context.trace_id for p in phases}) == 1


# ── Claude call ────────────────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_failed_claude_call_keeps_its_prompt_and_error(
    world: World,  # noqa: F811
    sent: Sent,
    claude: FakeClaude,
) -> None:
    claude.error = RuntimeError("529 overloaded")
    world.db.tables["runs"][0]["status"] = "discovering"
    await world.orchestrator().start("manual", "https://example.com/p")
    await settle()

    call = sent.one("claude_generate_posts")
    assert (call["level"], call["status_message"]) == ("ERROR", "529 overloaded")
    assert "Flat" in call["input"]
    assert sent.one("content_generation")["level"] == "ERROR"
    assert sent.one("write_posts")["level"] == "ERROR"


@pytest.mark.asyncio
async def test_cache_tokens_count_as_usage(
    world: World,  # noqa: F811
    sent: Sent,
    claude: FakeClaude,
) -> None:
    orch = await start_and_reach_review(world)
    await orch.reject(RUN)
    await settle()

    assert json.loads(sent.one("claude_generate_posts")["usage_details"]) == {
        "input": 400,
        "output": 1200,
        "cache_read_input_tokens": 0,
        "cache_creation_input_tokens": 1500,
    }


@pytest.mark.asyncio
async def test_unusable_claude_answer_still_shows_its_tokens(
    world: World,  # noqa: F811
    sent: Sent,
    claude: FakeClaude,
) -> None:
    claude.drafts = {"facebook": "only one"}
    world.db.tables["runs"][0]["status"] = "discovering"
    await world.orchestrator().start("manual", "https://example.com/p")
    await settle()

    call = sent.one("claude_generate_posts")
    assert call["level"] == "ERROR"
    assert json.loads(call["usage_details"])["output"] == 1200


# ── Langfuse off or unreachable ────────────────────────────────────────────────


def test_child_without_a_parent_does_nothing() -> None:
    with child(None, name="x") as observation:
        assert observation is None


@pytest.mark.asyncio
async def test_run_survives_a_broken_langfuse(
    world: World,  # noqa: F811
    claude: FakeClaude,
) -> None:
    broken = MagicMock()
    broken.start_observation.side_effect = RuntimeError("no")
    broken.create_score.side_effect = RuntimeError("no")
    with patch("log_setup._langfuse", broken):
        orch = await start_and_reach_review(world)
        await orch.resume(RUN, dict(APPROVED))
        await settle()
    assert world.db.status == "completed"
