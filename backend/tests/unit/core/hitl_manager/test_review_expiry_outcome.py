"""FAR-1854 / FAR-3152 / FAR-3162: an expired HITL review is RECORDED as
unanswered, exactly once.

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
* FAR-3162: the run-scoped evidence is claimed atomically on the claim row and
  appended in the SAME transaction as the claim marker, so a re-driven tick (or a
  concurrent invocation) records a gate AT MOST ONCE — a gate skipped as already
  recorded is not counted — and a failed append rolls the marker back (the
  exception propagates out of ``_record_run_evidence`` so its transaction rolls
  back), so the gate is never left permanently marked as recorded;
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
def _patches(run_append: AsyncMock, gate_append: AsyncMock) -> Iterator[None]:
    """Apply the RLS no-ops and the two append seams every recorder test shares."""
    with (
        patch("farna.db.background.set_rls_org", new=AsyncMock()),
        patch("farna.db.background.set_rls_execution_context", new=AsyncMock()),
        patch.object(review_expiry, "append_audit_event", run_append),
        patch.object(review_expiry, "append_background_audit_event", gate_append),
    ):
        yield


async def test_undecided_gate_records_both_expiry_and_run_evidence() -> None:
    """Two events: the gate-level expiry event AND the run-scoped evidence event.

    The gate-level event records a MISSING decision rather than a verdict; the
    run-scoped ``hitl.gate_decided`` event carries the honest ``expired_undecided``
    outcome into the run's signed evidence pack (FAR-3152).
    """
    factory = _factory([_undecided_gate()], [(_CLAIM,)])
    run_append = AsyncMock(return_value=MagicMock())
    gate_append = AsyncMock(return_value=True)

    with _patches(run_append, gate_append):
        recorded = await record_review_expiry_outcomes(factory, [(_RUN, _ORG)])

    assert recorded == 1

    # Run-scoped evidence event (run) — the one the run's evidence pack collects.
    # It is appended through ``append_audit_event`` on the SAME session that ran
    # the claim UPDATE, so the claim marker and the evidence commit together.
    run_append.assert_awaited_once()
    claim_session = factory.return_value.__aenter__.return_value
    assert run_append.await_args.args[0] is claim_session
    run_kwargs = run_append.await_args.kwargs
    assert run_kwargs["org_id"] == _ORG
    assert run_kwargs["event_type"] == "hitl.gate_decided"
    assert run_kwargs["resource_type"] == "run"
    assert run_kwargs["resource_id"] == _RUN
    assert run_kwargs["actor_user_id"] is None
    evidence = run_kwargs["payload_json"]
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
    # SYSTEM-actor provenance markers the background wrapper would have added.
    assert evidence["actor"] == SYSTEM_ACTOR
    assert evidence["actor_source"] == "dispatcher_reconcile"

    # Gate-level expiry event (hitl_claim) — unchanged contract.
    gate_append.assert_awaited_once()
    gate_kwargs = gate_append.await_args.kwargs
    assert gate_kwargs["org_id"] == _ORG
    assert gate_kwargs["event_type"] == EXPIRY_EVENT_TYPE
    assert gate_kwargs["resource_type"] == "hitl_claim"
    assert gate_kwargs["resource_id"] == _CLAIM
    payload = gate_kwargs["payload_json"]
    assert payload["pipeline_run_id"] == str(_RUN)
    assert payload["node_id"] == _GATE
    assert payload["outcome"] == EXPIRY_OUTCOME
    assert payload["decision"] is None
    assert payload["cancel_reason"] == CANCEL_REASON_HITL_REVIEW_EXPIRED
    assert payload["summary"] == "HITL review expired unanswered; no verdict was recorded"


async def test_expiry_evidence_reports_an_unknown_node_as_null() -> None:
    """FIX 5: without a fire-time briefing the run evidence has node_id null.

    The gate id is a synthetic handle, not a graph node, so it is never
    substituted for the node id.
    """
    factory = _factory([_undecided_gate(context=None, revision=None)], [(_CLAIM,)])
    run_append = AsyncMock(return_value=MagicMock())
    gate_append = AsyncMock(return_value=True)

    with _patches(run_append, gate_append):
        await record_review_expiry_outcomes(factory, [(_RUN, _ORG)])

    evidence = run_append.await_args.kwargs["payload_json"]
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
    conditional UPDATE (with ``RETURNING``) is what makes the claim atomic.
    """
    sql = str(review_expiry._expiry_claim_update(_ORG, _CLAIM))

    assert "UPDATE hitl_claims" in sql
    assert "hitl_claims.expiry_evidence_recorded_at IS NULL" in sql
    assert "hitl_claims.organisation_id" in sql
    assert "RETURNING hitl_claims.id" in sql


async def test_decided_gate_records_no_expiry_event() -> None:
    """When the selection returns nothing (a decided gate), no append happens."""
    factory = _factory([], [])
    run_append = AsyncMock(return_value=MagicMock())
    gate_append = AsyncMock(return_value=True)

    with _patches(run_append, gate_append):
        recorded = await record_review_expiry_outcomes(factory, [(_RUN, _ORG)])

    assert recorded == 0
    run_append.assert_not_awaited()
    gate_append.assert_not_awaited()


async def test_second_invocation_for_the_same_run_records_nothing() -> None:
    """FAR-3162: a re-driven tick for an already-recorded gate writes nothing.

    The selection still returns the gate (its ``decision`` stays NULL), but the
    atomic claim UPDATE matches no row the second time, so neither the run-scoped
    nor the gate-level event is appended and nothing is counted. Across two
    invocations the gate ends with EXACTLY ONE of each event.
    """
    factory = _factory([_undecided_gate()], [(_CLAIM,), None])
    run_append = AsyncMock(return_value=MagicMock())
    gate_append = AsyncMock(return_value=True)

    with _patches(run_append, gate_append):
        first = await record_review_expiry_outcomes(factory, [(_RUN, _ORG)])
        second = await record_review_expiry_outcomes(factory, [(_RUN, _ORG)])

    assert first == 1
    assert second == 0
    assert run_append.await_count == 1
    assert gate_append.await_count == 1


async def test_a_genuine_second_gate_still_records() -> None:
    """FAR-3162: idempotency is PER GATE, not per run.

    A second, different undecided gate on the same run is a distinct claim and is
    recorded normally — two gates give two run-scoped and two gate-level events.
    """
    factory = _factory([_undecided_gate(), _undecided_gate(claim_id=_CLAIM_B, review_id=_GATE_B)], [(_CLAIM,), (_CLAIM_B,)])
    run_append = AsyncMock(return_value=MagicMock())
    gate_append = AsyncMock(return_value=True)

    with _patches(run_append, gate_append):
        recorded = await record_review_expiry_outcomes(factory, [(_RUN, _ORG)])

    assert recorded == 2
    assert run_append.await_count == 2
    assert gate_append.await_count == 2
    recorded_reviews = {call.kwargs["payload_json"]["review_id"] for call in run_append.await_args_list}
    assert recorded_reviews == {_GATE, _GATE_B}


async def test_failed_run_evidence_append_raises_for_rollback() -> None:
    """FAR-3162: a failed append propagates so the claim marker rolls back.

    The claim UPDATE and the append share one ``background_session`` transaction.
    A raise from the append escapes ``_record_run_evidence``, so that transaction
    rolls back and the gate is NOT left marked as recorded — a later tick can
    still record it. (The integration suite proves the DB marker is actually NULL
    after a failed append.)
    """
    factory = _factory([_undecided_gate()], [(_CLAIM,)])
    run_append = AsyncMock(side_effect=RuntimeError("evidence db down"))
    gate_append = AsyncMock(return_value=True)

    with (
        _patches(run_append, gate_append),
        pytest.raises(RuntimeError),
    ):
        await review_expiry._record_run_evidence(
            factory,
            org_id=_ORG,
            claim_id=_CLAIM,
            run_id=_RUN,
            review_id=_GATE,
            gate_config={"label": "Release approval"},
            context_json=_DEFAULT_CONTEXT,
            revision="abc123",
        )


async def test_run_evidence_failure_logs_and_does_not_break_the_tick(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Fail open WITH a log: a failed append is logged and the sweep continues.

    Nothing is counted (the run-scoped evidence is the counted event) and the
    gate-level event is not attempted, because the claim never succeeded.
    """
    factory = _factory([_undecided_gate()], [(_CLAIM,)])
    run_append = AsyncMock(side_effect=RuntimeError("evidence db down"))
    gate_append = AsyncMock(return_value=True)

    with (
        _patches(run_append, gate_append),
        caplog.at_level(logging.WARNING),
    ):
        recorded = await record_review_expiry_outcomes(factory, [(_RUN, _ORG)])

    assert recorded == 0
    gate_append.assert_not_awaited()
    assert any(EXPIRY_AUDIT_LOG_KEY in record.message for record in caplog.records)


async def test_a_failed_legacy_event_never_suppresses_the_run_evidence() -> None:
    """The gate-level event is appended AFTER the run-scoped evidence commits.

    The run-scoped ``hitl.gate_decided`` append succeeds (the gate is counted);
    the gate-level ``hitl.review_expired`` append then raises and is swallowed by
    its own fail-open wrapper, so the pack's evidence is never suppressed by the
    legacy event failing.
    """
    factory = _factory([_undecided_gate()], [(_CLAIM,)])
    run_append = AsyncMock(return_value=MagicMock())
    gate_append = AsyncMock(side_effect=RuntimeError("legacy event down"))

    with _patches(run_append, gate_append):
        recorded = await record_review_expiry_outcomes(factory, [(_RUN, _ORG)])

    assert recorded == 1
    run_append.assert_awaited_once()
    gate_append.assert_awaited_once()


async def test_gate_level_fail_open_does_not_uncount_the_run_evidence() -> None:
    """A fail-open gate-level append (returns False) never changes the count.

    ``recorded`` tracks the run-scoped evidence, which already committed; the
    legacy event failing open is independent of it.
    """
    factory = _factory([_undecided_gate()], [(_CLAIM,)])
    run_append = AsyncMock(return_value=MagicMock())
    gate_append = AsyncMock(return_value=False)

    with _patches(run_append, gate_append):
        recorded = await record_review_expiry_outcomes(factory, [(_RUN, _ORG)])

    assert recorded == 1
    run_append.assert_awaited_once()
    gate_append.assert_awaited_once()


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


async def test_cancelled_error_during_run_evidence_propagates() -> None:
    """Cancellation of the RUN-SCOPED evidence append is never swallowed."""
    factory = _factory([_undecided_gate()], [(_CLAIM,)])
    run_append = AsyncMock(side_effect=asyncio.CancelledError)
    gate_append = AsyncMock(return_value=True)

    with (
        _patches(run_append, gate_append),
        pytest.raises(asyncio.CancelledError),
    ):
        await record_review_expiry_outcomes(factory, [(_RUN, _ORG)])


async def test_cancelled_error_during_gate_level_append_propagates() -> None:
    """Cancellation of the gate-level append propagates for the same reason."""
    factory = _factory([_undecided_gate()], [(_CLAIM,)])
    run_append = AsyncMock(return_value=MagicMock())
    gate_append = AsyncMock(side_effect=asyncio.CancelledError)

    with (
        _patches(run_append, gate_append),
        pytest.raises(asyncio.CancelledError),
    ):
        await record_review_expiry_outcomes(factory, [(_RUN, _ORG)])
