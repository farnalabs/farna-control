"""FAR-1854: an expired HITL review is RECORDED as unanswered, never dropped.

``_terminalize_expired_hitl_reviews`` cancels the run and leaves the gate
``decision IS NULL``. Both pending surfaces fence undecided gates to
actionable run statuses, so the expired review vanished with no gate-level
evidence. These tests pin the recorder's contract without a database:

* an undecided gate on an expiry-cancelled run gets a ``hitl.review_expired``
  event whose payload says ``expired_undecided`` and carries ``decision: null``
  — never a fabricated verdict — PLUS the run-scoped ``hitl.gate_decided``
  evidence event (FAR-3152) that carries the ``expired_undecided`` outcome into
  the run's signed evidence pack;
* the selection predicate excludes gates that were already decided (the
  ``decision IS NULL`` guard) and runs that were not cancelled for expiry
  (the ``cancel_reason`` / ``error_code`` guard);
* an audit failure is logged under the dedicated key and never raised —
  the cancellation has already committed and must not be undone by its own
  record.
"""

from __future__ import annotations

import asyncio
import logging
import uuid
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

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
_GATE = "review-step"
#: A fire-time briefing carrying a source node (FIX 5: node_id is derived from it).
_DEFAULT_CONTEXT: dict[str, Any] = {"source_node_id": "release-node"}


def _factory(rows: list[Any]) -> MagicMock:
    """A sessionmaker mock usable as ``async with factory() as s, s.begin():``."""
    session = MagicMock()
    result = MagicMock()
    result.all.return_value = rows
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
    context: dict[str, Any] | None = _DEFAULT_CONTEXT,
    revision: str | None = "abc123",
) -> tuple[uuid.UUID, uuid.UUID, str, str, dict[str, Any], dict[str, Any] | None, str | None]:
    """The (claim, run, review_id, cancel_reason, gate_config, context, revision) row."""
    return (_CLAIM, _RUN, _GATE, CANCEL_REASON_HITL_REVIEW_EXPIRED, {"label": "Release approval"}, context, revision)


async def test_undecided_gate_on_expiring_run_gets_both_expiry_and_run_evidence() -> None:
    """Two events: the gate-level expiry event AND the run-scoped evidence event.

    The gate-level event records a MISSING decision rather than a verdict; the
    run-scoped ``hitl.gate_decided`` event carries the honest ``expired_undecided``
    outcome into the run's signed evidence pack (FAR-3152).
    """
    factory = _factory([_undecided_gate()])
    append = AsyncMock(return_value=True)

    with (
        patch("farna.db.background.set_rls_org", new=AsyncMock()),
        patch("farna.db.background.set_rls_execution_context", new=AsyncMock()),
        patch.object(review_expiry, "append_background_audit_event", append),
    ):
        recorded = await record_review_expiry_outcomes(factory, [(_RUN, _ORG)])

    assert recorded == 1
    assert append.await_count == 2
    gate_event, run_event = append.await_args_list

    # Gate-level expiry event (hitl_claim) — unchanged contract.
    assert gate_event.kwargs["org_id"] == _ORG
    assert gate_event.kwargs["event_type"] == EXPIRY_EVENT_TYPE
    assert gate_event.kwargs["resource_type"] == "hitl_claim"
    assert gate_event.kwargs["resource_id"] == _CLAIM
    payload = gate_event.kwargs["payload_json"]
    assert payload["pipeline_run_id"] == str(_RUN)
    assert payload["node_id"] == _GATE
    assert payload["outcome"] == EXPIRY_OUTCOME
    assert payload["decision"] is None
    assert payload["cancel_reason"] == CANCEL_REASON_HITL_REVIEW_EXPIRED
    assert payload["summary"] == "HITL review expired unanswered; no verdict was recorded"

    # Run-scoped evidence event (run) — the one the run's evidence pack collects.
    assert run_event.kwargs["org_id"] == _ORG
    assert run_event.kwargs["event_type"] == "hitl.gate_decided"
    assert run_event.kwargs["resource_type"] == "run"
    assert run_event.kwargs["resource_id"] == _RUN
    evidence = run_event.kwargs["payload_json"]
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


async def test_expiry_evidence_reports_an_unknown_node_as_null() -> None:
    """FIX 5: without a fire-time briefing the run evidence has node_id null.

    The gate id is a synthetic handle, not a graph node, so it is never
    substituted for the node id.
    """
    factory = _factory([_undecided_gate(context=None, revision=None)])
    append = AsyncMock(return_value=True)

    with (
        patch("farna.db.background.set_rls_org", new=AsyncMock()),
        patch("farna.db.background.set_rls_execution_context", new=AsyncMock()),
        patch.object(review_expiry, "append_background_audit_event", append),
    ):
        await record_review_expiry_outcomes(factory, [(_RUN, _ORG)])

    _gate_event, run_event = append.await_args_list
    evidence = run_event.kwargs["payload_json"]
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


async def test_decided_gate_records_no_expiry_event() -> None:
    """When the selection returns nothing (a decided gate), no append happens."""
    factory = _factory([])
    append = AsyncMock(return_value=True)

    with (
        patch("farna.db.background.set_rls_org", new=AsyncMock()),
        patch("farna.db.background.set_rls_execution_context", new=AsyncMock()),
        patch.object(review_expiry, "append_background_audit_event", append),
    ):
        recorded = await record_review_expiry_outcomes(factory, [(_RUN, _ORG)])

    assert recorded == 0
    append.assert_not_awaited()


async def test_audit_failure_logs_under_the_dedicated_key_and_does_not_raise(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Fail open WITH a log: the cancellation is already committed."""
    factory = _factory([_undecided_gate()])

    with (
        patch("farna.db.background.set_rls_org", new=AsyncMock()),
        patch("farna.db.background.set_rls_execution_context", new=AsyncMock()),
        patch.object(
            review_expiry,
            "append_background_audit_event",
            AsyncMock(side_effect=RuntimeError("db down")),
        ),
        caplog.at_level(logging.WARNING),
    ):
        recorded = await record_review_expiry_outcomes(factory, [(_RUN, _ORG)])

    assert recorded == 0
    assert any(EXPIRY_AUDIT_LOG_KEY in record.message for record in caplog.records)


async def test_selection_failure_logs_and_does_not_raise(caplog: pytest.LogCaptureFixture) -> None:
    """A failed read is loud and swallowed — the cancellation stands."""
    factory = _factory([])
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
    factory = _factory([])
    factory.return_value.__aenter__.return_value.execute = AsyncMock(side_effect=asyncio.CancelledError)

    with (
        patch("farna.db.background.set_rls_org", new=AsyncMock()),
        patch("farna.db.background.set_rls_execution_context", new=AsyncMock()),
        pytest.raises(asyncio.CancelledError),
    ):
        await record_review_expiry_outcomes(factory, [(_RUN, _ORG)])


async def test_cancelled_error_during_append_propagates() -> None:
    """Cancellation on the append path propagates for the same reason."""
    factory = _factory([_undecided_gate()])

    with (
        patch("farna.db.background.set_rls_org", new=AsyncMock()),
        patch("farna.db.background.set_rls_execution_context", new=AsyncMock()),
        patch.object(
            review_expiry,
            "append_background_audit_event",
            AsyncMock(side_effect=asyncio.CancelledError),
        ),
        pytest.raises(asyncio.CancelledError),
    ):
        await record_review_expiry_outcomes(factory, [(_RUN, _ORG)])


async def test_cancelled_error_in_run_scoped_evidence_propagates() -> None:
    """Cancellation of the RUN-SCOPED evidence append is never swallowed.

    The legacy gate-level ``hitl.review_expired`` append succeeds; the
    run-scoped ``hitl.gate_decided`` append is then cancelled mid-tick. The
    best-effort wrapper re-raises instead of logging it as an audit failure, so
    a torn-down tick is not recorded as "nothing was written".
    """
    factory = _factory([_undecided_gate()])

    with (
        patch("farna.db.background.set_rls_org", new=AsyncMock()),
        patch("farna.db.background.set_rls_execution_context", new=AsyncMock()),
        patch.object(
            review_expiry,
            "append_background_audit_event",
            AsyncMock(side_effect=[True, asyncio.CancelledError]),
        ),
        pytest.raises(asyncio.CancelledError),
    ):
        await record_review_expiry_outcomes(factory, [(_RUN, _ORG)])


async def test_append_returning_false_is_not_counted() -> None:
    """Both appends are attempted; a fail-open append records nothing."""
    factory = _factory([_undecided_gate()])
    append = AsyncMock(return_value=False)

    with (
        patch("farna.db.background.set_rls_org", new=AsyncMock()),
        patch("farna.db.background.set_rls_execution_context", new=AsyncMock()),
        patch.object(review_expiry, "append_background_audit_event", append),
    ):
        recorded = await record_review_expiry_outcomes(factory, [(_RUN, _ORG)])

    assert recorded == 0
    # Both appends are attempted independently even though neither records.
    assert append.await_count == 2


async def test_a_failed_legacy_event_never_suppresses_the_run_evidence() -> None:
    """FIX 7: the two appends are independent.

    The legacy gate-level ``hitl.review_expired`` append raises; the run-scoped
    evidence append still runs and succeeds, so the packet the run's signed pack
    collects is written and the gate is counted.
    """
    factory = _factory([_undecided_gate()])
    append = AsyncMock(side_effect=[RuntimeError("legacy event down"), True])

    with (
        patch("farna.db.background.set_rls_org", new=AsyncMock()),
        patch("farna.db.background.set_rls_execution_context", new=AsyncMock()),
        patch.object(review_expiry, "append_background_audit_event", append),
    ):
        recorded = await record_review_expiry_outcomes(factory, [(_RUN, _ORG)])

    assert recorded == 1
    assert append.await_count == 2
    first_event, second_event = append.await_args_list
    assert first_event.kwargs["event_type"] == EXPIRY_EVENT_TYPE
    assert second_event.kwargs["event_type"] == "hitl.gate_decided"
    assert second_event.kwargs["resource_type"] == "run"
