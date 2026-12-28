"""Unit coverage for the ``CheckSuiteRun`` model's pure surface (FAR-366).

The runner tests (``tests/unit/core/check_engine/test_execute_check_suite_run.py``)
drive ``CheckSuiteRun`` rows through SQLite, but they never exercise the model's
exported helpers directly: the state-transition table (``is_terminal`` /
``can_transition``), the two transition exception types, the sync
``transition_state`` helper (the async runner has its own counterpart), and the
canonical snapshot-signature helpers. This module pins those contracts with a
hand-rolled session double, so a change in the transition matrix or the
signature canonicalisation fails here rather than silently changing baseline
identity.
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime
from typing import Any

import pytest

from farna.db.models.check_suite_run import (
    CheckSuiteRun,
    CheckSuiteRunState,
    IllegalStateTransitionError,
    OptimisticLockError,
    can_transition,
    canonical_hash,
    compute_definition_checksum,
    compute_scenario_signature,
    is_terminal,
    transition_state,
)


class _ScalarResult:
    """Minimal stand-in for a SQLAlchemy ``CursorResult``."""

    def __init__(self, value: int | None) -> None:
        self._value = value

    def scalar_one_or_none(self) -> int | None:
        return self._value


class _RecordingSession:
    """Records the statements a transition issues and returns a fixed version."""

    def __init__(self, returned_version: int | None) -> None:
        self.returned_version = returned_version
        self.statements: list[Any] = []

    def execute(self, statement: Any) -> _ScalarResult:
        self.statements.append(statement)
        return _ScalarResult(self.returned_version)


def _suite_run(*, state: str = "pending", version: int = 0) -> CheckSuiteRun:
    return CheckSuiteRun(
        id=uuid.uuid4(),
        organisation_id=uuid.uuid4(),
        suite_id=uuid.uuid4(),
        dataset_id=uuid.uuid4(),
        definition_checksum="checksum",
        model_backend_id=uuid.uuid4(),
        state=state,
        version=version,
    )


# --------------------------------------------------------------------------- #
# State vocabulary and transition matrix                                      #
# --------------------------------------------------------------------------- #
def test_state_enum_values_are_the_wire_strings() -> None:
    assert CheckSuiteRunState.PENDING.value == "pending"
    assert CheckSuiteRunState.RUNNING.value == "running"
    assert CheckSuiteRunState.COMPLETED.value == "completed"
    assert CheckSuiteRunState.PARTIAL.value == "partial"
    assert CheckSuiteRunState.FAILED.value == "failed"
    assert CheckSuiteRunState.CANCELLED.value == "cancelled"


@pytest.mark.parametrize("state", ["completed", "partial", "failed", "cancelled"])
def test_is_terminal_accepts_plain_strings(state: str) -> None:
    assert is_terminal(state) is True


@pytest.mark.parametrize("state", ["pending", "running"])
def test_non_terminal_strings_are_not_terminal(state: str) -> None:
    assert is_terminal(state) is False


def test_is_terminal_accepts_the_enum_member() -> None:
    assert is_terminal(CheckSuiteRunState.COMPLETED) is True
    assert is_terminal(CheckSuiteRunState.RUNNING) is False


@pytest.mark.parametrize(
    ("current", "target"),
    [
        ("pending", "running"),
        ("pending", "cancelled"),
        ("running", "completed"),
        ("running", "partial"),
        ("running", "failed"),
        ("running", "cancelled"),
    ],
)
def test_legal_transitions_are_allowed_from_strings(current: str, target: str) -> None:
    assert can_transition(current, target) is True


@pytest.mark.parametrize(
    ("current", "target"),
    [
        ("pending", "completed"),
        ("completed", "running"),
        ("partial", "running"),
        ("failed", "completed"),
        ("cancelled", "pending"),
    ],
)
def test_illegal_transitions_are_rejected_from_strings(current: str, target: str) -> None:
    assert can_transition(current, target) is False


def test_can_transition_accepts_enum_members() -> None:
    assert can_transition(CheckSuiteRunState.RUNNING, CheckSuiteRunState.COMPLETED) is True
    assert can_transition(CheckSuiteRunState.COMPLETED, CheckSuiteRunState.RUNNING) is False


# --------------------------------------------------------------------------- #
# Exception contracts                                                         #
# --------------------------------------------------------------------------- #
def test_illegal_transition_error_carries_both_states() -> None:
    error = IllegalStateTransitionError("pending", "completed")

    assert isinstance(error, RuntimeError)
    assert error.current == "pending"
    assert error.target == "completed"
    assert "pending" in str(error)
    assert "completed" in str(error)


def test_optimistic_lock_error_carries_run_identity() -> None:
    run_id = uuid.uuid4()

    error = OptimisticLockError(run_id, 7)

    assert isinstance(error, RuntimeError)
    assert error.run_id == run_id
    assert error.expected_version == 7
    assert str(run_id) in str(error)


# --------------------------------------------------------------------------- #
# transition_state — sync, version-guarded helper                             #
# --------------------------------------------------------------------------- #
def test_transition_state_rejects_an_unpersisted_run() -> None:
    run = _suite_run()
    run.id = None

    with pytest.raises(ValueError, match="persisted CheckSuiteRun"):
        transition_state(_RecordingSession(1), run, CheckSuiteRunState.RUNNING)


def test_transition_state_rejects_an_illegal_edge_before_touching_the_db() -> None:
    run = _suite_run(state="pending")
    session = _RecordingSession(1)

    with pytest.raises(IllegalStateTransitionError):
        transition_state(session, run, "completed")

    assert not session.statements


def test_transition_state_moves_to_a_non_terminal_state() -> None:
    run = _suite_run(state="pending", version=3)
    session = _RecordingSession(4)

    returned = transition_state(session, run, CheckSuiteRunState.RUNNING)

    assert returned == 4
    assert run.state == "running"
    assert run.version == 4
    assert run.completed_at is None
    assert len(session.statements) == 1


def test_transition_state_accepts_a_string_target() -> None:
    run = _suite_run(state="pending", version=0)

    returned = transition_state(_RecordingSession(1), run, "running")

    assert returned == 1
    assert run.state == "running"


def test_terminal_transition_stamps_the_supplied_completion_time() -> None:
    run = _suite_run(state="running", version=2)
    completed_at = datetime(2026, 1, 2, 3, 4, 5, tzinfo=UTC)

    returned = transition_state(_RecordingSession(3), run, CheckSuiteRunState.COMPLETED, completed_at=completed_at)

    assert returned == 3
    assert run.state == "completed"
    assert run.completed_at == completed_at


def test_terminal_transition_defaults_completion_time_to_utc_now() -> None:
    run = _suite_run(state="running", version=2)

    transition_state(_RecordingSession(3), run, CheckSuiteRunState.FAILED)

    assert run.state == "failed"
    assert run.completed_at is not None
    assert run.completed_at.tzinfo is UTC


def test_transition_state_raises_when_the_version_guard_misses() -> None:
    run = _suite_run(state="running", version=5)

    with pytest.raises(OptimisticLockError) as caught:
        transition_state(_RecordingSession(None), run, CheckSuiteRunState.COMPLETED)

    assert caught.value.run_id == run.id
    assert caught.value.expected_version == 5
    # The in-memory row is untouched when the guarded UPDATE matches nothing.
    assert run.state == "running"
    assert run.version == 5


def test_transition_state_honours_an_explicit_expected_version() -> None:
    run = _suite_run(state="running", version=5)

    with pytest.raises(OptimisticLockError) as caught:
        transition_state(_RecordingSession(None), run, CheckSuiteRunState.COMPLETED, expected_version=9)

    assert caught.value.expected_version == 9


# --------------------------------------------------------------------------- #
# Canonical signature helpers                                                 #
# --------------------------------------------------------------------------- #
def test_canonical_hash_is_key_order_insensitive() -> None:
    first = canonical_hash({"a": 1, "b": 2})
    reordered = canonical_hash({"b": 2, "a": 1})

    assert first == reordered
    assert len(first) == 64


def test_canonical_hash_serialises_non_json_values_by_str() -> None:
    identifier = uuid.uuid4()

    hashed = canonical_hash({"id": identifier})

    assert hashed == canonical_hash({"id": str(identifier)})


def test_compute_scenario_signature_returns_none_for_none() -> None:
    assert compute_scenario_signature(None) is None


def test_compute_scenario_signature_returns_none_for_an_empty_mapping() -> None:
    assert compute_scenario_signature({}) is None


def test_compute_scenario_signature_is_deterministic() -> None:
    first = compute_scenario_signature({"tier": "gold", "region": "eu"})
    reordered = compute_scenario_signature({"region": "eu", "tier": "gold"})

    assert first is not None
    assert first == reordered


def test_compute_scenario_signature_changes_with_the_inputs() -> None:
    gold = compute_scenario_signature({"tier": "gold"})
    silver = compute_scenario_signature({"tier": "silver"})

    assert gold != silver


def test_compute_definition_checksum_ignores_definition_order() -> None:
    first = {
        "id": uuid.UUID("00000000-0000-0000-0000-000000000001"),
        "check_type": "exact_match",
        "config_json": {"expected": "yes"},
    }
    second = {
        "id": uuid.UUID("00000000-0000-0000-0000-000000000002"),
        "check_type": "contains",
        "config_json": {"needle": "ok"},
    }

    forward = compute_definition_checksum([first, second])
    backward = compute_definition_checksum([second, first])

    assert forward == backward


def test_compute_definition_checksum_changes_with_the_config() -> None:
    base = {
        "id": uuid.UUID("00000000-0000-0000-0000-000000000001"),
        "check_type": "exact_match",
        "config_json": {"expected": "yes"},
    }
    changed = {**base, "config_json": {"expected": "no"}}

    assert compute_definition_checksum([base]) != compute_definition_checksum([changed])
