"""Unit tests for FAR-2938 triage confidence thresholding and human fallback.

The pure decision/aggregation functions are exercised directly; the DB-backed
fallback-rate query is proved against a real in-memory SQLite engine (the same
dialect-parity approach the run-classification suite uses).
"""

from __future__ import annotations

import uuid
from collections.abc import AsyncGenerator
from datetime import UTC, datetime, timedelta
from typing import Any, cast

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


@pytest.mark.parametrize(
    "config",
    [
        None,
        {},
        {"unrelated": "value"},
        {"triage": {"unrelated": "value"}},
        "not-a-mapping",
    ],
)
def test_coerce_absent_threshold_reports_default_not_configured(config: object) -> None:
    threshold, source = coerce_confidence_threshold(config)  # type: ignore[arg-type]
    assert threshold == pytest.approx(0.7)
    assert source == "default"


def test_coerce_nested_configured_threshold_marks_source() -> None:
    threshold, source = coerce_confidence_threshold({"triage": {"confidence_threshold": 0.42}})
    assert threshold == pytest.approx(0.42)
    assert source == "configured"


@pytest.mark.parametrize("value", [True, "abc", -1, 2, None])
def test_extract_confidence_rejects_unusable(value: object) -> None:
    assert extract_confidence({"confidence": value}) is None


def test_extract_confidence_accepts_numeric_and_numeric_string() -> None:
    assert extract_confidence({"confidence": 0.8}) == pytest.approx(0.8)
    assert extract_confidence({"confidence": "0.25"}) == pytest.approx(0.25)
    assert extract_confidence({"confidence": float("nan")}) is None


def test_triage_report_helpers_reject_malformed_records_and_payloads() -> None:
    from farna.core import triage

    assert triage._looks_like_triage_report(None) is False
    assert triage._looks_like_triage_report({"confidence": 0.8}) is False
    assert triage._embedded_record_owner({"triage": {"threshold": 0.7}}) is None

    malformed = [
        {"threshold": "bad"},
        {"threshold": 0.7, "confidence": "bad"},
        {"threshold": 0.7, "confidence": 0.8, "auto_applied": "yes", "requires_human": True, "reason": "x"},
        {"threshold": 0.7, "confidence": 0.8, "auto_applied": False, "requires_human": True, "reason": 3},
    ]
    assert all(triage.record_from_mapping(value) is None for value in malformed)


def test_label_extraction_and_comment_cover_bounded_variants() -> None:
    from farna.core import triage

    assert not triage._extract_labels({"suggested_labels": "not-a-list"})
    labels = triage._extract_labels({"suggested_labels": [f"label-{i}" for i in range(60)]})
    assert len(labels) == 50
    assert triage._build_comment({"summary": "summary"}, (), 0.8).startswith("Triaged with confidence")
    assert "Suggested labels" in triage._build_comment({}, ("bug",), 0.8)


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


def test_find_triage_report_none_for_non_mapping_outputs() -> None:
    assert find_triage_report(None) is None
    assert find_triage_report(cast(Any, "not-outputs")) is None


def test_find_triage_report_tolerates_non_mapping_node_values() -> None:
    outputs = {"n0": "not-a-mapping", "n1": _REPORT}
    assert find_triage_report(outputs) is _REPORT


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
    assert payload["human_fields"] == list(TRIAGE_HUMAN_FIELDS)


def test_recomputed_record_never_claims_auto_applied_without_apply_evidence() -> None:
    """A raw agent report (no apply record) means nothing was written, so an
    above-threshold confidence must NOT be recorded as auto-applied."""
    record = build_run_triage_record({"issue-triage-agent": _REPORT}, None)
    assert record is not None
    assert record.confidence == pytest.approx(0.9)
    assert record.auto_applied is False
    assert record.requires_human is True


_APPLY_RECORD = {
    "confidence": 0.9,
    "threshold": 0.95,
    "auto_applied": False,
    "requires_human": True,
    "reason": REASON_BELOW_THRESHOLD,
    "labels": [],
    "human_fields": list(TRIAGE_HUMAN_FIELDS),
    "threshold_source": "node_config",
}


def test_find_triage_report_prefers_embedded_record_from_a_later_node() -> None:
    """The shipped graph's agent node sorts before the apply node; the apply
    node's embedded record must still win over the earlier raw report."""
    outputs = {
        "issue-triage-agent": _REPORT,
        "triage-apply": {**_REPORT, TRIAGE_RECORD_KEY: _APPLY_RECORD},
    }
    found = find_triage_report(outputs)
    assert found is not None
    assert found[TRIAGE_RECORD_KEY] == _APPLY_RECORD


def test_find_triage_report_finds_embedded_record_in_nested_envelope() -> None:
    outputs = {"apply": {"output": {**_REPORT, TRIAGE_RECORD_KEY: _APPLY_RECORD}}}
    found = find_triage_report(outputs)
    assert found is not None
    assert found[TRIAGE_RECORD_KEY] == _APPLY_RECORD


def test_build_record_prefers_the_apply_record_over_earlier_raw_report() -> None:
    outputs = {
        "issue-triage-agent": _REPORT,
        "triage-apply": {**_REPORT, TRIAGE_RECORD_KEY: _APPLY_RECORD},
    }
    record = build_run_triage_record(outputs, {"confidence_threshold": 0.1})
    assert record is not None
    # The apply node's 0.95 / node_config wins over the run-input 0.1 recompute.
    assert record.threshold == pytest.approx(0.95)
    assert record.threshold_source == "node_config"
    assert record.auto_applied is False
    assert record.requires_human is True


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
    owner_team_id: uuid.UUID | None = None,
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
        owner_team_id=owner_team_id,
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


async def test_query_fallback_rate_signals_truncation_at_the_row_cap(session: AsyncSession) -> None:
    now = datetime.now(UTC)
    window_from = now - timedelta(days=7)
    async with session.begin():
        for days in (1, 2, 3):
            await _add_run(
                session,
                completed_at=now - timedelta(days=days),
                classification={"value": "no_delivery", TRIAGE_RECORD_KEY: {"requires_human": True}},
            )

    async with session.begin():
        capped = await query_fallback_rate(session, org_id=_ORG, date_from=window_from, date_to=now, limit=2)
    assert capped.truncated is True
    assert capped.total == 2

    async with session.begin():
        uncapped = await query_fallback_rate(session, org_id=_ORG, date_from=window_from, date_to=now, limit=10)
    assert uncapped.truncated is False
    assert uncapped.total == 3


async def test_query_fallback_rate_exactly_at_the_cap_is_not_truncated(session: AsyncSession) -> None:
    """A window holding exactly ``limit`` rows is complete, not truncated."""
    now = datetime.now(UTC)
    window_from = now - timedelta(days=7)
    async with session.begin():
        for days in (1, 2):
            await _add_run(
                session,
                completed_at=now - timedelta(days=days),
                classification={"value": "no_delivery", TRIAGE_RECORD_KEY: {"requires_human": True}},
            )

    async with session.begin():
        rate = await query_fallback_rate(session, org_id=_ORG, date_from=window_from, date_to=now, limit=2)
    assert rate.total == 2
    assert rate.truncated is False


async def test_query_fallback_rate_scopes_to_the_callers_teams(session: AsyncSession) -> None:
    """A scoped caller sees own-team + org-level runs only (#1795)."""
    now = datetime.now(UTC)
    window_from = now - timedelta(days=7)
    team_a = uuid.uuid4()
    team_b = uuid.uuid4()
    other_pipeline = uuid.uuid4()
    async with session.begin():
        session.add(
            Pipeline(
                id=other_pipeline,
                organisation_id=_ORG,
                name="other-team-pipeline",
                account_id=uuid.uuid4(),
                owner_team_id=team_b,
                workspace_id=uuid.uuid4(),
            )
        )
        await session.flush()
        await _add_run(
            session,
            completed_at=now - timedelta(days=1),
            classification={TRIAGE_RECORD_KEY: {"requires_human": True}},
            owner_team_id=team_a,
        )
        await _add_run(
            session,
            completed_at=now - timedelta(days=2),
            classification={TRIAGE_RECORD_KEY: {"requires_human": False}},
            owner_team_id=team_b,
        )
        await _add_run(
            session,
            completed_at=now - timedelta(days=3),
            classification={TRIAGE_RECORD_KEY: {"requires_human": False}},
            owner_team_id=None,
        )
        # Legacy run: no owner stamp, but its pipeline belongs to another team.
        await _add_run(
            session,
            completed_at=now - timedelta(days=4),
            classification={TRIAGE_RECORD_KEY: {"requires_human": True}},
            owner_team_id=None,
            pipeline_id=other_pipeline,
        )

    async with session.begin():
        scoped = await query_fallback_rate(session, org_id=_ORG, date_from=window_from, date_to=now, team_ids=(team_a,))
    assert scoped.total == 2
    assert scoped.fallbacks == 1
    assert scoped.auto_applied == 1

    async with session.begin():
        unscoped = await query_fallback_rate(session, org_id=_ORG, date_from=window_from, date_to=now)
    assert unscoped.total == 4


async def test_query_fallback_rate_cannot_reach_another_teams_pipeline(session: AsyncSession) -> None:
    """A team-scoped viewer cannot read another team's runs, even via pipeline_id.

    The route forwards the caller's ``pipeline_id`` verbatim, so the boundary
    must hold in the query itself: a viewer may pass another team's pipeline id
    without that parameter widening what they can read.
    """
    now = datetime.now(UTC)
    window_from = now - timedelta(days=7)
    team_a = uuid.uuid4()
    team_b = uuid.uuid4()
    team_b_pipeline = uuid.uuid4()
    async with session.begin():
        session.add(
            Pipeline(
                id=team_b_pipeline,
                organisation_id=_ORG,
                name="team-b-pipeline",
                account_id=uuid.uuid4(),
                owner_team_id=team_b,
                workspace_id=uuid.uuid4(),
            )
        )
        await session.flush()
        await _add_run(
            session,
            completed_at=now - timedelta(days=1),
            classification={TRIAGE_RECORD_KEY: {"requires_human": True}},
            owner_team_id=team_a,
        )
        await _add_run(
            session,
            completed_at=now - timedelta(days=2),
            classification={TRIAGE_RECORD_KEY: {"requires_human": False}},
            owner_team_id=team_b,
        )
        # Legacy team-B run: no owner stamp, but its pipeline belongs to team B.
        await _add_run(
            session,
            completed_at=now - timedelta(days=3),
            classification={TRIAGE_RECORD_KEY: {"requires_human": True}},
            owner_team_id=None,
            pipeline_id=team_b_pipeline,
        )

    async with session.begin():
        scoped = await query_fallback_rate(session, org_id=_ORG, date_from=window_from, date_to=now, team_ids=(team_a,))
    assert scoped.total == 1
    assert scoped.fallbacks == 1

    async with session.begin():
        escaped = await query_fallback_rate(
            session,
            org_id=_ORG,
            date_from=window_from,
            date_to=now,
            team_ids=(team_a,),
            pipeline_id=team_b_pipeline,
        )
    assert escaped.total == 0
    assert escaped.rate is None

    # Sanity: the same pipeline IS readable by an unscoped (admin) caller, so
    # the zero above is the boundary, not an empty pipeline.
    async with session.begin():
        unscoped = await query_fallback_rate(session, org_id=_ORG, date_from=window_from, date_to=now, pipeline_id=team_b_pipeline)
    assert unscoped.total == 1


async def test_query_fallback_rate_empty_team_boundary_sees_org_level_only(session: AsyncSession) -> None:
    """An empty membership tuple fails closed to org-level runs only."""
    now = datetime.now(UTC)
    window_from = now - timedelta(days=7)
    async with session.begin():
        await _add_run(
            session,
            completed_at=now - timedelta(days=1),
            classification={TRIAGE_RECORD_KEY: {"requires_human": True}},
            owner_team_id=uuid.uuid4(),
        )
        await _add_run(
            session,
            completed_at=now - timedelta(days=2),
            classification={TRIAGE_RECORD_KEY: {"requires_human": False}},
            owner_team_id=None,
        )

    async with session.begin():
        rate = await query_fallback_rate(session, org_id=_ORG, date_from=window_from, date_to=now, team_ids=())
    assert rate.total == 1
    assert rate.auto_applied == 1


def test_fallback_rate_dict_carries_truncation_signal() -> None:
    rate = compute_fallback_rate([{"requires_human": True}])
    assert rate.truncated is False
    assert rate.to_dict()["truncated"] is False


async def test_query_fallback_rate_skips_non_mapping_classification(session: AsyncSession) -> None:
    now = datetime.now(UTC)
    window_from = now - timedelta(days=7)
    async with session.begin():
        await _add_run(
            session,
            completed_at=now - timedelta(days=1),
            classification=cast(Any, ["not", "a", "mapping"]),
        )
        await _add_run(
            session,
            completed_at=now - timedelta(days=2),
            classification={"value": "no_delivery", TRIAGE_RECORD_KEY: {"requires_human": True}},
        )

    async with session.begin():
        rate = await query_fallback_rate(session, org_id=_ORG, date_from=window_from, date_to=now)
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
