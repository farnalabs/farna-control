"""Integration tests for the FAR-1176 shadow autonomy signal evaluator.

Real Postgres (testcontainers) + real migrations + real FastAPI routes. Covers:

* the escape join (a bypassed-gate run later joined to a failure FeedbackRecord,
  a correction run, or a downstream check block for the same run);
* the shadow event persisting under strict RLS and appearing through the audit
  log API (``GET /api/v1/admin/audit?event_type=...``);
* no autonomy state change (the pipeline's ``earned_autonomy_level`` stays NULL).
"""

from __future__ import annotations

import json
import uuid
from collections.abc import AsyncGenerator
from datetime import UTC, datetime, timedelta

import pytest
import pytest_asyncio
from httpx import ASGITransport, AsyncClient
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine, async_sessionmaker

from farna.auth.jwt import create_access_token
from farna.core.guardrails.config import GuardrailPin, hash_autonomy_policy, hash_config_set, load_config_set
from farna.core.run_context import autonomy_signals as sig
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


async def _seed_base(db_engine: AsyncEngine, now: datetime) -> dict[str, uuid.UUID]:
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
                "settings": json.dumps({"feature_overrides": {"autonomy_gating": True}}),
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
                (
                    "INSERT INTO pipelines (id, organisation_id, name, account_id, max_concurrent_runs, lock_wait_timeout_seconds, "
                    "node_timeout_seconds, run_context_defaults, graph_nodes_json, default_autonomy_level, max_autonomy_level, visi"
                    "bility, workspace_id) VALUES (:id, :oid, :name, :uid, 10, 30, 300, '{}'::json, '[]'::json, 'notify_on_complete"
                    "', 'fully_autonomous', 'org', test_default_workspace(:oid))"
                ),
            ),
            {
                "id": str(pipeline_id),
                "oid": str(org_id),
                "name": "Autonomy Shadow Pipeline",
                "uid": str(user_id),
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


async def _insert_run(
    db_engine: AsyncEngine,
    *,
    org_id: uuid.UUID,
    pipeline_id: uuid.UUID,
    snapshot_id: uuid.UUID,
    run_number: int,
    created_at: datetime,
    error_code: str | None = None,
) -> uuid.UUID:
    run_id = uuid.uuid4()
    async with db_engine.connect() as conn, conn.begin():
        await conn.execute(
            text(
                "INSERT INTO runs (id, organisation_id, pipeline_id, snapshot_id, trigger_type, status, input_hash, langgraph_thread_id, run_number, created_at, error_code) VALUES (:id, :oid, :pid, :sid, 'manual', 'complete', :hash, :thread, :rnum, :created, :err)",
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
) -> uuid.UUID:
    record_id = uuid.uuid4()
    async with db_engine.connect() as conn, conn.begin():
        await conn.execute(
            text(
                "INSERT INTO feedback_records (id, organisation_id, run_id, review_id, account_id, "
                "rejection_reason, rejected_output, producing_node_id, feedback_status, "
                "feedback_handler_type, correction_run_id, created_at) "
                "VALUES (:id, :oid, :rid, 'gate-1', :aid, 'rejected output', '{}'::json, "
                ":nid, 'escalated', 'human', :cid, :created)",
            ),
            {
                "id": str(record_id),
                "oid": str(org_id),
                "rid": str(run_id),
                "aid": str(account_id),
                "nid": str(uuid.uuid4()),
                "cid": str(correction_run_id) if correction_run_id else None,
                "created": created_at,
            },
        )
    return record_id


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
    report = await sig.run_autonomy_shadow_evaluation(factory, org_id=org_id, pipeline_id=pipeline_id, now=now)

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

    # No autonomy state change: earned_autonomy_level stays NULL.
    async with db_engine.connect() as conn:
        row = await conn.execute(text("SELECT earned_autonomy_level FROM pipelines WHERE id = :pid"), {"pid": str(pipeline_id)})
        assert row.scalar_one() is None

    # The shadow event is visible through the audit log API.
    resp = await integration_client.get(
        "/api/v1/admin/audit",
        params={"event_type": sig.AUTONOMY_DEMOTION_SHADOWED},
        headers={"Authorization": f"Bearer {_token(org_id, user_id)}"},
    )
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["total"] == 1
    assert len(body["items"]) == 1
    item = body["items"][0]
    assert item["event_type"] == sig.AUTONOMY_DEMOTION_SHADOWED
    assert item["resource_type"] == "pipeline"
    assert item["resource_id"] == str(pipeline_id)
    payload = item["payload_json"]
    assert payload["decision"] == sig.DECISION_DEMOTION
    assert payload["mode"] == sig.MODE_SHADOW
    assert payload["window"]["days"] == 7
    assert payload["sample_size"] == 4
    assert payload["policy_hash"] == hash_autonomy_policy(load_config_set(_POLICY_YAML).autonomy_policy)
    assert payload["signals"][sig.SIGNAL_ESCAPES]["details"]["escape_runs"] == 3
    assert payload["signals"][sig.SIGNAL_ESCAPES]["details"]["escape_feedback"] == 2
    assert payload["signals"][sig.SIGNAL_ESCAPES]["details"]["escape_correction_run"] == 1
    assert payload["signals"][sig.SIGNAL_ESCAPES]["details"]["escape_downstream_block"] == 1
    assert payload["triggering_signals"] == [sig.SIGNAL_ESCAPES]
