"""The activity report reports what exists, and grades how it knows it.

Drives the real generator against an in-memory SQLite schema so the report
queries, the provenance grading and the scheduled-export parity are all
exercised end to end. The self-reported guard is the acceptance test: the
agent-reported pull-request links must never surface as observed.
"""

from __future__ import annotations

import json
import uuid
from collections.abc import AsyncGenerator, Iterator
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any

import pytest
from sqlalchemy import Table
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker, create_async_engine

from farna.core.reports.activity_report import (
    PROVENANCE_DERIVED,
    PROVENANCE_OBSERVED,
    PROVENANCE_SELF_REPORTED,
    Fact,
    ProvenanceError,
    format_activity_report,
    generate_activity_report,
    make_fact,
)
from farna.core.reports.scheduler import get_formatter, get_generator
from farna.db.models.account import Account
from farna.db.models.audit_event import AuditEvent
from farna.db.models.base import Base
from farna.db.models.hitl_claim import HitlClaim
from farna.db.models.organisation import Organisation
from farna.db.models.pipeline import Pipeline
from farna.db.models.pipeline_snapshot import PipelineSnapshot
from farna.db.models.run import Run
from farna.db.models.scheduled_report import ScheduledReport

_ORG = uuid.UUID("00000000-0000-0000-0000-0000000000aa")
_ACCOUNT = uuid.UUID("00000000-0000-0000-0000-0000000000a1")
_PIPELINE = uuid.UUID("00000000-0000-0000-0000-0000000000b1")
_SNAPSHOT = uuid.UUID("00000000-0000-0000-0000-0000000000c1")

_START = datetime(2026, 1, 1, tzinfo=UTC)
_END = datetime(2026, 1, 8, tzinfo=UTC)

_TABLES: list[Table] = [
    Organisation.__table__,
    Account.__table__,
    Pipeline.__table__,
    PipelineSnapshot.__table__,
    Run.__table__,
    HitlClaim.__table__,
    AuditEvent.__table__,
    ScheduledReport.__table__,
]


class _Ids:
    # Distinct but stable ids so assertions can name the run they refer to.
    delivered = uuid.UUID("10000000-0000-0000-0000-000000000001")
    failed = uuid.UUID("10000000-0000-0000-0000-000000000002")
    rejected = uuid.UUID("10000000-0000-0000-0000-000000000003")
    policy_stop = uuid.UUID("10000000-0000-0000-0000-000000000004")


def _run(run_id: uuid.UUID, *, status: str, run_number: int, classification: dict[str, Any], created_at: datetime) -> Run:
    return Run(
        id=run_id,
        organisation_id=_ORG,
        pipeline_id=_PIPELINE,
        snapshot_id=_SNAPSHOT,
        trigger_type="manual",
        status=status,
        run_number=run_number,
        input_hash="a" * 64,
        langgraph_thread_id=f"thread-{run_number}",
        created_at=created_at,
        completed_at=created_at,
        run_classification=classification,
    )


@pytest.fixture
async def engine() -> AsyncGenerator[AsyncEngine, None]:
    eng = create_async_engine("sqlite+aiosqlite://", echo=False)
    async with eng.begin() as conn:
        await conn.run_sync(lambda sync_conn: Base.metadata.create_all(sync_conn, tables=_TABLES))
        # The fixture seeds only the tables the report reads; FKs to teams /
        # triggers / environment profiles are deliberately not created.
        await conn.exec_driver_sql("PRAGMA foreign_keys = OFF")
    yield eng
    await eng.dispose()


@pytest.fixture
async def session(engine: AsyncEngine) -> AsyncGenerator[AsyncSession, None]:
    maker = async_sessionmaker(engine, expire_on_commit=False)
    async with maker() as s:
        s.add(Organisation(id=_ORG, name="Acme", slug="acme"))
        s.add(Account(id=_ACCOUNT, display_name="Ada Reviewer", email="ada@example.com", kind="human"))
        s.add(
            Pipeline(
                id=_PIPELINE,
                organisation_id=_ORG,
                name="Delivery",
                account_id=_ACCOUNT,
                graph_nodes_json=[],
            )
        )
        await s.flush()
        s.add(
            PipelineSnapshot(
                id=_SNAPSHOT,
                organisation_id=_ORG,
                pipeline_id=_PIPELINE,
                snapshot_version=1,
                graph_json={},
                connector_bindings_json=[],
                schema_pins_json=[],
                prompt_pins_json=[],
                model_backend_pins_json=[{"agent_id": "a1", "model_backend_id": "b1", "model_id": "deepseek-v4"}],
                guardrail_pins_json=[{"guardrail_id": "g1"}],
                policy_gate_pins_json=[{"policy_gate_id": "pg1"}],
                default_autonomy_level="manual_approval",
                max_autonomy_level="notify_on_complete",
            )
        )
        s.add_all(
            [
                _run(
                    _Ids.delivered,
                    status="complete",
                    run_number=1,
                    classification={
                        "value": "delivered",
                        "reason": "pr_delivered",
                        "delivered_pr_urls": ["https://github.com/acme/repo/pull/7"],
                        "delivery_confidence": "agent_reported",
                        "pr_url_provenance": {"https://github.com/acme/repo/pull/7": "declared"},
                    },
                    created_at=datetime(2026, 1, 2, tzinfo=UTC),
                ),
                _run(
                    _Ids.failed,
                    status="failed",
                    run_number=2,
                    classification={"value": "no_delivery", "reason": "source_error"},
                    created_at=datetime(2026, 1, 3, tzinfo=UTC),
                ),
                _run(
                    _Ids.rejected,
                    status="rejected",
                    run_number=3,
                    classification={"value": "excluded", "reason": "hitl_rejected"},
                    created_at=datetime(2026, 1, 4, tzinfo=UTC),
                ),
                _run(
                    _Ids.policy_stop,
                    status="eval_failed",
                    run_number=4,
                    classification={"value": "no_delivery", "reason": "benign_outcome"},
                    created_at=datetime(2026, 1, 5, tzinfo=UTC),
                ),
            ]
        )
        s.add(
            HitlClaim(
                organisation_id=_ORG,
                run_id=_Ids.rejected,
                pipeline_id=_PIPELINE,
                review_id="hitl_review_node_a_node_b",
                decision="rejected",
                decided_by=_ACCOUNT,
                decision_at=datetime(2026, 1, 4, 12, tzinfo=UTC),
                expires_at=datetime(2026, 1, 5, tzinfo=UTC),
            )
        )
        s.add(
            AuditEvent(
                organisation_id=_ORG,
                event_type="run.autonomy_level_applied",
                resource_type="run",
                resource_id=_Ids.delivered,
                payload_json={"autonomy_level": "notify_on_complete", "gate_outcome": "fired", "human_only": True},
                created_at=datetime(2026, 1, 2, 1, tzinfo=UTC),
            )
        )
        await s.flush()
        yield s


def _facts(value: Any) -> Iterator[dict[str, Any]]:
    """Yield every fact-shaped dict nested anywhere in the report."""
    if isinstance(value, dict):
        if set(value) == {"value", "provenance", "source"}:
            yield value
            return
        for child in value.values():
            yield from _facts(child)
    elif isinstance(value, list):
        for child in value:
            yield from _facts(child)


def _run_row(report: dict[str, Any], run_id: uuid.UUID) -> dict[str, Any]:
    for row in report["runs"]:
        if row["run_id"]["value"] == str(run_id):
            return row
    raise AssertionError(f"run {run_id} not in report")


async def test_report_includes_failures_refusals_and_escalations(session: AsyncSession) -> None:
    report = await generate_activity_report(session, _ORG, {"start": _START.isoformat(), "end": _END.isoformat()})

    assert [row["run_id"]["value"] for row in report["failures"]] == [str(_Ids.failed)]
    assert [row["run_id"]["value"] for row in report["refusals"]] == [str(_Ids.rejected)]
    assert [row["run_id"]["value"] for row in report["policy_stops"]] == [str(_Ids.policy_stop)]
    assert [row["run_id"]["value"] for row in report["escalations"]] == [str(_Ids.delivered)]
    assert report["summary"]["runs_failed"]["value"] == 1
    assert report["summary"]["changes_refused"]["value"] == 1
    assert report["summary"]["policy_stops"]["value"] == 1


async def test_report_links_each_row_to_its_run(session: AsyncSession) -> None:
    report = await generate_activity_report(session, _ORG, {"start": _START.isoformat(), "end": _END.isoformat()})

    for row in report["runs"]:
        assert row["links"]["value"]["run"] == f"/runs/{row['run_id']['value']}"
    approval = report["approvals"][0]
    assert approval["links"]["value"]["run"] == f"/runs/{_Ids.rejected}"


async def test_approval_records_the_approver(session: AsyncSession) -> None:
    report = await generate_activity_report(session, _ORG, {"start": _START.isoformat(), "end": _END.isoformat()})

    approvals = report["approvals"]
    assert len(approvals) == 1
    approval = approvals[0]
    assert approval["decision"]["provenance"] == PROVENANCE_OBSERVED
    assert approval["approver"]["value"]["display_name"] == "Ada Reviewer"
    assert approval["approver"]["value"]["account_id"] == str(_ACCOUNT)


async def test_every_fact_carries_a_provenance_grade(session: AsyncSession) -> None:
    report = await generate_activity_report(session, _ORG, {"start": _START.isoformat(), "end": _END.isoformat()})

    facts = list(_facts(report))
    # A generous lower bound: one graded fact per run field across four runs.
    assert len(facts) > 40
    assert {fact["provenance"] for fact in facts} <= {PROVENANCE_OBSERVED, PROVENANCE_DERIVED, PROVENANCE_SELF_REPORTED}


async def test_self_reported_delivery_cannot_render_as_observed(session: AsyncSession) -> None:
    report = await generate_activity_report(session, _ORG, {"start": _START.isoformat(), "end": _END.isoformat()})
    row = _run_row(report, _Ids.delivered)

    delivery = row["delivery"]
    assert delivery["provenance"] == PROVENANCE_SELF_REPORTED
    assert delivery["value"]["pr_urls"] == ["https://github.com/acme/repo/pull/7"]
    # The raw value is reachable, but only through the observed accessor when
    # the grade actually is observed.
    self_reported = Fact(value=delivery["value"], provenance=delivery["provenance"], source=delivery["source"])
    with pytest.raises(ProvenanceError):
        self_reported.as_observed()


async def test_model_and_policy_are_observed_from_the_snapshot(session: AsyncSession) -> None:
    report = await generate_activity_report(session, _ORG, {"start": _START.isoformat(), "end": _END.isoformat()})
    row = _run_row(report, _Ids.delivered)

    assert row["model"]["provenance"] == PROVENANCE_OBSERVED
    assert row["model"]["value"] == ["deepseek-v4"]
    assert row["policy"]["guardrail_count"]["value"] == 1
    assert row["policy"]["policy_gates"]["provenance"] == PROVENANCE_OBSERVED
    assert row["autonomy"]["provenance"] == PROVENANCE_OBSERVED
    assert row["autonomy"]["value"]["gate_outcome"] == "fired"


async def test_gaps_explain_what_could_not_be_observed(session: AsyncSession) -> None:
    report = await generate_activity_report(session, _ORG, {"start": _START.isoformat(), "end": _END.isoformat()})

    fields = {gap["field"] for gap in report["gaps"]}
    assert "delivery.pr_urls" in fields
    assert "commit_links" in fields
    delivery_gap = next(gap for gap in report["gaps"] if gap["field"].startswith("delivery."))
    assert delivery_gap["run_count"] == 1
    assert str(_Ids.delivered) in delivery_gap["run_ids"]


async def test_scheduled_generator_matches_the_on_demand_view(session: AsyncSession) -> None:
    config = {"start": _START.isoformat(), "end": _END.isoformat()}
    on_demand = await generate_activity_report(session, _ORG, config)

    scheduled_generator = get_generator("activity")
    assert scheduled_generator is generate_activity_report
    scheduled = await scheduled_generator(session, _ORG, dict(config))

    for key in ("summary", "runs", "changes", "failures", "refusals", "policy_stops", "escalations", "approvals", "gaps"):
        assert scheduled[key] == on_demand[key]
    # The formatter wraps the same report, not a parallel rendering.
    assert get_formatter("activity") is format_activity_report


async def test_scheduled_export_renders_the_same_content(session: AsyncSession) -> None:
    report = await generate_activity_report(session, _ORG, {"start": _START.isoformat(), "end": _END.isoformat()})
    payload = format_activity_report({**report, "format": "json", "generated_at": "fixed"})

    body = json.loads(payload["body_text"])
    assert body["runs"] == report["runs"]
    assert body["failures"] == report["failures"]
    assert body["gaps"] == report["gaps"]
    assert "activity report" in payload["subject"]


async def test_csv_export_is_a_flat_period_table(session: AsyncSession) -> None:
    report = await generate_activity_report(session, _ORG, {"start": _START.isoformat(), "end": _END.isoformat()})
    payload = format_activity_report({**report, "format": "csv"})

    lines = payload["body_text"].strip().splitlines()
    assert lines[0].split(",")[0] == "run_id"
    # Header plus one row per run in the period.
    assert len(lines) == 1 + len(report["runs"])
    assert "deepseek-v4" in payload["body_text"]


def test_fact_rejects_a_self_reported_value_as_observed() -> None:
    fact = make_fact({"pr_url": "https://example.com/pr/1"}, PROVENANCE_SELF_REPORTED, "agent output")
    wrapped = Fact(value=fact["value"], provenance=fact["provenance"], source=fact["source"])
    with pytest.raises(ProvenanceError, match="self_reported"):
        wrapped.as_observed()


def test_fact_rejects_an_unknown_grade() -> None:
    with pytest.raises(ProvenanceError, match="unknown provenance grade"):
        Fact(value=1, provenance="guessed", source="nowhere")


@pytest.mark.parametrize(
    ("config", "match"),
    [
        ({"start": "2026-01-08T00:00:00+00:00", "end": "2026-01-01T00:00:00+00:00"}, "start must be before end"),
        ({"start": "not-a-date", "end": "2026-01-08T00:00:00+00:00"}, "Invalid activity report start"),
        ({"start": "2026-01-01T00:00:00+00:00", "end": "2026-01-08T00:00:00+00:00", "format": "xml"}, "Unsupported activity report format"),
    ],
)
async def test_invalid_config_is_rejected(session: AsyncSession, config: dict[str, str], match: str) -> None:
    with pytest.raises(ValueError, match=match):
        await generate_activity_report(session, _ORG, config)


async def test_empty_period_reports_no_activity(session: AsyncSession) -> None:
    report = await generate_activity_report(
        session,
        _ORG,
        {"start": datetime(2025, 1, 1, tzinfo=UTC).isoformat(), "end": datetime(2025, 1, 8, tzinfo=UTC).isoformat()},
    )

    assert report["summary"]["total_runs"]["value"] == 0
    assert not report["runs"]
    assert not report["failures"]


async def test_on_demand_route_returns_the_report(session: AsyncSession) -> None:
    from farna.api.routes.activity_reports import get_activity_report

    await session.commit()
    principal = SimpleNamespace(organisation_id=_ORG, account_id=_ACCOUNT)

    report = await get_activity_report(
        date_from=_START,
        date_to=_END,
        format="json",
        principal=principal,
        session=session,
    )

    assert report["summary"]["total_runs"]["value"] == 4
    assert report["summary"]["runs_failed"]["value"] == 1

    csv_response = await get_activity_report(
        date_from=_START,
        date_to=_END,
        format="csv",
        principal=principal,
        session=session,
    )
    assert csv_response.media_type == "text/csv"
    assert csv_response.body.decode().splitlines()[0].startswith("run_id")


async def test_on_demand_route_rejects_an_invalid_period(session: AsyncSession) -> None:
    from fastapi import HTTPException

    from farna.api.routes.activity_reports import get_activity_report

    await session.commit()
    principal = SimpleNamespace(organisation_id=_ORG, account_id=_ACCOUNT)

    with pytest.raises(HTTPException) as exc_info:
        await get_activity_report(
            date_from=_END,
            date_to=_START,
            format="json",
            principal=principal,
            session=session,
        )

    assert exc_info.value.status_code == 422


async def test_schedule_route_stores_an_activity_report(session: AsyncSession) -> None:
    from farna.api.routes.activity_reports import (
        ActivityReportScheduleRequest,
        create_activity_report_schedule,
    )

    await session.commit()
    principal = SimpleNamespace(organisation_id=_ORG, account_id=_ACCOUNT)
    request = ActivityReportScheduleRequest(
        name="Weekly agent activity",
        cron_expression="0 9 * * 1",
        start=_START,
        end=_END,
        format="json",
        recipients=["ops@example.com"],
    )

    response = await create_activity_report_schedule(request=request, principal=principal, session=session)

    assert response.report_type == "activity"
    assert response.next_send_at is not None
    stored = (await session.execute(ScheduledReport.__table__.select())).all()
    assert len(stored) == 1
    assert stored[0].report_type == "activity"
