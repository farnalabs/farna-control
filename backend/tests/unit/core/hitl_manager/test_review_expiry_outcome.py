"""FAR-1854 / FAR-3152 / FAR-3162: an expired HITL review is RECORDED as
unanswered, once per event, independently.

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
* FAR-3162: each event has its OWN idempotency marker and its OWN atomic claim,
  written in its OWN transaction, so the two are at-most-once INDEPENDENTLY. A
  failure of one is logged and never suppresses or rolls back the other, and a
  gate skipped as already recorded is not counted;
* an audit failure is logged under the dedicated key and never raised — the
  cancellation has already committed and must not be undone by its own record.

FAR-3190 adds the bounded pending re-drive (``record_pending_expiry_evidence``):
an event lost to a transient failure in one tick is picked up and recorded
exactly once by a later tick, a fully recorded gate is never touched, only the
recorder whose marker is NULL is called (no no-op UPDATE on an already-set
marker), a non-positive limit short-circuits, an empty selection is a quiet
no-op, the query keeps only terminal expiry gates that still owe evidence
(org-scoped, oldest-first, bounded), every event the re-drive writes carries a
backfill marker (absent on the normal path), and the partial index predicate is
pinned to the query's claim-side predicate so they cannot drift.
"""

from __future__ import annotations

import asyncio
import logging
import uuid
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import UTC, datetime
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
    record_pending_expiry_evidence,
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


def _factory(rows: list[Any], *, gate_claims: list[Any], run_claims: list[Any]) -> MagicMock:
    """A sessionmaker mock that routes the two claim UPDATEs by their marker.

    ``rows`` is what the gate SELECT returns (``.all()``). ``gate_claims`` /
    ``run_claims`` are the sequences the two atomic claim UPDATEs return
    (``.first()``), one entry per attempt — ``(claim_id,)`` for a claim, ``None``
    for "already recorded". The two UPDATEs are told apart by the marker column in
    their SQL (``expiry_gate_event_recorded_at`` vs ``expiry_evidence_recorded_at``).
    """
    gate_iter = iter(gate_claims)
    run_iter = iter(run_claims)
    session = MagicMock()

    def _execute(stmt: Any) -> MagicMock:
        sql = str(stmt)
        result = MagicMock()
        if "UPDATE hitl_claims" in sql and "expiry_gate_event_recorded_at" in sql:
            result.first.return_value = next(gate_iter, None)
        elif "UPDATE hitl_claims" in sql:
            result.first.return_value = next(run_iter, None)
        else:
            result.all.return_value = rows
        return result

    session.execute = AsyncMock(side_effect=_execute)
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


def _executed_claim_updates(factory: MagicMock) -> list[str]:
    """The SQL of every ``UPDATE hitl_claims`` executed through the mock session.

    The ``_factory`` mock shares ONE session across every ``background_session``,
    so this is the full set of claim-marker UPDATEs the call issued. The pending
    SELECT is excluded (it is not an ``UPDATE hitl_claims``), which lets a test
    assert exactly which marker claim ran -- and, crucially, that a NOP for an
    already-set marker was NOT issued.
    """
    session = factory.return_value.__aenter__.return_value
    return [str(call.args[0]) for call in session.execute.await_args_list if "UPDATE hitl_claims" in str(call.args[0])]


def _undecided_gate(
    *,
    claim_id: uuid.UUID = _CLAIM,
    review_id: str = _GATE,
    context: dict[str, Any] | None = _DEFAULT_CONTEXT,
    revision: str | None = "abc123",
) -> tuple[uuid.UUID, uuid.UUID, str, str, dict[str, Any], dict[str, Any] | None, str | None]:
    """The (claim, run, review_id, cancel_reason, gate_config, context, revision) row."""
    return (claim_id, _RUN, review_id, CANCEL_REASON_HITL_REVIEW_EXPIRED, {"label": "Release approval"}, context, revision)


#: A concrete marker value for the pending-row helpers (the code only tests NULL).
_STAMP = datetime(2026, 1, 1, tzinfo=UTC)


def _pending_gate(
    *,
    claim_id: uuid.UUID = _CLAIM,
    review_id: str = _GATE,
    context: dict[str, Any] | None = _DEFAULT_CONTEXT,
    revision: str | None = "abc123",
    gate_marker: datetime | None = None,
    run_marker: datetime | None = None,
) -> tuple[Any, ...]:
    """The 9-column pending row: the 7 selection columns plus both marker values."""
    return (
        claim_id,
        _RUN,
        review_id,
        CANCEL_REASON_HITL_REVIEW_EXPIRED,
        {"label": "Release approval"},
        context,
        revision,
        gate_marker,
        run_marker,
    )


def _append_raising(failing_event_type: str) -> AsyncMock:
    """An ``append_audit_event`` double that raises only for *failing_event_type*.

    Both events flow through the one ``append_audit_event`` seam, so a side effect
    that inspects ``event_type`` is what isolates a failure to one event.
    """

    def _side_effect(_session: Any, **kwargs: Any) -> MagicMock:
        if kwargs["event_type"] == failing_event_type:
            raise RuntimeError(f"{failing_event_type} down")
        return MagicMock()

    return AsyncMock(side_effect=_side_effect)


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
    """Two independent records: gate-level expiry AND run-scoped evidence.

    The gate-level event records a MISSING decision rather than a verdict; the
    run-scoped ``hitl.gate_decided`` event carries the honest ``expired_undecided``
    outcome into the run's signed evidence pack (FAR-3152).
    """
    factory = _factory([_undecided_gate()], gate_claims=[(_CLAIM,)], run_claims=[(_CLAIM,)])
    append = AsyncMock(return_value=MagicMock())

    with _patches(append):
        recorded = await record_review_expiry_outcomes(factory, [(_RUN, _ORG)])

    assert recorded == 1
    assert append.await_count == 2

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
    factory = _factory([_undecided_gate(context=None, revision=None)], gate_claims=[(_CLAIM,)], run_claims=[(_CLAIM,)])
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


def test_claim_updates_are_atomic_once_only_guards() -> None:
    """FAR-3162: each event has its OWN atomic claim UPDATE, on its OWN marker.

    A read-then-write existence check would race two concurrent invocations; each
    conditional UPDATE (with ``RETURNING``) is what makes the claim atomic. Each
    re-verifies ``decision IS NULL`` ATOMICALLY and scopes to the organisation.
    """
    run_sql = str(review_expiry._run_scoped_claim_update(_ORG, _CLAIM))
    gate_sql = str(review_expiry._gate_event_claim_update(_ORG, _CLAIM))

    assert "UPDATE hitl_claims" in run_sql
    assert "hitl_claims.expiry_evidence_recorded_at IS NULL" in run_sql
    assert "hitl_claims.decision IS NULL" in run_sql
    assert "hitl_claims.organisation_id" in run_sql
    assert "RETURNING hitl_claims.id" in run_sql

    assert "UPDATE hitl_claims" in gate_sql
    assert "hitl_claims.expiry_gate_event_recorded_at IS NULL" in gate_sql
    assert "hitl_claims.decision IS NULL" in gate_sql
    assert "hitl_claims.organisation_id" in gate_sql
    assert "RETURNING hitl_claims.id" in gate_sql


async def test_decided_gate_records_no_expiry_event() -> None:
    """When the selection returns nothing (a decided gate), no append happens."""
    factory = _factory([], gate_claims=[], run_claims=[])
    append = AsyncMock(return_value=MagicMock())

    with _patches(append):
        recorded = await record_review_expiry_outcomes(factory, [(_RUN, _ORG)])

    assert recorded == 0
    append.assert_not_awaited()


async def test_second_invocation_for_the_same_run_records_nothing() -> None:
    """FAR-3162: a re-driven tick for an already-recorded gate writes nothing.

    The selection still returns the gate, but both atomic claims match no row the
    second time, so neither event is appended and nothing is counted. Across two
    invocations the gate ends with EXACTLY ONE of each event.
    """
    factory = _factory([_undecided_gate()], gate_claims=[(_CLAIM,), None], run_claims=[(_CLAIM,), None])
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
    factory = _factory(
        [_undecided_gate(), _undecided_gate(claim_id=_CLAIM_B, review_id=_GATE_B)],
        gate_claims=[(_CLAIM,), (_CLAIM_B,)],
        run_claims=[(_CLAIM,), (_CLAIM_B,)],
    )
    append = AsyncMock(return_value=MagicMock())

    with _patches(append):
        recorded = await record_review_expiry_outcomes(factory, [(_RUN, _ORG)])

    assert recorded == 2
    assert len(_calls_for(append, EXPIRY_EVENT_TYPE)) == 2
    assert len(_calls_for(append, RUN_EVIDENCE_EVENT_TYPE)) == 2
    recorded_reviews = {call["payload_json"]["review_id"] for call in _calls_for(append, RUN_EVIDENCE_EVENT_TYPE)}
    assert recorded_reviews == {_GATE, _GATE_B}


async def test_gate_level_failure_does_not_suppress_the_run_scoped_event(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """FAR-3162: the two records are independent — one failure loses one event.

    The gate-level append raises; the run-scoped append still runs and is counted
    (the run-scoped evidence is the counted event). The failure is logged, not
    raised — the sweep continues.
    """
    factory = _factory([_undecided_gate()], gate_claims=[(_CLAIM,)], run_claims=[(_CLAIM,)])
    append = _append_raising(EXPIRY_EVENT_TYPE)

    with _patches(append), caplog.at_level(logging.WARNING):
        recorded = await record_review_expiry_outcomes(factory, [(_RUN, _ORG)])

    assert recorded == 1
    assert len(_calls_for(append, EXPIRY_EVENT_TYPE)) == 1
    assert len(_calls_for(append, RUN_EVIDENCE_EVENT_TYPE)) == 1
    assert any(EXPIRY_AUDIT_LOG_KEY in record.message for record in caplog.records)


async def test_run_scoped_failure_does_not_suppress_the_gate_level_event() -> None:
    """FAR-3162: the reverse isolation — a run-scoped failure still records the gate.

    The run-scoped append raises; the gate-level append already ran and succeeded,
    so the gate-level event is written. ``recorded`` is 0 because the counted
    (run-scoped) event was not written.
    """
    factory = _factory([_undecided_gate()], gate_claims=[(_CLAIM,)], run_claims=[(_CLAIM,)])
    append = _append_raising(RUN_EVIDENCE_EVENT_TYPE)

    with _patches(append):
        recorded = await record_review_expiry_outcomes(factory, [(_RUN, _ORG)])

    assert recorded == 0
    assert len(_calls_for(append, EXPIRY_EVENT_TYPE)) == 1
    assert len(_calls_for(append, RUN_EVIDENCE_EVENT_TYPE)) == 1


async def test_selection_failure_logs_and_does_not_raise(caplog: pytest.LogCaptureFixture) -> None:
    """A failed read is loud and swallowed — the cancellation stands."""
    factory = _factory([], gate_claims=[], run_claims=[])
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
    factory = _factory([], gate_claims=[], run_claims=[])
    factory.return_value.__aenter__.return_value.execute = AsyncMock(side_effect=asyncio.CancelledError)

    with (
        patch("farna.db.background.set_rls_org", new=AsyncMock()),
        patch("farna.db.background.set_rls_execution_context", new=AsyncMock()),
        pytest.raises(asyncio.CancelledError),
    ):
        await record_review_expiry_outcomes(factory, [(_RUN, _ORG)])


async def test_cancelled_error_during_append_propagates() -> None:
    """Cancellation of an append is never swallowed."""
    factory = _factory([_undecided_gate()], gate_claims=[(_CLAIM,)], run_claims=[(_CLAIM,)])
    append = AsyncMock(side_effect=asyncio.CancelledError)

    with _patches(append), pytest.raises(asyncio.CancelledError):
        await record_review_expiry_outcomes(factory, [(_RUN, _ORG)])


# ---------------------------------------------------------------------------
# FAR-3190: bounded pending-expiry re-drive
# ---------------------------------------------------------------------------


def test_pending_select_filters_markers_expiry_and_terminal_run() -> None:
    """The re-drive query selects terminal expiry gates owing evidence, oldest first.

    It must (a) keep only undecided gates, (b) keep only gates whose run-scoped
    OR gate-level marker is still NULL, (c) re-verify the run is an EXPIRY
    cancellation and terminal, (d) scope to the organisation, (e) order
    oldest-first and bound to a limit, and (f) RETURN both marker columns so the
    caller records only the missing event.
    """
    stmt = review_expiry._pending_expiry_gate_select(_ORG, 7)
    sql = str(stmt)

    # (f) both markers are in the SELECT list, not only the WHERE predicate.
    assert "expiry_gate_event_recorded_at" in stmt.selected_columns
    assert "expiry_evidence_recorded_at" in stmt.selected_columns

    assert "hitl_claims.decision IS NULL" in sql
    assert "hitl_claims.expiry_evidence_recorded_at IS NULL" in sql
    assert "hitl_claims.expiry_gate_event_recorded_at IS NULL" in sql
    assert "runs.cancel_reason" in sql
    assert "runs.error_code" in sql
    assert "runs.status IN" in sql
    assert "hitl_claims.organisation_id" in sql
    assert "ORDER BY hitl_claims.terminalize_at" in sql
    assert "LIMIT" in sql


def test_model_index_predicate_matches_the_pending_query() -> None:
    """The partial index and the query's claim-side predicate cannot drift apart.

    A performance index that silently stops matching its query is invisible until
    the table grows. Pin the column tuple AND the three null-checks on both the
    model index and the query, so changing one without the other fails here.
    """
    from farna.db.models.hitl_claim import HitlClaim

    index = next(i for i in HitlClaim.__table__.indexes if i.name == "ix_hitl_claims_pending_expiry")
    assert [c.name for c in index.columns] == ["organisation_id", "terminalize_at", "id"]
    predicate = index.dialect_options["postgresql"]["where"]
    predicate_sql = str(predicate) if predicate is not None else ""
    for column in ("decision", "expiry_evidence_recorded_at", "expiry_gate_event_recorded_at"):
        assert column in predicate_sql, f"index predicate lost {column}"

    query_sql = str(review_expiry._pending_expiry_gate_select(_ORG, 5))
    for column in (
        "hitl_claims.decision",
        "hitl_claims.expiry_evidence_recorded_at",
        "hitl_claims.expiry_gate_event_recorded_at",
    ):
        assert column in query_sql, f"pending query lost {column}"


async def test_redrive_records_a_gate_left_unrecorded_by_a_failure_exactly_once() -> None:
    """FAR-3190: an event lost to a transient failure is filled by the next tick.

    Tick 1 records the gate-level event but the run-scoped append raises, so the
    run-scoped marker stays NULL and the run-scoped event is not written. The
    re-drive on a later tick selects the gate again (gate-level marker set,
    run-scoped marker NULL), records ONLY the missing run-scoped event, and marks
    it as a backfill. Across both ticks the gate ends with exactly one of each.
    """
    tick1_factory = _factory([_undecided_gate()], gate_claims=[(_CLAIM,)], run_claims=[(_CLAIM,)])
    failing = _append_raising(RUN_EVIDENCE_EVENT_TYPE)

    with _patches(failing):
        first = await record_review_expiry_outcomes(tick1_factory, [(_RUN, _ORG)])

    assert first == 0
    # Tick 1 wrote the gate-level event and attempted (but failed) the run-scoped one.
    assert len(_calls_for(failing, EXPIRY_EVENT_TYPE)) == 1
    assert len(_calls_for(failing, RUN_EVIDENCE_EVENT_TYPE)) == 1

    # The re-drive sees gate-level SET, run-scoped NULL -> only the run-scoped
    # recorder is called (no no-op gate-level UPDATE).
    redrive_factory = _factory(
        [_pending_gate(gate_marker=_STAMP, run_marker=None)],
        gate_claims=[],
        run_claims=[(_CLAIM,)],
    )
    ok = AsyncMock(return_value=MagicMock())
    with _patches(ok):
        second = await record_pending_expiry_evidence(redrive_factory, _ORG)

    assert second == 1
    assert len(_calls_for(ok, RUN_EVIDENCE_EVENT_TYPE)) == 1
    assert not _calls_for(ok, EXPIRY_EVENT_TYPE)
    # The re-driven evidence is honestly marked as created after the fact.
    assert _calls_for(ok, RUN_EVIDENCE_EVENT_TYPE)[0]["payload_json"]["reason"] == "evidence_backfill"


async def test_redrive_does_not_touch_a_fully_recorded_gate() -> None:
    """A gate whose both markers are already set is claimed on neither marker."""
    factory = _factory(
        [_pending_gate(gate_marker=_STAMP, run_marker=_STAMP)],
        gate_claims=[],
        run_claims=[],
    )
    append = AsyncMock(return_value=MagicMock())

    with _patches(append):
        recorded = await record_pending_expiry_evidence(factory, _ORG)

    assert recorded == 0
    append.assert_not_awaited()


async def test_redrive_honours_the_batch_bound() -> None:
    """A non-positive limit short-circuits without opening a session."""
    factory = MagicMock()

    recorded = await record_pending_expiry_evidence(factory, _ORG, limit=0)

    assert recorded == 0
    factory.assert_not_called()


async def test_redrive_records_each_gate_in_the_selected_batch() -> None:
    """Two fully-unrecorded pending gates in one batch both record."""
    factory = _factory(
        [_pending_gate(), _pending_gate(claim_id=_CLAIM_B, review_id=_GATE_B)],
        gate_claims=[(_CLAIM,), (_CLAIM_B,)],
        run_claims=[(_CLAIM,), (_CLAIM_B,)],
    )
    append = AsyncMock(return_value=MagicMock())

    with _patches(append):
        recorded = await record_pending_expiry_evidence(factory, _ORG)

    assert recorded == 2
    assert len(_calls_for(append, RUN_EVIDENCE_EVENT_TYPE)) == 2
    assert len(_calls_for(append, EXPIRY_EVENT_TYPE)) == 2


async def test_redrive_calls_only_the_missing_recorder() -> None:
    """A gate with one marker already set never takes a no-op UPDATE on it."""
    # Gate-level set, run-scoped NULL -> only the run-scoped recorder.
    run_only = _factory(
        [_pending_gate(gate_marker=_STAMP, run_marker=None)],
        gate_claims=[],
        run_claims=[(_CLAIM,)],
    )
    run_append = AsyncMock(return_value=MagicMock())
    with _patches(run_append):
        run_recorded = await record_pending_expiry_evidence(run_only, _ORG)
    assert run_recorded == 1
    assert not _calls_for(run_append, EXPIRY_EVENT_TYPE)
    assert len(_calls_for(run_append, RUN_EVIDENCE_EVENT_TYPE)) == 1

    # Run-scoped set, gate-level NULL -> only the gate-level recorder.
    gate_only = _factory(
        [_pending_gate(gate_marker=None, run_marker=_STAMP)],
        gate_claims=[(_CLAIM,)],
        run_claims=[],
    )
    gate_append = AsyncMock(return_value=MagicMock())
    with _patches(gate_append):
        gate_recorded = await record_pending_expiry_evidence(gate_only, _ORG)
    assert gate_recorded == 0
    assert len(_calls_for(gate_append, EXPIRY_EVENT_TYPE)) == 1
    assert not _calls_for(gate_append, RUN_EVIDENCE_EVENT_TYPE)


async def test_redrive_with_no_pending_gates_returns_zero_and_logs_nothing(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """The empty-selection arm: no pending gates -> return 0, no log, nothing written.

    This is the ``if gates:`` FALSE arc. Every other re-drive test returns a
    non-empty selection (or returns before the query on ``limit <= 0`` / a read
    failure), so this pins the "nothing to do" path separately: the loop body
    never runs, nothing is appended, and the quiet-tick log line is skipped.
    """
    factory = _factory([], gate_claims=[], run_claims=[])
    append = AsyncMock(return_value=MagicMock())

    with _patches(append), caplog.at_level(logging.INFO):
        recorded = await record_pending_expiry_evidence(factory, _ORG)

    assert recorded == 0
    append.assert_not_awaited()
    assert not any("cron_helpers.review_expiry_redrive" in record.message for record in caplog.records)


async def test_redrive_never_executes_the_gate_update_when_its_marker_is_set() -> None:
    """Gate-level marker already set: the gate UPDATE must NOT execute at all.

    Appends alone cannot prove this (a zero-row UPDATE appends nothing either
    way), so assert on the EXECUTED statements: no claim UPDATE carrying
    ``expiry_gate_event_recorded_at`` is issued, exactly one carrying
    ``expiry_evidence_recorded_at`` is. Removing the ``if gate_marker is None``
    guard makes this fail.
    """
    factory = _factory([_pending_gate(gate_marker=_STAMP, run_marker=None)], gate_claims=[], run_claims=[(_CLAIM,)])
    append = AsyncMock(return_value=MagicMock())

    with _patches(append):
        recorded = await record_pending_expiry_evidence(factory, _ORG)

    assert recorded == 1
    updates = _executed_claim_updates(factory)
    assert not any("expiry_gate_event_recorded_at" in sql for sql in updates)
    assert sum("expiry_evidence_recorded_at" in sql for sql in updates) == 1


async def test_redrive_never_executes_the_run_update_when_its_marker_is_set() -> None:
    """Run-scoped marker already set: the run UPDATE must NOT execute at all.

    The mirror of the gate case: assert the only executed claim UPDATE carries
    ``expiry_gate_event_recorded_at`` and none carries ``expiry_evidence_recorded_at``.
    Removing the ``if run_marker is None`` guard makes this fail.
    """
    factory = _factory([_pending_gate(gate_marker=None, run_marker=_STAMP)], gate_claims=[(_CLAIM,)], run_claims=[])
    append = AsyncMock(return_value=MagicMock())

    with _patches(append):
        recorded = await record_pending_expiry_evidence(factory, _ORG)

    assert recorded == 0
    updates = _executed_claim_updates(factory)
    assert sum("expiry_gate_event_recorded_at" in sql for sql in updates) == 1
    assert not any("expiry_evidence_recorded_at" in sql for sql in updates)


async def test_redrive_marks_both_events_as_backfilled() -> None:
    """Both events a re-drive writes carry a backfill marker."""
    factory = _factory([_pending_gate()], gate_claims=[(_CLAIM,)], run_claims=[(_CLAIM,)])
    append = AsyncMock(return_value=MagicMock())

    with _patches(append):
        await record_pending_expiry_evidence(factory, _ORG)

    gate_payload = _calls_for(append, EXPIRY_EVENT_TYPE)[0]["payload_json"]
    run_payload = _calls_for(append, RUN_EVIDENCE_EVENT_TYPE)[0]["payload_json"]
    assert gate_payload["backfilled"] is True
    assert run_payload["reason"] == "evidence_backfill"


async def test_normal_path_payload_is_not_marked_backfilled() -> None:
    """The normal (this-tick) path carries NO backfill marker."""
    factory = _factory([_undecided_gate()], gate_claims=[(_CLAIM,)], run_claims=[(_CLAIM,)])
    append = AsyncMock(return_value=MagicMock())

    with _patches(append):
        await record_review_expiry_outcomes(factory, [(_RUN, _ORG)])

    gate_payload = _calls_for(append, EXPIRY_EVENT_TYPE)[0]["payload_json"]
    run_payload = _calls_for(append, RUN_EVIDENCE_EVENT_TYPE)[0]["payload_json"]
    assert "backfilled" not in gate_payload
    assert run_payload["reason"] is None


async def test_redrive_read_failure_logs_and_does_not_raise(caplog: pytest.LogCaptureFixture) -> None:
    """A failed pending read is loud and swallowed -- the tick continues."""
    factory = _factory([], gate_claims=[], run_claims=[])
    factory.return_value.__aenter__.return_value.execute = AsyncMock(side_effect=RuntimeError("read failed"))

    with (
        patch("farna.db.background.set_rls_org", new=AsyncMock()),
        patch("farna.db.background.set_rls_execution_context", new=AsyncMock()),
        caplog.at_level(logging.WARNING),
    ):
        recorded = await record_pending_expiry_evidence(factory, _ORG)

    assert recorded == 0
    assert any(EXPIRY_AUDIT_LOG_KEY in record.message for record in caplog.records)


async def test_redrive_cancelled_error_during_selection_propagates() -> None:
    """Cancellation during the pending read is never swallowed."""
    factory = _factory([], gate_claims=[], run_claims=[])
    factory.return_value.__aenter__.return_value.execute = AsyncMock(side_effect=asyncio.CancelledError)

    with (
        patch("farna.db.background.set_rls_org", new=AsyncMock()),
        patch("farna.db.background.set_rls_execution_context", new=AsyncMock()),
        pytest.raises(asyncio.CancelledError),
    ):
        await record_pending_expiry_evidence(factory, _ORG)
