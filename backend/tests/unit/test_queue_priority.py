"""FAR-3739: shared queue-priority vocabulary and fail-hard readers."""

from __future__ import annotations

import uuid
from types import SimpleNamespace
from typing import Any

import pytest

from farna.queue_priority import (
    QUEUE_PRIORITY_DEFAULT,
    QUEUE_PRIORITY_MAX,
    QUEUE_PRIORITY_MIN,
    QueuePriorityError,
    read_pipeline_queue_priority,
    read_run_queue_priority,
    validate_queue_priority,
)


def test_priority_vocabulary_constants() -> None:
    assert QUEUE_PRIORITY_MIN == 0
    assert QUEUE_PRIORITY_MAX == 9
    assert QUEUE_PRIORITY_DEFAULT == 5


@pytest.mark.parametrize("value", [0, 1, 5, 9])
def test_validate_queue_priority_accepts_0_through_9(value: int) -> None:
    assert validate_queue_priority(value) == value


@pytest.mark.parametrize(
    "value",
    [-1, 10, 100, None, "5", 5.0, True, False],
    ids=["negative", "ten", "large", "none", "string", "float", "true", "false"],
)
def test_validate_queue_priority_rejects_out_of_range_and_non_int(value: Any) -> None:
    with pytest.raises(QueuePriorityError) as exc_info:
        validate_queue_priority(value)
    assert "must be an integer between 0 and 9" in str(exc_info.value)


def test_validate_queue_priority_names_the_source_row() -> None:
    run_id = uuid.uuid4()
    with pytest.raises(QueuePriorityError) as exc_info:
        validate_queue_priority(10, run_id=run_id)
    assert f"run {run_id}" in str(exc_info.value)
    pipeline_id = uuid.uuid4()
    with pytest.raises(QueuePriorityError) as exc_info:
        validate_queue_priority(-1, field="pipeline_priority", pipeline_id=pipeline_id)
    assert f"pipeline {pipeline_id}" in str(exc_info.value)
    assert "pipeline_priority" in str(exc_info.value)


def test_read_run_queue_priority_returns_stored_int() -> None:
    row = SimpleNamespace(id=uuid.uuid4(), queue_priority=2)
    assert read_run_queue_priority(row) == 2


def test_read_run_queue_priority_fails_hard_on_out_of_range() -> None:
    row = SimpleNamespace(id=uuid.uuid4(), queue_priority=10)
    with pytest.raises(QueuePriorityError):
        read_run_queue_priority(row)


def test_read_run_queue_priority_fails_hard_when_attribute_missing() -> None:
    row = SimpleNamespace(id=uuid.uuid4())
    with pytest.raises(QueuePriorityError):
        read_run_queue_priority(row)


def test_read_pipeline_queue_priority_returns_stored_int() -> None:
    pipeline = SimpleNamespace(id=uuid.uuid4(), queue_priority=0)
    assert read_pipeline_queue_priority(pipeline) == 0


def test_read_pipeline_queue_priority_fails_hard_on_out_of_range() -> None:
    pipeline = SimpleNamespace(id=uuid.uuid4(), queue_priority=-1)
    with pytest.raises(QueuePriorityError):
        read_pipeline_queue_priority(pipeline)


def test_read_pipeline_queue_priority_fails_hard_when_attribute_missing() -> None:
    pipeline = SimpleNamespace(id=uuid.uuid4())
    with pytest.raises(QueuePriorityError):
        read_pipeline_queue_priority(pipeline)
