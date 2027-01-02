"""Real-Postgres coverage for agent purge, soft-deleted guards and direct dual-write paths."""

from __future__ import annotations

import asyncio
import json
import uuid
from typing import Any

import pytest
from fastapi import HTTPException
from sqlalchemy import func, select, text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker

import farna.db.crud.agent as agent_crud
from farna.core.agent_command_sync import sync_agent_row_commands
from farna.core.library_service.upgrade import _reconcile_agent_entity
from farna.db.crud.agent import add_prompt_version, create_agent, delete_agent, get_agent, update_agent
from farna.db.crud.agent_version import purge_agent_versions
from farna.db.crud.model_backend import create_model_backend, delete_model_backend, list_pipeline_references_for_backend
from farna.db.crud.org_deletion import confirm_org_deletion
from farna.db.crud.organisation import delete_organisation
from farna.db.crud.parameter_schema import create_schema as create_parameter_schema
from farna.db.crud.parameter_schema import delete_schema as delete_parameter_schema
from farna.db.crud.parameter_schema import get_schema_references
from farna.db.crud.schema import SchemaDeletionProtectedError, create_schema, create_schema_version, delete_schema
from farna.db.crud.workspace import ensure_default_workspace
from farna.db.models.agent_version import AgentVersion
from farna.db.rls import set_rls_execution_context, set_rls_org
from tests.integration._workspace import ensure_workspace_id

pytestmark = pytest.mark.integration


async def _create_org_and_account(db_engine: AsyncEngine, label: str) -> tuple[uuid.UUID, uuid.UUID]:
    org_id = uuid.uuid4()
    account_id = uuid.uuid4()
    async with db_engine.connect() as conn, conn.begin():
        await conn.execute(
            text("INSERT INTO organisations (id, name, slug, settings_json) VALUES (:id, :name, :slug, '{}'::json)"),
            {"id": str(org_id), "name": f"{label} {org_id.hex[:6]}", "slug": f"{label}-{org_id.hex[:8]}"},
        )
        await conn.execute(
            text("INSERT INTO accounts (id, email, display_name, password_hash, auth_provider, active) VALUES (:id, :email, 'Purge User', 'hash', 'local', true)"),
            {"id": str(account_id), "email": f"purge-{account_id.hex[:8]}@example.com"},
        )
    return org_id, account_id


async def _seed_versioned_agent(db_engine: AsyncEngine, org_id: uuid.UUID, account_id: uuid.UUID) -> uuid.UUID:
    factory = async_sessionmaker(db_engine, expire_on_commit=False)
    async with factory() as session, session.begin():
        await set_rls_org(session, org_id)
        await set_rls_execution_context(session)
        agent = await create_agent(
            session,
            workspace_id=await ensure_workspace_id(session, org_id),
            org_id=org_id,
            name=f"Purge Agent {uuid.uuid4().hex[:6]}",
            account_id=account_id,
            prompt_template="purge prompt",
        )
        await update_agent(session, agent.id, {"prompt_template": "purge prompt v2"})
    return agent.id


async def test_delete_organisation_purges_agents_and_versions(db_engine: AsyncEngine) -> None:
    org_id, account_id = await _create_org_and_account(db_engine, "purge")
    agent_id = await _seed_versioned_agent(db_engine, org_id, account_id)
    factory = async_sessionmaker(db_engine, expire_on_commit=False)
    async with factory() as session, session.begin():
        await set_rls_org(session, org_id)
        await set_rls_execution_context(session)
        assert await delete_organisation(session, org_id) is True
    async with db_engine.connect() as conn:
        org_count = (await conn.execute(text("SELECT count(*) FROM organisations WHERE id = :id"), {"id": str(org_id)})).scalar_one()
        agent_count = (await conn.execute(text("SELECT count(*) FROM agents WHERE organisation_id = :oid"), {"oid": str(org_id)})).scalar_one()
        version_count = (await conn.execute(text("SELECT count(*) FROM agent_versions WHERE organisation_id = :oid"), {"oid": str(org_id)})).scalar_one()
        versions_for_agent = (await conn.execute(text("SELECT count(*) FROM agent_versions WHERE agent_id = :aid"), {"aid": str(agent_id)})).scalar_one()
    assert org_count == 0
    assert agent_count == 0
    assert version_count == 0
    assert versions_for_agent == 0


async def test_confirm_org_deletion_purges_agents_and_versions(db_engine: AsyncEngine) -> None:
    org_id, account_id = await _create_org_and_account(db_engine, "confirm-purge")
    agent_id = await _seed_versioned_agent(db_engine, org_id, account_id)
    factory = async_sessionmaker(db_engine, expire_on_commit=False)
    async with factory() as session:
        result = await confirm_org_deletion(session, org_id, token="ignored", immediate=True)
        await session.commit()
    async with db_engine.connect() as conn:
        org_count = (await conn.execute(text("SELECT count(*) FROM organisations WHERE id = :id"), {"id": str(org_id)})).scalar_one()
        agent_count = (await conn.execute(text("SELECT count(*) FROM agents WHERE organisation_id = :id"), {"id": str(org_id)})).scalar_one()
        version_count = (await conn.execute(text("SELECT count(*) FROM agent_versions WHERE agent_id = :id"), {"id": str(agent_id)})).scalar_one()
    assert result["deleted_organisation_id"] == str(org_id)
    assert org_count == 0
    assert agent_count == 0
    assert version_count == 0


async def test_soft_deleted_agent_still_blocks_schema_parameter_and_backend_deletion(
    rls_session: AsyncSession,
    test_org: uuid.UUID,
    test_user: uuid.UUID,
) -> None:
    schema = await create_schema(rls_session, workspace_id=await ensure_workspace_id(rls_session, test_org), org_id=test_org, name=f"SoftGuard-{uuid.uuid4().hex[:6]}", account_id=test_user)
    sv = await create_schema_version(
        rls_session,
        org_id=test_org,
        schema_id=schema.id,
        version="1.0",
        version_number=1,
        definition_json={"type": "object"},
        account_id=test_user,
    )
    workspace = await ensure_default_workspace(rls_session, org_id=test_org, created_by=test_user)
    parameter_schema = await create_parameter_schema(
        rls_session,
        org_id=test_org,
        workspace_id=workspace.id,
        name=f"SoftParams-{uuid.uuid4().hex[:6]}",
        description=None,
        parameters=[],
        account_id=test_user,
    )
    backend = await create_model_backend(
        rls_session,
        workspace_id=await ensure_workspace_id(rls_session, test_org),
        org_id=test_org,
        name=f"SoftBackend-{uuid.uuid4().hex[:6]}",
        display_name="Soft Backend",
        provider="anthropic",
        model_id="stub-model",
        credentials_ciphertext=b"cipher",
        account_id=test_user,
    )
    agent = await create_agent(
        rls_session,
        workspace_id=await ensure_workspace_id(rls_session, test_org),
        org_id=test_org,
        name=f"SoftAgent-{uuid.uuid4().hex[:6]}",
        account_id=test_user,
        input_schema_id=schema.id,
        input_schema_version=sv.version,
        output_schema_id=schema.id,
        output_schema_version=sv.version,
        prompt_template="soft prompt",
        model_backend_id=backend.id,
        parameter_schema_id=parameter_schema.id,
    )
    assert await delete_agent(rls_session, agent.id) is True
    assert await get_agent(rls_session, agent.id) is None

    with pytest.raises(SchemaDeletionProtectedError) as exc_info:
        await delete_schema(rls_session, schema.id)
    assert "Agent definitions" in str(exc_info.value)
    assert await delete_parameter_schema(rls_session, parameter_schema.id) is False
    refs = await get_schema_references(rls_session, parameter_schema.id)
    assert refs["agents"] == [agent.id]
    with pytest.raises(HTTPException) as http_exc:
        await delete_model_backend(rls_session, backend.id)
    assert http_exc.value.status_code == 409
    assert "still in use" in str(http_exc.value.detail)


async def test_direct_agent_writes_append_published_versions(
    rls_session: AsyncSession,
    test_org: uuid.UUID,
    test_user: uuid.UUID,
) -> None:
    agent = await create_agent(
        rls_session,
        workspace_id=await ensure_workspace_id(rls_session, test_org),
        org_id=test_org,
        name=f"DirectWrite-{uuid.uuid4().hex[:6]}",
        account_id=test_user,
        prompt_template="initial prompt",
        agent_commands=["old-command"],
    )
    await rls_session.flush()
    v1_id = agent.current_version_id
    nodes = [{"id": str(uuid.uuid4()), "agent_id": str(agent.id), "agent_commands": ["new-command"]}]
    changed = await sync_agent_row_commands(rls_session, org_id=test_org, nodes=nodes, pipeline_id=uuid.uuid4())
    assert changed == [agent.id]
    await rls_session.refresh(agent)
    v2 = (await rls_session.execute(select(AgentVersion).where(AgentVersion.id == agent.current_version_id))).scalar_one()
    assert v2.id != v1_id
    assert v2.version_no == 2
    assert v2.agent_commands == ["new-command"]
    assert agent.agent_commands == ["new-command"]

    warnings: list[str] = []
    content: dict[str, Any] = {
        "prompt_template": "library prompt",
        "description": "library description",
        "connector_type_refs": [],
        "checks": None,
        "retry_policy": {},
        "token_budget": 1234,
    }
    reconciled = await _reconcile_agent_entity(rls_session, test_org, agent.id, content, {}, warnings)
    assert reconciled is True
    assert not warnings
    await rls_session.refresh(agent)
    v3 = (await rls_session.execute(select(AgentVersion).where(AgentVersion.id == agent.current_version_id))).scalar_one()
    assert v3.version_no == 3
    assert v3.prompt_template == "library prompt"
    assert v3.source == "library"
    assert v3.token_budget == 1234
    count = (await rls_session.execute(select(func.count()).select_from(AgentVersion).where(AgentVersion.agent_id == agent.id))).scalar_one()
    assert count == 3


async def test_purge_aware_triggers_enforce_immutability_and_allow_child_purge(db_engine: AsyncEngine) -> None:
    org_id, account_id = await _create_org_and_account(db_engine, "trigger-purge")
    agent_id = await _seed_versioned_agent(db_engine, org_id, account_id)
    async with db_engine.connect() as conn:
        row = (await conn.execute(text("SELECT current_version_id FROM agents WHERE id = :id"), {"id": str(agent_id)})).one()
        v1_id = uuid.UUID(str(row[0]))
        max_no = (await conn.execute(text("SELECT max(version_no) FROM agent_versions WHERE agent_id = :id"), {"id": str(agent_id)})).scalar_one()

    with pytest.raises(DBAPIError):
        async with db_engine.begin() as conn:
            await conn.execute(text("UPDATE agent_versions SET prompt_template = 'tampered' WHERE id = :id"), {"id": str(v1_id)})
    with pytest.raises(DBAPIError):
        async with db_engine.begin() as conn:
            await conn.execute(text("DELETE FROM agent_versions WHERE id = :id"), {"id": str(v1_id)})

    draft_id = uuid.uuid4()
    file_id = uuid.uuid4()
    async with db_engine.begin() as conn:
        await conn.execute(
            text("INSERT INTO agent_versions (id, organisation_id, agent_id, version_no, status, kind, source) VALUES (:id, :oid, :aid, :version_no, 'draft', 'inline_llm', 'authored')"),
            {"id": str(draft_id), "oid": str(org_id), "aid": str(agent_id), "version_no": int(max_no) + 1},
        )
        await conn.execute(
            text("INSERT INTO agent_version_files (id, organisation_id, agent_version_id, path, content, sha256) VALUES (:id, :oid, :vid, 'skill/demo/SKILL.md', 'body', :sha)"),
            {"id": str(file_id), "oid": str(org_id), "vid": str(draft_id), "sha": "c" * 64},
        )
        await conn.execute(
            text("UPDATE agent_versions SET status = 'published', resolved_json = '{}'::jsonb, resolved_digest = :rd, bundle_text = '{}', bundle_digest = :bd, published_at = CURRENT_TIMESTAMP WHERE id = :id"),
            {"id": str(draft_id), "rd": "a" * 64, "bd": "b" * 64},
        )

    with pytest.raises(DBAPIError):
        async with db_engine.begin() as conn:
            await conn.execute(text("UPDATE agent_version_files SET content = 'tampered' WHERE id = :id"), {"id": str(file_id)})
    with pytest.raises(DBAPIError):
        async with db_engine.begin() as conn:
            await conn.execute(text("DELETE FROM agent_versions WHERE id = :id"), {"id": str(draft_id)})

    async with db_engine.begin() as conn:
        await conn.execute(text("SELECT set_config('app.agent_versions_purge', 'on', true)"))
        await conn.execute(text("UPDATE agents SET current_version_id = NULL WHERE id = :id"), {"id": str(agent_id)})
        await conn.execute(text("DELETE FROM agent_versions WHERE agent_id = :aid"), {"aid": str(agent_id)})
        await conn.execute(text("SELECT set_config('app.agent_versions_purge', 'off', true)"))
        setting = (await conn.execute(text("SELECT current_setting('app.agent_versions_purge', true)"))).scalar_one()
        assert setting == "off"

    async with db_engine.connect() as conn:
        versions = (await conn.execute(text("SELECT count(*) FROM agent_versions WHERE agent_id = :aid"), {"aid": str(agent_id)})).scalar_one()
        files = (await conn.execute(text("SELECT count(*) FROM agent_version_files WHERE id = :id"), {"id": str(file_id)})).scalar_one()
    assert versions == 0
    assert files == 0
    async with db_engine.begin() as conn:
        await conn.execute(text("DELETE FROM organisations WHERE id = :oid"), {"oid": str(org_id)})


async def test_delete_organisation_purges_snippet_versions_folders_and_snippets(db_engine: AsyncEngine) -> None:
    org_id, _account_id = await _create_org_and_account(db_engine, "snippet-purge")
    folder_id = uuid.uuid4()
    child_folder_id = uuid.uuid4()
    snippet_id = uuid.uuid4()
    version_id = uuid.uuid4()
    tag_id = uuid.uuid4()
    async with db_engine.begin() as conn:
        await conn.execute(
            text("INSERT INTO snippet_folders (id, organisation_id, workspace_id, name, parent_id) VALUES (:id, :oid, test_default_workspace(:oid), 'Root', NULL)"),
            {"id": str(folder_id), "oid": str(org_id)},
        )
        await conn.execute(
            text("INSERT INTO snippet_folders (id, organisation_id, workspace_id, name, parent_id) VALUES (:id, :oid, test_default_workspace(:oid), 'Child', :pid)"),
            {"id": str(child_folder_id), "oid": str(org_id), "pid": str(folder_id)},
        )
        await conn.execute(
            text("INSERT INTO snippets (id, organisation_id, name, slug, kind, folder_id, workspace_id) VALUES (:id, :oid, 'Role', 'role', 'role', :fid, test_default_workspace(:oid))"),
            {"id": str(snippet_id), "oid": str(org_id), "fid": str(folder_id)},
        )
        await conn.execute(
            text("INSERT INTO snippet_versions (id, organisation_id, snippet_id, version_no, body, body_sha256) VALUES (:id, :oid, :sid, 1, 'body', :sha)"),
            {"id": str(version_id), "oid": str(org_id), "sid": str(snippet_id), "sha": "d" * 64},
        )
        await conn.execute(
            text("INSERT INTO tags (id, organisation_id, name) VALUES (:id, :oid, 'tag')"),
            {"id": str(tag_id), "oid": str(org_id)},
        )
        await conn.execute(
            text("INSERT INTO snippet_tags (id, organisation_id, snippet_id, tag_id) VALUES (:id, :oid, :sid, :tid)"),
            {"id": str(uuid.uuid4()), "oid": str(org_id), "sid": str(snippet_id), "tid": str(tag_id)},
        )

    with pytest.raises(DBAPIError):
        async with db_engine.begin() as conn:
            await conn.execute(text("DELETE FROM snippet_versions WHERE id = :id"), {"id": str(version_id)})

    factory = async_sessionmaker(db_engine, expire_on_commit=False)
    async with factory() as session, session.begin():
        await set_rls_org(session, org_id)
        await set_rls_execution_context(session)
        assert await delete_organisation(session, org_id) is True
    async with db_engine.connect() as conn:
        counts = {
            "snippets": (await conn.execute(text("SELECT count(*) FROM snippets WHERE organisation_id = :oid"), {"oid": str(org_id)})).scalar_one(),
            "snippet_versions": (await conn.execute(text("SELECT count(*) FROM snippet_versions WHERE organisation_id = :oid"), {"oid": str(org_id)})).scalar_one(),
            "snippet_folders": (await conn.execute(text("SELECT count(*) FROM snippet_folders WHERE organisation_id = :oid"), {"oid": str(org_id)})).scalar_one(),
            "tags": (await conn.execute(text("SELECT count(*) FROM tags WHERE organisation_id = :oid"), {"oid": str(org_id)})).scalar_one(),
            "snippet_tags": (await conn.execute(text("SELECT count(*) FROM snippet_tags WHERE organisation_id = :oid"), {"oid": str(org_id)})).scalar_one(),
        }
    assert counts == {"snippets": 0, "snippet_versions": 0, "snippet_folders": 0, "tags": 0, "snippet_tags": 0}


async def test_purge_agent_versions_resets_setting_and_clears_parent_across_agents(db_engine: AsyncEngine) -> None:
    org_id, account_id = await _create_org_and_account(db_engine, "cross-parent")
    factory = async_sessionmaker(db_engine, expire_on_commit=False)
    async with factory() as session, session.begin():
        await set_rls_org(session, org_id)
        await set_rls_execution_context(session)
        agent_a = await create_agent(session, workspace_id=await ensure_workspace_id(session, org_id), org_id=org_id, name="Parent Agent", account_id=account_id, prompt_template="parent")
        agent_b = await create_agent(session, workspace_id=await ensure_workspace_id(session, org_id), org_id=org_id, name="Child Agent", account_id=account_id, prompt_template="child")
    async with db_engine.begin() as conn:
        parent_version = (await conn.execute(text("SELECT current_version_id FROM agents WHERE id = :id"), {"id": str(agent_a.id)})).scalar_one()
        child_version = (await conn.execute(text("SELECT current_version_id FROM agents WHERE id = :id"), {"id": str(agent_b.id)})).scalar_one()
        await conn.execute(text("SELECT set_config('app.agent_versions_purge', 'on', true)"))
        await conn.execute(
            text("UPDATE agent_versions SET parent_version_id = :pid WHERE id = :cid"),
            {"pid": str(parent_version), "cid": str(child_version)},
        )
        await conn.execute(text("SELECT set_config('app.agent_versions_purge', 'off', true)"))

    async with factory() as session, session.begin():
        await set_rls_org(session, org_id)
        await set_rls_execution_context(session)
        deleted = await purge_agent_versions(session, org_id=org_id, agent_ids=[agent_a.id])
        assert deleted == 1
        setting = (await session.execute(text("SELECT current_setting('app.agent_versions_purge', true)"))).scalar_one()
        assert setting == "off"

    async with db_engine.connect() as conn:
        parent_versions = (await conn.execute(text("SELECT count(*) FROM agent_versions WHERE agent_id = :id"), {"id": str(agent_a.id)})).scalar_one()
        child_parent = (await conn.execute(text("SELECT parent_version_id FROM agent_versions WHERE id = :id"), {"id": str(child_version)})).scalar_one()
        setting_after = (await conn.execute(text("SELECT current_setting('app.agent_versions_purge', true)"))).scalar_one()
    assert parent_versions == 0
    assert child_parent is None
    assert setting_after in (None, "")
    async with factory() as session, session.begin():
        await set_rls_org(session, org_id)
        await set_rls_execution_context(session)
        await delete_organisation(session, org_id)


async def test_transaction_abort_does_not_mask_original_error_and_clears_purge_setting(db_engine: AsyncEngine) -> None:
    async with db_engine.connect() as conn:
        transaction = await conn.begin()
        await conn.execute(text("SELECT set_config('app.agent_versions_purge', 'on', true)"))
        with pytest.raises(DBAPIError):
            await conn.execute(text("SELECT 1 / 0"))
        await transaction.rollback()
    async with db_engine.connect() as conn:
        value = (await conn.execute(text("SELECT current_setting('app.agent_versions_purge', true)"))).scalar_one()
    assert value in (None, "")


async def test_update_agent_locks_and_populates_latest_row_before_version_append(db_engine: AsyncEngine) -> None:
    org_id, account_id = await _create_org_and_account(db_engine, "update-merge")
    agent_id = await _seed_versioned_agent(db_engine, org_id, account_id)
    factory = async_sessionmaker(db_engine, expire_on_commit=False)
    stale_session = factory()
    try:
        await stale_session.execute(text("SELECT 1"))
        await set_rls_org(stale_session, org_id)
        await set_rls_execution_context(stale_session)
        cached = await get_agent(stale_session, agent_id)
        assert cached is not None
        assert cached.prompt_template == "purge prompt v2"

        async with factory() as other, other.begin():
            await set_rls_org(other, org_id)
            await set_rls_execution_context(other)
            await update_agent(other, agent_id, {"prompt_template": "concurrent prompt"})

        updated = await update_agent(stale_session, agent_id, {"token_budget": 777})
        await stale_session.commit()
        assert updated is not None
        assert updated.prompt_template == "concurrent prompt"
        assert updated.token_budget == 777
    finally:
        await stale_session.close()

    async with db_engine.connect() as conn:
        version = (
            await conn.execute(
                text("SELECT prompt_template, token_budget FROM agent_versions WHERE id = (SELECT current_version_id FROM agents WHERE id = :id)"),
                {"id": str(agent_id)},
            )
        ).one()
    assert version.prompt_template == "concurrent prompt"
    assert version.token_budget == 777
    async with factory() as session, session.begin():
        await set_rls_org(session, org_id)
        await set_rls_execution_context(session)
        await delete_organisation(session, org_id)


async def test_concurrent_update_agent_calls_serialize_version_allocation(db_engine: AsyncEngine) -> None:
    org_id, account_id = await _create_org_and_account(db_engine, "concurrent-update")
    factory = async_sessionmaker(db_engine, expire_on_commit=False)
    async with factory() as session, session.begin():
        await set_rls_org(session, org_id)
        await set_rls_execution_context(session)
        agent = await create_agent(session, workspace_id=await ensure_workspace_id(session, org_id), org_id=org_id, name="Concurrent Update", account_id=account_id, prompt_template="base")
        agent_id = agent.id

    async def _update(field: str, value: object) -> None:
        async with factory() as session, session.begin():
            await set_rls_org(session, org_id)
            await set_rls_execution_context(session)
            await update_agent(session, agent_id, {field: value})

    await asyncio.gather(_update("prompt_template", "prompt-a"), _update("token_budget", 111))

    async with db_engine.connect() as conn:
        agent_row = (await conn.execute(text("SELECT prompt_template, token_budget, current_version_id FROM agents WHERE id = :id"), {"id": str(agent_id)})).one()
        versions = (await conn.execute(text("SELECT version_no, prompt_template, token_budget, id FROM agent_versions WHERE agent_id = :id ORDER BY version_no"), {"id": str(agent_id)})).all()
    assert agent_row.prompt_template == "prompt-a"
    assert agent_row.token_budget == 111
    assert [row.version_no for row in versions] == [1, 2, 3]
    current = next(row for row in versions if row.id == agent_row.current_version_id)
    assert current.prompt_template == "prompt-a"
    assert current.token_budget == 111
    async with factory() as session, session.begin():
        await set_rls_org(session, org_id)
        await set_rls_execution_context(session)
        await delete_organisation(session, org_id)


async def test_concurrent_create_agent_slug_collisions_get_suffixes(db_engine: AsyncEngine, monkeypatch: pytest.MonkeyPatch) -> None:
    org_id, account_id = await _create_org_and_account(db_engine, "concurrent-slug")
    factory = async_sessionmaker(db_engine, expire_on_commit=False)
    real_slug = agent_crud.generate_unique_agent_slug
    barrier = asyncio.Barrier(2)
    gate_lock = asyncio.Lock()
    first_calls = 0

    async def synchronized_slug(session: AsyncSession, *, org_id: uuid.UUID, name: str) -> str:
        nonlocal first_calls
        async with gate_lock:
            first_calls += 1
            call_number = first_calls
        if call_number <= 2:
            await barrier.wait()
            return "race-name"
        return await real_slug(session, org_id=org_id, name=name)

    monkeypatch.setattr(agent_crud, "generate_unique_agent_slug", synchronized_slug)

    async with factory() as seed_session, seed_session.begin():
        workspace_id = await ensure_workspace_id(seed_session, org_id)

    async def _create() -> str:
        async with factory() as session, session.begin():
            await set_rls_org(session, org_id)
            await set_rls_execution_context(session)
            agent = await agent_crud.create_agent(session, workspace_id=workspace_id, org_id=org_id, name="Race Name", account_id=account_id, prompt_template="prompt")
            return str(agent.slug)

    slugs = await asyncio.gather(_create(), _create())
    assert sorted(slugs) == ["race-name", "race-name-2"]
    async with db_engine.connect() as conn:
        agent_count = (await conn.execute(text("SELECT count(*) FROM agents WHERE organisation_id = :oid"), {"oid": str(org_id)})).scalar_one()
        version_count = (await conn.execute(text("SELECT count(*) FROM agent_versions WHERE organisation_id = :oid"), {"oid": str(org_id)})).scalar_one()
    assert agent_count == 2
    assert version_count == 2
    async with factory() as session, session.begin():
        await set_rls_org(session, org_id)
        await set_rls_execution_context(session)
        await delete_organisation(session, org_id)


async def test_soft_deleted_agent_backend_reference_parity_between_guard_and_references(db_engine: AsyncEngine) -> None:
    org_id, account_id = await _create_org_and_account(db_engine, "backend-ref-parity")
    factory = async_sessionmaker(db_engine, expire_on_commit=False)
    async with factory() as session, session.begin():
        await set_rls_org(session, org_id)
        await set_rls_execution_context(session)
        backend = await create_model_backend(
            session,
            workspace_id=await ensure_workspace_id(session, org_id),
            org_id=org_id,
            name=f"Parity Backend {uuid.uuid4().hex[:6]}",
            display_name="Parity",
            provider="anthropic",
            model_id="stub-model",
            credentials_ciphertext=b"cipher",
            account_id=account_id,
        )
        agent = await create_agent(
            session,
            workspace_id=await ensure_workspace_id(session, org_id),
            org_id=org_id,
            name="Parity Agent",
            account_id=account_id,
            prompt_template="prompt",
            model_backend_id=backend.id,
        )
        assert await delete_agent(session, agent.id) is True
        backend_id = backend.id
        agent_id = agent.id
    pipeline_id = uuid.uuid4()
    async with db_engine.begin() as conn:
        await conn.execute(
            text(
                "INSERT INTO pipelines (id, organisation_id, name, account_id, visibility, max_concurrent_runs, lock_wait_timeo"
                "ut_seconds, run_context_defaults, graph_nodes_json, workspace_id) VALUES (:id, :oid, :name, :aid, 'org', 1, 30"
                ", '{}'::json, CAST(:nodes AS json), test_default_workspace(:oid))"
            ),
            {
                "id": str(pipeline_id),
                "oid": str(org_id),
                "name": "Parity Pipeline",
                "aid": str(account_id),
                "nodes": json.dumps([{"id": "n1", "agent_id": str(agent_id)}]),
            },
        )
    async with factory() as session, session.begin():
        await set_rls_org(session, org_id)
        await set_rls_execution_context(session)
        references = await list_pipeline_references_for_backend(session, org_id=org_id, backend_id=backend_id)
    assert references.total == 1
    assert references.items[0]["reference_type"] == "agent"
    assert references.items[0]["agent_id"] == agent_id
    assert references.items[0]["agent_name"] == "Parity Agent"
    async with factory() as session, session.begin():
        await set_rls_org(session, org_id)
        await set_rls_execution_context(session)
        with pytest.raises(HTTPException) as exc_info:
            await delete_model_backend(session, backend_id)
        assert exc_info.value.status_code == 409
        assert "still in use" in str(exc_info.value.detail)
        await delete_organisation(session, org_id)


async def test_agent_version_actor_tracks_editing_account(db_engine: AsyncEngine) -> None:
    org_id, creator_id = await _create_org_and_account(db_engine, "two-actor")
    editor_id = uuid.uuid4()
    async with db_engine.begin() as conn:
        await conn.execute(
            text("INSERT INTO accounts (id, email, display_name, password_hash, auth_provider, active) VALUES (:id, :email, 'Editor', 'hash', 'local', true)"),
            {"id": str(editor_id), "email": f"editor-{editor_id.hex[:8]}@example.com"},
        )
    factory = async_sessionmaker(db_engine, expire_on_commit=False)
    async with factory() as session, session.begin():
        await set_rls_org(session, org_id)
        await set_rls_execution_context(session)
        agent = await create_agent(session, workspace_id=await ensure_workspace_id(session, org_id), org_id=org_id, name="Two Actor Agent", account_id=creator_id, prompt_template="v1")
        agent_id = agent.id
        await update_agent(session, agent_id, {"prompt_template": "v2"}, actor_account_id=editor_id)
        await add_prompt_version(session, agent_id, new_template="v3", actor_account_id=editor_id)
    async with db_engine.connect() as conn:
        rows = (
            await conn.execute(
                text("SELECT version_no, created_by, published_by FROM agent_versions WHERE agent_id = :aid ORDER BY version_no"),
                {"aid": str(agent_id)},
            )
        ).all()
    assert [(row.version_no, row.created_by, row.published_by) for row in rows] == [
        (1, creator_id, creator_id),
        (2, editor_id, editor_id),
        (3, editor_id, editor_id),
    ]
    async with factory() as session, session.begin():
        await set_rls_org(session, org_id)
        await set_rls_execution_context(session)
        await delete_organisation(session, org_id)
