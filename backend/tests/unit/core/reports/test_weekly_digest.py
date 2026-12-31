"""The weekly digest is the channel view of the same activity report.

The parity tests are the acceptance guard for FAR-2937's consistency rule: the
digest must report the SAME rows and the SAME counts as the full activity
report, so the two cannot drift. The remaining tests prove the provenance
grades, the org-level cost scoping, the full-record links and both delivery
channels.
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
    generate_activity_report,
)
from farna.core.reports.weekly_digest import (
    _absolute_run_url,
    _blocked_lines,
    _escalation_lines,
    _format_usd,
    _human_change_lines,
    _merged_lines,
    _run_path,
    _run_text,
    _valid_webhook_urls,
    deliver_weekly_digest,
    format_weekly_digest,
    generate_weekly_digest,
)
from farna.db.models.account import Account
from farna.db.models.audit_event import AuditEvent
from farna.db.models.base import Base
from farna.db.models.daily_run_count import OrgDailyRunCount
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
_TEAM = uuid.UUID("00000000-0000-0000-0000-0000000000d1")

_START = datetime(2026, 1, 1, tzinfo=UTC)
_END = datetime(2026, 1, 8, tzinfo=UTC)

#: A deliberately fixed base so link assertions never depend on ambient settings.
_BASE_URL = "https://control.example.com"

_TABLES: list[Table] = [
    Organisation.__table__,
    Account.__table__,
    Pipeline.__table__,
    PipelineSnapshot.__table__,
    Run.__table__,
    HitlClaim.__table__,
    AuditEvent.__table__,
    ScheduledReport.__table__,
    OrgDailyRunCount.__table__,
]


class _Ids:
    delivered = uuid.UUID("10000000-0000-0000-0000-000000000001")
    failed = uuid.UUID("10000000-0000-0000-0000-000000000002")
    rejected = uuid.UUID("10000000-0000-0000-0000-000000000003")
    policy_stop = uuid.UUID("10000000-0000-0000-0000-000000000004")
    manual = uuid.UUID("10000000-0000-0000-0000-000000000005")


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
                workspace_id=uuid.uuid4(),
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
                    status="check_failed",
                    run_number=4,
                    classification={"value": "no_delivery", "reason": "benign_outcome"},
                    created_at=datetime(2026, 1, 5, tzinfo=UTC),
                ),
                _run(
                    _Ids.manual,
                    status="complete",
                    run_number=5,
                    classification={"value": "delivered", "reason": "manual_output"},
                    created_at=datetime(2026, 1, 6, tzinfo=UTC),
                ),
            ]
        )
        s.add_all(
            [
                HitlClaim(
                    organisation_id=_ORG,
                    run_id=_Ids.rejected,
                    pipeline_id=_PIPELINE,
                    review_id="hitl_rejected",
                    decision="rejected",
                    decided_by=_ACCOUNT,
                    decision_at=datetime(2026, 1, 4, 12, tzinfo=UTC),
                    expires_at=datetime(2026, 1, 5, tzinfo=UTC),
                ),
                HitlClaim(
                    organisation_id=_ORG,
                    run_id=_Ids.delivered,
                    pipeline_id=_PIPELINE,
                    review_id="hitl_approved",
                    decision="approved",
                    decided_by=_ACCOUNT,
                    decision_at=datetime(2026, 1, 2, 12, tzinfo=UTC),
                    expires_at=datetime(2026, 1, 3, tzinfo=UTC),
                ),
                HitlClaim(
                    organisation_id=_ORG,
                    run_id=_Ids.manual,
                    pipeline_id=_PIPELINE,
                    review_id="hitl_manual",
                    decision="deliver_manual",
                    decided_by=_ACCOUNT,
                    decision_at=datetime(2026, 1, 6, 12, tzinfo=UTC),
                    expires_at=datetime(2026, 1, 7, tzinfo=UTC),
                ),
            ]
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
        # 10.50 org-level spend inside the period, plus a team row that must NOT
        # be added (the org row already includes it) and a row outside the period.
        s.add_all(
            [
                OrgDailyRunCount(
                    organisation_id=_ORG,
                    team_id=None,
                    run_date=datetime(2026, 1, 2, tzinfo=UTC).date(),
                    run_count=2,
                    total_spend_usd=10.5,
                ),
                OrgDailyRunCount(
                    organisation_id=_ORG,
                    team_id=_TEAM,
                    run_date=datetime(2026, 1, 2, tzinfo=UTC).date(),
                    run_count=2,
                    total_spend_usd=99.0,
                ),
                OrgDailyRunCount(
                    organisation_id=_ORG,
                    team_id=None,
                    run_date=datetime(2025, 12, 31, tzinfo=UTC).date(),
                    run_count=1,
                    total_spend_usd=1000.0,
                ),
            ]
        )
        await s.flush()
        yield s


def _config() -> dict[str, str]:
    return {"start": _START.isoformat(), "end": _END.isoformat(), "base_url": _BASE_URL}


def _facts(value: Any) -> Iterator[dict[str, Any]]:
    """Yield every fact-shaped dict nested anywhere in the digest."""
    if isinstance(value, dict):
        if set(value) == {"value", "provenance", "source"}:
            yield value
            return
        for child in value.values():
            yield from _facts(child)
    elif isinstance(value, list):
        for child in value:
            yield from _facts(child)


async def test_digest_reuses_the_activity_report_rows(session: AsyncSession) -> None:
    activity = await generate_activity_report(session, _ORG, _config())
    digest = await generate_weekly_digest(session, _ORG, _config())

    assert digest["merged"] == activity["changes"]
    assert digest["human_decisions"] == activity["approvals"]
    assert digest["gates_blocked"]["policy_stops"] == activity["policy_stops"]
    assert digest["gates_blocked"]["refusals"] == activity["refusals"]
    assert digest["escalations"] == activity["escalations"]
    assert digest["gaps"] == activity["gaps"]
    assert digest["period"] == activity["period"]
    assert digest["summary"]["agent_changes"]["value"] == len(digest["agent_changes"])
    assert digest["summary"]["human_changes"]["value"] == len(digest["human_changes"])
    assert digest["summary"]["gates_blocked"]["value"] == len(activity["policy_stops"]) + len(activity["refusals"])


async def test_agent_and_human_changes_are_distinguished(session: AsyncSession) -> None:
    digest = await generate_weekly_digest(session, _ORG, _config())

    # Two runs delivered in the period, but one had its output supplied by a
    # human at a deliver_manual gate, so only one is an agent change. One human
    # approved and one rejected.
    assert len(digest["merged"]) == 2
    assert digest["summary"]["agent_changes"]["value"] == 1
    assert digest["summary"]["human_changes"]["value"] == 1
    assert digest["summary"]["human_approvals"]["value"] == 1
    assert digest["summary"]["human_rejections"]["value"] == 1
    agent_run_ids = {row["run_id"]["value"] for row in digest["agent_changes"]}
    human_run_ids = {row["run_id"]["value"] for row in digest["human_changes"]}
    assert str(_Ids.delivered) in agent_run_ids
    assert str(_Ids.manual) not in agent_run_ids
    assert human_run_ids == {str(_Ids.manual)}
    assert digest["human_changes"][0]["decision"]["value"] == "deliver_manual"


async def test_every_figure_carries_a_provenance_grade(session: AsyncSession) -> None:
    digest = await generate_weekly_digest(session, _ORG, _config())

    facts = list(_facts(digest))
    assert len(facts) > 40
    assert {fact["provenance"] for fact in facts} <= {PROVENANCE_OBSERVED, PROVENANCE_DERIVED, PROVENANCE_SELF_REPORTED}
    assert digest["summary"]["cost_usd"]["provenance"] == PROVENANCE_DERIVED
    # The agent-reported pull-request links stay self-reported.
    delivered = next(row for row in digest["merged"] if row["run_id"]["value"] == str(_Ids.delivered))
    assert delivered["delivery"]["provenance"] == PROVENANCE_SELF_REPORTED
    assert delivered["delivery"]["value"]["pr_urls"] == ["https://github.com/acme/repo/pull/7"]


async def test_cost_reads_only_org_level_ledger_rows(session: AsyncSession) -> None:
    digest = await generate_weekly_digest(session, _ORG, _config())

    # 10.50 org-level; the 99.00 team row is already included in the org row and
    # the 1000.00 row is outside the period.
    assert digest["summary"]["cost_usd"]["value"] == 10.5
    assert digest["cost"]["total_usd"] == digest["summary"]["cost_usd"]


async def test_digest_links_to_the_full_record(session: AsyncSession) -> None:
    digest = await generate_weekly_digest(session, _ORG, _config())

    links = digest["links"]
    assert links["activity_report"].startswith(f"{_BASE_URL}/api/v1/activity-reports?")
    assert "date_from=" in links["activity_report"]
    assert "date_to=" in links["activity_report"]
    assert links["activity_report_csv"].endswith("&format=csv")


async def test_formatter_renders_grades_lists_and_links(session: AsyncSession) -> None:
    digest = await generate_weekly_digest(session, _ORG, _config())
    payload = format_weekly_digest(digest)

    assert payload["subject"].startswith("Farna Control weekly digest")
    assert "(derived)" in payload["body_text"]
    assert "(self-reported)" in payload["body_text"]
    assert "deliver_manual" in payload["body_text"]
    assert "Ada Reviewer" in payload["body_text"]
    assert digest["links"]["activity_report"] in payload["body_text"]
    assert digest["links"]["activity_report_csv"] in payload["body_text"]
    blocks = json.dumps(payload["slack_blocks"])
    assert "(derived)" in blocks
    assert digest["links"]["activity_report"] in blocks


async def test_deliverer_sends_to_email_and_slack(session: AsyncSession, monkeypatch: pytest.MonkeyPatch) -> None:
    from farna.core.reports import weekly_digest as weekly_digest_module

    digest = await generate_weekly_digest(session, _ORG, _config())
    payload = format_weekly_digest(digest)
    calls: dict[str, Any] = {}

    async def fake_email(email_payload: dict[str, str], recipient_config: dict[str, Any], *, report_kind: str) -> list[dict[str, Any]]:
        calls["email"] = (email_payload, recipient_config, report_kind)
        return [{"type": "email", "status": "delivered"}]

    async def fake_urls(
        urls: list[str],
        body: dict[str, Any],
        headers: dict[str, str] | None = None,
        *,
        request_timeout: float | None = None,
        signing_secret: str | None = None,
    ) -> list[dict[str, Any]]:
        calls["slack"] = (urls, body, signing_secret)
        return [{"url": url, "status": "delivered"} for url in urls]

    monkeypatch.setattr(weekly_digest_module, "deliver_email_report", fake_email)
    monkeypatch.setattr(weekly_digest_module, "_deliver_to_urls", fake_urls)

    results = await deliver_weekly_digest(
        payload,
        {
            "type": "digest",
            "emails": ["ops@example.com"],
            "webhook_urls": ["https://hooks.slack.com/services/x"],
        },
    )

    assert calls["email"][1] == {"type": "email", "emails": ["ops@example.com"]}
    assert calls["slack"][0] == ["https://hooks.slack.com/services/x"]
    assert calls["slack"][1]["blocks"] == payload["slack_blocks"]
    assert calls["slack"][1]["text"] == payload["slack_text"]
    assert len(results) == 2


async def test_deliverer_rejects_an_empty_or_unknown_config() -> None:
    payload = {"subject": "s", "body_text": "b", "body_html": "<p>b</p>", "slack_text": "s", "slack_blocks": []}

    with pytest.raises(ValueError, match="at least one"):
        await deliver_weekly_digest(payload, {"type": "digest"})
    with pytest.raises(ValueError, match="Unsupported"):
        await deliver_weekly_digest(payload, {"type": "carrier-pigeon"})
    with pytest.raises(ValueError, match="Slack recipients"):
        await deliver_weekly_digest(payload, {"type": "slack_webhook", "webhook_urls": "https://hooks.slack.com/x"})
    # An empty list must be rejected too: all() over an empty iterable is True,
    # and a schedule that silently sends nowhere is worse than a loud failure.
    with pytest.raises(ValueError, match="Slack recipients"):
        await deliver_weekly_digest(payload, {"type": "slack_webhook", "webhook_urls": []})


def test_scheduler_registers_the_weekly_digest() -> None:
    from farna.core.reports.scheduler import get_deliverer, get_formatter, get_generator

    assert get_generator("weekly_digest") is generate_weekly_digest
    assert get_formatter("weekly_digest") is format_weekly_digest
    assert get_deliverer("weekly_digest") is deliver_weekly_digest


async def test_route_creates_a_weekly_digest_schedule(session: AsyncSession) -> None:
    from farna.api.routes.activity_reports import (
        ActivityReportScheduleRequest,
        create_activity_report_schedule,
    )

    await session.commit()
    principal = SimpleNamespace(organisation_id=_ORG, account_id=_ACCOUNT)
    request = ActivityReportScheduleRequest(
        name="Weekly repository and governance digest",
        cron_expression="0 9 * * 1",
        format="digest",
        recipients=["ops@example.com", "https://hooks.slack.com/services/x"],
    )

    response = await create_activity_report_schedule(request=request, principal=principal, session=session)

    assert response.report_type == "weekly_digest"
    assert response.next_send_at is not None
    stored = (await session.execute(ScheduledReport.__table__.select())).all()
    assert len(stored) == 1
    assert stored[0].report_type == "weekly_digest"
    assert stored[0].recipient_config == {
        "type": "digest",
        "emails": ["ops@example.com"],
        "webhook_urls": ["https://hooks.slack.com/services/x"],
    }
    # A recurring digest resolves its window at fire time; no stale fixed period.
    assert stored[0].config_json == {"schedule_type": "recurring"}


async def test_route_rejects_a_digest_recipient_that_is_neither_email_nor_url(session: AsyncSession) -> None:
    from fastapi import HTTPException

    from farna.api.routes.activity_reports import (
        ActivityReportScheduleRequest,
        create_activity_report_schedule,
    )

    await session.commit()
    principal = SimpleNamespace(organisation_id=_ORG, account_id=_ACCOUNT)
    request = ActivityReportScheduleRequest(
        name="Weekly digest",
        cron_expression="0 9 * * 1",
        format="digest",
        recipients=["not-an-email"],
    )

    with pytest.raises(HTTPException) as rejected:
        await create_activity_report_schedule(request=request, principal=principal, session=session)
    assert rejected.value.status_code == 422


async def test_weekly_digest_schedule_fires_through_the_scheduler(
    engine: AsyncEngine,
    session: AsyncSession,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The stored schedule is fired by the same scheduler path as every report.

    This is the composed-system proof: a ``weekly_digest`` ScheduledReport row
    is read by ``_fire_scheduled_report``, run through the registered generator
    and formatter, and delivered to BOTH configured channels.
    """
    from farna.core.reports import scheduler as scheduler_module
    from farna.core.reports import weekly_digest as weekly_digest_module
    from farna.db.crud.digest_report import create_weekly_digest_scheduled_report

    await session.commit()
    report = await create_weekly_digest_scheduled_report(
        session,
        organisation_id=_ORG,
        name="Weekly repository and governance digest",
        cron_expression="0 9 * * 1",
        recipient_config={
            "type": "digest",
            "emails": ["ops@example.com"],
            "webhook_urls": ["https://hooks.slack.com/services/x"],
        },
        account_id=_ACCOUNT,
        next_run_at=datetime(2026, 1, 5, 9, tzinfo=UTC),
        # A fixed window so the seeded period is the one the digest reports.
        config={"schedule_type": "recurring", "start": _START.isoformat(), "end": _END.isoformat()},
    )
    report_id = report.id
    await session.commit()

    delivered: dict[str, Any] = {}

    async def fake_email(
        email_payload: dict[str, str],
        recipient_config: dict[str, Any],
        *,
        report_kind: str,
    ) -> list[dict[str, Any]]:
        delivered["email"] = (email_payload, recipient_config)
        return [{"type": "email", "status": "delivered"}]

    async def fake_urls(
        urls: list[str],
        body: dict[str, Any],
        headers: dict[str, str] | None = None,
        *,
        request_timeout: float | None = None,
        signing_secret: str | None = None,
    ) -> list[dict[str, Any]]:
        delivered["slack"] = (urls, body)
        return [{"url": url, "status": "delivered"} for url in urls]

    monkeypatch.setattr(weekly_digest_module, "deliver_email_report", fake_email)
    monkeypatch.setattr(weekly_digest_module, "_deliver_to_urls", fake_urls)

    class _FakeRedis:
        async def set(self, *_args: Any, **_kwargs: Any) -> bool:
            return True

        async def eval(self, *_args: Any, **_kwargs: Any) -> int:
            return 1

        async def get(self, _key: str) -> None:
            return None

    async def _noop_rls(_session: AsyncSession, _org_id: uuid.UUID) -> None:
        return None

    maker = async_sessionmaker(engine, expire_on_commit=False)
    result = await scheduler_module._fire_scheduled_report(
        report_id=report_id,
        org_id=_ORG,
        session_factory=maker,
        redis_client=_FakeRedis(),  # type: ignore[arg-type]
        rls_setter=_noop_rls,
    )

    assert result["status"] == "sent"
    assert result["report_type"] == "weekly_digest"
    assert delivered["email"][1] == {"type": "email", "emails": ["ops@example.com"]}
    assert delivered["slack"][0] == ["https://hooks.slack.com/services/x"]
    assert "Agent changes" in json.dumps(delivered["slack"][1]["blocks"])


async def test_empty_digest_renders_every_empty_section(session: AsyncSession) -> None:
    digest = await generate_weekly_digest(
        session,
        _ORG,
        {
            "start": datetime(2025, 1, 1, tzinfo=UTC).isoformat(),
            "end": datetime(2025, 1, 8, tzinfo=UTC).isoformat(),
            "base_url": _BASE_URL,
        },
    )

    assert digest["summary"]["cost_usd"]["value"] == 0.0
    payload = format_weekly_digest(digest)
    assert "Agent changes: 0 (derived)" in payload["body_text"]
    assert "Delivered / merged (agent-reported PR links):" not in payload["body_text"]
    assert "Human changes (deliver_manual):\n" not in payload["body_text"]
    assert "Gates that blocked:\n" not in payload["body_text"]
    assert "Escalations:\n" not in payload["body_text"]
    blocks = json.dumps(payload["slack_blocks"])
    assert "Delivered / merged" not in blocks
    assert "Full record" in blocks


def test_render_helpers_tolerate_missing_or_malformed_rows() -> None:
    assert not _run_path({})
    assert not _run_path({"links": "not-a-mapping"})
    assert not _run_path({"links": {"value": "not-a-mapping"}})
    assert not _run_path({"links": {"value": {"run": 123}}})
    assert _absolute_run_url({"links": {"value": {"run": "/runs/1"}}}, "") == "/runs/1"
    assert _run_text({}) == "run #? — ?"
    assert _format_usd("not-a-number") == "$0.00"

    merged = _merged_lines({"merged": [{"delivery": {"value": "not-a-mapping"}, "links": {}}]}, "")
    assert merged == ["• run #? — ? — no PR link reported (self-reported)"]

    blocked = _blocked_lines({"gates_blocked": {"policy_stops": [{"links": {}}], "refusals": []}}, "")
    assert "no error code" in blocked[0]

    human = _human_change_lines({"human_changes": [{"approver": None, "links": {}}]}, "")
    assert "an unknown account" in human[0]

    empty_slack = _escalation_lines({"escalations": []}, "")
    assert not empty_slack


async def test_render_helpers_cap_long_lists(session: AsyncSession) -> None:
    digest = await generate_weekly_digest(session, _ORG, _config())

    merged_rows = digest["merged"] * 12
    assert "more (see the full record)" in _merged_lines({"merged": merged_rows}, _BASE_URL)[-1]

    human_rows = digest["human_changes"] * 12
    assert "more (see the full record)" in _human_change_lines({"human_changes": human_rows}, _BASE_URL)[-1]

    blocked_rows = digest["gates_blocked"]["policy_stops"] * 12
    blocked = _blocked_lines({"gates_blocked": {"policy_stops": blocked_rows, "refusals": []}}, _BASE_URL)
    assert "more (see the full record)" in blocked[-1]

    escalation_rows = digest["escalations"] * 12
    assert "more (see the full record)" in _escalation_lines({"escalations": escalation_rows}, _BASE_URL)[-1]


def test_valid_webhook_urls_rejects_empty_and_malformed() -> None:
    assert not _valid_webhook_urls("not-a-list")
    assert not _valid_webhook_urls([])
    assert not _valid_webhook_urls([""])
    assert not _valid_webhook_urls(["https://hooks.slack.com/x", 123])
    assert _valid_webhook_urls(["https://hooks.slack.com/x"])


async def test_deliverer_supports_email_and_generic_webhook_types(monkeypatch: pytest.MonkeyPatch) -> None:
    from farna.core.reports import weekly_digest as weekly_digest_module

    payload = {"subject": "s", "body_text": "b", "body_html": "<p>b</p>", "slack_text": "s", "slack_blocks": []}

    async def fake_email(_payload: dict[str, str], _config: dict[str, Any], *, report_kind: str) -> list[dict[str, Any]]:
        return [{"type": "email", "status": "delivered", "report_kind": report_kind}]

    async def fake_urls(
        urls: list[str],
        body: dict[str, Any],
        headers: dict[str, str] | None = None,
        *,
        request_timeout: float | None = None,
        signing_secret: str | None = None,
    ) -> list[dict[str, Any]]:
        return [{"url": url, "status": "delivered", "format": body.get("format")} for url in urls]

    monkeypatch.setattr(weekly_digest_module, "deliver_email_report", fake_email)
    monkeypatch.setattr(weekly_digest_module, "_deliver_to_urls", fake_urls)

    email_results = await deliver_weekly_digest(payload, {"type": "email", "emails": ["ops@example.com"]})
    assert email_results[0]["report_kind"] == "weekly digest"

    with pytest.raises(ValueError, match="email recipients must be a list"):
        await deliver_weekly_digest(payload, {"type": "email", "emails": "ops@example.com"})

    webhook_results = await deliver_weekly_digest(payload, {"type": "webhook", "urls": ["https://example.com/hook"]})
    assert webhook_results[0]["format"] == "weekly_digest"

    with pytest.raises(ValueError, match="webhook recipients"):
        await deliver_weekly_digest(payload, {"type": "webhook", "urls": []})


async def test_create_digest_schedule_rejects_a_naive_next_run(session: AsyncSession) -> None:
    from farna.db.crud.digest_report import create_weekly_digest_scheduled_report

    with pytest.raises(ValueError, match="timezone-aware"):
        await create_weekly_digest_scheduled_report(
            session,
            organisation_id=_ORG,
            name="Weekly digest",
            cron_expression="0 9 * * 1",
            recipient_config={"type": "digest", "emails": ["ops@example.com"]},
            account_id=_ACCOUNT,
            next_run_at=datetime(2026, 1, 5, 9),
        )


async def test_route_creates_email_only_and_slack_only_digest_schedules(session: AsyncSession) -> None:
    from farna.api.routes.activity_reports import (
        ActivityReportScheduleRequest,
        create_activity_report_schedule,
    )

    await session.commit()
    principal = SimpleNamespace(organisation_id=_ORG, account_id=_ACCOUNT)

    email_only = await create_activity_report_schedule(
        request=ActivityReportScheduleRequest(
            name="Digest by email",
            cron_expression="0 9 * * 1",
            format="digest",
            recipients=["ops@example.com"],
        ),
        principal=principal,
        session=session,
    )
    slack_only = await create_activity_report_schedule(
        request=ActivityReportScheduleRequest(
            name="Digest by Slack",
            cron_expression="0 9 * * 1",
            format="digest",
            recipients=["https://hooks.slack.com/services/x"],
        ),
        principal=principal,
        session=session,
    )

    assert email_only.report_type == "weekly_digest"
    assert slack_only.report_type == "weekly_digest"
    stored = (await session.execute(ScheduledReport.__table__.select().order_by(ScheduledReport.__table__.c.created_at))).all()
    assert len(stored) == 2
    assert stored[0].recipient_config == {"type": "digest", "emails": ["ops@example.com"]}
    assert stored[1].recipient_config == {"type": "digest", "webhook_urls": ["https://hooks.slack.com/services/x"]}


async def test_route_rejects_a_blank_digest_recipient(session: AsyncSession) -> None:
    from fastapi import HTTPException

    from farna.api.routes.activity_reports import (
        ActivityReportScheduleRequest,
        create_activity_report_schedule,
    )

    await session.commit()
    principal = SimpleNamespace(organisation_id=_ORG, account_id=_ACCOUNT)
    request = ActivityReportScheduleRequest(
        name="Weekly digest",
        cron_expression="0 9 * * 1",
        format="digest",
        recipients=["   "],
    )

    with pytest.raises(HTTPException) as rejected:
        await create_activity_report_schedule(request=request, principal=principal, session=session)
    assert rejected.value.status_code == 422


def test_split_digest_recipients_rejects_an_empty_recipient_list() -> None:
    from fastapi import HTTPException

    from farna.api.routes.activity_reports import _split_digest_recipients

    with pytest.raises(HTTPException) as rejected:
        _split_digest_recipients([])
    assert rejected.value.status_code == 422


async def test_formatter_omits_link_sections_when_links_are_absent(session: AsyncSession) -> None:
    digest = await generate_weekly_digest(
        session,
        _ORG,
        {
            "start": datetime(2025, 1, 1, tzinfo=UTC).isoformat(),
            "end": datetime(2025, 1, 8, tzinfo=UTC).isoformat(),
        },
    )
    digest["links"] = {}

    payload = format_weekly_digest(digest)

    assert "Full record" not in payload["body_text"]
    assert "CSV export" not in payload["body_text"]
    assert "Full record" not in json.dumps(payload["slack_blocks"])
