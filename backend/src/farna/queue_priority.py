"""Queue priority vocabulary for the run capacity queue.

One static integer priority per pipeline and per run: 0..9, lower runs sooner,
5 is the default ("Normal"). The number is the only stored value; display band
names are a presentation concern. This module is a dependency-free leaf so the
API, CRUD, reconciler, dispatch path and CLI apply layers validate through one
place.
"""

from __future__ import annotations

from typing import Any

QUEUE_PRIORITY_MIN = 0
QUEUE_PRIORITY_MAX = 9
QUEUE_PRIORITY_DEFAULT = 5

__all__ = [
    "QUEUE_PRIORITY_DEFAULT",
    "QUEUE_PRIORITY_MAX",
    "QUEUE_PRIORITY_MIN",
    "QueuePriorityError",
    "read_pipeline_queue_priority",
    "read_run_queue_priority",
    "validate_queue_priority",
]


class QueuePriorityError(ValueError):
    """A queue_priority value is missing or outside the 0..9 vocabulary."""


def validate_queue_priority(
    value: Any,
    *,
    field: str = "queue_priority",
    run_id: Any | None = None,
    pipeline_id: Any | None = None,
) -> int:
    """Return *value* when it is an int in 0..9, else raise :class:`QueuePriorityError`.

    The error names the run or pipeline and the field so a corrupt row surfaces
    loudly instead of being coerced to the default and ordered as normal.
    """
    if isinstance(value, bool) or not isinstance(value, int) or not (QUEUE_PRIORITY_MIN <= value <= QUEUE_PRIORITY_MAX):
        subject = "value"
        if run_id is not None:
            subject = f"run {run_id}"
        elif pipeline_id is not None:
            subject = f"pipeline {pipeline_id}"
        raise QueuePriorityError(f"{field} for {subject} must be an integer between {QUEUE_PRIORITY_MIN} and {QUEUE_PRIORITY_MAX}, got {value!r}")
    return value


def read_run_queue_priority(run: Any) -> int:
    """Read and validate ``run.queue_priority``; fail hard when absent or invalid."""
    run_id = getattr(run, "id", None)
    raw = getattr(run, "queue_priority", None)
    return validate_queue_priority(raw, field="queue_priority", run_id=run_id)


def read_pipeline_queue_priority(pipeline: Any) -> int:
    """Read and validate ``pipeline.queue_priority``; fail hard when absent or invalid."""
    pipeline_id = getattr(pipeline, "id", None)
    raw = getattr(pipeline, "queue_priority", None)
    return validate_queue_priority(raw, field="queue_priority", pipeline_id=pipeline_id)
