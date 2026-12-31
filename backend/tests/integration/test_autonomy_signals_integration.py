"""Integration tests for the autonomy signal evaluator (FAR-1176 S2, FAR-1177 S3).

Real Postgres (testcontainers) + real migrations + real FastAPI routes. Covers:

* the escape join (a bypassed-gate run later joined to a failure FeedbackRecord,
  a correction run, or a downstream check block for the same run);
* automatic demotion under ``autonomy_gating``: the pipeline's
  ``earned_autonomy_level`` drops one step, the ``pipeline.autonomy_demoted``
  audit event persists under strict RLS and appears through the audit log API
  with the full evidence snapshot; the owner notification is dispatched;
* the next non-human_only HITL gate on an in-flight run (pinned at
  ``fully_autonomous`` at run start) FIRES for a human after the demotion;
* idempotency: the same evidence does not demote a second step;
* flag OFF leaves state, events and gate behaviour unchanged.
"""

from __future__ import annotations

import asyncio
import json
import time
import uuid
from collections.abc import AsyncGenerator
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest
import pytest_asyncio
from httpx import ASGITransport, AsyncClient
from langgraph.errors import GraphInterrupt
from langgraph.types import Interrupt
from sqlalchemy import text
from sqlalchemy.exc import OperationalError
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncEngine, async_sessionmaker

from farna.auth.jwt import create_access_token
from farna.core.guardrails.config import GuardrailPin, hash_autonomy_policy, hash_config_set, load_config_set
from farna.core.pipeline_engine.node_hitl import make_hitl_review_fn
from farna.core.run_context import autonomy_signals as sig
from farna.core.run_context.autonomy import PIPELINE_EARNED_AT_START_KEY, PIPELINE_MAX_AUTONOMY_KEY
from farna.db.sqlstates import sqlstate_of
from farna.settings import Settings

pytestmark = pytest.mark.integration

_VALID_32 = "a" * 32

_POLICY_YAML = """
version: 1
guardrails: []
autonomy_policy:
  rolling_window_days: 7
  baseline_window_days: 7
  thresholds:
    persistent_violation_rate: 0.5
    evasion_drift_margin: 0.05
    escape_rate: 0.5
    human_rejection_rate: 0.5
  sample_minimums:
    persistent_violation_corrections: 2
    evasion_guarded_runs: 2
    escape_bypassed_runs: 2
    fired_gate_decisions: 2
  cooldown_days: 3
  hysteresis_clean_gates: 2
"""


class _TeamPlan:
    """Plan-context double granting the Team entitlement (audit API read)."""

    def tier(self) -> str:
        return "team"

    def has_license_key(self) -> bool:
        return True

    def feature_enabled(self, name: str) -> bool:
        del name
        return True

    def list_enabled_features(self) -> list[str]:
        return []


def _token(org_id: uuid.UUID, user_id: uuid.UUID) -> str:
    return create_access_token(
        subject=f"user-{user_id.hex[:8]}",
        secret_key=_VALID_32,
        organisation_id=str(org_id),
        account_id=str(user_id),
        org_role="admin",
        client_kind="browser",
    )


@pytest_asyncio.fixture
async def integration_client(db_url: str, db_engine: AsyncEngine) -> AsyncGenerator[AsyncClient, None]:
    from farna.api.dependencies import _get_engine, get_db_session, get_plan_context
    from farna.api.main import app
    from farna.settings import get_settings

    settings = Settings(
        database_url=db_url,
        secret_key=_VALID_32,
        fernet_key=_VALID_32,
        csrf_enabled=False,
        auth_rate_limit_enabled=False,
        redis_url="",
        admin_password="",
    )

    async def override_session() -> AsyncGenerator:
        factory = async_sessionmaker(db_engine, expire_on_commit=False, autobegin=False)
        async with factory() as session:
            yield session

    app.dependency_overrides[get_settings] = lambda: settings
    app.dependency_overrides[_get_engine] = lambda: db_engine
    app.dependency_overrides[get_db_session] = override_session
    app.dependency_overrides[get_plan_context] = lambda: _TeamPlan()

    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test", timeout=60.0) as client:
        yield client

    app.dependency_overrides.clear()


class _StubNotifier:
    """Records ``dispatch_event`` calls; never opens a DB or network."""

    def __init__(self) -> None:
        self.calls: list[dict[str, object]] = []

    async def dispatch_event(
        self,
        org_id: uuid.UUID,
        event_type: str,
        payload: dict[str, object],
        *,
        run_id: uuid.UUID | None = None,
        retain_payload: bool = False,
        team_id: uuid.UUID | None = None,
        target_user_id: uuid.UUID | None = None,
    ) -> list[object]:
        del run_id, retain_payload
        self.calls.append(
            {
                "org_id": org_id,
                "event_type": event_type,
                "payload": payload,
                "team_id": team_id,
                "target_user_id": target_user_id,
            }
        )
        return []


async def _seed_base(
    db_engine: AsyncEngine,
    now: datetime,
    *,
    autonomy_gating: bool = True,
    default_level: str = "notify_on_complete",
    earned_level: str | None = None,
    max_level: str = "fully_autonomous",
) -> dict[str, uuid.UUID]:
    del now
    org_id = uuid.uuid4()
    user_id = uuid.uuid4()
    pipeline_id = uuid.uuid4()
    snapshot_id = uuid.uuid4()
    config_set = load_config_set(_POLICY_YAML)
    pin = GuardrailPin(
        org_id=org_id,
        applied_hash=hash_config_set(config_set),
        applied_at="2026-01-01T00:00:00+00:00",
        serialized_snapshot=_POLICY_YAML,
        status="clean",
    )
    async with db_engine.connect() as conn, conn.begin():
        await conn.execute(
            text(
                "INSERT INTO organisations (id, name, slug, settings_json, otel_config_json, guardrail_pins_json) VALUES (:id, :name, :slug, CAST(:settings AS jsonb), '{}'::jsonb, CAST(:pin AS jsonb))",
            ),
            {
                "id": str(org_id),
                "name": "Autonomy Shadow Org",
                "slug": f"autonomy-shadow-{org_id.hex[:8]}",
                "settings": json.dumps({"feature_overrides": {"autonomy_gating": autonomy_gating}}),
                "pin": json.dumps(pin.to_json()),
            },
        )
        await conn.execute(
            text(
                "INSERT INTO accounts (id, email, display_name, password_hash, auth_provider, active) VALUES (:id, :email, :name, 'hash', 'local', true)",
            ),
            {"id": str(user_id), "email": f"autonomy-{user_id.hex[:8]}@test.local", "name": "Autonomy Admin"},
        )
        await conn.execute(
            text(
                "INSERT INTO org_memberships (id, account_id, organisation_id, role) VALUES (:mid, :aid, :oid, 'admin')",
            ),
            {"mid": str(uuid.uuid4()), "aid": str(user_id), "oid": str(org_id)},
        )
        await conn.execute(
            text(
                "INSERT INTO pipelines (id, organisation_id, name, account_id, max_concurrent_runs, "
                "lock_wait_timeout_seconds, node_timeout_seconds, run_context_defaults, graph_nodes_json, "
                "default_autonomy_level, max_autonomy_level, visibility, earned_autonomy_level, workspace_id) "
                "VALUES (:id, :oid, :name, :uid, 10, 30, 300, '{}'::json, '[]'::json, "
                ":default_level, :max_level, 'org', :earned_level, test_default_workspace(:oid))",
            ),
            {
                "id": str(pipeline_id),
                "oid": str(org_id),
                "name": "Autonomy Shadow Pipeline",
                "uid": str(user_id),
                "default_level": default_level,
                "max_level": max_level,
                "earned_level": earned_level,
            },
        )
        await conn.execute(
            text(
                "INSERT INTO pipeline_snapshots (id, pipeline_id, organisation_id, snapshot_version, graph_json, "
                "connector_bindings_json, schema_pins_json, prompt_pins_json, model_backend_pins_json, "
                "run_context_defaults, config_json) "
                "VALUES (:id, :pid, :oid, 1, '{}'::json, '[]'::json, '[]'::json, '[]'::json, '[]'::json, "
                "'{}'::json, '{}'::json)",
            ),
            {"id": str(snapshot_id), "pid": str(pipeline_id), "oid": str(org_id)},
        )
    return {"org_id": org_id, "user_id": user_id, "pipeline_id": pipeline_id, "snapshot_id": snapshot_id}


async def _pipeline_state(db_engine: AsyncEngine, pipeline_id: uuid.UUID) -> tuple[str | None, datetime | None]:
    async with db_engine.connect() as conn:
        row = (await conn.execute(text("SELECT earned_autonomy_level, earned_autonomy_updated_at FROM pipelines WHERE id = :pid"), {"pid": str(pipeline_id)})).one()
        return row[0], row[1]


async def _seed_escape_evidence(db_engine: AsyncEngine, seeded: dict[str, uuid.UUID], *, now: datetime, run_number: int = 1) -> None:
    """Two bypassed-gate runs, one with failure feedback -> escape rate 0.5 (trips)."""
    org_id = seeded["org_id"]
    pipeline_id = seeded["pipeline_id"]
    snapshot_id = seeded["snapshot_id"]
    user_id = seeded["user_id"]
    event_time = now - timedelta(days=2)
    feedback_time = now - timedelta(days=1)
    run_escape = await _insert_run(db_engine, org_id=org_id, pipeline_id=pipeline_id, snapshot_id=snapshot_id, run_number=run_number, created_at=event_time)
    await _insert_gate_event(db_engine, org_id=org_id, pipeline_id=pipeline_id, run_id=run_escape, gate_outcome="skipped", created_at=event_time)
    await _insert_feedback(db_engine, org_id=org_id, run_id=run_escape, account_id=user_id, created_at=feedback_time)
    run_clean = await _insert_run(db_engine, org_id=org_id, pipeline_id=pipeline_id, snapshot_id=snapshot_id, run_number=run_number + 1, created_at=event_time)
    await _insert_gate_event(db_engine, org_id=org_id, pipeline_id=pipeline_id, run_id=run_clean, gate_outcome="skipped", created_at=event_time)


def _gate_state(pipeline_id: uuid.UUID, run_id: uuid.UUID, *, default_level: str = "notify_on_complete") -> dict[str, object]:
    return {
        "artifacts": [],
        "_hitl_reviews": [],
        "_pipeline_id": pipeline_id,
        "_run_id": run_id,
        "run_context": {
            "_pipeline_default_autonomy": default_level,
            PIPELINE_MAX_AUTONOMY_KEY: "fully_autonomous",
            PIPELINE_EARNED_AT_START_KEY: "fully_autonomous",
        },
    }


async def _insert_run(
    db_engine: AsyncEngine,
    *,
    org_id: uuid.UUID,
    pipeline_id: uuid.UUID,
    snapshot_id: uuid.UUID,
    run_number: int,
    created_at: datetime,
    error_code: str | None = None,
    guardrail_summary: dict[str, object] | None = None,
) -> uuid.UUID:
    run_id = uuid.uuid4()
    async with db_engine.connect() as conn, conn.begin():
        await conn.execute(
            text(
                "INSERT INTO runs (id, organisation_id, pipeline_id, snapshot_id, trigger_type, status, "
                "input_hash, langgraph_thread_id, run_number, created_at, error_code, guardrail_summary_json) "
                "VALUES (:id, :oid, :pid, :sid, 'manual', 'complete', :hash, :thread, :rnum, :created, "
                ":err, CAST(:guardrail AS jsonb))",
            ),
            {
                "id": str(run_id),
                "oid": str(org_id),
                "pid": str(pipeline_id),
                "sid": str(snapshot_id),
                "hash": uuid.uuid4().hex,
                "thread": f"thread-{run_id.hex}",
                "rnum": run_number,
                "created": created_at,
                "err": error_code,
                "guardrail": json.dumps(guardrail_summary) if guardrail_summary is not None else None,
            },
        )
    return run_id


async def _insert_gate_event(
    db_engine: AsyncEngine,
    *,
    org_id: uuid.UUID,
    pipeline_id: uuid.UUID,
    run_id: uuid.UUID,
    gate_outcome: str,
    created_at: datetime,
) -> None:
    async with db_engine.connect() as conn, conn.begin():
        await conn.execute(
            text(
                "INSERT INTO audit_events (id, organisation_id, event_type, resource_type, resource_id, payload_json, created_at) VALUES (:id, :oid, :et, 'run', :rid, CAST(:payload AS jsonb), :created)",
            ),
            {
                "id": str(uuid.uuid4()),
                "oid": str(org_id),
                "et": sig.AUTONOMY_LEVEL_APPLIED,
                "rid": str(run_id),
                "payload": json.dumps(
                    {
                        "gate_outcome": gate_outcome,
                        "review_id": f"gate-{run_id.hex[:8]}",
                        "autonomy_level": "fully_autonomous",
                        "pipeline_id": str(pipeline_id),
                    }
                ),
                "created": created_at,
            },
        )


async def _insert_feedback(
    db_engine: AsyncEngine,
    *,
    org_id: uuid.UUID,
    run_id: uuid.UUID,
    account_id: uuid.UUID,
    created_at: datetime,
    correction_run_id: uuid.UUID | None = None,
    handler: str = "human",
    status: str = "escalated",
) -> uuid.UUID:
    record_id = uuid.uuid4()
    async with db_engine.connect() as conn, conn.begin():
        await conn.execute(
            text(
                "INSERT INTO feedback_records (id, organisation_id, run_id, review_id, account_id, "
                "rejection_reason, rejected_output, producing_node_id, feedback_status, "
                "feedback_handler_type, correction_run_id, created_at) "
                "VALUES (:id, :oid, :rid, 'gate-1', :aid, 'rejected output', '{}'::json, "
                ":nid, :status, :handler, :cid, :created)",
            ),
            {
                "id": str(record_id),
                "oid": str(org_id),
                "rid": str(run_id),
                "aid": str(account_id),
                "nid": str(uuid.uuid4()),
                "status": status,
                "handler": handler,
                "cid": str(correction_run_id) if correction_run_id else None,
                "created": created_at,
            },
        )
    return record_id


async def _insert_escalation(
    db_engine: AsyncEngine,
    *,
    org_id: uuid.UUID,
    record_id: uuid.UUID,
    verdict: str,
    created_at: datetime,
) -> None:
    async with db_engine.connect() as conn, conn.begin():
        await conn.execute(
            text(
                "INSERT INTO audit_events (id, organisation_id, event_type, resource_type, resource_id, payload_json, created_at) VALUES (:id, :oid, 'guardrail.correction_escalated', 'feedback', :rid, CAST(:payload AS jsonb), :created)",
            ),
            {
                "id": str(uuid.uuid4()),
                "oid": str(org_id),
                "rid": str(record_id),
                "payload": json.dumps({"verdict": verdict}),
                "created": created_at,
            },
        )


@pytest.mark.asyncio
async def test_escape_join_and_audit_api_visibility(db_engine: AsyncEngine, app_engine: AsyncEngine, integration_client: AsyncClient) -> None:
    now = datetime(2026, 6, 15, 12, 0, tzinfo=UTC)
    seeded = await _seed_base(db_engine, now)
    org_id = seeded["org_id"]
    pipeline_id = seeded["pipeline_id"]
    snapshot_id = seeded["snapshot_id"]
    user_id = seeded["user_id"]
    event_time = now - timedelta(days=2)
    feedback_time = now - timedelta(days=1)

    run_feedback = await _insert_run(db_engine, org_id=org_id, pipeline_id=pipeline_id, snapshot_id=snapshot_id, run_number=1, created_at=event_time)
    await _insert_gate_event(db_engine, org_id=org_id, pipeline_id=pipeline_id, run_id=run_feedback, gate_outcome="skipped", created_at=event_time)
    await _insert_feedback(db_engine, org_id=org_id, run_id=run_feedback, account_id=user_id, created_at=feedback_time)

    run_correction = await _insert_run(db_engine, org_id=org_id, pipeline_id=pipeline_id, snapshot_id=snapshot_id, run_number=2, created_at=event_time)
    await _insert_gate_event(db_engine, org_id=org_id, pipeline_id=pipeline_id, run_id=run_correction, gate_outcome="auto_approved", created_at=event_time)
    correction_run = await _insert_run(db_engine, org_id=org_id, pipeline_id=pipeline_id, snapshot_id=snapshot_id, run_number=5, created_at=feedback_time)
    await _insert_feedback(
        db_engine,
        org_id=org_id,
        run_id=run_correction,
        account_id=user_id,
        created_at=feedback_time,
        correction_run_id=correction_run,
    )

    run_blocked = await _insert_run(db_engine, org_id=org_id, pipeline_id=pipeline_id, snapshot_id=snapshot_id, run_number=3, created_at=event_time, error_code="check.blocked")
    await _insert_gate_event(db_engine, org_id=org_id, pipeline_id=pipeline_id, run_id=run_blocked, gate_outcome="skipped", created_at=event_time)

    run_clean = await _insert_run(db_engine, org_id=org_id, pipeline_id=pipeline_id, snapshot_id=snapshot_id, run_number=4, created_at=event_time)
    await _insert_gate_event(db_engine, org_id=org_id, pipeline_id=pipeline_id, run_id=run_clean, gate_outcome="skipped", created_at=event_time)

    factory = async_sessionmaker(app_engine, expire_on_commit=False)
    notifier = _StubNotifier()
    report = await sig.run_autonomy_shadow_evaluation(factory, org_id=org_id, pipeline_id=pipeline_id, now=now, notifier=notifier)

    assert report is not None
    escapes = report.signals[sig.SIGNAL_ESCAPES]
    assert escapes.sample_size == 4
    assert escapes.value == 0.75
    assert escapes.details["bypassed_runs"] == 4
    assert escapes.details["escape_runs"] == 3
    assert escapes.details["escape_feedback"] == 2
    assert escapes.details["escape_correction_run"] == 1
    assert escapes.details["escape_downstream_block"] == 1
    assert escapes.rule_fired is True
    assert report.decision == sig.DECISION_DEMOTION
    assert report.proposed_level == "manual_approval"
    assert report.demotion_applied is True

    # Enforced demotion: earned level moved one step (notify -> manual) and
    # the cooldown timestamp was stamped.
    earned, updated_at = await _pipeline_state(db_engine, pipeline_id)
    assert earned == "manual_approval"
    assert updated_at is not None

    # The demotion audit event is visible through the audit log API.
    resp = await integration_client.get(
        "/api/v1/admin/audit",
        params={"event_type": sig.AUTONOMY_DEMOTED},
        headers={"Authorization": f"Bearer {_token(org_id, user_id)}"},
    )
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["total"] == 1
    assert len(body["items"]) == 1
    item = body["items"][0]
    assert item["event_type"] == sig.AUTONOMY_DEMOTED
    assert item["resource_type"] == "pipeline"
    assert item["resource_id"] == str(pipeline_id)
    payload = item["payload_json"]
    assert payload["decision"] == sig.DECISION_DEMOTION
    assert payload["mode"] == sig.MODE_ENFORCED
    assert payload["previous_level"] == "notify_on_complete"
    assert payload["new_level"] == "manual_approval"
    assert payload["window"]["days"] == 7
    assert payload["sample_size"] == 4
    assert payload["policy_hash"] == hash_autonomy_policy(load_config_set(_POLICY_YAML).autonomy_policy)
    assert payload["signals"][sig.SIGNAL_ESCAPES]["details"]["escape_runs"] == 3
    assert payload["signals"][sig.SIGNAL_ESCAPES]["details"]["escape_feedback"] == 2
    assert payload["signals"][sig.SIGNAL_ESCAPES]["details"]["escape_correction_run"] == 1
    assert payload["signals"][sig.SIGNAL_ESCAPES]["details"]["escape_downstream_block"] == 1
    assert payload["triggering_signals"] == [sig.SIGNAL_ESCAPES]
    assert payload["cooldown_days"] == 3
    assert payload["demoted_at"] == now.isoformat()
    assert payload["evidence_fingerprint"]
    assert payload["decision_metadata"]["evidence_fingerprint"] == payload["evidence_fingerprint"]
    assert payload["triggering_incident_identities"]
    assert payload["covered_incident_identities"] == payload["triggering_incident_identities"]
    assert payload["decision_metadata"]["triggering_incident_identities"] == payload["triggering_incident_identities"]
    assert payload["decision_metadata"]["covered_incident_identities"] == payload["triggering_incident_identities"]

    # No shadow demotion event in enforced mode; the owner notification fired.
    shadow_resp = await integration_client.get(
        "/api/v1/admin/audit",
        params={"event_type": sig.AUTONOMY_DEMOTION_SHADOWED},
        headers={"Authorization": f"Bearer {_token(org_id, user_id)}"},
    )
    assert shadow_resp.status_code == 200, shadow_resp.text
    assert shadow_resp.json()["total"] == 0
    assert len(notifier.calls) == 1
    assert notifier.calls[0]["event_type"] == "autonomy_demoted"
    assert notifier.calls[0]["team_id"] is None
    sent = notifier.calls[0]["payload"]
    assert sent["previous_level"] == "notify_on_complete"
    assert sent["new_level"] == "manual_approval"


def _raise_graph_interrupt(value: object) -> None:
    raise GraphInterrupt((Interrupt(value=value),))


@pytest.mark.asyncio
async def test_automatic_demotion_makes_next_in_flight_gate_fire_for_human(db_engine: AsyncEngine, app_engine: AsyncEngine, monkeypatch: pytest.MonkeyPatch) -> None:
    # Outside a LangGraph runtime Interrupt() needs the same shim the unit
    # gate tests use (which raises GraphInterrupt directly).
    monkeypatch.setattr("farna.core.pipeline_engine.node_hitl.interrupt", _raise_graph_interrupt)
    now = datetime(2026, 6, 15, 12, 0, tzinfo=UTC)
    seeded = await _seed_base(db_engine, now, default_level="notify_on_complete")
    org_id = seeded["org_id"]
    pipeline_id = seeded["pipeline_id"]
    await _seed_escape_evidence(db_engine, seeded, now=now)
    factory = async_sessionmaker(app_engine, expire_on_commit=False, autobegin=False)
    node_fn = make_hitl_review_fn(
        {"review_id": "in-flight-gate", "human_only": False},
        session_factory=factory,
        org_id=org_id,
    )
    run_id = uuid.uuid4()

    # Before the demotion the in-flight run's pinned fully_autonomous level
    # skips the non-human_only gate.
    pre = await node_fn(_gate_state(pipeline_id, run_id))
    assert pre["artifacts"][0]["status"] == "skipped"

    report = await sig.run_autonomy_shadow_evaluation(factory, org_id=org_id, pipeline_id=pipeline_id, now=now, notifier=_StubNotifier())
    assert report is not None
    assert report.demotion_applied is True
    earned, _updated = await _pipeline_state(db_engine, pipeline_id)
    assert earned == "manual_approval"

    # Same in-flight run, same pinned run_context: the gate now FIRES for a human
    # because the gate read the live earned level (S1/S3), without aborting the run.
    with pytest.raises(GraphInterrupt) as exc_info:
        await node_fn(_gate_state(pipeline_id, run_id))
    assert exc_info.value.args[0][0].value["autonomy_level"] == "manual_approval"


@pytest.mark.asyncio
async def test_same_evidence_does_not_double_demote_across_evaluations(db_engine: AsyncEngine, app_engine: AsyncEngine, integration_client: AsyncClient) -> None:
    now = datetime(2026, 6, 15, 12, 0, tzinfo=UTC)
    seeded = await _seed_base(db_engine, now, default_level="fully_autonomous")
    org_id = seeded["org_id"]
    pipeline_id = seeded["pipeline_id"]
    user_id = seeded["user_id"]
    await _seed_escape_evidence(db_engine, seeded, now=now)
    factory = async_sessionmaker(app_engine, expire_on_commit=False)

    first = await sig.run_autonomy_shadow_evaluation(factory, org_id=org_id, pipeline_id=pipeline_id, now=now, notifier=_StubNotifier())
    assert first is not None
    assert first.demotion_applied is True
    earned, _updated = await _pipeline_state(db_engine, pipeline_id)
    assert earned == "notify_on_complete"

    second = await sig.run_autonomy_shadow_evaluation(factory, org_id=org_id, pipeline_id=pipeline_id, now=now + timedelta(hours=3), notifier=_StubNotifier())
    assert second is not None
    assert second.decision == sig.DECISION_DEMOTION
    assert second.demotion_applied is False
    earned, _updated = await _pipeline_state(db_engine, pipeline_id)
    assert earned == "notify_on_complete"

    resp = await integration_client.get(
        "/api/v1/admin/audit",
        params={"event_type": sig.AUTONOMY_DEMOTED},
        headers={"Authorization": f"Bearer {_token(org_id, user_id)}"},
    )
    assert resp.status_code == 200, resp.text
    assert resp.json()["total"] == 1


@pytest.mark.asyncio
async def test_clean_bypassed_run_window_attrition_does_not_double_demote(db_engine: AsyncEngine, app_engine: AsyncEngine) -> None:
    now = datetime(2026, 6, 15, 12, 0, tzinfo=UTC)
    seeded = await _seed_base(db_engine, now, default_level="fully_autonomous")
    org_id = seeded["org_id"]
    pipeline_id = seeded["pipeline_id"]
    snapshot_id = seeded["snapshot_id"]
    user_id = seeded["user_id"]

    # A clean bypassed run near the window edge ages out within a day.
    clean_run = await _insert_run(
        db_engine,
        org_id=org_id,
        pipeline_id=pipeline_id,
        snapshot_id=snapshot_id,
        run_number=1,
        created_at=now - timedelta(days=6, hours=12),
    )
    await _insert_gate_event(
        db_engine,
        org_id=org_id,
        pipeline_id=pipeline_id,
        run_id=clean_run,
        gate_outcome="skipped",
        created_at=now - timedelta(days=6, hours=12),
    )
    # Three escape runs remain inside the window for both evaluations.
    for index in range(3):
        escape_run = await _insert_run(
            db_engine,
            org_id=org_id,
            pipeline_id=pipeline_id,
            snapshot_id=snapshot_id,
            run_number=10 + index,
            created_at=now - timedelta(days=1),
        )
        await _insert_gate_event(
            db_engine,
            org_id=org_id,
            pipeline_id=pipeline_id,
            run_id=escape_run,
            gate_outcome="skipped",
            created_at=now - timedelta(days=1),
        )
        await _insert_feedback(
            db_engine,
            org_id=org_id,
            run_id=escape_run,
            account_id=user_id,
            created_at=now - timedelta(days=1) + timedelta(minutes=30),
        )

    factory = async_sessionmaker(app_engine, expire_on_commit=False)
    notifier = _StubNotifier()
    first = await sig.run_autonomy_shadow_evaluation(factory, org_id=org_id, pipeline_id=pipeline_id, now=now, notifier=notifier)
    assert first is not None
    assert first.decision == sig.DECISION_DEMOTION
    assert first.demotion_applied is True
    assert first.signals[sig.SIGNAL_ESCAPES].details["bypassed_runs"] == 4
    assert first.signals[sig.SIGNAL_ESCAPES].details["escape_runs"] == 3
    assert len(notifier.calls) == 1

    second = await sig.run_autonomy_shadow_evaluation(
        factory,
        org_id=org_id,
        pipeline_id=pipeline_id,
        now=now + timedelta(days=1),
        notifier=notifier,
    )
    assert second is not None
    assert second.decision == sig.DECISION_DEMOTION
    assert second.triggering_signals == [sig.SIGNAL_ESCAPES]
    assert second.signals[sig.SIGNAL_ESCAPES].details["bypassed_runs"] == 3
    assert second.signals[sig.SIGNAL_ESCAPES].details["escape_runs"] == 3
    assert sig._evidence_fingerprint(second) == sig._evidence_fingerprint(first)
    assert second.demotion_applied is False
    assert len(notifier.calls) == 1
    earned, _updated = await _pipeline_state(db_engine, pipeline_id)
    assert earned == "notify_on_complete"
    assert await _demotion_event_count(db_engine, org_id, pipeline_id) == 1


@pytest.mark.asyncio
async def test_escape_incident_window_attrition_does_not_double_demote(db_engine: AsyncEngine, app_engine: AsyncEngine) -> None:
    now = datetime(2026, 6, 15, 12, 0, tzinfo=UTC)
    seeded = await _seed_base(db_engine, now, default_level="fully_autonomous")
    org_id = seeded["org_id"]
    pipeline_id = seeded["pipeline_id"]
    snapshot_id = seeded["snapshot_id"]
    user_id = seeded["user_id"]

    # R1 escapes but ages out within a day; R2 escapes and remains; R3 is a
    # recent clean bypassed run so the remaining escape rate still trips.
    old_stamp = now - timedelta(days=6, hours=12)
    r1 = await _insert_run(db_engine, org_id=org_id, pipeline_id=pipeline_id, snapshot_id=snapshot_id, run_number=1, created_at=old_stamp)
    await _insert_gate_event(db_engine, org_id=org_id, pipeline_id=pipeline_id, run_id=r1, gate_outcome="skipped", created_at=old_stamp)
    await _insert_feedback(db_engine, org_id=org_id, run_id=r1, account_id=user_id, created_at=old_stamp + timedelta(minutes=30))
    recent_stamp = now - timedelta(days=1)
    r2 = await _insert_run(db_engine, org_id=org_id, pipeline_id=pipeline_id, snapshot_id=snapshot_id, run_number=2, created_at=recent_stamp)
    await _insert_gate_event(db_engine, org_id=org_id, pipeline_id=pipeline_id, run_id=r2, gate_outcome="skipped", created_at=recent_stamp)
    await _insert_feedback(db_engine, org_id=org_id, run_id=r2, account_id=user_id, created_at=recent_stamp + timedelta(minutes=30))
    r3 = await _insert_run(db_engine, org_id=org_id, pipeline_id=pipeline_id, snapshot_id=snapshot_id, run_number=3, created_at=recent_stamp)
    await _insert_gate_event(db_engine, org_id=org_id, pipeline_id=pipeline_id, run_id=r3, gate_outcome="skipped", created_at=recent_stamp)

    factory = async_sessionmaker(app_engine, expire_on_commit=False)
    notifier = _StubNotifier()
    first = await sig.run_autonomy_shadow_evaluation(factory, org_id=org_id, pipeline_id=pipeline_id, now=now, notifier=notifier)
    assert first is not None
    assert first.demotion_applied is True
    assert first.signals[sig.SIGNAL_ESCAPES].details["bypassed_runs"] == 3
    assert first.signals[sig.SIGNAL_ESCAPES].details["escape_runs"] == 2
    assert len(notifier.calls) == 1

    second = await sig.run_autonomy_shadow_evaluation(factory, org_id=org_id, pipeline_id=pipeline_id, now=now + timedelta(days=1), notifier=notifier)
    assert second is not None
    assert second.decision == sig.DECISION_DEMOTION
    assert second.triggering_signals == [sig.SIGNAL_ESCAPES]
    assert second.signals[sig.SIGNAL_ESCAPES].details["bypassed_runs"] == 2
    assert second.signals[sig.SIGNAL_ESCAPES].details["escape_runs"] == 1
    assert second.incident_identities[sig.SIGNAL_ESCAPES] == (f"{r2}:feedback",)
    assert second.demotion_applied is False
    assert len(notifier.calls) == 1
    earned, _updated = await _pipeline_state(db_engine, pipeline_id)
    assert earned == "notify_on_complete"
    assert await _demotion_event_count(db_engine, org_id, pipeline_id) == 1


@pytest.mark.asyncio
async def test_persistent_violation_incident_attrition_does_not_double_demote(db_engine: AsyncEngine, app_engine: AsyncEngine) -> None:
    now = datetime(2026, 6, 15, 12, 0, tzinfo=UTC)
    seeded = await _seed_base(db_engine, now, default_level="fully_autonomous")
    org_id = seeded["org_id"]
    pipeline_id = seeded["pipeline_id"]
    snapshot_id = seeded["snapshot_id"]
    user_id = seeded["user_id"]

    old_stamp = now - timedelta(days=6, hours=12)
    old_run = await _insert_run(db_engine, org_id=org_id, pipeline_id=pipeline_id, snapshot_id=snapshot_id, run_number=1, created_at=old_stamp)
    old_feedback = await _insert_feedback(
        db_engine,
        org_id=org_id,
        run_id=old_run,
        account_id=user_id,
        created_at=old_stamp,
        handler="ai_correction",
        status="escalated",
    )
    await _insert_escalation(db_engine, org_id=org_id, record_id=old_feedback, verdict="budget_exhausted", created_at=old_stamp)
    recent_stamp = now - timedelta(days=1)
    recent_run = await _insert_run(db_engine, org_id=org_id, pipeline_id=pipeline_id, snapshot_id=snapshot_id, run_number=2, created_at=recent_stamp)
    recent_feedback = await _insert_feedback(
        db_engine,
        org_id=org_id,
        run_id=recent_run,
        account_id=user_id,
        created_at=recent_stamp,
        handler="ai_correction",
        status="escalated",
    )
    await _insert_escalation(db_engine, org_id=org_id, record_id=recent_feedback, verdict="budget_exhausted", created_at=recent_stamp)
    # A recent clean correction keeps the sample at the minimum after attrition.
    clean_run = await _insert_run(db_engine, org_id=org_id, pipeline_id=pipeline_id, snapshot_id=snapshot_id, run_number=3, created_at=recent_stamp)
    await _insert_feedback(
        db_engine,
        org_id=org_id,
        run_id=clean_run,
        account_id=user_id,
        created_at=recent_stamp,
        handler="ai_correction",
        status="resolved",
    )

    factory = async_sessionmaker(app_engine, expire_on_commit=False)
    notifier = _StubNotifier()
    first = await sig.run_autonomy_shadow_evaluation(factory, org_id=org_id, pipeline_id=pipeline_id, now=now, notifier=notifier)
    assert first is not None
    assert first.demotion_applied is True
    assert first.signals[sig.SIGNAL_PERSISTENT_VIOLATIONS].details["budget_exhausted"] == 2
    assert first.signals[sig.SIGNAL_PERSISTENT_VIOLATIONS].details["corrections_total"] == 3
    assert len(first.incident_identities[sig.SIGNAL_PERSISTENT_VIOLATIONS]) == 2
    assert len(notifier.calls) == 1

    second = await sig.run_autonomy_shadow_evaluation(factory, org_id=org_id, pipeline_id=pipeline_id, now=now + timedelta(days=1), notifier=notifier)
    assert second is not None
    assert second.decision == sig.DECISION_DEMOTION
    assert second.triggering_signals == [sig.SIGNAL_PERSISTENT_VIOLATIONS]
    assert second.signals[sig.SIGNAL_PERSISTENT_VIOLATIONS].details["budget_exhausted"] == 1
    assert second.signals[sig.SIGNAL_PERSISTENT_VIOLATIONS].details["corrections_total"] == 2
    assert second.incident_identities[sig.SIGNAL_PERSISTENT_VIOLATIONS] == (str(recent_feedback),)
    assert second.demotion_applied is False
    assert len(notifier.calls) == 1
    earned, _updated = await _pipeline_state(db_engine, pipeline_id)
    assert earned == "notify_on_complete"
    assert await _demotion_event_count(db_engine, org_id, pipeline_id) == 1


@pytest.mark.asyncio
async def test_evasion_incident_attrition_does_not_double_demote(db_engine: AsyncEngine, app_engine: AsyncEngine) -> None:
    now = datetime(2026, 6, 15, 12, 0, tzinfo=UTC)
    seeded = await _seed_base(db_engine, now, default_level="fully_autonomous")
    org_id = seeded["org_id"]
    pipeline_id = seeded["pipeline_id"]
    snapshot_id = seeded["snapshot_id"]
    summary = {"bound": 10, "errored": 0, "unexpected_skips": 1}

    older = await _insert_run(
        db_engine,
        org_id=org_id,
        pipeline_id=pipeline_id,
        snapshot_id=snapshot_id,
        run_number=1,
        created_at=now - timedelta(days=6, hours=12),
        guardrail_summary=summary,
    )
    recent_1 = await _insert_run(
        db_engine,
        org_id=org_id,
        pipeline_id=pipeline_id,
        snapshot_id=snapshot_id,
        run_number=2,
        created_at=now - timedelta(days=1),
        guardrail_summary=summary,
    )
    recent_2 = await _insert_run(
        db_engine,
        org_id=org_id,
        pipeline_id=pipeline_id,
        snapshot_id=snapshot_id,
        run_number=3,
        created_at=now - timedelta(days=2),
        guardrail_summary=summary,
    )

    factory = async_sessionmaker(app_engine, expire_on_commit=False)
    notifier = _StubNotifier()
    first = await sig.run_autonomy_shadow_evaluation(factory, org_id=org_id, pipeline_id=pipeline_id, now=now, notifier=notifier)
    assert first is not None
    assert first.demotion_applied is True
    assert first.triggering_signals == [sig.SIGNAL_EVASION_DRIFT]
    assert first.incident_identities[sig.SIGNAL_EVASION_DRIFT] == tuple(sorted((str(older), str(recent_1), str(recent_2))))
    assert len(notifier.calls) == 1

    second = await sig.run_autonomy_shadow_evaluation(factory, org_id=org_id, pipeline_id=pipeline_id, now=now + timedelta(days=1), notifier=notifier)
    assert second is not None
    assert second.decision == sig.DECISION_DEMOTION
    assert second.triggering_signals == [sig.SIGNAL_EVASION_DRIFT]
    assert second.incident_identities[sig.SIGNAL_EVASION_DRIFT] == tuple(sorted((str(recent_1), str(recent_2))))
    assert second.demotion_applied is False
    assert len(notifier.calls) == 1
    earned, _updated = await _pipeline_state(db_engine, pipeline_id)
    assert earned == "notify_on_complete"
    assert await _demotion_event_count(db_engine, org_id, pipeline_id) == 1


@pytest.mark.asyncio
async def test_multi_signal_evidence_retreat_does_not_double_demote(db_engine: AsyncEngine, app_engine: AsyncEngine) -> None:
    now = datetime(2026, 6, 15, 12, 0, tzinfo=UTC)
    seeded = await _seed_base(db_engine, now, default_level="fully_autonomous")
    org_id = seeded["org_id"]
    pipeline_id = seeded["pipeline_id"]
    snapshot_id = seeded["snapshot_id"]
    user_id = seeded["user_id"]

    # Escapes stay in-window for both evaluations (one escape of two bypassed).
    recent_stamp = now - timedelta(days=1)
    escape_run = await _insert_run(db_engine, org_id=org_id, pipeline_id=pipeline_id, snapshot_id=snapshot_id, run_number=1, created_at=recent_stamp)
    await _insert_gate_event(db_engine, org_id=org_id, pipeline_id=pipeline_id, run_id=escape_run, gate_outcome="skipped", created_at=recent_stamp)
    await _insert_feedback(db_engine, org_id=org_id, run_id=escape_run, account_id=user_id, created_at=recent_stamp + timedelta(minutes=30))
    clean_bypassed = await _insert_run(db_engine, org_id=org_id, pipeline_id=pipeline_id, snapshot_id=snapshot_id, run_number=2, created_at=recent_stamp)
    await _insert_gate_event(db_engine, org_id=org_id, pipeline_id=pipeline_id, run_id=clean_bypassed, gate_outcome="skipped", created_at=recent_stamp)

    # Persistent evidence triggers at now but ages out entirely by the next day.
    old_stamp = now - timedelta(days=6, hours=12)
    persistent_run = await _insert_run(db_engine, org_id=org_id, pipeline_id=pipeline_id, snapshot_id=snapshot_id, run_number=3, created_at=old_stamp)
    persistent_feedback = await _insert_feedback(
        db_engine,
        org_id=org_id,
        run_id=persistent_run,
        account_id=user_id,
        created_at=old_stamp,
        handler="ai_correction",
        status="escalated",
    )
    await _insert_escalation(db_engine, org_id=org_id, record_id=persistent_feedback, verdict="budget_exhausted", created_at=old_stamp)
    clean_correction_run = await _insert_run(db_engine, org_id=org_id, pipeline_id=pipeline_id, snapshot_id=snapshot_id, run_number=4, created_at=recent_stamp)
    await _insert_feedback(
        db_engine,
        org_id=org_id,
        run_id=clean_correction_run,
        account_id=user_id,
        created_at=recent_stamp,
        handler="ai_correction",
        status="resolved",
    )

    factory = async_sessionmaker(app_engine, expire_on_commit=False)
    notifier = _StubNotifier()
    first = await sig.run_autonomy_shadow_evaluation(factory, org_id=org_id, pipeline_id=pipeline_id, now=now, notifier=notifier)
    assert first is not None
    assert first.demotion_applied is True
    assert first.triggering_signals == [sig.SIGNAL_PERSISTENT_VIOLATIONS, sig.SIGNAL_ESCAPES]
    assert len(notifier.calls) == 1

    second = await sig.run_autonomy_shadow_evaluation(factory, org_id=org_id, pipeline_id=pipeline_id, now=now + timedelta(days=1), notifier=notifier)
    assert second is not None
    assert second.decision == sig.DECISION_DEMOTION
    assert second.triggering_signals == [sig.SIGNAL_ESCAPES]
    assert second.signals[sig.SIGNAL_PERSISTENT_VIOLATIONS].rule_fired is False
    assert second.demotion_applied is False
    assert len(notifier.calls) == 1
    earned, _updated = await _pipeline_state(db_engine, pipeline_id)
    assert earned == "notify_on_complete"
    assert await _demotion_event_count(db_engine, org_id, pipeline_id) == 1


@pytest.mark.asyncio
async def test_flag_off_leaves_state_events_and_gate_unchanged(db_engine: AsyncEngine, app_engine: AsyncEngine, integration_client: AsyncClient) -> None:
    now = datetime(2026, 6, 15, 12, 0, tzinfo=UTC)
    # Seed a live earned level that WOULD fire the gate if gating were wrongly
    # enabled (min(pinned fully_autonomous, live manual_approval) = manual),
    # so the flag-off skip assertion cannot pass vacuously.
    seeded = await _seed_base(
        db_engine,
        now,
        autonomy_gating=False,
        default_level="fully_autonomous",
        earned_level="manual_approval",
    )
    org_id = seeded["org_id"]
    pipeline_id = seeded["pipeline_id"]
    user_id = seeded["user_id"]
    await _seed_escape_evidence(db_engine, seeded, now=now)
    factory = async_sessionmaker(app_engine, expire_on_commit=False, autobegin=False)
    notifier = _StubNotifier()

    report = await sig.run_autonomy_shadow_evaluation(factory, org_id=org_id, pipeline_id=pipeline_id, now=now, notifier=notifier)
    assert report is None
    assert not notifier.calls
    earned, updated = await _pipeline_state(db_engine, pipeline_id)
    assert earned == "manual_approval"
    assert updated is None

    resp = await integration_client.get(
        "/api/v1/admin/audit",
        params={"event_type": sig.AUTONOMY_DEMOTED},
        headers={"Authorization": f"Bearer {_token(org_id, user_id)}"},
    )
    assert resp.status_code == 200, resp.text
    assert resp.json()["total"] == 0

    # Flag off: the gate ignores earned state and uses the pinned default
    # (fully_autonomous), so the non-human_only gate still skips even though a
    # live manual_approval earned level exists.
    node_fn = make_hitl_review_fn(
        {"review_id": "flag-off-gate", "human_only": False},
        session_factory=factory,
        org_id=org_id,
    )
    result = await node_fn(_gate_state(pipeline_id, uuid.uuid4(), default_level="fully_autonomous"))
    assert result["artifacts"][0]["status"] == "skipped"


async def _pipeline_lock_waiter_count(db_engine: AsyncEngine) -> int:
    """Count ungranted row-lock waiters (a FOR UPDATE conflict waits on a row lock)."""
    async with db_engine.connect() as conn:
        rows = await conn.execute(text("SELECT count(*) FROM pg_locks WHERE NOT granted AND pid <> pg_backend_pid()"))
        return int(rows.scalar_one())


async def _demotion_event_count(db_engine: AsyncEngine, org_id: uuid.UUID, pipeline_id: uuid.UUID) -> int:
    async with db_engine.connect() as conn:
        rows = await conn.execute(
            text("SELECT count(*) FROM audit_events WHERE organisation_id = :oid AND event_type = :et AND resource_type = 'pipeline' AND resource_id = :pid"),
            {"oid": str(org_id), "et": sig.AUTONOMY_DEMOTED, "pid": str(pipeline_id)},
        )
        return int(rows.scalar_one())


@pytest.mark.asyncio
async def test_concurrent_evaluations_for_same_evidence_demote_once(
    db_engine: AsyncEngine,
    app_engine: AsyncEngine,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    now = datetime(2026, 6, 15, 12, 0, tzinfo=UTC)
    seeded = await _seed_base(db_engine, now, default_level="fully_autonomous")
    org_id = seeded["org_id"]
    pipeline_id = seeded["pipeline_id"]
    await _seed_escape_evidence(db_engine, seeded, now=now)
    factory = async_sessionmaker(app_engine, expire_on_commit=False)
    notifier = _StubNotifier()
    # The test deliberately parks the second evaluator on the pipeline row
    # lock until the first is released; keep the bound well above that pause
    # so this exercises serialisation, not an incidental lock_timeout expiry.
    monkeypatch.setattr(
        "farna.db.crud.row_lock.get_settings",
        lambda: SimpleNamespace(mutation_row_lock_timeout_ms=30_000),
    )

    first_entered = asyncio.Event()
    release_first = asyncio.Event()
    call_count = 0
    original_gather = sig._gather_signal_counts

    async def gated_gather(*args: object, **kwargs: object) -> object:
        nonlocal call_count
        call_count += 1
        if call_count == 1:
            first_entered.set()
            await release_first.wait()
        return await original_gather(*args, **kwargs)

    monkeypatch.setattr(sig, "_gather_signal_counts", gated_gather)

    first = asyncio.create_task(sig.run_autonomy_shadow_evaluation(factory, org_id=org_id, pipeline_id=pipeline_id, now=now, notifier=notifier))
    await asyncio.wait_for(first_entered.wait(), timeout=10)

    second = asyncio.create_task(sig.run_autonomy_shadow_evaluation(factory, org_id=org_id, pipeline_id=pipeline_id, now=now, notifier=notifier))
    waiter_count = 0
    for _ in range(200):
        waiter_count = await _pipeline_lock_waiter_count(db_engine)
        if waiter_count:
            break
        await asyncio.sleep(0.05)
    assert waiter_count >= 1, "second evaluation did not block on the pipeline row lock"
    assert call_count == 1
    assert not second.done()
    assert not notifier.calls

    release_first.set()
    first_report = await asyncio.wait_for(first, timeout=30)
    second_report = await asyncio.wait_for(second, timeout=30)

    assert first_report is not None
    assert first_report.demotion_applied is True
    assert second_report is not None
    assert second_report.decision == sig.DECISION_DEMOTION
    assert second_report.demotion_applied is False
    assert len(notifier.calls) == 1
    assert await _demotion_event_count(db_engine, org_id, pipeline_id) == 1
    earned, _updated = await _pipeline_state(db_engine, pipeline_id)
    assert earned == "notify_on_complete"


_SHORT_LOCK_TIMEOUT_MS = 300
_BOUNDED_WAIT_CEILING_SECONDS = 5.0


async def _hold_pipeline_row_lock(db_engine: AsyncEngine, pipeline_id: uuid.UUID) -> AsyncConnection:
    holder = await db_engine.connect()
    await holder.execute(
        text("SELECT id FROM pipelines WHERE id = :pid FOR UPDATE"),
        {"pid": str(pipeline_id)},
    )
    return holder


@pytest.mark.asyncio
async def test_contended_pipeline_lock_times_out_with_55p03(
    db_engine: AsyncEngine,
    app_engine: AsyncEngine,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The evaluator's pipeline row lock is bounded by Settings, not unbounded.

    A separate connection holds the pipeline row ``FOR UPDATE``; the evaluator's
    first lock must raise SQLSTATE 55P03 once the tiny configured bound expires,
    instead of parking a pooled connection indefinitely.
    """
    from farna.db.background import apply_background_grant

    now = datetime(2026, 6, 15, 12, 0, tzinfo=UTC)
    seeded = await _seed_base(db_engine, now, default_level="fully_autonomous")
    org_id = seeded["org_id"]
    pipeline_id = seeded["pipeline_id"]
    factory = async_sessionmaker(app_engine, expire_on_commit=False)
    monkeypatch.setattr(
        "farna.db.crud.row_lock.get_settings",
        lambda: SimpleNamespace(mutation_row_lock_timeout_ms=_SHORT_LOCK_TIMEOUT_MS),
    )

    async def _run_evaluation() -> None:
        async with factory() as session, session.begin():
            await apply_background_grant(session, org_id)
            await sig.evaluate_pipeline_in_session(
                session,
                org_id=org_id,
                pipeline_id=pipeline_id,
                now=now,
                gating_enabled=True,
            )

    holder = await _hold_pipeline_row_lock(db_engine, pipeline_id)
    try:
        started = time.monotonic()
        with pytest.raises(OperationalError) as exc_info:
            await _run_evaluation()
        elapsed = time.monotonic() - started
    finally:
        await holder.rollback()
        await holder.close()

    assert sqlstate_of(exc_info.value) == "55P03"
    assert elapsed >= _SHORT_LOCK_TIMEOUT_MS / 2000
    assert elapsed < _BOUNDED_WAIT_CEILING_SECONDS


@pytest.mark.asyncio
async def test_contended_pipeline_lock_is_logged_and_isolated(
    db_engine: AsyncEngine,
    app_engine: AsyncEngine,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """The production entry point swallows the bounded 55P03 with a log line.

    A contended pipeline must not raise into run finalisation or the sweep: the
    evaluator logs ``evaluation_failed`` and returns None within the bound.
    """
    now = datetime(2026, 6, 15, 12, 0, tzinfo=UTC)
    seeded = await _seed_base(db_engine, now, default_level="fully_autonomous")
    org_id = seeded["org_id"]
    pipeline_id = seeded["pipeline_id"]
    factory = async_sessionmaker(app_engine, expire_on_commit=False)
    notifier = _StubNotifier()
    monkeypatch.setattr(
        "farna.db.crud.row_lock.get_settings",
        lambda: SimpleNamespace(mutation_row_lock_timeout_ms=_SHORT_LOCK_TIMEOUT_MS),
    )

    holder = await _hold_pipeline_row_lock(db_engine, pipeline_id)
    try:
        started = time.monotonic()
        with caplog.at_level("ERROR", logger="farna.core.run_context.autonomy_signals"):
            report = await sig.run_autonomy_shadow_evaluation(
                factory,
                org_id=org_id,
                pipeline_id=pipeline_id,
                now=now,
                notifier=notifier,
            )
        elapsed = time.monotonic() - started
    finally:
        await holder.rollback()
        await holder.close()

    assert report is None
    assert "autonomy_signals.evaluation_failed" in caplog.text
    assert not notifier.calls
    assert elapsed >= _SHORT_LOCK_TIMEOUT_MS / 2000
    assert elapsed < _BOUNDED_WAIT_CEILING_SECONDS
