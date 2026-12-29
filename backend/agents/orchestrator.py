"""Orchestrator: owns the run lifecycle and the state machine.

State machine
─────────────
  discovering → generating → validating → awaiting_review → publishing → completed
                                ↘              ↓  ↑                          ↘
                            regenerating    scheduled                     partial ──→ completed
                                ↘              ↓                              ↑
                              rejected     publishing              failed ──→ partial / completed

  awaiting_review → scheduled: approved (email link or in-app "Approve & Schedule"),
  publishing deferred to the Thursday 5 PM scheduler job.
  scheduled → awaiting_review: operator cancelled the schedule before publish.
  scheduled → publishing: the Thursday job, or a manual "Publish Now" override.

  any state → failed
"""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime
from typing import Any

import structlog
from budget import check_daily_budget
from tracing import score_edit, score_first_try, score_review, start_phase

log = structlog.get_logger()


# ── Background task helper ────────────────────────────────────────────────────


def _fire_and_forget(coro) -> asyncio.Task:
    """Schedule a coroutine as a background task, logging any unhandled exception."""
    task = asyncio.create_task(coro)

    def _on_done(t: asyncio.Task) -> None:
        if not t.cancelled() and t.exception():
            log.error("background_task_error", exc=str(t.exception()))

    task.add_done_callback(_on_done)
    return task


# ── Alert helpers (module-level so they're easy to mock in tests) ──────────────


async def _alert_failed(run_id: str, error: str) -> None:
    from tools.gmail import send_alert

    await send_alert(
        f"[Real Estate AI Agent] Run FAILED — {run_id[:8]}",
        f"Run {run_id} failed.\n\nError:\n{error}",
    )


async def _alert_partial(run_id: str, failed_platforms: list[str]) -> None:
    from tools.gmail import send_alert

    await send_alert(
        f"[Real Estate AI Agent] Run PARTIAL — {run_id[:8]}",
        f"Run {run_id} published to some platforms but not all.\n\n"
        f"Failed platforms: {', '.join(failed_platforms)}\n\n"
        "Use the retry-publish endpoint to re-attempt the failed platforms.",
    )


async def _alert_budget_exceeded(spent: float, cap: float) -> None:
    from tools.gmail import send_alert

    await send_alert(
        "[Real Estate AI Agent] Daily budget cap exceeded — run refused",
        f"A new run was refused because the daily cost cap was reached.\n\n"
        f"Spent today: ${spent:.4f}\n"
        f"Cap:         ${cap:.2f}\n\n"
        "Raise DAILY_COST_CAP_USD or wait until tomorrow (UTC midnight).",
    )


async def _alert_review_ready(
    run_id: str,
    property_title: str,
    property_url: str | None,
    drafts: dict[str, Any],
    image_url: str | None,
) -> None:
    from tools.gmail import send_review_ready

    await send_review_ready(
        run_id=run_id,
        property_title=property_title,
        property_url=property_url,
        drafts=drafts,
        image_url=image_url,
    )


# ── State machine ─────────────────────────────────────────────────────────────

VALID_TRANSITIONS: dict[str, frozenset[str]] = {
    "discovering": frozenset({"generating", "failed"}),
    "generating": frozenset({"validating", "failed"}),
    "validating": frozenset({"regenerating", "awaiting_review", "failed"}),
    "regenerating": frozenset({"validating", "awaiting_review", "rejected", "failed"}),
    "awaiting_review": frozenset({"publishing", "scheduled", "rejected", "failed"}),
    "scheduled": frozenset({"publishing", "awaiting_review"}),
    "publishing": frozenset({"completed", "partial", "failed"}),
    "completed": frozenset(),
    # retry-publish paths: partial fully succeeds → completed;
    # failed partially or fully succeeds → partial / completed
    "partial": frozenset({"completed"}),
    "rejected": frozenset(),
    "failed": frozenset({"partial", "completed"}),
}

TERMINAL_STATES = frozenset({"completed", "partial", "rejected", "failed"})


def validate_transition(current: str, target: str) -> None:
    """Raise ValueError if the transition from current → target is illegal."""
    allowed = VALID_TRANSITIONS.get(current, frozenset())
    if target not in allowed:
        raise ValueError(f"Invalid state transition: {current!r} → {target!r}")


# ── Exceptions ────────────────────────────────────────────────────────────────


class BudgetExceededError(Exception):
    def __init__(self, spent: float, cap: float) -> None:
        self.spent = spent
        self.cap = cap
        super().__init__(f"Daily budget exceeded: ${spent:.4f} spent of ${cap:.2f} cap")


class NotAwaitingReviewError(Exception):
    pass


class NotScheduledError(Exception):
    pass


class NotRetriableError(Exception):
    pass


# ── Orchestrator ──────────────────────────────────────────────────────────────


_OUTCOME_UNSET = object()  # sentinel: review not yet submitted


class _ScheduledOutcome:
    """Review outcome: approved, but defer publishing to the Thursday 5 PM job."""

    __slots__ = ("posts",)

    def __init__(self, posts: dict) -> None:
        self.posts = posts


class Orchestrator:
    def __init__(self, hub: Any) -> None:
        self.hub = hub
        self._review_events: dict[str, asyncio.Event] = {}
        self._review_outcomes: dict[str, Any] = {}
        self._review_locks: dict[str, asyncio.Lock] = {}
        # run_id → open Langfuse observation of the phase that is running now
        self._traces: dict[str, Any] = {}

    # ── Public API ────────────────────────────────────────────────────────────

    async def start(self, triggered_by: str, property_url: str | None = None) -> str:
        """Check budget, create run row, start pipeline in background, return run_id."""
        within, spent, cap = await asyncio.to_thread(check_daily_budget)
        if not within:
            _fire_and_forget(_alert_budget_exceeded(spent, cap))
            raise BudgetExceededError(spent=spent, cap=cap)

        run_id = await asyncio.to_thread(self._db_create_run, triggered_by, property_url)
        log.info("run_started", run_id=run_id, triggered_by=triggered_by)

        self._lf_start_phase(
            run_id, "write_posts", {"triggered_by": triggered_by, "property_url": property_url}
        )
        _fire_and_forget(self._run_pipeline(run_id, property_url))
        return run_id

    async def resume(self, run_id: str, approved_posts: dict) -> None:
        """Signal the paused pipeline to continue with approved content."""
        if run_id not in self._review_events:
            # Server may have restarted — verify DB state then recover directly.
            # Locked so a concurrent reject/schedule call on the same run can't
            # race between the status check and the action.
            lock = self._review_locks.setdefault(run_id, asyncio.Lock())
            async with lock:
                run = await asyncio.to_thread(self._db_load_run, run_id)
                if run["status"] != "awaiting_review":
                    raise NotAwaitingReviewError(
                        f"Run {run_id} is not awaiting review (status: {run['status']!r})"
                    )
                score_review(run_id, True, "Approved by operator")
                _fire_and_forget(self.approve_and_publish(run_id, approved_posts))
            return

        lock = self._review_locks.setdefault(run_id, asyncio.Lock())
        async with lock:
            if run_id not in self._review_events:
                raise NotAwaitingReviewError(f"Run {run_id} review gate is no longer active")
            if self._review_outcomes.get(run_id, _OUTCOME_UNSET) is not _OUTCOME_UNSET:
                raise NotAwaitingReviewError(f"Run {run_id} review has already been submitted")
            score_review(run_id, True, "Approved by operator")
            self._review_outcomes[run_id] = approved_posts
            self._review_events[run_id].set()

    async def reject(self, run_id: str) -> None:
        """Signal the paused pipeline to abort."""
        if run_id not in self._review_events:
            # Server may have restarted — verify DB state then recover directly.
            lock = self._review_locks.setdefault(run_id, asyncio.Lock())
            async with lock:
                run = await asyncio.to_thread(self._db_load_run, run_id)
                if run["status"] != "awaiting_review":
                    raise NotAwaitingReviewError(
                        f"Run {run_id} is not awaiting review (status: {run['status']!r})"
                    )
                await self._transition(run_id, "rejected")
                score_review(run_id, False, "Rejected by operator")
                await self._emit(run_id, "orchestrator", "run_rejected", {})
                log.info("run_rejected_via_recovery", run_id=run_id)
            return

        lock = self._review_locks.setdefault(run_id, asyncio.Lock())
        async with lock:
            if run_id not in self._review_events:
                raise NotAwaitingReviewError(f"Run {run_id} review gate is no longer active")
            if self._review_outcomes.get(run_id, _OUTCOME_UNSET) is not _OUTCOME_UNSET:
                raise NotAwaitingReviewError(f"Run {run_id} review has already been submitted")
            score_review(run_id, False, "Rejected by operator")
            self._review_outcomes[run_id] = None
            self._review_events[run_id].set()

    async def schedule_for_later(self, run_id: str, approved_posts: dict | None = None) -> None:
        """Approve content but defer publishing to the Thursday 5 PM scheduler job.

        approved_posts=None means "use whatever content already exists" — the
        email-approval link has no per-platform editing UI, so it approves
        drafts as-is.
        """
        if run_id not in self._review_events:
            # Server may have restarted — verify DB state then recover directly.
            lock = self._review_locks.setdefault(run_id, asyncio.Lock())
            async with lock:
                run = await asyncio.to_thread(self._db_load_run, run_id)
                if run["status"] != "awaiting_review":
                    raise NotAwaitingReviewError(
                        f"Run {run_id} is not awaiting review (status: {run['status']!r})"
                    )
                posts = approved_posts
                if posts is None:
                    posts = await asyncio.to_thread(self._db_load_final_contents, run_id)
                await asyncio.to_thread(self._db_store_approved, run_id, posts)
                await self._transition(run_id, "scheduled")
                score_review(run_id, True, "Approved by operator — scheduled for later publish")
                await self._emit(run_id, "orchestrator", "run_scheduled", {})
                log.info("run_scheduled_via_recovery", run_id=run_id)
            return

        lock = self._review_locks.setdefault(run_id, asyncio.Lock())
        async with lock:
            if run_id not in self._review_events:
                raise NotAwaitingReviewError(f"Run {run_id} review gate is no longer active")
            if self._review_outcomes.get(run_id, _OUTCOME_UNSET) is not _OUTCOME_UNSET:
                raise NotAwaitingReviewError(f"Run {run_id} review has already been submitted")
            posts = approved_posts
            if posts is None:
                posts = await asyncio.to_thread(self._db_load_final_contents, run_id)
            score_review(run_id, True, "Approved by operator — scheduled for later publish")
            self._review_outcomes[run_id] = _ScheduledOutcome(posts)
            self._review_events[run_id].set()

    async def publish_scheduled_run(self, run_id: str) -> None:
        """Publish a 'scheduled' run now — the Thursday 5 PM job or a manual override."""
        lock = self._review_locks.setdefault(run_id, asyncio.Lock())
        async with lock:
            run = await asyncio.to_thread(self._db_load_run, run_id)
            if run["status"] != "scheduled":
                raise NotScheduledError(
                    f"Run {run_id} is not scheduled (status: {run['status']!r})"
                )
            approved_posts = await asyncio.to_thread(self._db_load_approved_contents, run_id)
            _fire_and_forget(self.approve_and_publish(run_id, approved_posts))

    async def cancel_schedule(self, run_id: str) -> None:
        """Revert a 'scheduled' run back to 'awaiting_review' for re-edit/reject/re-approve."""
        lock = self._review_locks.setdefault(run_id, asyncio.Lock())
        async with lock:
            run = await asyncio.to_thread(self._db_load_run, run_id)
            if run["status"] != "scheduled":
                raise NotScheduledError(
                    f"Run {run_id} is not scheduled (status: {run['status']!r})"
                )
            await self._transition(run_id, "awaiting_review")
            await self._emit(run_id, "orchestrator", "schedule_cancelled", {})
            log.info("schedule_cancelled", run_id=run_id)

    async def retry_publish(self, run_id: str, platforms: list[str]) -> None:
        """Validate state, then start a background retry for the given platforms."""
        run = await asyncio.to_thread(self._db_load_run, run_id)
        if run["status"] not in ("partial", "failed"):
            raise NotRetriableError(
                f"Run {run_id} cannot be retried (status: {run['status']!r}). "
                "Only 'partial' or 'failed' runs are retriable."
            )
        _fire_and_forget(self._retry_pipeline(run_id, platforms))

    # ── Pipeline (background task) ────────────────────────────────────────────

    async def _run_pipeline(self, run_id: str, property_url: str | None) -> None:
        bound = log.bind(run_id=run_id)
        lf_trace = self._traces.get(run_id)
        try:
            # ── Discovery (Gate 8) ────────────────────────────────────────
            from agents.discovery import DiscoveryAgent

            if property_url:
                await self._emit(run_id, "discovery", "url_provided", {"url": property_url})
            else:
                discovery = DiscoveryAgent(
                    run_id=run_id,
                    emit=self._emit,
                    logger=log.bind(run_id=run_id),
                    lf_trace=lf_trace,
                )
                result = await discovery.run()
                property_url = result["property_url"]
                await asyncio.to_thread(self._db_set_property_url, run_id, property_url)

            await self._transition(run_id, "generating")

            # ── Content generation (Gate 9) ──────────────────────────────
            from agents.content import ContentAgent

            content = ContentAgent(
                run_id=run_id,
                emit=self._emit,
                logger=log.bind(run_id=run_id),
                lf_trace=lf_trace,
            )
            content_result = await content.run(property_url=property_url)
            property_data = content_result["property_data"]
            image_url = content_result["image_url"]
            drafts = content_result["drafts"]

            if property_data.title:
                await asyncio.to_thread(self._db_set_property_title, run_id, property_data.title)

            await self._transition(run_id, "validating")

            # ── Validation + regeneration loop (Gate 10) ──────────────────
            from agents.validation import ValidationAgent

            MAX_REGEN = 2
            for attempt in range(MAX_REGEN + 1):
                validator = ValidationAgent(
                    run_id=run_id,
                    emit=self._emit,
                    logger=log.bind(run_id=run_id),
                    lf_trace=lf_trace,
                )
                v_result = await validator.run(property_data=property_data, drafts=drafts)
                if attempt == 0:
                    score_first_try(run_id, v_result.passed, v_result.errors)

                if v_result.passed:
                    break

                if attempt < MAX_REGEN:
                    await self._emit(
                        run_id,
                        "validation",
                        "retry_attempted",
                        {"attempt": attempt + 1, "errors": v_result.errors},
                    )
                    await self._transition(run_id, "regenerating")

                    regen = ContentAgent(
                        run_id=run_id,
                        emit=self._emit,
                        logger=log.bind(run_id=run_id),
                        lf_trace=lf_trace,
                    )
                    regen_result = await regen.run(
                        property_url=property_url,
                        existing_data=property_data,
                        image_url=image_url,
                        validation_feedback=v_result.errors,
                        attempt=attempt + 1,
                    )
                    drafts = regen_result["drafts"]
                    await self._transition(run_id, "validating")
                else:
                    await self._emit(
                        run_id,
                        "validation",
                        "validation_max_retries",
                        {"warnings": v_result.errors},
                    )

            await self._transition(run_id, "awaiting_review")

            # ── Notify reviewer by email ──────────────────────────────────
            await self._emit(run_id, "orchestrator", "review_email_sent", {})
            _fire_and_forget(
                _alert_review_ready(
                    run_id=run_id,
                    property_title=property_data.title or "",
                    property_url=property_url,
                    drafts=drafts,
                    image_url=image_url,
                )
            )

            # The wait below can last days; an open observation would be lost on restart
            self._lf_finalize_trace(run_id, "awaiting_review", {"property_url": property_url})

            # ── Human review gate ─────────────────────────────────────────
            review_event = asyncio.Event()
            self._review_events[run_id] = review_event
            await self._emit(run_id, "orchestrator", "awaiting_human_review", {})
            bound.info("waiting_for_review")
            await review_event.wait()

            outcome = self._review_outcomes.pop(run_id, None)

            if outcome is None:
                await self._transition(run_id, "rejected")
                await self._emit(run_id, "orchestrator", "run_rejected", {})
                bound.info("run_rejected")
                return

            if isinstance(outcome, _ScheduledOutcome):
                await asyncio.to_thread(self._db_store_approved, run_id, outcome.posts)
                await self._transition(run_id, "scheduled")
                await self._emit(run_id, "orchestrator", "run_scheduled", {})
                bound.info("run_scheduled")
                return

            # ── Store approved content ────────────────────────────────────
            lf_trace = self._lf_start_phase(run_id, "publish_posts", {"via": "review"})
            await asyncio.to_thread(self._db_store_approved, run_id, outcome)

            # ── Publishing ────────────────────────────────────────────────
            await self._transition(run_id, "publishing")

            from agents.publisher import PublisherAgent

            publisher = PublisherAgent(
                run_id=run_id,
                emit=self._emit,
                logger=log.bind(run_id=run_id),
                lf_trace=lf_trace,
            )
            pub_result = await publisher.run(property_url=property_url or "")

            effective = pub_result.effective_successes
            if pub_result.platforms_failed:
                if effective:
                    await self._transition(run_id, "partial")
                    await self._emit(
                        run_id,
                        "orchestrator",
                        "run_partial",
                        {
                            "failed": pub_result.platforms_failed,
                            "not_configured": pub_result.platforms_not_configured,
                        },
                    )
                    bound.warning("run_partial", failed=pub_result.platforms_failed)
                    self._lf_finalize_trace(
                        run_id,
                        "partial",
                        {
                            "property_url": property_url,
                            "succeeded": pub_result.platforms_succeeded,
                            "failed": pub_result.platforms_failed,
                        },
                    )
                    _fire_and_forget(_alert_partial(run_id, pub_result.platforms_failed))
                else:
                    msg = "All platforms failed: " + ", ".join(pub_result.platforms_failed)
                    await self._fail(run_id, msg)
                    bound.error("all_platforms_failed")
            else:
                await self._transition(run_id, "completed")
                await self._emit(
                    run_id,
                    "orchestrator",
                    "run_completed",
                    {"not_configured": pub_result.platforms_not_configured},
                )
                bound.info("run_completed")
                self._lf_finalize_trace(
                    run_id,
                    "completed",
                    {
                        "property_url": property_url,
                        "platforms": effective,
                        "not_configured": pub_result.platforms_not_configured,
                    },
                )

        except asyncio.CancelledError:
            pass
        except Exception as exc:
            bound.error("pipeline_error", error=str(exc))
            safe_error = str(exc)[:500]
            await self._fail(run_id, safe_error)
        finally:
            self._review_events.pop(run_id, None)
            self._review_locks.pop(run_id, None)
            self._review_outcomes.pop(run_id, None)
            self._lf_finalize_trace(run_id, "interrupted", {})

    async def approve_and_publish(self, run_id: str, approved_posts: dict) -> None:
        """Store approval, transition to publishing, and run the publisher.

        Used both when resuming after a server restart (run still 'awaiting_review'
        with a fresh HTTP approval) and when a 'scheduled' run is published — via
        the Thursday 5 PM job or a manual "Publish Now" override.
        """
        bound = log.bind(run_id=run_id)
        lf_trace = self._lf_start_phase(run_id, "publish_posts", {"via": "deferred"})
        try:
            run = await asyncio.to_thread(self._db_load_run, run_id)
            property_url = run.get("property_url") or ""

            await asyncio.to_thread(self._db_store_approved, run_id, approved_posts)
            await self._transition(run_id, "publishing")

            from agents.publisher import PublisherAgent

            publisher = PublisherAgent(
                run_id=run_id,
                emit=self._emit,
                logger=bound,
                lf_trace=lf_trace,
            )
            pub_result = await publisher.run(property_url=property_url)

            if pub_result.platforms_failed:
                if pub_result.effective_successes:
                    await self._transition(run_id, "partial")
                    await self._emit(
                        run_id,
                        "orchestrator",
                        "run_partial",
                        {
                            "failed": pub_result.platforms_failed,
                            "not_configured": pub_result.platforms_not_configured,
                        },
                    )
                    self._lf_finalize_trace(
                        run_id,
                        "partial",
                        {
                            "property_url": property_url,
                            "succeeded": pub_result.platforms_succeeded,
                            "failed": pub_result.platforms_failed,
                        },
                    )
                    _fire_and_forget(_alert_partial(run_id, pub_result.platforms_failed))
                else:
                    await self._fail(
                        run_id, "All platforms failed: " + ", ".join(pub_result.platforms_failed)
                    )
            else:
                await self._transition(run_id, "completed")
                await self._emit(
                    run_id,
                    "orchestrator",
                    "run_completed",
                    {"not_configured": pub_result.platforms_not_configured},
                )
                bound.info("run_completed_via_recovery")
                self._lf_finalize_trace(
                    run_id,
                    "completed",
                    {
                        "property_url": property_url,
                        "platforms": pub_result.effective_successes,
                        "not_configured": pub_result.platforms_not_configured,
                    },
                )
        except asyncio.CancelledError:
            pass
        except Exception as exc:
            bound.error("recovery_pipeline_error", error=str(exc))
            await self._fail(run_id, str(exc)[:500])
        finally:
            self._lf_finalize_trace(run_id, "interrupted", {})

    async def _retry_pipeline(self, run_id: str, platforms: list[str]) -> None:
        """Background retry: re-runs publisher for specified platforms only."""
        bound = log.bind(run_id=run_id)
        lf_trace = self._lf_start_phase(
            run_id, "publish_posts", {"via": "retry", "platforms": platforms}
        )
        try:
            run = await asyncio.to_thread(self._db_load_run, run_id)
            property_url = run.get("property_url") or ""
            current_status = run["status"]

            from agents.publisher import PublisherAgent

            publisher = PublisherAgent(
                run_id=run_id,
                emit=self._emit,
                logger=log.bind(run_id=run_id),
                lf_trace=lf_trace,
            )
            await publisher.run(
                property_url=property_url,
                platforms_to_attempt=platforms,
            )

            # Platforms with a succeeded attempt after the retry
            succeeded = await asyncio.to_thread(self._db_load_succeeded_platforms, run_id)
            approved = await asyncio.to_thread(self._db_load_approved_contents, run_id)

            from config import get_settings as _get_settings
            from tools.social import get_configured_platforms

            # Done = everything that was approved and can be posted has been posted.
            # Platforms the reviewer left out must not hold the run at 'partial'.
            expected = set(get_configured_platforms(_get_settings())) & set(approved)

            outcome = {"succeeded": sorted(succeeded)}
            if expected and expected <= succeeded:
                await self._transition(run_id, "completed")
                await asyncio.to_thread(self._db_clear_error, run_id)
                await self._emit(run_id, "orchestrator", "run_completed", {"via": "retry"})
                bound.info("retry_completed_fully")
                self._lf_finalize_trace(run_id, "completed", outcome)
            elif succeeded and current_status == "failed":
                await self._transition(run_id, "partial")
                await asyncio.to_thread(self._db_clear_error, run_id)
                bound.info("retry_partial", succeeded=sorted(succeeded))
                self._lf_finalize_trace(run_id, "partial", outcome)
            else:
                bound.warning("retry_no_improvement", succeeded=sorted(succeeded))
                self._lf_finalize_trace(run_id, "failed", outcome)

        except asyncio.CancelledError:
            pass
        except Exception as exc:
            bound.error("retry_pipeline_error", error=str(exc))
            self._lf_finalize_trace(run_id, "failed", {"error": str(exc)[:500]})
        finally:
            self._lf_finalize_trace(run_id, "interrupted", {})

    # ── State helpers ─────────────────────────────────────────────────────────

    async def _transition(self, run_id: str, new_status: str) -> None:
        """Validate, update DB, insert event row, broadcast to SSE."""
        await asyncio.to_thread(self._db_transition, run_id, new_status)
        await self.hub.broadcast(
            {
                "run_id": run_id,
                "agent": "orchestrator",
                "event_type": "state_transition",
                "payload": {"status": new_status},
                "timestamp": datetime.now(UTC).isoformat(),
            },
            run_id,
        )

    async def _emit(self, run_id: str, agent: str, event_type: str, payload: dict) -> None:
        """Persist a non-state event row and broadcast to SSE."""
        await asyncio.to_thread(self._db_insert_event, run_id, agent, event_type, payload)
        await self.hub.broadcast(
            {
                "run_id": run_id,
                "agent": agent,
                "event_type": event_type,
                "payload": payload,
                "timestamp": datetime.now(UTC).isoformat(),
            },
            run_id,
        )

    async def _fail(self, run_id: str, error: str) -> None:
        try:
            await asyncio.to_thread(self._db_fail, run_id, error)
            await self.hub.broadcast(
                {
                    "run_id": run_id,
                    "agent": "orchestrator",
                    "event_type": "run_failed",
                    "payload": {"error": error},
                    "timestamp": datetime.now(UTC).isoformat(),
                },
                run_id,
            )
            self._lf_finalize_trace(run_id, "failed", {"error": error})
            _fire_and_forget(_alert_failed(run_id, error))
        except Exception as fail_exc:
            log.error("_fail_handler_error", run_id=run_id, error=str(fail_exc))

    def _lf_start_phase(self, run_id: str, name: str, phase_input: dict) -> Any:
        """Open the Langfuse observation for the next phase of a run."""
        phase = start_phase(run_id, name, input=phase_input, metadata={"run_id": run_id})
        if phase is not None:
            self._traces[run_id] = phase
        return phase

    def _lf_finalize_trace(self, run_id: str, status: str, output: dict) -> None:
        """End the open phase with its status and output. No-op when none is open."""
        trace = self._traces.pop(run_id, None)
        if trace is None:
            return
        output["status"] = status
        trace.update(
            output=output,
            level={"failed": "ERROR", "interrupted": "WARNING"}.get(status, "DEFAULT"),
        )
        trace.end()

    # ── Sync DB helpers (called via asyncio.to_thread) ────────────────────────

    def _db_set_property_url(self, run_id: str, property_url: str) -> None:
        from db.client import get_client

        get_client().table("runs").update({"property_url": property_url}).eq("id", run_id).execute()

    def _db_set_property_title(self, run_id: str, title: str) -> None:
        from db.client import get_client

        get_client().table("runs").update({"property_title": title}).eq("id", run_id).execute()

    def _db_create_run(self, triggered_by: str, property_url: str | None) -> str:
        from db.client import get_client

        result = (
            get_client()
            .table("runs")
            .insert(
                {
                    "status": "discovering",
                    "triggered_by": triggered_by,
                    "property_url": property_url,
                }
            )
            .execute()
        )
        return result.data[0]["id"]

    def _db_transition(self, run_id: str, new_status: str) -> None:
        from db.client import get_client

        client = get_client()
        now = datetime.now(UTC).isoformat()

        # Read current status to validate the transition
        current = client.table("runs").select("status").eq("id", run_id).limit(1).execute()
        if not current.data:
            raise ValueError(f"Run {run_id} not found")
        current_status = current.data[0]["status"]
        validate_transition(current_status, new_status)

        update: dict = {"status": new_status, "updated_at": now}
        if new_status in TERMINAL_STATES:
            update["completed_at"] = now
        client.table("runs").update(update).eq("id", run_id).execute()

        client.table("run_events").insert(
            {
                "run_id": run_id,
                "agent": "orchestrator",
                "event_type": "state_transition",
                "payload": {"from": current_status, "to": new_status},
            }
        ).execute()

    def _db_insert_event(self, run_id: str, agent: str, event_type: str, payload: dict) -> None:
        from db.client import get_client

        get_client().table("run_events").insert(
            {
                "run_id": run_id,
                "agent": agent,
                "event_type": event_type,
                "payload": payload,
            }
        ).execute()

    def _db_fail(self, run_id: str, error: str) -> None:
        from db.client import get_client

        now = datetime.now(UTC).isoformat()
        client = get_client()
        client.table("runs").update(
            {
                "status": "failed",
                "error_message": error,
                "updated_at": now,
                "completed_at": now,
            }
        ).eq("id", run_id).execute()
        client.table("run_events").insert(
            {
                "run_id": run_id,
                "agent": "orchestrator",
                "event_type": "run_failed",
                "payload": {"error": error},
            }
        ).execute()

    def _db_load_run(self, run_id: str) -> dict:
        from db.client import get_client

        result = get_client().table("runs").select("*").eq("id", run_id).limit(1).execute()
        if not result.data:
            raise ValueError(f"Run {run_id} not found")
        return result.data[0]

    def _db_load_final_contents(self, run_id: str) -> dict[str, str]:
        """Read each platform's current final content (edited or generated) for a run."""
        from db.client import get_client

        drafts = (
            get_client()
            .table("draft_posts")
            .select("platform, edited_content, generated_content")
            .eq("run_id", run_id)
            .execute()
            .data
        )
        return {
            d["platform"]: d.get("edited_content") or d["generated_content"]
            for d in drafts
            if d.get("edited_content") or d.get("generated_content")
        }

    def _db_load_approved_contents(self, run_id: str) -> dict[str, str]:
        """Final content of the platforms the reviewer approved (approved_at set)."""
        from db.client import get_client

        drafts = (
            get_client()
            .table("draft_posts")
            .select("platform, final_content, approved_at")
            .eq("run_id", run_id)
            .execute()
            .data
        )
        return {
            d["platform"]: d["final_content"]
            for d in drafts
            if d.get("approved_at") and d.get("final_content")
        }

    def _db_clear_error(self, run_id: str) -> None:
        from db.client import get_client

        get_client().table("runs").update({"error_message": None}).eq("id", run_id).execute()

    def _db_load_succeeded_platforms(self, run_id: str) -> set[str]:
        """Platforms that have a succeeded publish_attempt for this run."""
        from db.client import get_client

        result = (
            get_client()
            .table("publish_attempts")
            .select("platform")
            .eq("run_id", run_id)
            .eq("status", "succeeded")
            .execute()
        )
        return {row["platform"] for row in result.data}

    def _db_store_approved(self, run_id: str, approved_posts: dict) -> None:
        """Upsert draft_posts with the human-approved content.

        approved_at is the durable record of the reviewer's choice: the publisher
        posts only drafts that have it. Platforms left out (missing or empty here)
        get it cleared first, so a choice made before a cancelled schedule does not
        linger.
        """
        from db.client import get_client

        from agents.publisher import PLATFORMS

        now = datetime.now(UTC).isoformat()
        client = get_client()

        left_out = [p for p in PLATFORMS if not approved_posts.get(p)]
        if left_out:
            client.table("draft_posts").update({"approved_at": None}).eq("run_id", run_id).in_(
                "platform", left_out
            ).execute()

        for platform, content in approved_posts.items():
            if not content:
                continue
            existing = (
                client.table("draft_posts")
                .select("id, generated_content")
                .eq("run_id", run_id)
                .eq("platform", platform)
                .limit(1)
                .execute()
            )
            if existing.data:
                client.table("draft_posts").update(
                    {"edited_content": content, "approved_at": now}
                ).eq("id", existing.data[0]["id"]).execute()
                # generated_content is never overwritten, so this compares with the AI's draft
                score_edit(run_id, platform, existing.data[0]["generated_content"], content)
            else:
                # Stub run: no Content Agent draft exists yet — insert directly
                client.table("draft_posts").insert(
                    {
                        "run_id": run_id,
                        "platform": platform,
                        "generated_content": content,
                        "approved_at": now,
                    }
                ).execute()
