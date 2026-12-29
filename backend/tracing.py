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


def _score(run_id: str, name: str, value: float, comment: str, data_type: str = "NUMERIC") -> None:
    """Attach a score to the run's trace. Scoring the same name again replaces it."""
    lf = get_langfuse()
    if lf is None:
        return
    try:
        lf.create_score(
            trace_id=trace_id_for(run_id),
            score_id=f"{run_id}-{name}",
            name=name,
            value=value,
            data_type=data_type,
            comment=comment,
        )
    except Exception as exc:
        log.warning("langfuse_score_failed", run_id=run_id, name=name, error=str(exc))


def score_review(run_id: str, approved: bool, comment: str) -> None:
    """The reviewer's decision. A later one replaces it, e.g. after a cancelled schedule."""
    _score(run_id, "human_review", 1.0 if approved else 0.0, comment)


def score_first_try(run_id: str, passed: bool, errors: dict[str, list[str]]) -> None:
    """Whether the first drafts passed validation without a rewrite."""
    problems = "; ".join(f"{p}: {', '.join(errs)}" for p, errs in errors.items() if errs)
    _score(
        run_id,
        "passed_first_try",
        1.0 if passed else 0.0,
        problems[:500] or "No validation errors",
        data_type="BOOLEAN",
    )


def score_edit(run_id: str, platform: str, generated: str, approved: str) -> None:
    """How much the reviewer changed a post: 0 = nothing, 1 = every word."""
    changed, total = word_edits(generated, approved)
    _score(
        run_id,
        f"edit_distance_{platform}",
        round(changed / total, 3) if total else 0.0,
        f"{changed} word edits, longer version has {total} words",
    )


def word_edits(before: str, after: str) -> tuple[int, int]:
    """Fewest word insertions, removals and swaps between two texts, and the longer length.

    Spacing and line breaks are ignored.
    """
    a, b = before.split(), after.split()
    row = list(range(len(b) + 1))
    for i, word in enumerate(a, 1):
        previous, row[0] = row[0], i
        for j, other in enumerate(b, 1):
            previous, row[j] = (
                row[j],
                min(row[j] + 1, row[j - 1] + 1, previous + (word != other)),
            )
    return row[-1], max(len(a), len(b))
