"""Langfuse tracing helpers. Everything here does nothing when Langfuse is off.

All phases of a run share one trace: its ID is derived from run_id, so writing on
Wednesday and publishing on Thursday line up even if the server restarted between.
Observations are only sent to Langfuse once they end, so none may stay open while
the pipeline waits for a reviewer.
"""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from typing import Any

import structlog
from log_setup import get_langfuse

log = structlog.get_logger()

TRACE_NAME = "pipeline_run"


def trace_id_for(run_id: str) -> str:
    """The Langfuse trace ID of a run. The same run_id always gives the same ID."""
    from langfuse import Langfuse

    return Langfuse.create_trace_id(seed=run_id)


def start_phase(run_id: str, name: str, **kwargs: Any) -> Any:
    """Open a top-level observation in the run's trace. The caller must end it."""
    lf = get_langfuse()
    if lf is None:
        return None
    try:
        from langfuse import propagate_attributes

        with propagate_attributes(trace_name=TRACE_NAME):
            return lf.start_observation(
                trace_context={"trace_id": trace_id_for(run_id)}, name=name, **kwargs
            )
    except Exception as exc:  # tracing must never stop a run
        log.warning("langfuse_phase_failed", run_id=run_id, error=str(exc))
        return None


@contextmanager
def child(parent: Any, **kwargs: Any) -> Iterator[Any]:
    """Observation nested under parent, ended however the block exits.

    An escaping exception marks it as ERROR with the message. Yields None when
    parent is None, so callers still check before updating it.
    """
    if parent is None:
        yield None
        return
    observation = parent.start_observation(**kwargs)
    try:
        yield observation
    except BaseException as exc:
        observation.update(level="ERROR", status_message=(str(exc) or type(exc).__name__)[:500])
        raise
    finally:
        observation.end()


def score_review(run_id: str, approved: bool, comment: str) -> None:
    """Attach the reviewer's decision to the run's trace.

    The fixed score_id means a later decision replaces an earlier one, for example
    when a scheduled run is cancelled and then rejected.
    """
    lf = get_langfuse()
    if lf is None:
        return
    try:
        lf.create_score(
            trace_id=trace_id_for(run_id),
            score_id=f"{run_id}-human_review",
            name="human_review",
            value=1.0 if approved else 0.0,
            comment=comment,
        )
    except Exception as exc:
        log.warning("langfuse_score_failed", run_id=run_id, error=str(exc))
