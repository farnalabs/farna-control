"""Integration proof for AGT-04: catalogue bundle support contracts at run mint.

Real Postgres mint through ``create_run`` refuses a run whose stack tuple or
resolved capabilities do not satisfy a catalogue bundle's declared support
contract with a named error, and a satisfied bundle mints normally.
"""

from __future__ import annotations

import json
import uuid
from dataclasses import replace
from typing import Any

import pytest
from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker

import farna.catalogue_bundle_content as catalogue_bundle_content
import farna.catalogue_bundle_requirements as catalogue_requirements
from farna.catalogue_bundle_requirements import (
    CATALOGUE_BUNDLE_CURRENT_VERSIONS,
    CATALOGUE_BUNDLE_REQUIRED_CAPABILITY_MISSING_CODE,
    CATALOGUE_BUNDLE_REQUIREMENTS,
    CATALOGUE_BUNDLE_STACK_TUPLE_MISMATCH_CODE,
    CatalogueBundleCapabilityMissingError,
    CatalogueBundleRequirements,
    CatalogueBundleStackMismatchError,
    CatalogueCapabilityRequirement,
    get_catalogue_bundle_requirements,
)
from farna.composition_root.binding_validation import drain_pending_capability_refusal_audits
from farna.core.agent_catalogue import (
    AgentCatalogueBundle,
    AgentCatalogueBundleContent,
    agent_catalogue_bundle_payload,
    bundle_digest,
    catalogue_source_payload,
    get_agent_catalogue_bundle,
)
from farna.db.crud.run import create_run
from farna.db.models.run_binding_snapshot import RunBindingSnapshot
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
                "INSERT INTO pipelines (id, organisation_id, name, account_id, max_concurrent_runs, lock_wait_timeout_seconds, "
                "node_timeout_seconds, run_context_defaults, graph_nodes_json, default_autonomy_level, visibility, workspace_id"
                ") VALUES (:id, :oid, :name, :aid, 10, 30, 300, '{}'::json, '[]'::json, 'manual_approval', 'org', test_default_"
                "workspace(:oid))"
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


async def _seed_catalogue_agent(
    engine: AsyncEngine,
    org_id: uuid.UUID,
    account_id: uuid.UUID,
    identifier: str,
    version: str | None = None,
) -> uuid.UUID:
    bundle = get_agent_catalogue_bundle(identifier, version)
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
    minted_session: AsyncSession | None = None
    try:
        async with factory() as session, session.begin():
            minted_session = session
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
    finally:
        # The refusal audit is deferred until the caller transaction ends
        # (rollback releases any caller-held audit-chain lock); await the
        # session's deferred append so it is complete before the next query.
        if minted_session is not None:
            await drain_pending_capability_refusal_audits(minted_session)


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


def _register_new_current_version(monkeypatch: pytest.MonkeyPatch) -> tuple[AgentCatalogueBundle, str]:
    identifier = "runtime-repository"
    old_bundle = get_agent_catalogue_bundle(identifier, "1.0.0")
    old_requirements = get_catalogue_bundle_requirements(identifier, "1.0.0")
    assert old_bundle is not None
    assert old_requirements is not None
    new_content = AgentCatalogueBundleContent(
        identifier=old_bundle.identifier,
        name=old_bundle.name,
        kind=old_bundle.kind,
        description="Current repository runtime that also needs pull request reads.",
        prompt_template=old_bundle.prompt_template,
        agent_commands=old_bundle.agent_commands,
        required_environment_capabilities=old_bundle.required_environment_capabilities,
        connector_type_refs=old_bundle.connector_type_refs,
    )
    provisional = AgentCatalogueBundle(
        identifier=new_content.identifier,
        name=new_content.name,
        kind=new_content.kind,
        version="1.1.0",
        description=new_content.description,
        prompt_template=new_content.prompt_template,
        agent_commands=new_content.agent_commands,
        required_environment_capabilities=new_content.required_environment_capabilities,
        connector_type_refs=new_content.connector_type_refs,
    )
    new_requirements = CatalogueBundleRequirements(
        identifier=identifier,
        version="1.1.0",
        compatible_stack_tuples=("python-uv-pytest",),
        required_capabilities=(
            *old_requirements.required_capabilities,
            CatalogueCapabilityRequirement(port="source_host", capability="pull_request.read"),
        ),
        content_digest=bundle_digest(provisional),
    )
    deprecated_old = replace(
        old_requirements,
        deprecated=True,
        deprecation_notice="Version 1.0.0 is deprecated. Use version 1.1.0.",
        replaced_by_version="1.1.0",
    )
    updated_requirements = dict(CATALOGUE_BUNDLE_REQUIREMENTS)
    updated_requirements[(identifier, "1.0.0")] = deprecated_old
    updated_requirements[(identifier, "1.1.0")] = new_requirements
    updated_versions = dict(CATALOGUE_BUNDLE_CURRENT_VERSIONS)
    updated_versions[identifier] = "1.1.0"
    updated_content = dict(catalogue_bundle_content.CATALOGUE_BUNDLE_CONTENT_VERSIONS)
    updated_content[(identifier, "1.1.0")] = new_content
    monkeypatch.setattr(catalogue_requirements, "CATALOGUE_BUNDLE_REQUIREMENTS", updated_requirements)
    monkeypatch.setattr(catalogue_requirements, "CATALOGUE_BUNDLE_CURRENT_VERSIONS", updated_versions)
    monkeypatch.setattr(catalogue_bundle_content, "CATALOGUE_BUNDLE_CONTENT_VERSIONS", updated_content)
    return old_bundle, bundle_digest(old_bundle)


async def test_catalogue_pinned_historical_version_resolves_after_deprecation(
    db_engine: AsyncEngine,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    old_bundle, old_digest = _register_new_current_version(monkeypatch)
    org_id, account_id = await _seed_org_account(db_engine)
    agent_id = await _seed_catalogue_agent(db_engine, org_id, account_id, "runtime-repository", "1.0.0")
    pipeline_id, profile_id, snapshot_id = await _seed_pipeline_profile_snapshot(db_engine, org_id, account_id, agent_id=agent_id)
    try:
        factory = async_sessionmaker(db_engine, expire_on_commit=False)
        run = await _mint(factory, org_id, pipeline_id, snapshot_id, account_id)
        assert await _run_count(db_engine, pipeline_id) == 1
        current = get_agent_catalogue_bundle("runtime-repository")
        assert current is not None
        assert current.version == "1.1.0"
        assert current.deprecated is False
        resolved_requirements = catalogue_requirements.resolve_catalogue_bundle_pin("runtime-repository", old_bundle.version, old_digest)
        assert resolved_requirements.version == "1.0.0"
        assert resolved_requirements.deprecated is True
        assert resolved_requirements.deprecation_notice == "Version 1.0.0 is deprecated. Use version 1.1.0."
        resolved = get_agent_catalogue_bundle("runtime-repository", old_bundle.version)
        assert resolved is not None
        assert resolved.description == old_bundle.description
        payload = agent_catalogue_bundle_payload(current)
        deprecated_entry = next(entry for entry in payload["available_versions"] if entry["version"] == "1.0.0")
        assert deprecated_entry["deprecated"] is True
        assert deprecated_entry["deprecation_notice"] == "Version 1.0.0 is deprecated. Use version 1.1.0."
        async with factory() as session:
            snapshot_row = (
                await session.execute(
                    select(RunBindingSnapshot).where(
                        RunBindingSnapshot.run_id == run.id,
                        RunBindingSnapshot.slot == "execution_environment",
                    )
                )
            ).scalar_one()
            agents = {entry["agent_id"]: entry for entry in snapshot_row.binding_config["conformance_agents"]}
            pinned = agents[str(agent_id)]["catalogue_source"]
            assert pinned["version"] == "1.0.0"
            assert pinned["digest"] == old_digest
    finally:
        await _cleanup(db_engine, pipeline_id=pipeline_id, snapshot_id=snapshot_id, profile_id=profile_id, agent_id=agent_id)
