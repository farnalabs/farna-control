"""Seeded-run persistence and capture-boundary tests (OBS-01/OBS-02/OBS-03)."""

from __future__ import annotations

import json
import uuid
from collections.abc import AsyncGenerator, Mapping
from datetime import datetime
from typing import Any, cast

import pytest
from sqlalchemy import Table, event, select
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker, create_async_engine

import farna.db.crud.observation_capture as capture_crud
import farna.db.crud.run as run_crud
from farna.capture.contract import (
    CAPTURE_SCHEMA_VERSION,
    CaptureForbiddenFieldError,
    CaptureValidationError,
    capture_allowlist_schema,
    validate_capture_payload,
)
from farna.capture.redaction import CaptureScrubError, capture_tombstone_payload
from farna.credential_redaction import REDACTED_VALUE, SENSITIVE_VALUE_MASK
from farna.db.crud.observation_capture import (
    CaptureDegradedSummary,
    capture_record,
    configuration_snapshot_payload,
    list_observation_captures,
    summarize_capture_degradation_for_runs,
    summarize_run_capture_degradation,
)
from farna.db.crud.run import create_run
from farna.db.models.account import Account
from farna.db.models.base import Base
from farna.db.models.check import Check
from farna.db.models.environment_profile import EnvironmentProfile
from farna.db.models.journey import Journey
from farna.db.models.observation_capture import ObservationCapture
from farna.db.models.organisation import Organisation
from farna.db.models.pipeline import Pipeline
from farna.db.models.pipeline_snapshot import PipelineSnapshot
from farna.db.models.policy_decision import PolicyDecisionRecord
from farna.db.models.run import Run
from farna.db.models.run_binding_snapshot import RunBindingSnapshot
from farna.db.models.system_config import SystemConfig
from farna.db.models.team import Team

_ORG = uuid.UUID("00000000-0000-0000-0000-000000000001")
_PIPELINE = uuid.UUID("00000000-0000-0000-0000-0000000000a1")
_SNAPSHOT = uuid.UUID("00000000-0000-0000-0000-0000000000b1")
_ACCOUNT = uuid.UUID("00000000-0000-0000-0000-0000000000d1")
_ENV_PROFILE = uuid.UUID("00000000-0000-0000-0000-0000000000e1")

_TABLES: list[Table] = cast(
    list[Table],
    [
        Organisation.__table__,
        Pipeline.__table__,
        Account.__table__,
        Team.__table__,
        Run.__table__,
        PolicyDecisionRecord.__table__,
        PipelineSnapshot.__table__,
        EnvironmentProfile.__table__,
        Journey.__table__,
        Check.__table__,
        SystemConfig.__table__,
        ObservationCapture.__table__,
        RunBindingSnapshot.__table__,
    ],
)


@pytest.fixture
async def engine() -> AsyncGenerator[AsyncEngine, None]:
    eng = create_async_engine("sqlite+aiosqlite://", echo=False)
    async with eng.begin() as conn:
        await conn.run_sync(lambda sync_conn: Base.metadata.create_all(sync_conn, tables=_TABLES))
        await conn.exec_driver_sql("PRAGMA foreign_keys = OFF")
    yield eng
    await eng.dispose()


@pytest.fixture
async def session(engine: AsyncEngine) -> AsyncGenerator[AsyncSession, None]:
    maker = async_sessionmaker(engine, expire_on_commit=False)
    async with maker() as s:
        yield s


async def _seed(session: AsyncSession, *, graph_json: dict[str, Any]) -> None:
    from tests.helpers.run_binding import seed_bound_local_profile

    session.add(Organisation(id=_ORG, name="capture org", slug="capture-org"))
    session.add(Account(id=_ACCOUNT, email="capture@example.com", display_name="capture"))
    session.add(Pipeline(id=_PIPELINE, organisation_id=_ORG, name="capture-pipeline", account_id=_ACCOUNT, visibility="org"))
    await seed_bound_local_profile(session, org_id=_ORG, account_id=_ACCOUNT, profile_id=_ENV_PROFILE)
    session.add(
        PipelineSnapshot(
            id=_SNAPSHOT,
            organisation_id=_ORG,
            pipeline_id=_PIPELINE,
            snapshot_version=1,
            graph_json=graph_json,
            connector_bindings_json=[],
            schema_pins_json=[],
            prompt_pins_json=[],
            model_backend_pins_json=[],
            guardrail_pins_json=None,
            run_context_defaults={},
            environment_profile_id=_ENV_PROFILE,
            default_autonomy_level="manual_approval",
            max_autonomy_level="fully_autonomous",
        )
    )
    await session.flush()


def _all_keys(value: Any) -> set[str]:
    keys: set[str] = set()
    if isinstance(value, Mapping):
        for key, item in value.items():
            keys.add(str(key))
            keys.update(_all_keys(item))
    elif isinstance(value, list):
        for item in value:
            keys.update(_all_keys(item))
    return keys


def _schema_keys(schema: Mapping[str, Any]) -> set[str]:
    keys: set[str] = set()
    properties = schema.get("properties")
    if isinstance(properties, Mapping):
        for name, spec in properties.items():
            keys.add(str(name))
            if isinstance(spec, Mapping):
                keys.update(_schema_keys(spec))
    return keys


def _allowed_keys(record_class: str) -> set[str]:
    return _schema_keys(capture_allowlist_schema()["classes"][record_class])


async def _captures(session: AsyncSession, run_id: uuid.UUID) -> list[ObservationCapture]:
    result = await session.execute(select(ObservationCapture).where(ObservationCapture.run_id == run_id))
    return list(result.scalars().all())


async def test_seeded_run_persists_only_allowlisted_configuration_capture(session: AsyncSession) -> None:
    graph_json = {"nodes": [{"id": "n1"}, {"id": "n2"}], "edges": [{"source": "n1", "target": "n2"}]}
    await _seed(session, graph_json=graph_json)

    run = await create_run(
        session,
        org_id=_ORG,
        pipeline_id=_PIPELINE,
        snapshot_id=_SNAPSHOT,
        trigger_type="manual",
        input_payload={"spec": "run it"},
    )
    await session.flush()

    rows = await _captures(session, run.id)
    assert len(rows) == 1
    row = rows[0]
    assert row.capture_class == "configuration_snapshot"
    assert row.schema_version == CAPTURE_SCHEMA_VERSION
    assert set(row.payload) == {
        "snapshot_id",
        "pipeline_id",
        "contract_version",
        "content_hash",
        "node_count",
        "provenance",
        "configuration",
    }
    assert row.payload["snapshot_id"] == str(_SNAPSHOT)
    assert row.payload["pipeline_id"] == str(_PIPELINE)
    assert row.payload["node_count"] == 2
    assert row.payload["configuration"] == {
        "trigger_type": "manual",
        "environment_profile_id": str(_ENV_PROFILE),
        "default_autonomy_level": "manual_approval",
        "max_autonomy_level": "fully_autonomous",
    }
    assert _all_keys(row.payload) <= _allowed_keys("configuration_snapshot")


async def test_seeded_run_capture_rejects_forbidden_fields_without_persisting(session: AsyncSession) -> None:
    await _seed(session, graph_json={"nodes": [], "edges": []})
    run = await create_run(
        session,
        org_id=_ORG,
        pipeline_id=_PIPELINE,
        snapshot_id=_SNAPSHOT,
        trigger_type="manual",
        input_payload={},
    )
    await session.flush()
    before = await _captures(session, run.id)
    assert len(before) == 1

    with pytest.raises(CaptureForbiddenFieldError):
        capture_record(
            session,
            run_id=run.id,
            record_class="approval",
            payload={"approval_id": "a1", "decision": "approved", "reasoning": "private thoughts"},
        )
    with pytest.raises(CaptureValidationError):
        capture_record(
            session,
            run_id=run.id,
            record_class="approval",
            payload={"approval_id": "a1", "decision": "approved", "unexpected": "value"},
        )
    await session.flush()
    after = await _captures(session, run.id)
    assert len(after) == 1


async def test_capture_record_persists_allowlisted_metadata_for_every_class(session: AsyncSession) -> None:
    await _seed(session, graph_json={"nodes": [], "edges": []})
    run = await create_run(
        session,
        org_id=_ORG,
        pipeline_id=_PIPELINE,
        snapshot_id=_SNAPSHOT,
        trigger_type="manual",
        input_payload={},
    )
    await session.flush()
    payloads = {
        "governance_event": {"event_id": "evt-1", "event_type": "run.started", "sequence": 1},
        "tool_call_metadata": {"call_id": "tc-1", "tool_name": "read_file", "argument_keys": ["path"]},
        "model_call_metadata": {"call_id": "mc-1", "requested_model_class": "builder", "total_tokens": 5},
        "approval": {"approval_id": "ap-1", "decision": "approved", "actor_id": "actor-1"},
        "policy_decision": {"decision_id": "pd-1", "action": "block", "policy_version": 1},
    }
    for record_class, payload in payloads.items():
        capture_record(session, run_id=run.id, record_class=record_class, payload=payload)
    await session.flush()

    rows = await _captures(session, run.id)
    assert len(rows) == 6
    for row in rows:
        assert row.schema_version == CAPTURE_SCHEMA_VERSION
        assert validate_capture_payload(row.capture_class, row.payload) == row.payload
        assert _all_keys(row.payload) <= _allowed_keys(row.capture_class)


async def test_list_observation_captures_returns_only_the_runs_records_in_order(session: AsyncSession) -> None:
    await _seed(session, graph_json={"nodes": [], "edges": []})
    run = await _manual_run(session, spec="run it")
    other_run = await _manual_run(session, spec="other run")
    other_capture = capture_record(
        session,
        run_id=other_run.id,
        record_class="approval",
        payload={"approval_id": "ap-other", "decision": "approved", "actor_id": "actor-other"},
    )
    later = capture_record(
        session,
        run_id=run.id,
        record_class="approval",
        payload={"approval_id": "ap-1", "decision": "approved", "actor_id": "actor-1"},
    )
    later.id = uuid.UUID("00000000-0000-0000-0000-000000000001")
    later.captured_at = datetime(2026, 12, 16, 12, 0)
    earlier = capture_record(
        session,
        run_id=run.id,
        record_class="governance_event",
        payload={"event_id": "evt-1", "event_type": "run.started", "sequence": 1},
    )
    earlier.id = uuid.UUID("00000000-0000-0000-0000-000000000002")
    earlier.captured_at = datetime(2026, 12, 15, 12, 0)
    await session.flush()

    rows = await list_observation_captures(session, run_id=run.id)

    assert len(rows) == 3
    assert {row.run_id for row in rows} == {run.id}
    assert other_capture.id not in {row.id for row in rows}
    assert {row.capture_class for row in rows} == {"configuration_snapshot", "approval", "governance_event"}
    assert [row.id for row in rows] == [row.id for row in sorted(rows, key=lambda row: (row.captured_at, row.id))]
    ids = [row.id for row in rows]
    assert ids.index(earlier.id) < ids.index(later.id)


def test_configuration_snapshot_payload_covers_optional_fields_and_graph_shapes() -> None:
    payload = configuration_snapshot_payload(
        snapshot_id=_SNAPSHOT,
        pipeline_id=_PIPELINE,
        trigger_type="webhook",
        execution_origin="dispatched",
        environment_profile_id=_ENV_PROFILE,
        default_autonomy_level="manual_approval",
        max_autonomy_level="notify_on_complete",
        graph_json={"nodes": [{"id": "n1"}]},
    )
    assert payload["configuration"] == {
        "trigger_type": "webhook",
        "execution_origin": "dispatched",
        "environment_profile_id": str(_ENV_PROFILE),
        "default_autonomy_level": "manual_approval",
        "max_autonomy_level": "notify_on_complete",
    }
    assert payload["node_count"] == 1
    no_nodes = configuration_snapshot_payload(
        snapshot_id=_SNAPSHOT,
        pipeline_id=_PIPELINE,
        trigger_type="manual",
        graph_json={"nodes": "not-a-list"},
    )
    assert no_nodes["node_count"] == 0
    non_object = configuration_snapshot_payload(
        snapshot_id=_SNAPSHOT,
        pipeline_id=_PIPELINE,
        trigger_type="manual",
        graph_json=["not", "an", "object"],
    )
    assert "content_hash" not in non_object
    assert "node_count" not in non_object
    without_graph = configuration_snapshot_payload(
        snapshot_id=_SNAPSHOT,
        pipeline_id=_PIPELINE,
        trigger_type="manual",
    )
    assert "content_hash" not in without_graph
    assert "node_count" not in without_graph


async def test_create_run_without_snapshot_row_fails_closed_at_mint(session: AsyncSession) -> None:
    from farna.db.models.run import Run
    from farna.ports import UnboundSlotError

    session.add(Organisation(id=_ORG, name="capture org", slug="capture-org-empty"))
    session.add(Account(id=_ACCOUNT, email="capture-empty@example.com", display_name="capture"))
    session.add(Pipeline(id=_PIPELINE, organisation_id=_ORG, name="capture-pipeline-empty", account_id=_ACCOUNT, visibility="org"))
    await session.flush()
    with pytest.raises(UnboundSlotError) as excinfo:
        await create_run(
            session,
            org_id=_ORG,
            pipeline_id=_PIPELINE,
            snapshot_id=_SNAPSHOT,
            trigger_type="manual",
            input_payload={},
        )
    assert excinfo.value.slot == "execution_environment"
    assert "workspace.create" in excinfo.value.requirement
    runs = (await session.execute(select(Run))).scalars().all()
    assert not runs
    captures = (await session.execute(select(ObservationCapture))).scalars().all()
    assert not captures


_SEEDED_CREDENTIAL = "ghp_" + ("a" * 40)


async def _manual_run(session: AsyncSession, *, spec: str) -> Run:
    run = await create_run(
        session,
        org_id=_ORG,
        pipeline_id=_PIPELINE,
        snapshot_id=_SNAPSHOT,
        trigger_type="manual",
        input_payload={"spec": spec},
    )
    await session.flush()
    return run


async def _ready_run(session: AsyncSession) -> Run:
    await _seed(session, graph_json={"nodes": [], "edges": []})
    return await _manual_run(session, spec="run it")


def _serialized(value: Any) -> str:
    return json.dumps(value, sort_keys=True, default=str)


async def test_redaction_runs_before_insert(session: AsyncSession, monkeypatch: pytest.MonkeyPatch) -> None:
    run = await _ready_run(session)
    order: list[str] = []
    original_scrub = capture_crud.scrub_capture_payload

    def recording_scrub(payload: Mapping[str, Any]) -> dict[str, Any]:
        pending = [row for row in session.new if isinstance(row, ObservationCapture)]
        assert not pending
        order.append("scrub")
        return original_scrub(payload)

    monkeypatch.setattr(capture_crud, "scrub_capture_payload", recording_scrub)

    def record_flush(sync_session: Any, flush_context: Any, instances: Any) -> None:
        pending = [obj for obj in session.new if isinstance(obj, ObservationCapture) and obj.capture_class == "governance_event"]
        if pending:
            order.append("insert")

    event.listen(session.sync_session, "before_flush", record_flush)
    capture_record(
        session,
        run_id=run.id,
        record_class="governance_event",
        payload={
            "event_id": "evt-1",
            "event_type": "run.started",
            "resource_id": _SEEDED_CREDENTIAL,
            "sequence": 1,
        },
    )
    await session.flush()
    event.remove(session.sync_session, "before_flush", record_flush)

    assert order == ["scrub", "insert"]
    rows = [row for row in await _captures(session, run.id) if row.capture_class == "governance_event"]
    assert len(rows) == 1
    assert rows[0].payload["resource_id"] == SENSITIVE_VALUE_MASK
    assert _SEEDED_CREDENTIAL not in _serialized(rows[0].payload)


async def test_successful_capture_request_scrubs_seeded_credential(session: AsyncSession) -> None:
    run = await _ready_run(session)

    capture_record(
        session,
        run_id=run.id,
        record_class="governance_event",
        payload={
            "event_id": "evt-1",
            "event_type": "run.started",
            "resource_id": _SEEDED_CREDENTIAL,
            "sequence": 1,
        },
    )
    await session.flush()

    rows = [row for row in await _captures(session, run.id) if row.capture_class == "governance_event"]
    assert len(rows) == 1
    row = rows[0]
    assert row.capture_degraded is False
    assert _SEEDED_CREDENTIAL not in _serialized(row.payload)
    assert _SEEDED_CREDENTIAL not in _serialized(run.input_payload)


async def test_refused_capture_request_with_credential_persists_nothing(session: AsyncSession) -> None:
    run = await _ready_run(session)
    before = len(await _captures(session, run.id))

    with pytest.raises(CaptureForbiddenFieldError):
        capture_record(
            session,
            run_id=run.id,
            record_class="approval",
            payload={
                "approval_id": "ap-1",
                "decision": "approved",
                "reasoning": _SEEDED_CREDENTIAL,
            },
        )
    with pytest.raises(CaptureValidationError):
        capture_record(
            session,
            run_id=run.id,
            record_class="approval",
            payload={
                "approval_id": "ap-2",
                "decision": "approved",
                "api_key": "opaque-api-secret",
            },
        )
    with pytest.raises(CaptureValidationError):
        capture_record(
            session,
            run_id=run.id,
            record_class="approval",
            payload=cast(Any, ["not", "a", "mapping"]),
        )
    await session.flush()

    rows = await _captures(session, run.id)
    assert len(rows) == before
    assert _SEEDED_CREDENTIAL not in _serialized([row.payload for row in rows])
    assert "opaque-api-secret" not in _serialized([row.payload for row in rows])


async def test_scrub_failure_writes_tombstone_and_marks_capture_degraded(
    session: AsyncSession,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    run = await _ready_run(session)
    before = len(await _captures(session, run.id))

    def failing_scrub(payload: Mapping[str, Any]) -> dict[str, Any]:
        raise CaptureScrubError("injected scrub failure")

    monkeypatch.setattr(capture_crud, "scrub_capture_payload", failing_scrub)
    capture_record(
        session,
        run_id=run.id,
        record_class="approval",
        payload={
            "approval_id": "ap-1",
            "decision": "approved",
            "actor_id": _SEEDED_CREDENTIAL,
        },
    )
    await session.flush()

    all_rows = await _captures(session, run.id)
    assert len(all_rows) == before + 1
    rows = [row for row in all_rows if row.capture_class == "approval"]
    assert len(rows) == 1
    row = rows[0]
    assert row.capture_degraded is True
    assert row.payload == capture_tombstone_payload()
    assert "approval_id" not in row.payload
    assert "decision" not in row.payload
    assert _SEEDED_CREDENTIAL not in _serialized(row.payload)
    assert _SEEDED_CREDENTIAL not in _serialized([item.payload for item in all_rows])


async def test_summarize_run_capture_degradation_reads_existing_degraded_rows(
    session: AsyncSession,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """OBS-07: the run-level marker is derived from existing capture rows only."""
    run = await _ready_run(session)
    clean = await summarize_run_capture_degradation(session, run_id=run.id)
    assert clean == CaptureDegradedSummary()
    assert clean.capture_degraded is False

    def failing_scrub(payload: Mapping[str, Any]) -> dict[str, Any]:
        raise CaptureScrubError("injected scrub failure")

    monkeypatch.setattr(capture_crud, "scrub_capture_payload", failing_scrub)
    for record_class in ("policy_decision", "approval"):
        capture_record(
            session,
            run_id=run.id,
            record_class=record_class,
            payload={"approval_id": record_class, "decision": "approved"},
        )
    await session.flush()

    summary = await summarize_run_capture_degradation(session, run_id=run.id)
    assert summary.capture_degraded is True
    assert summary.degraded_capture_count == 2
    assert summary.degraded_capture_classes == ("approval", "policy_decision")

    other_run_id = uuid.uuid4()
    by_run = await summarize_capture_degradation_for_runs(session, run_ids=(run.id, other_run_id))
    assert by_run[run.id] == summary
    assert other_run_id not in by_run
    empty = await summarize_capture_degradation_for_runs(session, run_ids=())
    assert not empty


async def test_create_run_scrubs_credential_from_stored_input_payload(session: AsyncSession) -> None:
    await _seed(session, graph_json={"nodes": [], "edges": []})
    run = await create_run(
        session,
        org_id=_ORG,
        pipeline_id=_PIPELINE,
        snapshot_id=_SNAPSHOT,
        trigger_type="manual",
        input_payload={
            "spec": f"use {_SEEDED_CREDENTIAL}",
            "api_key": "opaque-api-secret",
            "nested": {"password": "opaque-password"},
        },
    )
    await session.flush()

    stored = _serialized(run.input_payload)
    assert _SEEDED_CREDENTIAL not in stored
    assert "opaque-api-secret" not in stored
    assert "opaque-password" not in stored
    assert run.input_payload["api_key"] == REDACTED_VALUE
    assert run.input_payload["nested"]["password"] == REDACTED_VALUE
    rows = await _captures(session, run.id)
    assert _SEEDED_CREDENTIAL not in _serialized([row.payload for row in rows])


async def test_create_run_input_scrub_failure_stores_tombstone_only(
    session: AsyncSession,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def failing_scrub(payload: Mapping[str, Any]) -> dict[str, Any]:
        raise RuntimeError("injected scrub failure")

    monkeypatch.setattr(run_crud, "scrub_capture_payload", failing_scrub)
    await _seed(session, graph_json={"nodes": [], "edges": []})
    run = await create_run(
        session,
        org_id=_ORG,
        pipeline_id=_PIPELINE,
        snapshot_id=_SNAPSHOT,
        trigger_type="manual",
        input_payload={"spec": _SEEDED_CREDENTIAL},
    )
    await session.flush()

    assert run.input_payload == capture_tombstone_payload()
    assert _SEEDED_CREDENTIAL not in _serialized(run.input_payload)
    rows = await _captures(session, run.id)
    assert _SEEDED_CREDENTIAL not in _serialized([row.payload for row in rows])
