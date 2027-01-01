"""End-to-end trace reference proof on real Postgres (FAR-3766).

The composed path: a retained OpenCode JSONL stream (``sessionID`` and
``step_finish``) is fed through the real node-completion path
(``finalize_cost`` reading the merged node telemetry and retained markers),
which persists the ``run_trace_refs`` row. The row is then read back through
BOTH run-detail surfaces — ``GET /api/v1/runs/{run_id}`` and the MCP
``get_run_status(detail=True)`` detail payload — and the two must be identical.

Also pinned here:

* the status states this slice can reach: ``session_seen`` (configured target +
  observed session), ``configured`` (configured target, no session observed),
  ``unverifiable`` (observed session, no configured target) and the
  unconfigured/no-session case that records nothing;
* cross-tenant RLS isolation of the persisted row;
* the harness side: with the org's ``agent_trace`` settings enabled, the
  real settings read and the per-run ``OPENCODE_CONFIG_CONTENT`` builder
  produce the exact ``farna:`` correlation tags and ``LANGFUSE_*`` env keys;
  disabled leaves the config untouched.

No live Langfuse is involved — Farna only stores and links the reference.
"""

from __future__ import annotations

import json
import uuid
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from httpx import AsyncClient
from sqlalchemy import select, text, update
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker

from farna.api import mcp_server
from farna.api.dependencies import _get_session_factory
from farna.api.main import app
from farna.auth.jwt import create_access_token
from farna.core.cost_controller.finalize import finalize_cost
from farna.core.pipeline_engine.node_sandbox_commands import (
    _build_sandbox_envs,
    _resolve_agent_trace_payload,
)
from farna.core.trace_refs import load_trace_refs, trace_ref_contract
from farna.db.crud.run_node_outputs import replace_run_node_outputs, write_run_markers
from farna.db.models.account import Account
from farna.db.models.org_membership import OrgMembership
from farna.db.models.organisation import Organisation
from farna.db.models.pipeline import Pipeline
from farna.db.models.pipeline_snapshot import PipelineSnapshot
from farna.db.models.run import Run
from farna.db.models.run_trace_ref import RunTraceRef
from farna.db.models.workspace import Workspace
from farna.db.rls import set_rls_execution_context, set_rls_org

pytestmark = pytest.mark.integration

_VALID_32 = "a" * 32
_HOST = "https://cloud.langfuse.com"
_PROJECT_ID = "proj-trace-e2e"
_FIXTURE_DIR = Path(__file__).resolve().parents[1] / "fixtures" / "trace_e2e"
_SESSION_A = "ses_e2e_trace_7f3a91"
_SESSION_B = "ses_e2e_marker_2b14c0"
_TRACE_SETTINGS: dict[str, Any] = {
    "enabled": True,
    "provider": "langfuse",
    "host": _HOST,
    "project_id": _PROJECT_ID,
    "public_key_ref": "secretref://langfuse-public",
    "secret_key_ref": "secretref://langfuse-secret",
}


def _stream(name: str) -> str:
    return (_FIXTURE_DIR / name).read_text(encoding="utf-8")


def _attempt_key(run_id: uuid.UUID, node_id: str, attempt: int) -> str:
    return f"run:{run_id}:node:{node_id}:{attempt}"


async def _seed(
    db_engine: AsyncEngine,
    *,
    agent_trace: dict[str, Any] | None,
) -> dict[str, uuid.UUID]:
    """Seed org A (with the given ``agent_trace`` settings), org B and a run."""
    org_id, other_org_id = uuid.uuid4(), uuid.uuid4()
    account_id, pipeline_id = uuid.uuid4(), uuid.uuid4()
    snapshot_id, run_id = uuid.uuid4(), uuid.uuid4()
    otel_config: dict[str, Any] = {} if agent_trace is None else {"agent_trace": agent_trace}
    now = datetime(2026, 12, 31, 9, 0, tzinfo=UTC)
    factory = async_sessionmaker(db_engine, expire_on_commit=False)
    async with factory() as session, session.begin():
        session.add(Organisation(id=org_id, name="Trace E2E A", slug=f"trace-e2e-a-{org_id.hex[:8]}", otel_config_json=otel_config))
        session.add(Organisation(id=other_org_id, name="Trace E2E B", slug=f"trace-e2e-b-{other_org_id.hex[:8]}"))
        session.add(
            Account(
                id=account_id,
                email=f"trace-e2e-{account_id.hex[:8]}@example.com",
                display_name="Trace E2E User",
                kind="human",
                auth_provider="local",
                active=True,
            ),
        )
        await session.flush()
        session.add(OrgMembership(organisation_id=org_id, account_id=account_id, role="admin"))
        session.add(
            Pipeline(
                id=pipeline_id,
                organisation_id=org_id,
                name="Trace E2E Pipeline",
                account_id=account_id,
                workspace=Workspace(organisation_id=org_id, name=f"Trace E2E Workspace {uuid.uuid4().hex[:8]}"),
            ),
        )
        await session.flush()
        session.add(
            PipelineSnapshot(
                id=snapshot_id,
                organisation_id=org_id,
                pipeline_id=pipeline_id,
                snapshot_version=1,
                graph_json={"nodes": []},
                connector_bindings_json=[],
                schema_pins_json=[],
                prompt_pins_json=[],
                model_backend_pins_json=[],
                config_json={},
                run_context_defaults={},
            ),
        )
        await session.flush()
        session.add(
            Run(
                id=run_id,
                organisation_id=org_id,
                pipeline_id=pipeline_id,
                snapshot_id=snapshot_id,
                trigger_type="manual",
                status="running",
                run_number=1,
                input_hash=uuid.uuid4().hex,
                langgraph_thread_id=str(uuid.uuid4()),
                created_at=now,
                started_at=now,
            ),
        )
    async with db_engine.begin() as conn:
        await conn.execute(
            text(
                "INSERT INTO organisation_cost_state (org_id, max_run_cost_cents, spend_ceiling_cents, org_cumulative_spend_cents) VALUES (:id, NULL, 10000, 0)",
            ),
            {"id": str(org_id)},
        )
    return {
        "org_id": org_id,
        "other_org_id": other_org_id,
        "account_id": account_id,
        "pipeline_id": pipeline_id,
        "snapshot_id": snapshot_id,
        "run_id": run_id,
    }


async def _write_node_evidence(
    factory: async_sessionmaker[AsyncSession],
    *,
    org_id: uuid.UUID,
    run_id: uuid.UUID,
    outputs: dict[str, Any],
    telemetry: dict[str, Any],
    markers: dict[str, Any] | None = None,
) -> None:
    """Persist retained node outputs/telemetry and markers through the repo writers."""
    async with factory() as session, session.begin():
        await set_rls_org(session, org_id)
        await set_rls_execution_context(session)
        await replace_run_node_outputs(
            session,
            run_id=run_id,
            organisation_id=org_id,
            outputs=outputs,
            telemetry=telemetry,
        )
        if markers:
            await write_run_markers(session, run_id=run_id, organisation_id=org_id, markers=markers)


async def _finalize(
    factory: async_sessionmaker[AsyncSession],
    *,
    org_id: uuid.UUID,
    run_id: uuid.UUID,
) -> None:
    """Run the real node-completion finalisation as the executor does."""
    async with factory() as session, session.begin():
        await set_rls_org(session, org_id)
        await set_rls_execution_context(session)
        await finalize_cost(
            session,
            run_id=run_id,
            org_id=org_id,
            status="complete",
            segment_node_token_usage=None,
            segment_completed_node_outputs=None,
            node_type_map={},
            is_terminal=True,
        )


async def _read_rows(
    factory: async_sessionmaker[AsyncSession],
    *,
    org_id: uuid.UUID,
    run_id: uuid.UUID,
) -> list[dict[str, Any]]:
    async with factory() as session, session.begin():
        await set_rls_org(session, org_id)
        rows = await load_trace_refs(session, run_id=run_id, organisation_id=org_id)
        return [trace_ref_contract(row) for row in rows]


def _expected_contract(
    *,
    run_id: uuid.UUID,
    node_id: str,
    attempt: int,
    session_id: str | None,
    host: str | None = _HOST,
    project_id: str | None = _PROJECT_ID,
    status: str = "session_seen",
) -> dict[str, Any]:
    """The exact trace-ref contract row the node-completion path must persist."""
    link: str | None = None
    link_kind: str | None = None
    if session_id and host and project_id:
        link = f"{host}/project/{project_id}/sessions/{session_id}"
        link_kind = "session"
    return {
        "provider": "langfuse",
        "node_id": node_id,
        "attempt": attempt,
        "host": host or None,
        "project_id": project_id or None,
        "run_tag": f"farna:run_id={run_id}",
        "node_tag": f"farna:node_id={node_id}",
        "attempt_tag": f"farna:attempt={attempt}",
        "session_id": session_id,
        "link": link,
        "link_kind": link_kind,
        "status": status,
        "provenance": {"trace": "reported", "session_id": "observed", "tags": "derived"},
        "confirmed_at": None,
    }


async def _rest_trace_refs(
    integration_client: AsyncClient,
    app_engine: AsyncEngine,
    *,
    org_id: uuid.UUID,
    account_id: uuid.UUID,
    run_id: uuid.UUID,
) -> list[dict[str, Any]]:
    """Read trace_refs through the real GET /api/v1/runs/{run_id} route."""
    token = create_access_token(
        subject=f"user-{account_id.hex[:8]}",
        secret_key=_VALID_32,
        organisation_id=str(org_id),
        account_id=str(account_id),
        org_role="admin",
        client_kind="browser",
    )
    factory = async_sessionmaker(app_engine, expire_on_commit=False, autobegin=False)
    app.dependency_overrides[_get_session_factory] = lambda: factory
    try:
        response = await integration_client.get(
            f"/api/v1/runs/{run_id}",
            headers={"Authorization": f"Bearer {token}"},
        )
    finally:
        app.dependency_overrides.pop(_get_session_factory, None)
    assert response.status_code == 200, response.text
    return response.json()["trace_refs"]


async def _mcp_trace_refs(
    app_engine: AsyncEngine,
    *,
    org_id: uuid.UUID,
    account_id: uuid.UUID,
    run_id: uuid.UUID,
) -> list[dict[str, Any]]:
    """Read trace_refs through the real MCP get_run_status(detail=True) path."""
    factory = async_sessionmaker(app_engine, expire_on_commit=False, autobegin=False)
    tokens = [
        (mcp_server._ctx_org_id, org_id),
        (mcp_server._ctx_user_id, account_id),
        (mcp_server._ctx_role, "admin"),
        (mcp_server._ctx_auth_type, "api_key"),
        (mcp_server._ctx_auth_token, "mk_test_token"),
    ]
    previous = [(var, var.set(value)) for var, value in tokens]
    try:
        with (
            patch("farna.api.mcp_server.validate_current_auth", AsyncMock(return_value=True)),
            patch("farna.api.mcp_server._get_session_factory", return_value=factory),
        ):
            result = await mcp_server._get_run_status_impl(str(run_id), True)
    finally:
        for var, token in reversed(previous):
            var.reset(token)
    assert "error" not in result
    return result["trace_refs"]


async def _cleanup(db_engine: AsyncEngine, *org_ids: uuid.UUID) -> None:
    async with db_engine.connect() as conn, conn.begin():
        for org_id in org_ids:
            await conn.execute(text("DELETE FROM organisations WHERE id = :id"), {"id": str(org_id)})


async def test_trace_ref_end_to_end_from_stream_to_api_and_mcp(
    db_engine: AsyncEngine,
    app_engine: AsyncEngine,
    integration_client: AsyncClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """sessionID stream -> finalize_cost -> run_trace_refs -> REST == MCP."""
    monkeypatch.delenv("LANGFUSE_HOST", raising=False)
    monkeypatch.delenv("LANGFUSE_PROJECT_ID", raising=False)
    seeded = await _seed(db_engine, agent_trace=_TRACE_SETTINGS)
    org_id = seeded["org_id"]
    run_id = seeded["run_id"]
    factory = async_sessionmaker(app_engine, expire_on_commit=False)
    try:
        await _write_node_evidence(
            factory,
            org_id=org_id,
            run_id=run_id,
            outputs={"node-a": {"result": "done"}},
            telemetry={
                "node-a": {
                    "attempt_key": _attempt_key(run_id, "node-a", 1),
                    "agent_stdout": _stream("opencode_stream.jsonl"),
                },
            },
            markers={
                _attempt_key(run_id, "node-b", 2): {
                    "node_id": "node-b",
                    "attempt_key": _attempt_key(run_id, "node-b", 2),
                    "raw_output": _stream("opencode_stream_marker.jsonl"),
                },
            },
        )

        await _finalize(factory, org_id=org_id, run_id=run_id)

        expected = [
            _expected_contract(run_id=run_id, node_id="node-a", attempt=1, session_id=_SESSION_A),
            _expected_contract(run_id=run_id, node_id="node-b", attempt=2, session_id=_SESSION_B),
        ]

        # Persisted row: exact tags, observed session id, built link, status, provenance.
        rows = await _read_rows(factory, org_id=org_id, run_id=run_id)
        assert rows == expected

        # Both run-detail surfaces read the SAME contract back.
        rest_refs = await _rest_trace_refs(
            integration_client,
            app_engine,
            org_id=org_id,
            account_id=seeded["account_id"],
            run_id=run_id,
        )
        mcp_refs = await _mcp_trace_refs(
            app_engine,
            org_id=org_id,
            account_id=seeded["account_id"],
            run_id=run_id,
        )
        assert rest_refs == expected
        assert mcp_refs == rest_refs

        # RLS STILL isolates the new row from another tenant.
        other_org_id = seeded["other_org_id"]
        async with factory() as session, session.begin():
            await set_rls_org(session, other_org_id)
            assert not (await load_trace_refs(session, run_id=run_id, organisation_id=other_org_id))
            assert not (await session.execute(select(RunTraceRef))).scalars().all()
            updated = await session.execute(
                update(RunTraceRef).where(RunTraceRef.run_id == run_id).values(status="confirmed"),
            )
            assert updated.rowcount == 0
    finally:
        await _cleanup(db_engine, org_id, seeded["other_org_id"])


async def test_configured_target_without_session_records_configured_ref(
    db_engine: AsyncEngine,
    app_engine: AsyncEngine,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A configured destination with no observed session id records ``configured``."""
    monkeypatch.delenv("LANGFUSE_HOST", raising=False)
    monkeypatch.delenv("LANGFUSE_PROJECT_ID", raising=False)
    seeded = await _seed(db_engine, agent_trace=_TRACE_SETTINGS)
    org_id = seeded["org_id"]
    run_id = seeded["run_id"]
    factory = async_sessionmaker(app_engine, expire_on_commit=False)
    try:
        await _write_node_evidence(
            factory,
            org_id=org_id,
            run_id=run_id,
            outputs={"node-c": {"result": "done"}},
            telemetry={
                "node-c": {
                    "attempt_key": _attempt_key(run_id, "node-c", 1),
                    "agent_stdout": _stream("opencode_stream_no_session.jsonl"),
                },
            },
        )

        await _finalize(factory, org_id=org_id, run_id=run_id)

        rows = await _read_rows(factory, org_id=org_id, run_id=run_id)
        assert rows == [
            _expected_contract(
                run_id=run_id,
                node_id="node-c",
                attempt=1,
                session_id=None,
                status="configured",
            ),
        ]
    finally:
        await _cleanup(db_engine, org_id, seeded["other_org_id"])


async def test_session_without_configured_target_records_unverifiable_ref(
    db_engine: AsyncEngine,
    app_engine: AsyncEngine,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An observed session with no configured destination is ``unverifiable``."""
    monkeypatch.delenv("LANGFUSE_HOST", raising=False)
    monkeypatch.delenv("LANGFUSE_PROJECT_ID", raising=False)
    seeded = await _seed(db_engine, agent_trace=None)
    org_id = seeded["org_id"]
    run_id = seeded["run_id"]
    factory = async_sessionmaker(app_engine, expire_on_commit=False)
    try:
        await _write_node_evidence(
            factory,
            org_id=org_id,
            run_id=run_id,
            outputs={"node-u": {"result": "done"}},
            telemetry={
                "node-u": {
                    "attempt_key": _attempt_key(run_id, "node-u", 1),
                    "agent_stdout": _stream("opencode_stream.jsonl"),
                },
            },
        )

        await _finalize(factory, org_id=org_id, run_id=run_id)

        rows = await _read_rows(factory, org_id=org_id, run_id=run_id)
        assert rows == [
            _expected_contract(
                run_id=run_id,
                node_id="node-u",
                attempt=1,
                session_id=_SESSION_A,
                host=None,
                project_id=None,
                status="unverifiable",
            ),
        ]
    finally:
        await _cleanup(db_engine, org_id, seeded["other_org_id"])


async def test_unconfigured_run_without_session_records_no_trace_refs(
    db_engine: AsyncEngine,
    app_engine: AsyncEngine,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """No trace configuration and no observed session id persists nothing."""
    monkeypatch.delenv("LANGFUSE_HOST", raising=False)
    monkeypatch.delenv("LANGFUSE_PROJECT_ID", raising=False)
    seeded = await _seed(db_engine, agent_trace=None)
    org_id = seeded["org_id"]
    run_id = seeded["run_id"]
    factory = async_sessionmaker(app_engine, expire_on_commit=False)
    try:
        await _write_node_evidence(
            factory,
            org_id=org_id,
            run_id=run_id,
            outputs={"node-n": {"result": "done"}},
            telemetry={
                "node-n": {
                    "attempt_key": _attempt_key(run_id, "node-n", 1),
                    "agent_stdout": _stream("opencode_stream_no_session.jsonl"),
                },
            },
        )

        await _finalize(factory, org_id=org_id, run_id=run_id)

        assert not await _read_rows(factory, org_id=org_id, run_id=run_id)
    finally:
        await _cleanup(db_engine, org_id, seeded["other_org_id"])


async def test_harness_config_enabled_carries_exact_tags_and_disabled_is_unchanged(
    db_engine: AsyncEngine,
    app_engine: AsyncEngine,
) -> None:
    """The org's agent_trace settings drive the per-run harness env (FAR-3764)."""
    enabled = await _seed(db_engine, agent_trace=_TRACE_SETTINGS)
    disabled = await _seed(
        db_engine,
        agent_trace={**_TRACE_SETTINGS, "enabled": False},
    )
    factory = async_sessionmaker(app_engine, expire_on_commit=False)
    run_id = enabled["run_id"]
    attempt_key = _attempt_key(run_id, "node-h", 2)
    try:
        with (
            patch("farna.core.secrets_backend.create_secrets_backend", return_value=MagicMock()),
            patch(
                "farna.core.secrets_backend.resolve_credential",
                AsyncMock(side_effect=["pk-lf-public", "sk-lf-secret"]),
            ),
            patch("farna.settings.get_settings", return_value=MagicMock(fernet_key="a" * 32)),
        ):
            payload = await _resolve_agent_trace_payload(
                session_factory=factory,
                org_id=str(enabled["org_id"]),
                run_id=str(run_id),
                node_id="node-h",
                attempt_key=attempt_key,
                node_def={"template_id": "opencode"},
                sandbox_mode="llm",
            )
        assert payload is not None
        assert payload.base_url == _HOST
        assert payload.public_key == "pk-lf-public"
        assert payload.secret_key == "sk-lf-secret"
        assert payload.tags == (
            f"farna:run_id={run_id}",
            "farna:node_id=node-h",
            "farna:attempt=2",
        )

        envs = _build_sandbox_envs(
            run_id=str(run_id),
            pipeline_id=str(enabled["pipeline_id"]),
            org_id=str(enabled["org_id"]),
            input_json="{}",
            sandbox_mode="llm",
            env_vars_extra={},
            runner_bindings={"OPENCODE_API_KEY": "provider-secret"},
            provider_type="e2b",
            agent_trace=payload,
        )
        assert envs["LANGFUSE_PUBLIC_KEY"] == "pk-lf-public"
        assert envs["LANGFUSE_SECRET_KEY"] == "sk-lf-secret"
        assert envs["LANGFUSE_BASE_URL"] == _HOST
        parsed = json.loads(envs["OPENCODE_CONFIG_CONTENT"])
        assert parsed["plugin"] == [
            [
                "@langfuse/opencode-observability-plugin",
                {"tags": [f"farna:run_id={run_id}", "farna:node_id=node-h", "farna:attempt=2"]},
            ],
        ]

        disabled_payload = await _resolve_agent_trace_payload(
            session_factory=factory,
            org_id=str(disabled["org_id"]),
            run_id=str(disabled["run_id"]),
            node_id="node-h",
            attempt_key=attempt_key,
            node_def={"template_id": "opencode"},
            sandbox_mode="llm",
        )
        assert disabled_payload is None
        disabled_envs = _build_sandbox_envs(
            run_id=str(disabled["run_id"]),
            pipeline_id=str(disabled["pipeline_id"]),
            org_id=str(disabled["org_id"]),
            input_json="{}",
            sandbox_mode="llm",
            env_vars_extra={},
            runner_bindings={"OPENCODE_API_KEY": "provider-secret"},
            provider_type="e2b",
            agent_trace=disabled_payload,
        )
        assert "LANGFUSE_PUBLIC_KEY" not in disabled_envs
        assert "LANGFUSE_SECRET_KEY" not in disabled_envs
        assert "LANGFUSE_BASE_URL" not in disabled_envs
        disabled_parsed = json.loads(disabled_envs["OPENCODE_CONFIG_CONTENT"])
        assert "plugin" not in disabled_parsed
    finally:
        await _cleanup(
            db_engine,
            enabled["org_id"],
            enabled["other_org_id"],
            disabled["org_id"],
            disabled["other_org_id"],
        )
