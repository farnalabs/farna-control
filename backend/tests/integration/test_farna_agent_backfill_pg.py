"""Real-Postgres coverage for the FAR-3516 agent backfill, dual-write and flag."""

from __future__ import annotations

import asyncio
import importlib.util
import json
import os
import sys
import uuid
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import ModuleType, SimpleNamespace
from typing import Any
from unittest.mock import patch

import pytest
import sqlalchemy as sa
from alembic import command
from alembic.config import Config
from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.pool import NullPool

from farna.core.feature_flags import get_registry, resolve_farna_agents
from farna.db.crud.agent import add_prompt_version, create_agent, delete_agent, get_agent, list_agents, rollback_prompt_version, update_agent
from farna.db.crud.agent_version import InlineVersionContent, build_inline_version_artifacts, canonical_json_text, sha256_hex
from farna.db.migrations import env as migration_env
from farna.db.models.agent_version import AgentVersion
from tests.integration._workspace import ensure_workspace_id

pytestmark = pytest.mark.integration

BACKEND_ROOT = Path(__file__).parents[2]
_MIGRATION_PATH = BACKEND_ROOT / "src" / "farna" / "db" / "migrations" / "versions" / "0401_farna_agent_backfill.py"
_BASE_TIME = datetime(2026, 12, 1, 9, 0, 0, tzinfo=UTC)


def _load_migration() -> ModuleType:
    spec = importlib.util.spec_from_file_location("migration_0390_backfill_integration", _MIGRATION_PATH)
    assert spec is not None
    assert spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


def _worker_database_name() -> str:
    worker = "".join(ch for ch in os.environ.get("PYTEST_XDIST_WORKER", "gw0").lower() if ch.isalnum())
    return f"far3516_agent_backfill_{worker}"


def _with_database(database_url: str, database: str) -> str:
    prefix, _, rest = database_url.partition("://")
    host_part, _, _db = rest.partition("/")
    return f"{prefix}://{host_part}/{database}"


async def _create_database(admin_url: str, database: str) -> None:
    engine = create_async_engine(admin_url, poolclass=NullPool, isolation_level="AUTOCOMMIT")
    try:
        async with engine.connect() as conn:
            await conn.execute(text(f'DROP DATABASE IF EXISTS "{database}" WITH (FORCE)'))
            await conn.execute(text(f'CREATE DATABASE "{database}"'))
    finally:
        await engine.dispose()


async def _drop_database(admin_url: str, database: str) -> None:
    engine = create_async_engine(admin_url, poolclass=NullPool, isolation_level="AUTOCOMMIT")
    try:
        async with engine.connect() as conn:
            await conn.execute(text(f'DROP DATABASE IF EXISTS "{database}" WITH (FORCE)'))
    finally:
        await engine.dispose()


def _alembic_config(database_url: str) -> Config:
    config = Config(BACKEND_ROOT / "alembic.ini")
    config.set_main_option("sqlalchemy.url", database_url)
    config.set_main_option("script_location", str(BACKEND_ROOT / "src" / "farna" / "db" / "migrations"))
    config.config_file_name = None
    return config


def _upgrade_database(database_url: str, target: str) -> None:
    with patch.dict(os.environ, {"DATABASE_URL": database_url, "DATABASE_ADMIN_URL": database_url}):
        command.upgrade(_alembic_config(database_url), target)


async def _seed_legacy_rows(database_url: str) -> SimpleNamespace:
    engine = create_async_engine(database_url, poolclass=NullPool)
    try:
        async with engine.begin() as conn:
            org_a = uuid.uuid4()
            org_b = uuid.uuid4()
            for org_id in (org_a, org_b):
                await conn.execute(
                    text("INSERT INTO organisations (id, name, slug, settings_json) VALUES (:id, :name, :slug, '{}'::json)"),
                    {"id": str(org_id), "name": f"Backfill Org {org_id.hex[:6]}", "slug": f"backfill-{org_id.hex[:6]}"},
                )
            account_a = uuid.uuid4()
            account_b = uuid.uuid4()
            for account_id in (account_a, account_b):
                await conn.execute(
                    text("INSERT INTO accounts (id, email, display_name, password_hash, auth_provider, active) VALUES (:id, :email, 'Backfill User', 'hash', 'local', true)"),
                    {"id": str(account_id), "email": f"backfill-{account_id.hex[:8]}@example.com"},
                )
            backend_a = uuid.uuid4()
            await conn.execute(
                text("INSERT INTO model_backends (id, organisation_id, account_id, name, display_name, provider, model_id, credentials_ciphertext, default_params) VALUES (:id, :oid, :aid, :name, 'Backfill Backend', 'openai', 'gpt-test', :cipher, '{}'::jsonb)"),
                {"id": str(backend_a), "oid": str(org_a), "aid": str(account_a), "name": f"backend-{backend_a.hex[:6]}", "cipher": b"cipher"},
            )
            parameter_schema_a = uuid.uuid4()
            await conn.execute(
                text("INSERT INTO parameter_schemas (id, organisation_id, account_id, name, version, parameters) VALUES (:id, :oid, :aid, :name, 1, '[]'::jsonb)"),
                {"id": str(parameter_schema_a), "oid": str(org_a), "aid": str(account_a), "name": f"params-{parameter_schema_a.hex[:6]}"},
            )
            schema_a = uuid.uuid4()
            await conn.execute(
                text("INSERT INTO schemas (id, organisation_id, name, account_id) VALUES (:id, :oid, :name, :aid)"),
                {"id": str(schema_a), "oid": str(org_a), "name": f"Schema {schema_a.hex[:6]}", "aid": str(account_a)},
            )
            await conn.execute(
                text("INSERT INTO schema_versions (id, organisation_id, schema_id, version, version_number, definition_json, account_id) VALUES (:id, :oid, :sid, '1.0', 1, '{\"type\": \"object\"}'::jsonb, :aid)"),
                {"id": str(uuid.uuid4()), "oid": str(org_a), "sid": str(schema_a), "aid": str(account_a)},
            )

            async def _agent(
                *,
                org_id: uuid.UUID,
                account_id: uuid.UUID,
                name: str,
                created_at: datetime,
                slug: str | None = None,
                prompt_template: str = "legacy prompt",
                prompt_version_history: list[dict[str, Any]] | None = None,
                deleted_at: datetime | None = None,
                full_fields: bool = False,
                input_schema_version_override: str | None = None,
            ) -> uuid.UUID:
                agent_id = uuid.uuid4()
                commands = ["gh", "pr"] if full_fields else None
                capabilities = ["docker", "git"] if full_fields else []
                await conn.execute(
                    text(
                        "INSERT INTO agents (id, organisation_id, account_id, name, slug, prompt_template, prompt_version_history, "
                        "connector_type_refs, required_environment_capabilities, retry_policy, is_executable, prompt_always_visible, "
                        "model_backend_id, agent_commands, token_budget, parameter_schema_id, input_schema_id, input_schema_version, "
                        "output_schema_id, output_schema_version, schema_profile, created_at, updated_at, deleted_at) VALUES ("
                        ":id, :oid, :aid, :name, :slug, :prompt_template, CAST(:history AS jsonb), '[]'::jsonb, "
                        "CAST(:capabilities AS jsonb), '{}'::jsonb, true, false, :model_backend_id, CAST(:commands AS jsonb), "
                        ":token_budget, :parameter_schema_id, :input_schema_id, :input_schema_version, :output_schema_id, "
                        ":output_schema_version, :schema_profile, :created_at, :created_at, :deleted_at)"
                    ),
                    {
                        "id": str(agent_id),
                        "oid": str(org_id),
                        "aid": str(account_id),
                        "name": name,
                        "slug": slug,
                        "prompt_template": prompt_template,
                        "history": json.dumps(prompt_version_history or []),
                        "capabilities": json.dumps(capabilities),
                        "model_backend_id": str(backend_a) if full_fields else None,
                        "commands": json.dumps(commands) if commands is not None else None,
                        "token_budget": 4096 if full_fields else None,
                        "parameter_schema_id": str(parameter_schema_a) if full_fields else None,
                        "input_schema_id": str(schema_a) if full_fields else None,
                        "input_schema_version": "1.0" if full_fields else input_schema_version_override,
                        "output_schema_id": str(schema_a) if full_fields else None,
                        "output_schema_version": "1.0" if full_fields else None,
                        "schema_profile": "provider-strict" if full_fields else None,
                        "created_at": created_at,
                        "deleted_at": deleted_at,
                    },
                )
                return agent_id

            reviewer_a = await _agent(
                org_id=org_a,
                account_id=account_a,
                name="PR Reviewer",
                created_at=_BASE_TIME,
                prompt_template="Review carefully \u2713",
                prompt_version_history=[{"version": "v1", "template": "old prompt", "notes": "legacy"}],
                full_fields=True,
            )
            collision_a = await _agent(
                org_id=org_a,
                account_id=account_a,
                name="pr reviewer",
                created_at=_BASE_TIME + timedelta(seconds=1),
                prompt_template="second prompt",
                input_schema_version_override="latest",
            )
            collision_a_2 = await _agent(
                org_id=org_a,
                account_id=account_a,
                name="PR Reviewer!",
                created_at=_BASE_TIME + timedelta(seconds=2),
                prompt_template="third prompt",
            )
            preslug_a = await _agent(
                org_id=org_a,
                account_id=account_a,
                name="Named Agent",
                slug="existing-slug",
                created_at=_BASE_TIME + timedelta(seconds=3),
            )
            deleted_a = await _agent(
                org_id=org_a,
                account_id=account_a,
                name="Deleted Agent",
                created_at=_BASE_TIME + timedelta(seconds=4),
                deleted_at=_BASE_TIME + timedelta(days=1),
            )
            reviewer_b = await _agent(
                org_id=org_b,
                account_id=account_b,
                name="PR Reviewer",
                created_at=_BASE_TIME,
                prompt_template="org b prompt",
            )
            return SimpleNamespace(
                org_a=org_a,
                org_b=org_b,
                account_a=account_a,
                account_b=account_b,
                backend_a=backend_a,
                parameter_schema_a=parameter_schema_a,
                schema_a=schema_a,
                reviewer_a=reviewer_a,
                collision_a=collision_a,
                collision_a_2=collision_a_2,
                preslug_a=preslug_a,
                deleted_a=deleted_a,
                reviewer_b=reviewer_b,
                seeded_ids=[reviewer_a, collision_a, collision_a_2, preslug_a, deleted_a, reviewer_b],
            )
    finally:
        await engine.dispose()


@pytest.fixture(scope="module")
async def seeded_backfill_db(migrated_db_url: str) -> Any:
    database = _worker_database_name()
    await _create_database(migrated_db_url, database)
    isolated_url = _with_database(migrated_db_url, database)
    try:
        await asyncio.to_thread(_upgrade_database, isolated_url, "0400_workspace_rules")
        seeded = await _seed_legacy_rows(isolated_url)
        await asyncio.to_thread(_upgrade_database, isolated_url, "heads")
        seeded.url = isolated_url
        yield seeded
    finally:
        await _drop_database(migrated_db_url, database)


async def test_migration_backfills_published_v1_with_legacy_identity_fields_and_slugs(seeded_backfill_db: Any) -> None:
    engine = create_async_engine(seeded_backfill_db.url, poolclass=NullPool)
    try:
        async with engine.connect() as conn:
            rows = (
                await conn.execute(
                    text("SELECT id, slug, current_version_id, prompt_template, prompt_version_history, deleted_at, name FROM agents WHERE organisation_id IN (:a, :b)"),
                    {"a": str(seeded_backfill_db.org_a), "b": str(seeded_backfill_db.org_b)},
                )
            ).all()
            agents = {uuid.UUID(str(row.id)): row for row in rows}
            assert set(agents) == set(seeded_backfill_db.seeded_ids)
            assert agents[seeded_backfill_db.reviewer_a].slug == "pr-reviewer"
            assert agents[seeded_backfill_db.collision_a].slug == "pr-reviewer-2"
            assert agents[seeded_backfill_db.collision_a_2].slug == "pr-reviewer-3"
            assert agents[seeded_backfill_db.preslug_a].slug == "existing-slug"
            assert agents[seeded_backfill_db.deleted_a].slug == "deleted-agent"
            assert agents[seeded_backfill_db.reviewer_b].slug == "pr-reviewer"
            assert agents[seeded_backfill_db.deleted_a].deleted_at is not None
            reviewer_legacy = agents[seeded_backfill_db.reviewer_a]
            assert reviewer_legacy.prompt_template == "Review carefully \u2713"
            assert reviewer_legacy.prompt_version_history == [{"version": "v1", "template": "old prompt", "notes": "legacy"}]
            for agent_id, row in agents.items():
                assert row.current_version_id is not None, f"agent {agent_id} has no current_version_id"

            agent_ids = list(agents)
            versions = (
                await conn.execute(
                    text(
                        "SELECT id, agent_id, version_no, status, kind, source, parent_version_id, harness, model_class, "
                        "prompt_template, model_backend_id, agent_commands, token_budget, parameter_schema_id, input_schema_id, "
                        "input_schema_version, output_schema_id, output_schema_version, schema_profile, "
                        "required_environment_capabilities, permissions_json, resolved_json, resolved_digest, bundle_text, "
                        "bundle_digest, created_by, published_by, published_at "
                        "FROM agent_versions WHERE agent_id IN :ids"
                    ).bindparams(sa.bindparam("ids", expanding=True)),
                    {"ids": [str(agent_id) for agent_id in agent_ids]},
                )
            ).all()
            assert len(versions) == 6
            versions_by_agent = {uuid.UUID(str(row.agent_id)): row for row in versions}
            assert len(versions_by_agent) == 6
            for row in versions:
                assert row.version_no == 1
                assert row.status == "published"
                assert row.kind == "inline_llm"
                assert row.source == "migration"
                assert row.parent_version_id is None
                assert row.harness is None
                assert row.model_class is None
                assert row.published_at is not None
                assert not row.permissions_json
                assert uuid.UUID(str(row.id)) == uuid.UUID(str(agents[uuid.UUID(str(row.agent_id))].current_version_id))

            half_specified_version = versions_by_agent[seeded_backfill_db.collision_a]
            assert half_specified_version.input_schema_id is None
            assert half_specified_version.input_schema_version is None
            assert half_specified_version.output_schema_id is None
            assert half_specified_version.output_schema_version is None

            reviewer_version = versions_by_agent[seeded_backfill_db.reviewer_a]
            assert reviewer_version.prompt_template == "Review carefully \u2713"
            assert uuid.UUID(str(reviewer_version.model_backend_id)) == seeded_backfill_db.backend_a
            assert reviewer_version.agent_commands == ["gh", "pr"]
            assert reviewer_version.token_budget == 4096
            assert uuid.UUID(str(reviewer_version.parameter_schema_id)) == seeded_backfill_db.parameter_schema_a
            assert uuid.UUID(str(reviewer_version.input_schema_id)) == seeded_backfill_db.schema_a
            assert reviewer_version.input_schema_version == "1.0"
            assert uuid.UUID(str(reviewer_version.output_schema_id)) == seeded_backfill_db.schema_a
            assert reviewer_version.output_schema_version == "1.0"
            assert reviewer_version.schema_profile == "provider-strict"
            assert reviewer_version.required_environment_capabilities == ["docker", "git"]
            assert uuid.UUID(str(reviewer_version.created_by)) == seeded_backfill_db.account_a
            assert uuid.UUID(str(reviewer_version.published_by)) == seeded_backfill_db.account_a

            artifacts = build_inline_version_artifacts(
                agent_id=seeded_backfill_db.reviewer_a,
                version_id=uuid.UUID(str(reviewer_version.id)),
                organisation_id=seeded_backfill_db.org_a,
                version_no=1,
                source="migration",
                content=InlineVersionContent(
                    prompt_template="Review carefully \u2713",
                    model_backend_id=seeded_backfill_db.backend_a,
                    agent_commands=["gh", "pr"],
                    token_budget=4096,
                    parameter_schema_id=seeded_backfill_db.parameter_schema_a,
                    input_schema_id=seeded_backfill_db.schema_a,
                    input_schema_version="1.0",
                    output_schema_id=seeded_backfill_db.schema_a,
                    output_schema_version="1.0",
                    schema_profile="provider-strict",
                    required_environment_capabilities=["docker", "git"],
                ),
            )
            assert reviewer_version.resolved_json == artifacts.resolved_json
            assert reviewer_version.resolved_digest == artifacts.resolved_digest
            assert reviewer_version.resolved_digest == sha256_hex(canonical_json_text(reviewer_version.resolved_json))
            assert reviewer_version.bundle_text == artifacts.bundle_text
            assert reviewer_version.bundle_digest == artifacts.bundle_digest
            assert reviewer_version.bundle_digest == sha256_hex(reviewer_version.bundle_text)
            assert '"secretRefs"' not in reviewer_version.bundle_text
            assert reviewer_version.resolved_json["provenance"]["source"] == "migration"
            assert not reviewer_version.resolved_json["secret_refs"]
    finally:
        await engine.dispose()


def _run_idempotent_rerun(database_url: str) -> tuple[tuple[int, int, int], bool, int]:
    migration = _load_migration()
    sync_url = migration_env._to_sync_url(database_url)
    sync_engine = sa.create_engine(sync_url)
    try:
        with sync_engine.begin() as conn:
            agent_rows = conn.execute(migration._SELECT_AGENTS_SQL).all()
            before = [(str(row[0]), row[3], row[6]) for row in agent_rows]
            counts = migration.backfill_agent_rows(conn, agent_rows)
            after_rows = conn.execute(migration._SELECT_AGENTS_SQL).all()
            after = [(str(row[0]), row[3], row[6]) for row in after_rows]
            version_count = int(conn.execute(sa.text("SELECT count(*) FROM public.agent_versions")).scalar_one())
            return counts, after == before, version_count
    finally:
        sync_engine.dispose()


async def test_migration_backfill_is_idempotent_on_rerun(seeded_backfill_db: Any) -> None:
    counts, agents_unchanged, version_count = await asyncio.to_thread(_run_idempotent_rerun, seeded_backfill_db.url)
    assert counts == (0, 0, 0)
    assert agents_unchanged is True
    assert version_count == 6


async def test_legacy_agent_crud_dual_writes_versions_and_soft_deletes(rls_session: AsyncSession, test_org: uuid.UUID, test_user: uuid.UUID) -> None:
    agent = await create_agent(
        rls_session,
        workspace_id=await ensure_workspace_id(rls_session, test_org),
        org_id=test_org,
        name="Dual Write Reviewer",
        account_id=test_user,
        prompt_template="v1 prompt",
    )
    await rls_session.flush()
    assert agent.slug == "dual-write-reviewer"
    assert agent.current_version_id is not None
    v1 = (await rls_session.execute(select(AgentVersion).where(AgentVersion.id == agent.current_version_id))).scalar_one()
    assert v1.version_no == 1
    assert v1.status == "published"
    assert v1.kind == "inline_llm"
    assert v1.source == "authored"
    assert v1.prompt_template == "v1 prompt"

    updated = await update_agent(rls_session, agent.id, {"prompt_template": "v2 prompt"})
    assert updated is not None
    assert updated.prompt_template == "v2 prompt"
    assert updated.current_version_id != v1.id
    v2 = (await rls_session.execute(select(AgentVersion).where(AgentVersion.id == updated.current_version_id))).scalar_one()
    assert v2.version_no == 2
    assert v2.prompt_template == "v2 prompt"
    stored_v1 = (await rls_session.execute(select(AgentVersion).where(AgentVersion.id == v1.id))).scalar_one()
    assert stored_v1.prompt_template == "v1 prompt"

    renamed = await update_agent(rls_session, agent.id, {"name": "Renamed Reviewer"})
    assert renamed is not None
    assert renamed.current_version_id == v2.id

    after_prompt = await add_prompt_version(rls_session, agent.id, new_template="v3 prompt", notes="tuned")
    assert after_prompt is not None
    v3 = (await rls_session.execute(select(AgentVersion).where(AgentVersion.id == after_prompt.current_version_id))).scalar_one()
    assert v3.version_no == 3
    assert v3.prompt_template == "v3 prompt"
    assert after_prompt.prompt_version_history[-1]["version"] == "v1"

    rolled_back = await rollback_prompt_version(rls_session, agent.id, "v1")
    assert rolled_back is not None
    v4 = (await rls_session.execute(select(AgentVersion).where(AgentVersion.id == rolled_back.current_version_id))).scalar_one()
    assert v4.version_no == 4
    assert v4.prompt_template == "v2 prompt"

    fetched = await get_agent(rls_session, agent.id)
    assert fetched is not None
    assert fetched.prompt_template == "v2 prompt"
    page = await list_agents(rls_session, org_id=test_org, page=1, page_size=100)
    assert any(item.id == agent.id for item in page.items)

    assert await delete_agent(rls_session, agent.id) is True
    assert await get_agent(rls_session, agent.id) is None
    versions_after_delete = (await rls_session.execute(select(AgentVersion).where(AgentVersion.agent_id == agent.id))).scalars().all()
    assert len(versions_after_delete) == 4


async def test_farna_agents_flag_resolves_org_override_on_real_organisation(db_engine: AsyncEngine) -> None:
    org_on = uuid.uuid4()
    org_off = uuid.uuid4()
    get_registry().clear_override("farna_agents")
    try:
        async with db_engine.begin() as conn:
            for org_id, overrides in ((org_on, {"farna_agents": True}), (org_off, {})):
                await conn.execute(
                    text("INSERT INTO organisations (id, name, slug, settings_json) VALUES (:id, :name, :slug, :settings)"),
                    {"id": str(org_id), "name": f"Flag Org {org_id.hex[:6]}", "slug": f"flag-{org_id.hex[:6]}", "settings": json.dumps({"feature_overrides": overrides})},
                )
        factory = async_sessionmaker(db_engine, expire_on_commit=False)
        async with factory() as session:
            assert await resolve_farna_agents(org_id=org_on, session=session) is True
            assert await resolve_farna_agents(org_id=org_off, session=session) is False
    finally:
        get_registry().clear_override("farna_agents")
        async with db_engine.begin() as conn:
            await conn.execute(text("DELETE FROM organisations WHERE id IN (:a, :b)"), {"a": str(org_on), "b": str(org_off)})
