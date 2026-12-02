"""Unit tests for FAR-2938 triage confidence thresholding and human fallback.

The pure decision/aggregation functions are exercised directly; the DB-backed
fallback-rate query is proved against a real in-memory SQLite engine (the same
dialect-parity approach the run-classification suite uses).
"""

from __future__ import annotations

import uuid
from collections.abc import AsyncGenerator
from datetime import UTC, datetime, timedelta
from typing import cast

import pytest
from sqlalchemy import StaticPool, Table
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker, create_async_engine

from farna.core.triage import (
    DEFAULT_TRIAGE_CONFIDENCE_THRESHOLD,
    REASON_ABOVE_THRESHOLD,
    REASON_BELOW_THRESHOLD,
    REASON_MISSING_CONFIDENCE,
    TRIAGE_HUMAN_FIELDS,
    TRIAGE_RECORD_KEY,
    build_run_triage_record,
    coerce_confidence_threshold,
    compute_fallback_rate,
    evaluate_triage,
    extract_confidence,
    find_triage_report,
    query_fallback_rate,
    resolve_confidence_threshold,
)
from farna.db.models.base import Base
from farna.db.models.pipeline import Pipeline
from farna.db.models.pipeline_snapshot import PipelineSnapshot
from farna.db.models.run import Run
from farna.db.models.run_node_outputs import RunNodeOutput

_ORG = uuid.UUID("00000000-0000-0000-0000-0000000000aa")
_PIPELINE = uuid.UUID("00000000-0000-0000-0000-0000000000bb")
_OTHER_PIPELINE = uuid.UUID("00000000-0000-0000-0000-0000000000cc")
_SNAPSHOT = uuid.UUID("00000000-0000-0000-0000-0000000000dd")


# ---------------------------------------------------------------------------
# threshold configuration
# ---------------------------------------------------------------------------


def test_default_threshold_is_point_seven() -> None:
    assert pytest.approx(0.7) == DEFAULT_TRIAGE_CONFIDENCE_THRESHOLD
    assert resolve_confidence_threshold(None) == pytest.approx(0.7)
    assert resolve_confidence_threshold({}) == pytest.approx(0.7)


def test_threshold_reads_top_level_config() -> None:
    assert resolve_confidence_threshold({"confidence_threshold": 0.55}) == pytest.approx(0.55)


def test_threshold_reads_nested_triage_config() -> None:
    assert resolve_confidence_threshold({"triage": {"confidence_threshold": 0.42}}) == pytest.approx(0.42)


def test_numeric_string_threshold_is_accepted() -> None:
    assert resolve_confidence_threshold({"confidence_threshold": "0.9"}) == pytest.approx(0.9)


@pytest.mark.parametrize("bad", [True, False, "high", -0.1, 1.1, object()])
def test_invalid_threshold_raises(bad: object) -> None:
    with pytest.raises(ValueError, match="confidence_threshold"):
        resolve_confidence_threshold({"confidence_threshold": bad})


def test_coerce_invalid_threshold_fails_safe_with_source() -> None:
    threshold, source = coerce_confidence_threshold({"confidence_threshold": "nonsense"})
    assert threshold == pytest.approx(0.7)
    assert source == "default_invalid_config"


def test_coerce_configured_threshold_marks_source() -> None:
    threshold, source = coerce_confidence_threshold({"confidence_threshold": 0.6})
    assert threshold == pytest.approx(0.6)
    assert source == "configured"


@pytest.mark.parametrize("value", [True, "abc", -1, 2, None])
def test_extract_confidence_rejects_unusable(value: object) -> None:
    assert extract_confidence({"confidence": value}) is None


def test_extract_confidence_accepts_numeric_and_numeric_string() -> None:
    assert extract_confidence({"confidence": 0.8}) == pytest.approx(0.8)
    assert extract_confidence({"confidence": "0.25"}) == pytest.approx(0.25)


# ---------------------------------------------------------------------------
# decision + fallback semantics
# ---------------------------------------------------------------------------

_REPORT = {
    "category": "bug",
    "priority": "P2",
    "confidence": 0.9,
    "suggested_labels": ["bug", "needs-triage", "bug"],
    "summary": "Login fails on Safari.",
}


def test_above_threshold_applies_labels_and_comment() -> None:
    decision = evaluate_triage(_REPORT, threshold=0.7)
    assert decision.auto_apply is True
    assert decision.requires_human is False
    assert decision.reason == REASON_ABOVE_THRESHOLD
    assert decision.labels == ("bug", "needs-triage")
    assert decision.comment is not None
    assert "Login fails on Safari." in decision.comment


def test_at_threshold_counts_as_above() -> None:
    decision = evaluate_triage({**_REPORT, "confidence": 0.7}, threshold=0.7)
    assert decision.auto_apply is True


def test_below_threshold_applies_nothing() -> None:
    decision = evaluate_triage({**_REPORT, "confidence": 0.3}, threshold=0.7)
    assert decision.auto_apply is False
    assert decision.requires_human is True
    assert decision.reason == REASON_BELOW_THRESHOLD
    assert not decision.labels
    assert decision.comment is None


def test_missing_confidence_falls_back_for_everything() -> None:
    decision = evaluate_triage({"category": "bug", "suggested_labels": ["bug"]}, threshold=0.7)
    assert decision.requires_human is True
    assert decision.auto_apply is False
    assert decision.reason == REASON_MISSING_CONFIDENCE
    assert not decision.labels


@pytest.mark.parametrize("report", [_REPORT, {"category": "bug"}, None])
def test_assignment_and_priority_always_wait_for_a_human(report: object) -> None:
    decision = evaluate_triage(cast(dict, report) if report is not None else None, threshold=0.7)
    assert decision.human_fields == TRIAGE_HUMAN_FIELDS
    assert decision.human_fields == ("assignment", "priority")
    # The persisted record carries the same always-human fields.
    assert decision.to_record().human_fields == TRIAGE_HUMAN_FIELDS


def test_labels_are_deduplicated_and_bounded() -> None:
    report = {**_REPORT, "suggested_labels": ["a", "a", "b", 7, " c "]}
    decision = evaluate_triage(report, threshold=0.7)
    assert decision.labels == ("a", "b", "c")


def test_find_triage_report_ignores_unrelated_confidence() -> None:
    outputs = {"n1": {"confidence": 0.9, "score": 3}}
    assert find_triage_report(outputs) is None


def test_find_triage_report_finds_nested_envelope() -> None:
    outputs = {"n1": {"output": _REPORT, "exit_code": 0}}
    found = find_triage_report(outputs)
    assert found is not None
    assert found["category"] == "bug"


# ---------------------------------------------------------------------------
# per-run record
# ---------------------------------------------------------------------------


def test_build_record_from_outputs_uses_configured_threshold() -> None:
    outputs = {"agent": _REPORT}
    record = build_run_triage_record(outputs, {"confidence_threshold": 0.95})
    assert record is not None
    assert record.threshold == pytest.approx(0.95)
    assert record.confidence == pytest.approx(0.9)
    assert record.auto_applied is False
    assert record.requires_human is True


def test_build_record_is_none_for_non_triage_run() -> None:
    assert build_run_triage_record({"agent": {"summary": "no confidence"}}, {"confidence_threshold": 0.7}) is None


def test_record_dict_carries_confidence_and_threshold() -> None:
    record = build_run_triage_record({"agent": _REPORT}, None)
    assert record is not None
    payload = record.to_dict()
    assert payload["confidence"] == pytest.approx(0.9)
    assert payload["threshold"] == pytest.approx(0.7)
    assert payload["auto_applied"] is True
    assert payload["human_fields"] == list(TRIAGE_HUMAN_FIELDS)


# ---------------------------------------------------------------------------
# fallback-rate aggregation
# ---------------------------------------------------------------------------


def test_fallback_rate_counts_only_well_formed_records() -> None:
    records = [
        {"requires_human": True},
        {"requires_human": False},
        {"requires_human": True},
        None,
        {"not_a_record": 1},
    ]
    rate = compute_fallback_rate(records)
    assert rate.total == 3
    assert rate.fallbacks == 2
    assert rate.auto_applied == 1
    assert rate.rate == pytest.approx(2 / 3)


def test_fallback_rate_is_none_without_data() -> None:
    rate = compute_fallback_rate([])
    assert rate.total == 0
    assert rate.rate is None


# ---------------------------------------------------------------------------
# DB-backed query
# ---------------------------------------------------------------------------

_TABLES: list[Table] = cast(
    list[Table],
    [
        Run.__table__,
        RunNodeOutput.__table__,
        Pipeline.__table__,
        PipelineSnapshot.__table__,
    ],
)


@pytest.fixture
async def engine() -> AsyncGenerator[AsyncEngine, None]:
    eng = create_async_engine("sqlite+aiosqlite://", poolclass=StaticPool, echo=False)
    async with eng.begin() as conn:
        await conn.run_sync(lambda sync_conn: Base.metadata.create_all(sync_conn, tables=_TABLES))
        await conn.exec_driver_sql("PRAGMA foreign_keys = OFF")
    yield eng
    await eng.dispose()


@pytest.fixture
async def session(engine: AsyncEngine) -> AsyncGenerator[AsyncSession, None]:
    maker = async_sessionmaker(engine, expire_on_commit=False, autobegin=False)
    async with maker() as s:
        yield s


async def _add_run(
    session: AsyncSession,
    *,
    completed_at: datetime | None,
    classification: dict | None,
    pipeline_id: uuid.UUID = _PIPELINE,
) -> Run:
    run_id = uuid.uuid4()
    run = Run(
        id=run_id,
        organisation_id=_ORG,
        pipeline_id=pipeline_id,
        snapshot_id=_SNAPSHOT,
        trigger_type="manual",
        status="complete",
        run_number=int(run_id.int % 10**9) + 1,
        input_hash="ih",
        input_payload={},
        langgraph_thread_id=f"thread-{run_id}",
        claim_token="tok",
        cancellation_requested=False,
        completed_at=completed_at,
        run_classification=classification,
    )
    session.add(run)
    await session.flush()
    return run


async def test_query_fallback_rate_aggregates_recorded_runs(session: AsyncSession) -> None:
    now = datetime.now(UTC)
    window_from = now - timedelta(days=7)
    async with session.begin():
        await _add_run(
            session,
            completed_at=now - timedelta(days=1),
            classification={"value": "no_delivery", TRIAGE_RECORD_KEY: {"requires_human": True}},
        )
        await _add_run(
            session,
            completed_at=now - timedelta(days=2),
            classification={"value": "no_delivery", TRIAGE_RECORD_KEY: {"requires_human": True}},
        )
        await _add_run(
            session,
            completed_at=now - timedelta(days=3),
            classification={"value": "no_delivery", TRIAGE_RECORD_KEY: {"requires_human": False}},
        )
        # Non-triage run: no triage record, must not count.
        await _add_run(session, completed_at=now - timedelta(days=4), classification={"value": "delivered"})
        # Outside the window: must not count.
        await _add_run(
            session,
            completed_at=now - timedelta(days=30),
            classification={"value": "no_delivery", TRIAGE_RECORD_KEY: {"requires_human": True}},
        )

    async with session.begin():
        rate = await query_fallback_rate(session, org_id=_ORG, date_from=window_from, date_to=now)
    assert rate.total == 3
    assert rate.fallbacks == 2
    assert rate.auto_applied == 1
    assert rate.rate == pytest.approx(2 / 3)


async def test_query_fallback_rate_filters_by_pipeline(session: AsyncSession) -> None:
    now = datetime.now(UTC)
    window_from = now - timedelta(days=7)
    async with session.begin():
        await _add_run(
            session,
            completed_at=now - timedelta(days=1),
            classification={"value": "no_delivery", TRIAGE_RECORD_KEY: {"requires_human": True}},
        )
        await _add_run(
            session,
            completed_at=now - timedelta(days=1),
            classification={"value": "no_delivery", TRIAGE_RECORD_KEY: {"requires_human": False}},
            pipeline_id=_OTHER_PIPELINE,
        )

    async with session.begin():
        rate = await query_fallback_rate(session, org_id=_ORG, date_from=window_from, date_to=now, pipeline_id=_PIPELINE)
    assert rate.total == 1
    assert rate.fallbacks == 1


def test_find_triage_report_prefers_an_embedded_record_over_a_raw_report() -> None:
    """A normal run has the agent report AND the apply record: the record wins.

    The agent node id sorts before the apply node id here (``agent`` <
    ``apply``), which is the order that used to return the raw report and make
    terminalization recompute at the default threshold.
    """
    embedded = {
        "confidence": 0.9,
        "threshold": 0.95,
        "auto_applied": False,
        "requires_human": True,
        "reason": "below_threshold",
        "labels": [],
        "human_fields": list(TRIAGE_HUMAN_FIELDS),
        "threshold_source": "node_config",
    }
    apply_output = {"output": {**_REPORT, TRIAGE_RECORD_KEY: embedded}}
    outputs = {"agent": _REPORT, "apply": apply_output}

    found = find_triage_report(outputs)
    assert found is not None
    assert found[TRIAGE_RECORD_KEY] == embedded

    record = build_run_triage_record(outputs, None)
    assert record is not None
    assert record.threshold == pytest.approx(0.95)
    assert record.threshold_source == "node_config"
    assert record.requires_human is True
    assert record.auto_applied is False
