"""Integration proof for AGT-04: catalogue bundle support contracts at run mint.

Real Postgres mint through ``create_run`` refuses a run whose stack tuple or
resolved capabilities do not satisfy a catalogue bundle's declared support
contract with a named error, and a satisfied bundle mints normally.
"""

from __future__ import annotations

import json
import uuid
from typing import Any

import pytest
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker

import farna.catalogue_bundle_requirements as catalogue_requirements
from farna.catalogue_bundle_requirements import (
    CATALOGUE_BUNDLE_REQUIRED_CAPABILITY_MISSING_CODE,
    CATALOGUE_BUNDLE_STACK_TUPLE_MISMATCH_CODE,
    CatalogueBundleCapabilityMissingError,
    CatalogueBundleStackMismatchError,
)
from farna.core.agent_catalogue import catalogue_source_payload, get_agent_catalogue_bundle
from farna.db.crud.run import create_run
from farna.db.rls import set_rls_execution_context, set_rls_org

pytestmark = pytest.mark.integration


async def _seed_org_account(engine: AsyncEngine) -> tuple[uuid.UUID, uuid.UUID]:
    org_id = uuid.uuid4()
    account_id = uuid.uuid4()
    async with engine.begin() as conn:
        await conn.execute(
            text("INSERT INTO organisations (id, name, slug, settings_json) VALUES (:id, :name, :slug, '{}'::json)"),
            {"id": str(org_id), "name": f"CatalogueOrg {org_id.hex[:6]}", "slug": f"catalogue-{org_id.hex[:8]}"},
        )
        await conn.execute(
            text("INSERT INTO accounts (id, email, display_name, auth_provider, active, password_hash) VALUES (:id, :email, :name, 'local', true, 'hash')"),
            {"id": str(account_id), "email": f"catalogue-{account_id.hex[:8]}@example.com", "name": "Catalogue User"},
        )
    return org_id, account_id


async def _seed_pipeline_profile_snapshot(
    engine: AsyncEngine,
    org_id: uuid.UUID,
    account_id: uuid.UUID,
    *,
    agent_id: uuid.UUID,
) -> tuple[uuid.UUID, uuid.UUID, uuid.UUID]:
    pipeline_id = uuid.uuid4()
    profile_id = uuid.uuid4()
    snapshot_id = uuid.uuid4()
    graph = {
        "nodes": [
            {
                "id": "catalogue-node",
                "node_type": "agent",
                "agent_id": str(agent_id),
            }
        ],
        "edges": [],
    }
    async with engine.begin() as conn:
        await conn.execute(
            text(
                "INSERT INTO pipelines (id, organisation_id, name, account_id, max_concurrent_runs, "
                "lock_wait_timeout_seconds, node_timeout_seconds, run_context_defaults, graph_nodes_json, "
                "default_autonomy_level, visibility) VALUES (:id, :oid, :name, :aid, 10, 30, 300, '{}'::json, "
                "'[]'::json, 'manual_approval', 'org')"
            ),
            {"id": str(pipeline_id), "oid": str(org_id), "aid": str(account_id), "name": f"CataloguePipe {pipeline_id.hex[:6]}"},
        )
        await conn.execute(
            text(
                "INSERT INTO environment_profiles (id, organisation_id, name, provider_type, image_ref, "
                "capabilities_json, config_json, network_policy, initialisation_strategy, secret_refs_json, "
                "persistence_policy, status, account_id, visibility) VALUES (:id, :oid, :name, 'local', "
                "'python:3.12-slim', '[]'::json, '{}'::json, 'outbound', 'git_clone', '[]'::json, "
                "'ephemeral', 'active', :aid, 'org')"
            ),
            {"id": str(profile_id), "oid": str(org_id), "aid": str(account_id), "name": f"CatalogueProfile {profile_id.hex[:6]}"},
        )
        await conn.execute(
            text(
                "INSERT INTO pipeline_snapshots (id, pipeline_id, organisation_id, snapshot_version, graph_json, "
                "connector_bindings_json, schema_pins_json, prompt_pins_json, model_backend_pins_json, "
                "run_context_defaults, config_json, environment_profile_id) VALUES (:id, :pid, :oid, 1, "
                "CAST(:graph AS json), '[]'::json, '[]'::json, '[]'::json, '[]'::json, '{}'::json, '{}'::json, :env)"
            ),
            {
                "id": str(snapshot_id),
                "pid": str(pipeline_id),
                "oid": str(org_id),
                "graph": json.dumps(graph),
                "env": str(profile_id),
            },
        )
    return pipeline_id, profile_id, snapshot_id


async def _seed_catalogue_agent(engine: AsyncEngine, org_id: uuid.UUID, account_id: uuid.UUID, identifier: str) -> uuid.UUID:
    bundle = get_agent_catalogue_bundle(identifier)
    assert bundle is not None
    agent_id = uuid.uuid4()
    async with engine.begin() as conn:
        await conn.execute(
            text(
                "INSERT INTO agents (id, organisation_id, name, prompt_template, account_id, is_executable, "
                "prompt_always_visible, prompt_version_history, connector_type_refs, "
                "required_environment_capabilities, retry_policy, catalogue_source) "
                "VALUES (:id, :oid, :name, 't', :aid, true, false, '[]'::json, '[]'::json, "
                "'[]'::json, '{}'::json, CAST(:source AS json))"
            ),
            {
                "id": str(agent_id),
                "oid": str(org_id),
                "name": bundle.name,
                "aid": str(account_id),
                "source": json.dumps(catalogue_source_payload(bundle)),
            },
        )
    return agent_id


async def _cleanup(
    engine: AsyncEngine,
    *,
    pipeline_id: uuid.UUID,
    snapshot_id: uuid.UUID,
    profile_id: uuid.UUID,
    agent_id: uuid.UUID,
) -> None:
    async with engine.begin() as conn:
        await conn.execute(text("DELETE FROM runs WHERE pipeline_id = :pid"), {"pid": str(pipeline_id)})
        await conn.execute(text("DELETE FROM pipeline_snapshots WHERE id = :sid"), {"sid": str(snapshot_id)})
        await conn.execute(text("DELETE FROM pipelines WHERE id = :pid"), {"pid": str(pipeline_id)})
        await conn.execute(text("DELETE FROM environment_profiles WHERE id = :id"), {"id": str(profile_id)})
        await conn.execute(text("DELETE FROM agents WHERE id = :id"), {"id": str(agent_id)})


async def _run_count(engine: AsyncEngine, pipeline_id: uuid.UUID) -> int:
    async with engine.connect() as conn:
        return int((await conn.execute(text("SELECT count(*) FROM runs WHERE pipeline_id = :pid"), {"pid": str(pipeline_id)})).scalar_one())


async def _mint(
    factory: async_sessionmaker[AsyncSession],
    org_id: uuid.UUID,
    pipeline_id: uuid.UUID,
    snapshot_id: uuid.UUID,
    account_id: uuid.UUID,
) -> Any:
    async with factory() as session, session.begin():
        await set_rls_org(session, org_id)
        await set_rls_execution_context(session)
        return await create_run(
            session,
            org_id=org_id,
            pipeline_id=pipeline_id,
            snapshot_id=snapshot_id,
            trigger_type="manual",
            input_payload={},
            account_id=account_id,
        )


async def test_catalogue_satisfied_bundle_mints_normally(db_engine: AsyncEngine) -> None:
    org_id, account_id = await _seed_org_account(db_engine)
    agent_id = await _seed_catalogue_agent(db_engine, org_id, account_id, "runtime-repository")
    pipeline_id, profile_id, snapshot_id = await _seed_pipeline_profile_snapshot(db_engine, org_id, account_id, agent_id=agent_id)
    try:
        factory = async_sessionmaker(db_engine, expire_on_commit=False)
        run = await _mint(factory, org_id, pipeline_id, snapshot_id, account_id)
        assert isinstance(run.id, uuid.UUID)
        assert await _run_count(db_engine, pipeline_id) == 1
    finally:
        await _cleanup(db_engine, pipeline_id=pipeline_id, snapshot_id=snapshot_id, profile_id=profile_id, agent_id=agent_id)


async def test_catalogue_unsupported_stack_fails_at_mint_with_named_error(
    db_engine: AsyncEngine,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    org_id, account_id = await _seed_org_account(db_engine)
    agent_id = await _seed_catalogue_agent(db_engine, org_id, account_id, "runtime-repository")
    pipeline_id, profile_id, snapshot_id = await _seed_pipeline_profile_snapshot(db_engine, org_id, account_id, agent_id=agent_id)
    # Simulate a run on the alternative declared TypeScript stack tuple so the
    # manifest-derived run stack tuple is unsupported by the Python bundle.
    monkeypatch.setattr(catalogue_requirements, "current_run_stack_tuple", lambda: "typescript-pnpm-vitest")
    try:
        factory = async_sessionmaker(db_engine, expire_on_commit=False)
        with pytest.raises(CatalogueBundleStackMismatchError) as excinfo:
            await _mint(factory, org_id, pipeline_id, snapshot_id, account_id)
        error = excinfo.value
        assert error.code == CATALOGUE_BUNDLE_STACK_TUPLE_MISMATCH_CODE
        assert "catalogue_bundle.stack_tuple_mismatch" in str(error)
        assert "runtime-repository" in str(error)
        assert "python-uv-pytest" in str(error)
        assert "typescript-pnpm-vitest" in str(error)
        assert await _run_count(db_engine, pipeline_id) == 0
    finally:
        await _cleanup(db_engine, pipeline_id=pipeline_id, snapshot_id=snapshot_id, profile_id=profile_id, agent_id=agent_id)


async def test_catalogue_absent_required_capability_fails_at_mint_with_named_error(db_engine: AsyncEngine) -> None:
    org_id, account_id = await _seed_org_account(db_engine)
    agent_id = await _seed_catalogue_agent(db_engine, org_id, account_id, "persona-pull-request-reviewer")
    pipeline_id, profile_id, snapshot_id = await _seed_pipeline_profile_snapshot(db_engine, org_id, account_id, agent_id=agent_id)
    try:
        factory = async_sessionmaker(db_engine, expire_on_commit=False)
        with pytest.raises(CatalogueBundleCapabilityMissingError) as excinfo:
            await _mint(factory, org_id, pipeline_id, snapshot_id, account_id)
        error = excinfo.value
        assert error.code == CATALOGUE_BUNDLE_REQUIRED_CAPABILITY_MISSING_CODE
        assert error.requirement_port == "source_host"
        assert error.capability == "pull_request.read"
        assert error.adapter_identifier == "unbound:source_host"
        assert "source_host" in str(error)
        assert "pull_request.read" in str(error)
        assert "unbound:source_host" in str(error)
        assert await _run_count(db_engine, pipeline_id) == 0
    finally:
        await _cleanup(db_engine, pipeline_id=pipeline_id, snapshot_id=snapshot_id, profile_id=profile_id, agent_id=agent_id)
