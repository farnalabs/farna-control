"""FAR-1854 / FAR-3152 / FAR-3162: an expired HITL review is RECORDED as
unanswered, exactly once, atomically.

``_terminalize_expired_hitl_reviews`` cancels the run and leaves the gate
``decision IS NULL``. Both pending surfaces fence undecided gates to actionable
run statuses, so the expired review vanished with no gate-level evidence. These
tests pin the recorder's contract without a database:

* an undecided gate on an expiry-cancelled run gets a ``hitl.review_expired``
  event whose payload says ``expired_undecided`` and carries ``decision: null``
  — never a fabricated verdict — PLUS the run-scoped ``hitl.gate_decided``
  evidence event (FAR-3152) that carries the ``expired_undecided`` outcome into
  the run's signed evidence pack;
* the selection predicate excludes gates that were already decided (the
  ``decision IS NULL`` guard) and runs that were not cancelled for expiry
  (the ``cancel_reason`` / ``error_code`` guard);
* FAR-3162: the claim marker and BOTH events are written in ONE transaction. The
  run-scoped evidence is claimed atomically on the claim row; a re-driven tick (or
  a concurrent invocation) records a gate AT MOST ONCE and a gate skipped as
  already recorded is not counted; and a failure of EITHER append rolls the whole
  thing back (the marker stays NULL and neither event is written), so a later tick
  retries and records both exactly once;
* an audit failure is logged under the dedicated key and never raised — the
  cancellation has already committed and must not be undone by its own record.
"""

from __future__ import annotations

import asyncio
import logging
import uuid
from collections.abc import Iterator
from contextlib import contextmanager
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from farna.core.audit_logger.labels import SYSTEM_ACTOR
from farna.core.hitl_manager import review_expiry
from farna.core.hitl_manager.evidence import RUN_EVIDENCE_EVENT_TYPE
from farna.core.hitl_manager.review_expiry import (
    EXPIRY_AUDIT_LOG_KEY,
    EXPIRY_EVENT_TYPE,
    EXPIRY_OUTCOME,
    record_review_expiry_outcomes,
)
from farna.db.models.run import CANCEL_REASON_HITL_REVIEW_EXPIRED

_ORG = uuid.uuid4()
_RUN = uuid.uuid4()
_CLAIM = uuid.uuid4()
_CLAIM_B = uuid.uuid4()
_GATE = "review-step"
_GATE_B = "review-other"
#: A fire-time briefing carrying a source node (FIX 5: node_id is derived from it).
_DEFAULT_CONTEXT: dict[str, Any] = {"source_node_id": "release-node"}


def _factory(rows: list[Any], claims: list[Any]) -> MagicMock:
    """A sessionmaker mock usable as ``async with factory() as s, s.begin():``.

    ``rows`` is what the gate SELECT returns (``.all()``); ``claims`` is the
    sequence of results the atomic claim UPDATE returns (``.first()``) — one per
    gate the recorder attempts, in order. A claimed gate yields ``(claim_id,)``; an
    already-recorded gate yields ``None``.
    """
    session = MagicMock()
    result = MagicMock()
    result.all.return_value = rows
    result.first.side_effect = claims
    session.execute = AsyncMock(return_value=result)
    begin_cm = MagicMock()
    begin_cm.__aenter__ = AsyncMock(return_value=session)
    begin_cm.__aexit__ = AsyncMock(return_value=False)
    session.begin.return_value = begin_cm
    session_cm = MagicMock()
    session_cm.__aenter__ = AsyncMock(return_value=session)
    session_cm.__aexit__ = AsyncMock(return_value=False)
    factory = MagicMock()
    factory.return_value = session_cm
    return factory


def _undecided_gate(
    *,
    claim_id: uuid.UUID = _CLAIM,
    review_id: str = _GATE,
    context: dict[str, Any] | None = _DEFAULT_CONTEXT,
    revision: str | None = "abc123",
) -> tuple[uuid.UUID, uuid.UUID, str, str, dict[str, Any], dict[str, Any] | None, str | None]:
    """The (claim, run, review_id, cancel_reason, gate_config, context, revision) row."""
    return (claim_id, _RUN, review_id, CANCEL_REASON_HITL_REVIEW_EXPIRED, {"label": "Release approval"}, context, revision)


@contextmanager
def _patches(append: AsyncMock) -> Iterator[None]:
    """Apply the RLS no-ops and the single append seam (both events go through it)."""
    with (
        patch("farna.db.background.set_rls_org", new=AsyncMock()),
        patch("farna.db.background.set_rls_execution_context", new=AsyncMock()),
        patch.object(review_expiry, "append_audit_event", append),
    ):
        yield


def _calls_for(append: AsyncMock, event_type: str) -> list[dict[str, Any]]:
    """The kwargs of every ``append_audit_event`` call carrying *event_type*."""
    return [call.kwargs for call in append.await_args_list if call.kwargs["event_type"] == event_type]


async def test_undecided_gate_records_both_expiry_and_run_evidence() -> None:
    """Two events, one transaction: gate-level expiry AND run-scoped evidence.

    The gate-level event records a MISSING decision rather than a verdict; the
    run-scoped ``hitl.gate_decided`` event carries the honest ``expired_undecided``
    outcome into the run's signed evidence pack (FAR-3152). Both are appended on
    the SAME session (the claim transaction), so the marker and both events commit
    together.
    """
    factory = _factory([_undecided_gate()], [(_CLAIM,)])
    append = AsyncMock(return_value=MagicMock())

    with _patches(append):
        recorded = await record_review_expiry_outcomes(factory, [(_RUN, _ORG)])

    assert recorded == 1
    assert append.await_count == 2

    # Both appends ride the SAME session — the one that ran the claim UPDATE.
    claim_session = factory.return_value.__aenter__.return_value
    assert append.await_args_list[0].args[0] is claim_session
    assert append.await_args_list[1].args[0] is claim_session

    # Gate-level expiry event (hitl_claim) — unchanged contract.
    gate_calls = _calls_for(append, EXPIRY_EVENT_TYPE)
    assert len(gate_calls) == 1
    gate = gate_calls[0]
    assert gate["org_id"] == _ORG
    assert gate["resource_type"] == "hitl_claim"
    assert gate["resource_id"] == _CLAIM
    assert gate["actor_user_id"] is None
    gate_payload = gate["payload_json"]
    assert gate_payload["pipeline_run_id"] == str(_RUN)
    assert gate_payload["node_id"] == _GATE
    assert gate_payload["outcome"] == EXPIRY_OUTCOME
    assert gate_payload["decision"] is None
    assert gate_payload["cancel_reason"] == CANCEL_REASON_HITL_REVIEW_EXPIRED
    assert gate_payload["summary"] == "HITL review expired unanswered; no verdict was recorded"
    assert gate_payload["actor"] == SYSTEM_ACTOR
    assert gate_payload["actor_source"] == "dispatcher_reconcile"

    # Run-scoped evidence event (run) — the one the run's evidence pack collects.
    run_calls = _calls_for(append, RUN_EVIDENCE_EVENT_TYPE)
    assert len(run_calls) == 1
    run = run_calls[0]
    assert run["org_id"] == _ORG
    assert run["resource_type"] == "run"
    assert run["resource_id"] == _RUN
    assert run["actor_user_id"] is None
    evidence = run["payload_json"]
    assert evidence["pipeline_run_id"] == str(_RUN)
    assert evidence["review_id"] == _GATE
    assert evidence["node_id"] == "release-node"
    assert evidence["gate_label"] == "Release approval"
    assert evidence["decision"] is None
    assert evidence["outcome"] == "expired_undecided"
    assert evidence["reason"] is None
    assert evidence["output_modified"] is False
    assert evidence["revision"] == "abc123"
    assert evidence["actor_account_id"] is None
    assert evidence["actor_display_name"] is None
    assert evidence["decided_at"] is None
    assert evidence["credential_class"] is None
    assert evidence["required_approvals"] == 1
    assert evidence["actor"] == SYSTEM_ACTOR
    assert evidence["actor_source"] == "dispatcher_reconcile"


async def test_expiry_evidence_reports_an_unknown_node_as_null() -> None:
    """FIX 5: without a fire-time briefing the run evidence has node_id null.

    The gate id is a synthetic handle, not a graph node, so it is never
    substituted for the node id.
    """
    factory = _factory([_undecided_gate(context=None, revision=None)], [(_CLAIM,)])
    append = AsyncMock(return_value=MagicMock())

    with _patches(append):
        await record_review_expiry_outcomes(factory, [(_RUN, _ORG)])

    evidence = _calls_for(append, RUN_EVIDENCE_EVENT_TYPE)[0]["payload_json"]
    assert evidence["node_id"] is None
    assert evidence["revision"] is None
    assert evidence["review_id"] == _GATE


def test_decided_gate_is_excluded_by_the_selection_predicate() -> None:
    """A gate decided before the sweep ran keeps its decision event.

    The exclusion is in the SQL selection (not a post-read filter), so a
    decided gate is never returned and therefore never re-labelled as expired.
    """
    stmt = review_expiry._expiry_gate_select(_ORG, [_RUN])
    sql = str(stmt)

    assert "hitl_claims.decision IS NULL" in sql
    # The run-marker re-verification: the sweep hands EVERY terminalised run id
    # here, so a non-expiry cancellation must be filtered out by predicate.
    assert "runs.cancel_reason" in sql
    assert "runs.error_code" in sql
    assert "hitl_claims.organisation_id" in sql
    assert "hitl_claims.run_id IN" in sql


def test_claim_update_is_the_atomic_once_only_guard() -> None:
    """FAR-3162: the claim is an ``UPDATE ... WHERE marker IS NULL RETURNING id``.

    A read-then-write existence check would race two concurrent invocations; the
    conditional UPDATE (with ``RETURNING``) is what makes the claim atomic. It
    re-verifies ``decision IS NULL`` ATOMICALLY (a gate decided between the read
    and this UPDATE is not recorded as expired) and scopes to the organisation.
    """
    sql = str(review_expiry._expiry_claim_update(_ORG, _CLAIM))

    assert "UPDATE hitl_claims" in sql
    assert "hitl_claims.expiry_evidence_recorded_at IS NULL" in sql
    assert "hitl_claims.decision IS NULL" in sql
    assert "hitl_claims.organisation_id" in sql
    assert "RETURNING hitl_claims.id" in sql


async def test_decided_gate_records_no_expiry_event() -> None:
    """When the selection returns nothing (a decided gate), no append happens."""
    factory = _factory([], [])
    append = AsyncMock(return_value=MagicMock())

    with _patches(append):
        recorded = await record_review_expiry_outcomes(factory, [(_RUN, _ORG)])

    assert recorded == 0
    append.assert_not_awaited()


async def test_second_invocation_for_the_same_run_records_nothing() -> None:
    """FAR-3162: a re-driven tick for an already-recorded gate writes nothing.

    The selection still returns the gate (its ``decision`` stays NULL), but the
    atomic claim UPDATE matches no row the second time, so neither event is
    appended and nothing is counted. Across two invocations the gate ends with
    EXACTLY ONE of each event.
    """
    factory = _factory([_undecided_gate()], [(_CLAIM,), None])
    append = AsyncMock(return_value=MagicMock())

    with _patches(append):
        first = await record_review_expiry_outcomes(factory, [(_RUN, _ORG)])
        second = await record_review_expiry_outcomes(factory, [(_RUN, _ORG)])

    assert first == 1
    assert second == 0
    assert len(_calls_for(append, EXPIRY_EVENT_TYPE)) == 1
    assert len(_calls_for(append, RUN_EVIDENCE_EVENT_TYPE)) == 1


async def test_a_genuine_second_gate_still_records() -> None:
    """FAR-3162: idempotency is PER GATE, not per run.

    A second, different undecided gate on the same run is a distinct claim and is
    recorded normally — two gates give two run-scoped and two gate-level events.
    """
    factory = _factory([_undecided_gate(), _undecided_gate(claim_id=_CLAIM_B, review_id=_GATE_B)], [(_CLAIM,), (_CLAIM_B,)])
    append = AsyncMock(return_value=MagicMock())

    with _patches(append):
        recorded = await record_review_expiry_outcomes(factory, [(_RUN, _ORG)])

    assert recorded == 2
    assert len(_calls_for(append, EXPIRY_EVENT_TYPE)) == 2
    assert len(_calls_for(append, RUN_EVIDENCE_EVENT_TYPE)) == 2
    recorded_reviews = {call["payload_json"]["review_id"] for call in _calls_for(append, RUN_EVIDENCE_EVENT_TYPE)}
    assert recorded_reviews == {_GATE, _GATE_B}


async def test_failed_append_raises_for_rollback() -> None:
    """FAR-3162: a failed append propagates so the claim marker rolls back.

    The claim UPDATE and BOTH appends share one ``background_session``
    transaction. A raise from an append escapes ``_record_expiry_evidence``, so
    that transaction rolls back and neither the marker nor either event survives —
    a later tick can still record the gate. (The integration suite proves the DB
    marker is actually NULL after a failed append.)
    """
    factory = _factory([_undecided_gate()], [(_CLAIM,)])
    append = AsyncMock(side_effect=RuntimeError("append db down"))

    with _patches(append), pytest.raises(RuntimeError):
        await review_expiry._record_expiry_evidence(
            factory,
            org_id=_ORG,
            claim_id=_CLAIM,
            run_id=_RUN,
            review_id=_GATE,
            cancel_reason=CANCEL_REASON_HITL_REVIEW_EXPIRED,
            gate_config={"label": "Release approval"},
            context_json=_DEFAULT_CONTEXT,
            revision="abc123",
        )


async def test_gate_level_append_failure_rolls_back_and_a_retry_writes_both(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A gate-level append failure loses NOTHING: the tick is retried, both events land.

    The whole transaction rolls back when the gate-level append raises (the marker
    stays NULL and the run-scoped event is never written), so a healthy retry
    claims the gate and writes BOTH events exactly once. The failure is logged,
    not raised — the sweep continues.
    """
    factory = _factory([_undecided_gate()], [(_CLAIM,), (_CLAIM,)])
    # 1st call (gate-level) raises; retry writes gate-level then run-scoped.
    append = AsyncMock(side_effect=[RuntimeError("gate event down"), MagicMock(), MagicMock()])

    with _patches(append), caplog.at_level(logging.WARNING):
        failed = await record_review_expiry_outcomes(factory, [(_RUN, _ORG)])
        recovered = await record_review_expiry_outcomes(factory, [(_RUN, _ORG)])

    assert failed == 0
    assert recovered == 1
    # The failed attempt wrote only the gate-level append (which raised); the
    # retry then wrote gate-level and run-scoped. The run-scoped was never
    # written on the failed attempt.
    assert append.await_count == 3
    assert len(_calls_for(append, RUN_EVIDENCE_EVENT_TYPE)) == 1
    assert len(_calls_for(append, EXPIRY_EVENT_TYPE)) == 2
    assert any(EXPIRY_AUDIT_LOG_KEY in record.message for record in caplog.records)


async def test_run_scoped_append_failure_rolls_back_and_a_retry_writes_both() -> None:
    """A run-scoped append failure also rolls back the gate-level event and the marker.

    The gate-level append succeeds, then the run-scoped append raises; the whole
    transaction rolls back, so a healthy retry writes BOTH events exactly once.
    """
    factory = _factory([_undecided_gate()], [(_CLAIM,), (_CLAIM,)])
    # gate-level ok, run-scoped raises; retry writes gate-level then run-scoped.
    append = AsyncMock(side_effect=[MagicMock(), RuntimeError("run event down"), MagicMock(), MagicMock()])

    with _patches(append):
        failed = await record_review_expiry_outcomes(factory, [(_RUN, _ORG)])
        recovered = await record_review_expiry_outcomes(factory, [(_RUN, _ORG)])

    assert failed == 0
    assert recovered == 1
    assert append.await_count == 4
    assert len(_calls_for(append, EXPIRY_EVENT_TYPE)) == 2
    assert len(_calls_for(append, RUN_EVIDENCE_EVENT_TYPE)) == 2


async def test_selection_failure_logs_and_does_not_raise(caplog: pytest.LogCaptureFixture) -> None:
    """A failed read is loud and swallowed — the cancellation stands."""
    factory = _factory([], [])
    factory.return_value.__aenter__.return_value.execute = AsyncMock(side_effect=RuntimeError("read failed"))

    with (
        patch("farna.db.background.set_rls_org", new=AsyncMock()),
        patch("farna.db.background.set_rls_execution_context", new=AsyncMock()),
        caplog.at_level(logging.WARNING),
    ):
        recorded = await record_review_expiry_outcomes(factory, [(_RUN, _ORG)])

    assert recorded == 0
    assert any(EXPIRY_AUDIT_LOG_KEY in record.message for record in caplog.records)


async def test_empty_input_opens_no_session() -> None:
    factory = MagicMock()

    recorded = await record_review_expiry_outcomes(factory, [])

    assert recorded == 0
    factory.assert_not_called()


async def test_cancelled_error_during_selection_propagates() -> None:
    """Cancellation is never swallowed — the tick is being torn down."""
    factory = _factory([], [])
    factory.return_value.__aenter__.return_value.execute = AsyncMock(side_effect=asyncio.CancelledError)

    with (
        patch("farna.db.background.set_rls_org", new=AsyncMock()),
        patch("farna.db.background.set_rls_execution_context", new=AsyncMock()),
        pytest.raises(asyncio.CancelledError),
    ):
        await record_review_expiry_outcomes(factory, [(_RUN, _ORG)])


async def test_cancelled_error_during_append_propagates() -> None:
    """Cancellation of an append is never swallowed."""
    factory = _factory([_undecided_gate()], [(_CLAIM,)])
    append = AsyncMock(side_effect=asyncio.CancelledError)

    with _patches(append), pytest.raises(asyncio.CancelledError):
        await record_review_expiry_outcomes(factory, [(_RUN, _ORG)])
