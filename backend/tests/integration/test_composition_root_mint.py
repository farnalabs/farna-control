"""Integration proof: composition-root mint refuses an unbound required slot (ARCH-04).

Real Postgres (RLS app engine), the real ``RuntimeProviderHub`` built from the
process environment, the real REST run-creation mint and the real sandbox
dispatch job-start seam. No private route helper is patched and no fake hub
returns ``None``: the unbound binding is a genuine unconfigured provider in a
real installation.
"""

from __future__ import annotations

import json
import uuid
from typing import Any
from unittest.mock import AsyncMock

import pytest
from httpx import AsyncClient
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine, async_sessionmaker

from farna.auth.jwt import create_access_token
from farna.composition_root.selection import (
    EXECUTION_ENVIRONMENT_SLOT_REQUIREMENT,
)
from farna.core.bundled_runner.runner_dispatch import SandboxDispatchUnboundError
from farna.core.pipeline_engine import node_runner
from farna.core.runtime_config.store import RuntimeConfigStore
from farna.core.runtime_provider import build_hub
from farna.ports import SLOT_EXECUTION_ENVIRONMENT, UNBOUND_SLOT_ERROR_CODE, UnboundSlotError
from tests.integration._workspace import ensure_workspace_id

pytestmark = pytest.mark.integration

_VALID_32 = "a" * 32
_MINIMAL_GRAPH_NODES = [
    {
        "id": "aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa",
        "node_type": "manual",
        "position": {"x": 0, "y": 0},
    }
]
_IMAGE_REF = "ghcr.io/farnalabs/farna-control/runner-opencode@sha256:" + "a" * 64


def _auth_headers(org_id: uuid.UUID, account_id: uuid.UUID, role: str = "admin") -> dict[str, str]:
    token = create_access_token(
        subject=f"mint-{account_id.hex[:8]}",
        secret_key=_VALID_32,
        organisation_id=str(org_id),
        account_id=str(account_id),
        org_role=role,
        client_kind="browser",
    )
    return {"Authorization": f"Bearer {token}"}


async def _seed_profile(
    db_engine: AsyncEngine,
    org_id: uuid.UUID,
    account_id: uuid.UUID,
    *,
    provider_type: str,
) -> uuid.UUID:
    from farna.db.crud.environment_profile import create_environment_profile

    factory = async_sessionmaker(db_engine, expire_on_commit=False)
    async with factory() as session, session.begin():
        await session.execute(text("SELECT set_config('app.organisation_id', :oid, true)"), {"oid": str(org_id)})
        profile = await create_environment_profile(
            session,
            workspace_id=await ensure_workspace_id(session, org_id),
            org_id=org_id,
            name=f"mint-{provider_type}-{uuid.uuid4().hex[:6]}",
            account_id=account_id,
            provider_type=provider_type,
            image_ref=_IMAGE_REF,
            visibility="org",
        )
        return profile.id


async def _seed_pipeline_with_binding(
    db_engine: AsyncEngine,
    org_id: uuid.UUID,
    account_id: uuid.UUID,
    profile_id: uuid.UUID | None,
) -> uuid.UUID:
    pipeline_id = uuid.uuid4()
    async with db_engine.begin() as conn:
        await conn.execute(
            text(
                "INSERT INTO pipelines (id, organisation_id, name, account_id, max_concurrent_runs, lock_wait_timeout_seconds, "
                "node_timeout_seconds, run_context_defaults, graph_nodes_json, default_autonomy_level, visibility, environment_"
                "profile_id, workspace_id) VALUES (:id, :oid, :name, :aid, 10, 30, 300, '{}'::json, (:graph)::json, 'manual_app"
                "roval', 'org', :pid, test_default_workspace(:oid))"
            ),
            {
                "id": str(pipeline_id),
                "oid": str(org_id),
                "aid": str(account_id),
                "name": f"mint-pipeline-{pipeline_id.hex[:8]}",
                "graph": json.dumps(_MINIMAL_GRAPH_NODES),
                "pid": str(profile_id) if profile_id is not None else None,
            },
        )
    return pipeline_id


async def _cleanup(db_engine: AsyncEngine, pipeline_id: uuid.UUID, profile_id: uuid.UUID | None) -> None:
    async with db_engine.begin() as conn:
        await conn.execute(text("DELETE FROM runs WHERE pipeline_id = :id"), {"id": str(pipeline_id)})
        await conn.execute(text("DELETE FROM pipeline_snapshots WHERE pipeline_id = :id"), {"id": str(pipeline_id)})
        await conn.execute(text("DELETE FROM pipelines WHERE id = :id"), {"id": str(pipeline_id)})
        if profile_id is not None:
            await conn.execute(text("DELETE FROM environment_profiles WHERE id = :id"), {"id": str(profile_id)})


async def _run_count(db_engine: AsyncEngine, pipeline_id: uuid.UUID) -> int:
    async with db_engine.connect() as conn:
        return int((await conn.execute(text("SELECT count(*) FROM runs WHERE pipeline_id = :id"), {"id": str(pipeline_id)})).scalar_one())


def _disable_kubernetes_provider(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("FARNA_CONTROL_KUBERNETES_ENABLED", raising=False)
    RuntimeConfigStore.reset()


def _disable_e2b_provider(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("FARNA_CONTROL_E2B_API_KEY", raising=False)
    monkeypatch.delenv("E2B_API_KEY", raising=False)
    RuntimeConfigStore.reset()


async def test_run_creation_mint_rejects_unbound_required_slot_before_any_run_or_job_exists(
    integration_client: AsyncClient,
    db_engine: AsyncEngine,
    test_org: uuid.UUID,
    test_user: uuid.UUID,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """POST /api/v1/runs bound to an unconfigured provider fails at mint naming slot and requirement."""
    _disable_kubernetes_provider(monkeypatch)
    # Premise: the REAL hub has no binding for this installation's declared provider.
    assert build_hub().get("kubernetes") is None
    profile_id = await _seed_profile(db_engine, test_org, test_user, provider_type="kubernetes")
    pipeline_id = await _seed_pipeline_with_binding(db_engine, test_org, test_user, profile_id)
    try:
        response = await integration_client.post(
            "/api/v1/runs",
            json={"pipeline_id": str(pipeline_id)},
            headers=_auth_headers(test_org, test_user),
        )
        assert response.status_code == 409, response.text
        detail = str(response.json().get("detail", ""))
        assert SLOT_EXECUTION_ENVIRONMENT in detail
        assert EXECUTION_ENVIRONMENT_SLOT_REQUIREMENT.requirement in detail
        assert "FARNA_CONTROL_KUBERNETES_ENABLED" in detail
        assert await _run_count(db_engine, pipeline_id) == 0
    finally:
        await _cleanup(db_engine, pipeline_id, profile_id)
        RuntimeConfigStore.reset()


async def test_profile_less_installation_without_a_default_provider_is_rejected_at_mint_before_any_run_or_job_exists(
    integration_client: AsyncClient,
    db_engine: AsyncEngine,
    test_org: uuid.UUID,
    test_user: uuid.UUID,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A profile-less installation with no default E2B provider fails closed at mint naming the slot and requirement."""
    _disable_e2b_provider(monkeypatch)
    # Premise: the REAL hub has no default-route (e2b) provider configured.
    assert build_hub().get("e2b") is None
    pipeline_id = await _seed_pipeline_with_binding(db_engine, test_org, test_user, None)
    try:
        response = await integration_client.post(
            "/api/v1/runs",
            json={"pipeline_id": str(pipeline_id)},
            headers=_auth_headers(test_org, test_user),
        )
        assert response.status_code == 409, response.text
        detail = str(response.json().get("detail", ""))
        assert SLOT_EXECUTION_ENVIRONMENT in detail
        assert EXECUTION_ENVIRONMENT_SLOT_REQUIREMENT.requirement in detail
        assert "no execution-environment binding profile is selected" in detail
        assert "e2b" in detail
        assert await _run_count(db_engine, pipeline_id) == 0
    finally:
        await _cleanup(db_engine, pipeline_id, None)
        RuntimeConfigStore.reset()


async def test_profile_less_pipeline_resolves_the_default_e2b_route_at_mint(
    integration_client: AsyncClient,
    db_engine: AsyncEngine,
    test_org: uuid.UUID,
    test_user: uuid.UUID,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A profile-less pipeline with E2B configured mints through the default route (FAR-3479)."""
    monkeypatch.setenv("FARNA_CONTROL_E2B_API_KEY", "integration-e2b-key")
    RuntimeConfigStore.reset()
    # Premise: the REAL hub registers the default-route e2b provider.
    premise_hub = build_hub()
    assert premise_hub.get("e2b") is not None
    await premise_hub.aclose()
    monkeypatch.setattr("farna.api.routes.runs.dispatch_run", AsyncMock())
    pipeline_id = await _seed_pipeline_with_binding(db_engine, test_org, test_user, None)
    try:
        response = await integration_client.post(
            "/api/v1/runs",
            json={"pipeline_id": str(pipeline_id)},
            headers=_auth_headers(test_org, test_user),
        )
        assert response.status_code == 202, response.text
        assert await _run_count(db_engine, pipeline_id) == 1
    finally:
        await _cleanup(db_engine, pipeline_id, None)
        RuntimeConfigStore.reset()


async def test_run_creation_mint_accepts_a_bound_installation_slot(
    integration_client: AsyncClient,
    db_engine: AsyncEngine,
    test_org: uuid.UUID,
    test_user: uuid.UUID,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Mirror: a bound execution-environment slot mints and a run row is created."""
    RuntimeConfigStore.reset()
    monkeypatch.setattr("farna.api.routes.runs.dispatch_run", AsyncMock())
    profile_id = await _seed_profile(db_engine, test_org, test_user, provider_type="local")
    pipeline_id = await _seed_pipeline_with_binding(db_engine, test_org, test_user, profile_id)
    try:
        response = await integration_client.post(
            "/api/v1/runs",
            json={"pipeline_id": str(pipeline_id)},
            headers=_auth_headers(test_org, test_user),
        )
        assert response.status_code == 202, response.text
        assert await _run_count(db_engine, pipeline_id) == 1
    finally:
        await _cleanup(db_engine, pipeline_id, profile_id)


async def test_job_dispatch_route_fails_closed_on_unbound_required_slot_naming_slot_and_requirement(
    db_engine: AsyncEngine,
    app_engine: AsyncEngine,
    test_org: uuid.UUID,
    test_user: uuid.UUID,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The real job-start dispatch seam refuses an unbound slot before any provider/workspace exists."""
    _disable_kubernetes_provider(monkeypatch)
    assert build_hub().get("kubernetes") is None
    profile_id = await _seed_profile(db_engine, test_org, test_user, provider_type="kubernetes")
    pipeline_id = await _seed_pipeline_with_binding(db_engine, test_org, test_user, profile_id)
    factory = async_sessionmaker(app_engine, expire_on_commit=False)
    node_runner.set_conformance_ctx(factory, test_org, profile_id, pipeline_id, [], False)
    state: dict[str, Any] = {"_org_id": str(test_org), "_pipeline_id": str(pipeline_id)}
    try:
        with pytest.raises(SandboxDispatchUnboundError) as exc_info:
            await node_runner._resolve_sandbox_dispatch_route_for_run(state, factory)
        message = str(exc_info.value)
        assert SLOT_EXECUTION_ENVIRONMENT in message
        assert EXECUTION_ENVIRONMENT_SLOT_REQUIREMENT.requirement in message
        assert "FARNA_CONTROL_KUBERNETES_ENABLED" in message
        cause = exc_info.value.__cause__
        assert isinstance(cause, UnboundSlotError)
        assert cause.slot == SLOT_EXECUTION_ENVIRONMENT
        assert cause.requirement == EXECUTION_ENVIRONMENT_SLOT_REQUIREMENT.requirement
        assert cause.code == UNBOUND_SLOT_ERROR_CODE
    finally:
        node_runner._conformance_ctx_cv.set(None)
        await _cleanup(db_engine, pipeline_id, profile_id)
        RuntimeConfigStore.reset()
