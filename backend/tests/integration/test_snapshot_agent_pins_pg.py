"""FAR-3519 - real-Postgres snapshot agent version pinning contracts.

Covers the migration's RLS/RESTRICT FK, snapshot mint pin rows and summary,
pinned materialisation from the immutable version row, legacy compatibility,
replay after live mutations, and clone/rollback handling.
"""

from __future__ import annotations

import hashlib
import json
import uuid
from typing import Any

import pytest
from httpx import AsyncClient
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncEngine, async_sessionmaker

from farna.auth.jwt import create_access_token
from farna.core.environment_profile_pinning import AgentVersionBindingError
from farna.core.graph_validator import GraphValidator
from farna.db.crud.environment_profile import create_environment_profile
from farna.db.crud.pipeline import clone_pipeline
from farna.db.crud.pipeline_snapshot import create_snapshot_from_live_graph
from farna.db.crud.pipeline_snapshot_versioning import rollback_to_snapshot
from farna.db.models.snapshot_agent_pin import SnapshotAgentPin
from farna.db.rls import set_rls_org, set_rls_user_context
from farna.settings import get_settings
from tests.integration._workspace import ensure_workspace_id

pytestmark = pytest.mark.integration

NODE_ID = "11111111-1111-1111-1111-111111111111"
INLINE_NODE_ID = "22222222-2222-2222-2222-222222222222"
_VALID_32 = "a" * 32


def _auth_headers(org_id: uuid.UUID, account_id: uuid.UUID) -> dict[str, str]:
    token = create_access_token(
        subject=f"user-{account_id.hex[:8]}",
        secret_key=_VALID_32,
        organisation_id=str(org_id),
        account_id=str(account_id),
        org_role="admin",
        client_kind="browser",
    )
    return {"Authorization": f"Bearer {token}"}


async def _seed_org(db_engine: AsyncEngine) -> uuid.UUID:
    org_id = uuid.uuid4()
    async with db_engine.begin() as conn:
        await conn.execute(
            text("INSERT INTO organisations (id, name, slug, settings_json) VALUES (:id, :name, :slug, '{}'::json)"),
            {"id": str(org_id), "name": f"pins-{org_id.hex[:6]}", "slug": f"pins-{org_id.hex[:8]}"},
        )
    return org_id


async def _seed_account(db_engine: AsyncEngine, org_id: uuid.UUID, *, role: str = "admin") -> uuid.UUID:
    account_id = uuid.uuid4()
    async with db_engine.begin() as conn:
        await conn.execute(
            text("INSERT INTO accounts (id, email, display_name, password_hash, auth_provider, active) VALUES (:id, :email, :name, 'hash', 'local', true)"),
            {"id": str(account_id), "email": f"pins-{account_id.hex[:10]}@example.com", "name": f"pins {account_id.hex[:6]}"},
        )
        await conn.execute(
            text("INSERT INTO org_memberships (id, account_id, organisation_id, role) VALUES (:mid, :aid, :oid, :role)"),
            {"mid": str(uuid.uuid4()), "aid": str(account_id), "oid": str(org_id), "role": role},
        )
    return account_id


async def _seed_agent(db_engine: AsyncEngine, org_id: uuid.UUID, account_id: uuid.UUID, *, kind: str = "harness") -> uuid.UUID:
    agent_id = uuid.uuid4()
    async with db_engine.begin() as conn:
        await conn.execute(
            text(
                "INSERT INTO agents (id, organisation_id, account_id, name, prompt_template, is_executable, prompt_always_visible, prompt_version_history, connector_type_refs, required_environment_capabilities, retry_policy, kind, workspace_id) VALUES (:id, :oid, :aid, :name, 'live agent prompt', true, false, '[]'::jsonb, '[]'::jsonb, '[]'::jsonb, '{}'::jsonb, :kind, test_default_workspace(:oid))"  # noqa: E501
            ),
            {"id": str(agent_id), "oid": str(org_id), "aid": str(account_id), "name": f"Agent {agent_id.hex[:6]}", "kind": kind},
        )
    return agent_id


async def _seed_agent_version(
    db_engine: AsyncEngine,
    org_id: uuid.UUID,
    agent_id: uuid.UUID,
    *,
    version_no: int = 1,
    kind: str = "harness",
    status: str = "published",
    parent_version_id: uuid.UUID | None = None,
    harness: str | None = "opencodev1",
    model_class: str | None = "builder",
    model_backend_id: uuid.UUID | None = None,
    prompt_template: str | None = None,
    agent_commands: list[str] | None = None,
    token_budget: int | None = None,
    parameter_schema_id: uuid.UUID | None = None,
    input_schema_id: uuid.UUID | None = None,
    input_schema_version: str | None = None,
    output_schema_id: uuid.UUID | None = None,
    output_schema_version: str | None = None,
    schema_profile: str | None = None,
    resolved_json: dict[str, Any] | None = None,
    required_environment_capabilities: list[str] | None = None,
) -> uuid.UUID:
    version_id = uuid.uuid4()
    published = status != "draft"
    resolved_payload = resolved_json if resolved_json is not None else {"requiredEnvironmentCapabilities": ["harness:opencodev1"]}
    resolved_digest = hashlib.sha256(json.dumps(resolved_payload, sort_keys=True).encode()).hexdigest()
    bundle_text = json.dumps({"schemaVersion": 1, "agentVersionId": str(version_id)}, sort_keys=True)
    bundle_digest = hashlib.sha256(bundle_text.encode()).hexdigest()
    caps = required_environment_capabilities if required_environment_capabilities is not None else ["harness:opencodev1"]
    async with db_engine.begin() as conn:
        await conn.execute(
            text(
                "INSERT INTO agent_versions (id, organisation_id, agent_id, version_no, status, kind, source, parent_version_id, "
                "harness, model_class, model_backend_id, prompt_template, agent_commands, token_budget, parameter_schema_id, "
                "input_schema_id, input_schema_version, output_schema_id, output_schema_version, schema_profile, "
                "required_environment_capabilities, permissions_json, resolved_json, resolved_digest, bundle_text, bundle_digest, published_at) "
                "VALUES (:id, :oid, :aid, :version_no, :status, :kind, 'authored', :parent_id, :harness, :model_class, :backend_id, "
                ":prompt_template, CAST(:agent_commands AS jsonb), :token_budget, :parameter_schema_id, :input_schema_id, :input_schema_version, "
                ":output_schema_id, :output_schema_version, :schema_profile, CAST(:caps AS jsonb), '{}'::jsonb, CAST(:resolved AS jsonb), :resolved_digest, "
                "CASE WHEN :published THEN :bundle_text ELSE NULL END, CASE WHEN :published THEN :bundle_digest ELSE NULL END, "
                "CASE WHEN :published THEN CURRENT_TIMESTAMP ELSE NULL END)"
            ),
            {
                "id": str(version_id),
                "oid": str(org_id),
                "aid": str(agent_id),
                "version_no": version_no,
                "status": status,
                "kind": kind,
                "parent_id": str(parent_version_id) if parent_version_id else None,
                "harness": harness,
                "model_class": model_class,
                "backend_id": str(model_backend_id) if model_backend_id else None,
                "prompt_template": prompt_template,
                "agent_commands": json.dumps(agent_commands) if agent_commands is not None else None,
                "token_budget": token_budget,
                "parameter_schema_id": str(parameter_schema_id) if parameter_schema_id else None,
                "input_schema_id": str(input_schema_id) if input_schema_id else None,
                "input_schema_version": input_schema_version,
                "output_schema_id": str(output_schema_id) if output_schema_id else None,
                "output_schema_version": output_schema_version,
                "schema_profile": schema_profile,
                "caps": json.dumps(caps),
                "resolved": json.dumps(resolved_payload),
                "resolved_digest": resolved_digest,
                "bundle_text": bundle_text,
                "bundle_digest": bundle_digest,
                "published": published,
            },
        )
    return version_id


async def _seed_profile(db_engine: AsyncEngine, org_id: uuid.UUID, account_id: uuid.UUID, *, capabilities: list[str] | None = None) -> uuid.UUID:
    factory = async_sessionmaker(db_engine, expire_on_commit=False)
    async with factory() as session, session.begin():
        await session.execute(text("SELECT set_config('app.organisation_id', :oid, true)"), {"oid": str(org_id)})
        profile = await create_environment_profile(
            session,
            workspace_id=await ensure_workspace_id(session, org_id),
            org_id=org_id,
            name=f"pins-profile-{uuid.uuid4().hex[:8]}",
            account_id=account_id,
            provider_type="e2b",
            image_ref="python:3.12-slim",
            capabilities=capabilities if capabilities is not None else ["harness:opencodev1"],
            visibility="org",
        )
        return profile.id


async def _seed_model_backend(db_engine: AsyncEngine, org_id: uuid.UUID, account_id: uuid.UUID, *, model_id: str = "backend-model") -> uuid.UUID:
    backend_id = uuid.uuid4()
    async with db_engine.begin() as conn:
        await conn.execute(
            text("INSERT INTO model_backends (id, organisation_id, account_id, name, display_name, provider, model_id, credentials_ciphertext, default_params, workspace_id) VALUES (:id, :oid, :aid, :name, 'Display', 'openai', :model_id, :cipher, '{}'::jsonb, test_default_workspace(:oid))"),
            {"id": str(backend_id), "oid": str(org_id), "aid": str(account_id), "name": f"backend-{backend_id.hex[:6]}", "model_id": model_id, "cipher": b"cipher"},
        )
    return backend_id


async def _seed_parameter_schema(db_engine: AsyncEngine, org_id: uuid.UUID, account_id: uuid.UUID) -> uuid.UUID:
    schema_id = uuid.uuid4()
    async with db_engine.begin() as conn:
        await conn.execute(
            text("INSERT INTO parameter_schemas (id, organisation_id, workspace_id, account_id, name, version, parameters) VALUES (:id, :oid, test_default_workspace(:oid), :aid, :name, 1, '[]'::jsonb)"),
            {"id": str(schema_id), "oid": str(org_id), "aid": str(account_id), "name": f"params-{schema_id.hex[:6]}"},
        )
    return schema_id


async def _seed_io_schema(db_engine: AsyncEngine, org_id: uuid.UUID, account_id: uuid.UUID) -> uuid.UUID:
    schema_id = uuid.uuid4()
    async with db_engine.begin() as conn:
        await conn.execute(
            text("INSERT INTO schemas (id, organisation_id, account_id, name, abstract_name, workspace_id) VALUES (:id, :oid, :aid, :name, :abstract, test_default_workspace(:oid))"),
            {"id": str(schema_id), "oid": str(org_id), "aid": str(account_id), "name": f"schema-{schema_id.hex[:6]}", "abstract": "abstract"},
        )
        await conn.execute(
            text("INSERT INTO schema_versions (schema_id, version, version_number, published, account_id, organisation_id, definition_json) VALUES (:sid, '1.0', 1, true, :aid, :oid, '{}'::jsonb)"),
            {"sid": str(schema_id), "aid": str(account_id), "oid": str(org_id)},
        )
    return schema_id


async def _seed_pipeline(
    db_engine: AsyncEngine,
    org_id: uuid.UUID,
    account_id: uuid.UUID,
    nodes: list[dict[str, Any]],
    *,
    environment_profile_id: uuid.UUID | None = None,
) -> uuid.UUID:
    pipeline_id = uuid.uuid4()
    async with db_engine.begin() as conn:
        await conn.execute(
            text(
                "INSERT INTO pipelines (id, organisation_id, name, account_id, max_concurrent_runs, lock_wait_timeout_seconds, "
                "node_timeout_seconds, run_context_defaults, graph_nodes_json, default_autonomy_level, visibility, environment_"
                "profile_id, workspace_id) VALUES (:id, :oid, :name, :aid, 10, 30, 300, '{}'::json, CAST(:graph AS json), 'manu"
                "al_approval', 'org', :eid, test_default_workspace(:oid))"
            ),
            {
                "id": str(pipeline_id),
                "oid": str(org_id),
                "aid": str(account_id),
                "name": f"pins-pipeline-{pipeline_id.hex[:8]}",
                "graph": json.dumps(nodes),
                "eid": str(environment_profile_id) if environment_profile_id else None,
            },
        )
    return pipeline_id


def _sandbox_node(version_id: uuid.UUID | None, *, node_id: str = NODE_ID, agent_id: uuid.UUID | None = None) -> dict[str, Any]:
    node: dict[str, Any] = {
        "id": node_id,
        "node_type": "sandbox_agent",
        "position": {"x": 0, "y": 0},
        "template_id": "opencode",
        "agent_prompt": "addendum instructions",
        "agent_commands": ["opencode run --auto"],
    }
    if agent_id is not None:
        node["agent_id"] = str(agent_id)
    if version_id is not None:
        node["agent_version_id"] = str(version_id)
    return node


def _registry(tmp_path: Any) -> str:
    path = tmp_path / "model-management.json"
    path.write_text(json.dumps({"classes": {"builder": {"model": "gpt-4o-mini"}}}), encoding="utf-8")
    return str(path)


def _resolved_json(version_id: uuid.UUID, *, caps: list[str] | None = None) -> dict[str, Any]:
    return {
        "requiredEnvironmentCapabilities": caps if caps is not None else ["harness:opencodev1"],
        "roleSnippets": [
            {
                "targetKey": "role-1",
                "snippetId": "snip-1",
                "snippetVersionId": "sv-1",
                "kind": "role",
                "slug": "reviewer",
                "bodySha256": "a" * 64,
                "origin": "version",
                "versionId": str(version_id),
            }
        ],
        "guidanceSnippets": [],
        "files": [{"path": "skill/review/SKILL.md", "sha256": "b" * 64, "origin": "version", "versionId": str(version_id)}],
        "mcpServers": [
            {
                "mcpServerId": "mcp-1",
                "toolsHash": "c" * 64,
                "allowedTools": ["read"],
                "transport": "stdio",
                "origin": "version",
                "versionId": str(version_id),
            }
        ],
    }


async def _mint(db_engine: AsyncEngine, org_id: uuid.UUID, account_id: uuid.UUID, pipeline_id: uuid.UUID) -> Any:
    factory = async_sessionmaker(db_engine, expire_on_commit=False)
    async with factory() as session, session.begin():
        await set_rls_org(session, org_id)
        await set_rls_user_context(session, account_id, "admin")
        return await create_snapshot_from_live_graph(session, pipeline_id=pipeline_id, account_id=account_id)


async def test_harness_version_pin_mint_fk_restrict_and_replay(db_engine: AsyncEngine, tmp_path: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(get_settings(), "model_class_registry_path", _registry(tmp_path))
    org_id = await _seed_org(db_engine)
    account_id = await _seed_account(db_engine, org_id)
    agent_id = await _seed_agent(db_engine, org_id, account_id)
    parent_id = await _seed_agent_version(db_engine, org_id, agent_id, version_no=1)
    version_id = await _seed_agent_version(
        db_engine,
        org_id,
        agent_id,
        version_no=2,
        parent_version_id=parent_id,
        resolved_json=_resolved_json(uuid.uuid4()),
        agent_commands=["opencode run --frozen"],
    )
    profile_id = await _seed_profile(db_engine, org_id, account_id)
    pipeline_id = await _seed_pipeline(db_engine, org_id, account_id, [_sandbox_node(version_id, agent_id=agent_id)], environment_profile_id=profile_id)

    snapshot = await _mint(db_engine, org_id, account_id, pipeline_id)
    assert snapshot is not None
    assert snapshot.agent_pins_json is not None
    pin = snapshot.agent_pins_json["nodes"][NODE_ID]
    assert pin["agent_id"] == str(agent_id)
    assert pin["agent_version_id"] == str(version_id)
    assert pin["agent_version_no"] == 2
    assert pin["parent_version_id"] == str(parent_id)
    assert pin["kind"] == "harness"
    assert pin["harness"] == "opencodev1"
    assert pin["model_class"] == "builder"
    assert pin["model_id"] == "gpt-4o-mini"
    assert pin["bootstrap_version_requirement"] == "farna-bootstrapper>=0.5.1"
    assert pin["capabilities"] == ["harness:opencodev1"]
    assert pin["snippets"][0]["snippetVersionId"] == "sv-1"
    assert pin["files"][0]["sha256"] == "b" * 64
    assert pin["mcp_servers"][0]["toolsHash"] == "c" * 64
    assert pin["node_addendum_hash"] == hashlib.sha256(b"addendum instructions").hexdigest()
    assert len(pin["resolved_digest"]) == 64
    assert len(pin["bundle_digest"]) == 64
    node = snapshot.graph_json["nodes"][0]
    assert node["_resolved_model"] == "gpt-4o-mini"
    assert node["model_class"] == "builder"
    assert node["_resolved_agent_version_id"] == str(version_id)
    assert node["agent_id"] == str(agent_id)
    assert node["agent_commands"] == ["opencode run --frozen"]
    assert any(entry.get("agent_version_id") == str(version_id) and entry.get("prompt_version_hash") == pin["bundle_digest"] for entry in snapshot.prompt_pins_json)

    factory = async_sessionmaker(db_engine, expire_on_commit=False)
    async with factory() as session, session.begin():
        await set_rls_org(session, org_id)
        rows = (await session.execute(text("SELECT count(*) FROM snapshot_agent_pins WHERE snapshot_id = :sid"), {"sid": str(snapshot.id)})).scalar_one()
    assert rows == 1

    with pytest.raises(DBAPIError):
        async with db_engine.begin() as conn:
            await conn.execute(text("DELETE FROM agent_versions WHERE id = :id"), {"id": str(version_id)})
    with pytest.raises(DBAPIError):
        async with db_engine.begin() as conn:
            await conn.execute(text("UPDATE agent_versions SET prompt_template = 'tamper' WHERE id = :id"), {"id": str(version_id)})

    async with db_engine.begin() as conn:
        await conn.execute(text("UPDATE agents SET prompt_template = 'live mutated', agent_commands = '[\"live\"]'::jsonb, deleted_at = CURRENT_TIMESTAMP WHERE id = :id"), {"id": str(agent_id)})
    async with factory() as session, session.begin():
        await set_rls_org(session, org_id)
        await set_rls_user_context(session, account_id, "admin")
        stored = await session.get(type(snapshot), snapshot.id)
        validation = await GraphValidator().validate(stored, session)
    assert validation.is_valid
    assert stored.graph_json["nodes"][0]["agent_commands"] == ["opencode run --frozen"]
    assert stored.agent_pins_json["nodes"][NODE_ID]["agent_version_id"] == str(version_id)


async def test_inline_version_pin_materialises_frozen_fields_and_pins(db_engine: AsyncEngine) -> None:
    org_id = await _seed_org(db_engine)
    account_id = await _seed_account(db_engine, org_id)
    agent_id = await _seed_agent(db_engine, org_id, account_id, kind="inline_llm")
    backend_id = await _seed_model_backend(db_engine, org_id, account_id)
    parameter_schema_id = await _seed_parameter_schema(db_engine, org_id, account_id)
    schema_id = await _seed_io_schema(db_engine, org_id, account_id)
    version_id = await _seed_agent_version(
        db_engine,
        org_id,
        agent_id,
        kind="inline_llm",
        harness=None,
        model_class=None,
        model_backend_id=backend_id,
        prompt_template="frozen inline prompt",
        agent_commands=["frozen inline command"],
        token_budget=900,
        parameter_schema_id=parameter_schema_id,
        input_schema_id=schema_id,
        input_schema_version="1.0",
        output_schema_id=schema_id,
        output_schema_version="1.0",
        schema_profile="provider-strict",
        resolved_json={"requiredEnvironmentCapabilities": [], "roleSnippets": [], "guidanceSnippets": [], "files": [], "mcpServers": []},
        required_environment_capabilities=[],
    )
    node = {
        "id": INLINE_NODE_ID,
        "node_type": "agent",
        "position": {"x": 0, "y": 0},
        "agent_id": str(agent_id),
        "agent_version_id": str(version_id),
    }
    pipeline_id = await _seed_pipeline(db_engine, org_id, account_id, [node])
    snapshot = await _mint(db_engine, org_id, account_id, pipeline_id)
    assert snapshot is not None
    snapshot_node = snapshot.graph_json["nodes"][0]
    assert snapshot_node["prompt_template"] == "frozen inline prompt"
    assert snapshot_node["model_backend_id"] == str(backend_id)
    assert snapshot_node["agent_commands"] == ["frozen inline command"]
    assert snapshot_node["token_budget"] == 900
    assert snapshot_node["parameter_schema_id"] == str(parameter_schema_id)
    assert snapshot_node["schema_profile"] == "provider-strict"
    assert snapshot_node["input_schema_pin"] == {"schema_id": str(schema_id), "schema_version": "1.0"}
    assert snapshot_node["output_schema_pin"] == {"schema_id": str(schema_id), "schema_version": "1.0"}
    assert snapshot_node["_resolved_agent_version_id"] == str(version_id)
    pin = snapshot.agent_pins_json["nodes"][INLINE_NODE_ID]
    assert pin["kind"] == "inline_llm"
    assert pin["model_id"] == "backend-model"
    assert pin["bootstrap_version_requirement"] is None
    assert snapshot.schema_pins_json == [{"schema_id": str(schema_id), "version": "1.0", "abstract_name": "abstract"}]
    assert any(entry.get("agent_version_id") == str(version_id) for entry in snapshot.model_backend_pins_json)
    assert any(entry.get("agent_version_id") == str(version_id) for entry in snapshot.prompt_pins_json)
    async with db_engine.connect() as conn:
        schema_pin_rows = (await conn.execute(text("SELECT count(*) FROM snapshot_schema_pins WHERE snapshot_id = :sid"), {"sid": str(snapshot.id)})).scalar_one()
        agent_pin_rows = (await conn.execute(text("SELECT count(*) FROM snapshot_agent_pins WHERE snapshot_id = :sid"), {"sid": str(snapshot.id)})).scalar_one()
    assert schema_pin_rows == 2
    assert agent_pin_rows == 1


async def test_mint_rejects_invalid_agent_version_pins_without_rows(db_engine: AsyncEngine, tmp_path: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(get_settings(), "model_class_registry_path", _registry(tmp_path))
    org_id = await _seed_org(db_engine)
    account_id = await _seed_account(db_engine, org_id)
    agent_id = await _seed_agent(db_engine, org_id, account_id)
    draft_id = await _seed_agent_version(db_engine, org_id, agent_id, version_no=1, status="draft")
    inline_id = await _seed_agent_version(db_engine, org_id, agent_id, version_no=2, kind="inline_llm", harness=None, model_class=None, required_environment_capabilities=[])
    profile_id = await _seed_profile(db_engine, org_id, account_id)

    draft_pipeline = await _seed_pipeline(db_engine, org_id, account_id, [_sandbox_node(draft_id)], environment_profile_id=profile_id)
    with pytest.raises(AgentVersionBindingError) as draft_exc:
        await _mint(db_engine, org_id, account_id, draft_pipeline)
    assert draft_exc.value.error_code == "agent_version_not_published"

    mismatch_pipeline = await _seed_pipeline(db_engine, org_id, account_id, [_sandbox_node(inline_id)], environment_profile_id=profile_id)
    with pytest.raises(AgentVersionBindingError) as mismatch_exc:
        await _mint(db_engine, org_id, account_id, mismatch_pipeline)
    assert mismatch_exc.value.error_code == "agent_version_kind_mismatch"

    missing_pipeline = await _seed_pipeline(db_engine, org_id, account_id, [_sandbox_node(uuid.uuid4())], environment_profile_id=profile_id)
    with pytest.raises(AgentVersionBindingError) as missing_exc:
        await _mint(db_engine, org_id, account_id, missing_pipeline)
    assert missing_exc.value.error_code == "agent_version_not_found"

    harness_id = await _seed_agent_version(db_engine, org_id, agent_id, version_no=3)
    no_profile_pipeline = await _seed_pipeline(db_engine, org_id, account_id, [_sandbox_node(harness_id)])
    with pytest.raises(AgentVersionBindingError) as profile_exc:
        await _mint(db_engine, org_id, account_id, no_profile_pipeline)
    assert profile_exc.value.error_code == "agent_version_environment_profile_missing"

    inherited_id = await _seed_agent_version(
        db_engine,
        org_id,
        agent_id,
        version_no=4,
        resolved_json={"requiredEnvironmentCapabilities": ["harness:opencodev1", "gpu"]},
        required_environment_capabilities=["harness:opencodev1"],
    )
    inherited_pipeline = await _seed_pipeline(db_engine, org_id, account_id, [_sandbox_node(inherited_id)], environment_profile_id=profile_id)
    with pytest.raises(AgentVersionBindingError) as inherited_exc:
        await _mint(db_engine, org_id, account_id, inherited_pipeline)
    assert inherited_exc.value.error_code == "agent_version_capability_mismatch"

    async with db_engine.connect() as conn:
        count = (
            await conn.execute(
                text("SELECT count(*) FROM pipeline_snapshots WHERE pipeline_id IN (:a, :b, :c, :d, :e)"),
                {
                    "a": str(draft_pipeline),
                    "b": str(mismatch_pipeline),
                    "c": str(missing_pipeline),
                    "d": str(no_profile_pipeline),
                    "e": str(inherited_pipeline),
                },
            )
        ).scalar_one()
    assert count == 0


async def test_legacy_unversioned_snapshot_has_no_agent_pins(db_engine: AsyncEngine, tmp_path: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(get_settings(), "model_class_registry_path", _registry(tmp_path))
    org_id = await _seed_org(db_engine)
    account_id = await _seed_account(db_engine, org_id)
    agent_id = await _seed_agent(db_engine, org_id, account_id, kind="inline_llm")
    pipeline_id = await _seed_pipeline(db_engine, org_id, account_id, [_sandbox_node(None, agent_id=agent_id)])
    snapshot = await _mint(db_engine, org_id, account_id, pipeline_id)
    assert snapshot is not None
    assert snapshot.agent_pins_json is None
    async with db_engine.connect() as conn:
        rows = (await conn.execute(text("SELECT count(*) FROM snapshot_agent_pins WHERE snapshot_id = :sid"), {"sid": str(snapshot.id)})).scalar_one()
    assert rows == 0


async def test_clone_copies_agent_pins_and_rollback_strips_stamp(db_engine: AsyncEngine, tmp_path: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(get_settings(), "model_class_registry_path", _registry(tmp_path))
    org_id = await _seed_org(db_engine)
    account_id = await _seed_account(db_engine, org_id)
    agent_id = await _seed_agent(db_engine, org_id, account_id)
    version_id = await _seed_agent_version(db_engine, org_id, agent_id, version_no=1)
    profile_id = await _seed_profile(db_engine, org_id, account_id)
    pipeline_id = await _seed_pipeline(db_engine, org_id, account_id, [_sandbox_node(version_id, agent_id=agent_id)], environment_profile_id=profile_id)
    source_snapshot = await _mint(db_engine, org_id, account_id, pipeline_id)
    assert source_snapshot is not None
    expected_pins = source_snapshot.agent_pins_json

    factory = async_sessionmaker(db_engine, expire_on_commit=False)
    async with factory() as session, session.begin():
        await set_rls_org(session, org_id)
        await set_rls_user_context(session, account_id, "admin")
        cloned = await clone_pipeline(session, org_id=org_id, pipeline_id=pipeline_id, account_id=account_id, org_role="admin")
        assert cloned is not None
        cloned_id = cloned.id
        await session.flush()
    async with factory() as session, session.begin():
        await set_rls_org(session, org_id)
        snapshot_row = (await session.execute(text("SELECT id, agent_pins_json FROM pipeline_snapshots WHERE pipeline_id = :pid ORDER BY snapshot_version LIMIT 1"), {"pid": str(cloned_id)})).one()
        pin_count = (await session.execute(text("SELECT count(*) FROM snapshot_agent_pins WHERE snapshot_id = :sid"), {"sid": str(snapshot_row[0])})).scalar_one()
    assert snapshot_row[1] == expected_pins
    assert pin_count == 1

    snapshot_id = uuid.uuid4()
    stamped_node = {**_sandbox_node(version_id, agent_id=agent_id), "_resolved_agent_version_id": str(version_id)}
    async with db_engine.begin() as conn:
        await conn.execute(
            text(
                "INSERT INTO pipeline_snapshots (id, pipeline_id, organisation_id, snapshot_version, account_id, graph_json, connector_bindings_json, "
                "schema_pins_json, prompt_pins_json, model_backend_pins_json, run_context_defaults, config_json, environment_profile_id) "
                "VALUES (:id, :pid, :oid, 99, :aid, CAST(:graph AS json), '[]'::json, '[]'::json, '[]'::json, '[]'::json, '{}'::json, '{}'::json, :eid)"
            ),
            {
                "id": str(snapshot_id),
                "pid": str(pipeline_id),
                "oid": str(org_id),
                "aid": str(account_id),
                "graph": json.dumps({"nodes": [stamped_node], "edges": []}),
                "eid": str(profile_id),
            },
        )
    async with factory() as session, session.begin():
        await set_rls_org(session, org_id)
        await set_rls_user_context(session, account_id, "admin")
        rolled = await rollback_to_snapshot(session, pipeline_id, snapshot_id, account_id=account_id, is_privileged=True, caller_type="rest")
        assert rolled is not None
        await session.flush()
    async with factory() as session, session.begin():
        await set_rls_org(session, org_id)
        live = (await session.execute(text("SELECT graph_nodes_json FROM pipelines WHERE id = :pid"), {"pid": str(pipeline_id)})).scalar_one()
    live_node = live[0]
    assert "_resolved_agent_version_id" not in live_node
    assert live_node["agent_version_id"] == str(version_id)


async def test_rls_isolates_snapshot_agent_pins(db_engine: AsyncEngine, app_engine: AsyncEngine, tmp_path: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(get_settings(), "model_class_registry_path", _registry(tmp_path))
    org_a = await _seed_org(db_engine)
    account_a = await _seed_account(db_engine, org_a)
    agent_a = await _seed_agent(db_engine, org_a, account_a)
    version_a = await _seed_agent_version(db_engine, org_a, agent_a, version_no=1)
    profile_a = await _seed_profile(db_engine, org_a, account_a)
    pipeline_a = await _seed_pipeline(db_engine, org_a, account_a, [_sandbox_node(version_a, agent_id=agent_a)], environment_profile_id=profile_a)
    snapshot_a = await _mint(db_engine, org_a, account_a, pipeline_a)
    assert snapshot_a is not None

    org_b = await _seed_org(db_engine)
    account_b = await _seed_account(db_engine, org_b)
    agent_b = await _seed_agent(db_engine, org_b, account_b)
    version_b = await _seed_agent_version(db_engine, org_b, agent_b, version_no=1)
    profile_b = await _seed_profile(db_engine, org_b, account_b)
    pipeline_b = await _seed_pipeline(db_engine, org_b, account_b, [_sandbox_node(version_b, agent_id=agent_b)], environment_profile_id=profile_b)
    snapshot_b = await _mint(db_engine, org_b, account_b, pipeline_b)
    assert snapshot_b is not None

    async with app_engine.begin() as conn:
        await conn.execute(text("SELECT set_config('app.organisation_id', :oid, true)"), {"oid": str(org_a)})
        seen = (await conn.execute(text("SELECT snapshot_id FROM snapshot_agent_pins"))).scalars().all()
    assert [str(row) for row in seen] == [str(snapshot_a.id)]
    async with app_engine.begin() as conn:
        await conn.execute(text("SELECT set_config('app.organisation_id', :oid, true)"), {"oid": str(org_b)})
        foreign = (await conn.execute(text("SELECT snapshot_id FROM snapshot_agent_pins WHERE snapshot_id = :sid"), {"sid": str(snapshot_a.id)})).all()
    assert not foreign


async def test_pin_model_round_trip(db_engine: AsyncEngine, tmp_path: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(get_settings(), "model_class_registry_path", _registry(tmp_path))
    org_id = await _seed_org(db_engine)
    account_id = await _seed_account(db_engine, org_id)
    agent_id = await _seed_agent(db_engine, org_id, account_id)
    version_id = await _seed_agent_version(db_engine, org_id, agent_id, version_no=1)
    profile_id = await _seed_profile(db_engine, org_id, account_id)
    pipeline_id = await _seed_pipeline(db_engine, org_id, account_id, [_sandbox_node(version_id, agent_id=agent_id)], environment_profile_id=profile_id)
    snapshot = await _mint(db_engine, org_id, account_id, pipeline_id)
    factory = async_sessionmaker(db_engine, expire_on_commit=False)
    async with factory() as session, session.begin():
        await set_rls_org(session, org_id)
        rows = (await session.execute(text("SELECT id FROM snapshot_agent_pins WHERE snapshot_id = :sid"), {"sid": str(snapshot.id)})).scalars().all()
        row = await session.get(SnapshotAgentPin, rows[0])
    assert row is not None
    assert row.agent_version_id == version_id
    assert row.snapshot_id == snapshot.id
    assert isinstance(row, SnapshotAgentPin)


async def test_graph_save_node_patch_and_snapshot_detail_routes(
    integration_client: AsyncClient,
    db_engine: AsyncEngine,
    tmp_path: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(get_settings(), "model_class_registry_path", _registry(tmp_path))
    org_id = await _seed_org(db_engine)
    account_id = await _seed_account(db_engine, org_id)
    headers = _auth_headers(org_id, account_id)
    agent_id = await _seed_agent(db_engine, org_id, account_id)
    version_id = await _seed_agent_version(db_engine, org_id, agent_id, version_no=1)
    draft_id = await _seed_agent_version(db_engine, org_id, agent_id, version_no=2, status="draft")
    profile_id = await _seed_profile(db_engine, org_id, account_id)
    pipeline_id = await _seed_pipeline(db_engine, org_id, account_id, [], environment_profile_id=profile_id)

    pinned_node = _sandbox_node(version_id, agent_id=agent_id)
    put = await integration_client.put(
        f"/api/v1/pipelines/{pipeline_id}/graph",
        json={"nodes": [pinned_node], "edges": []},
        headers=headers,
        timeout=30.0,
    )
    assert put.status_code == 200, put.text
    got = await integration_client.get(f"/api/v1/pipelines/{pipeline_id}/graph", headers=headers, timeout=30.0)
    assert got.status_code == 200, got.text
    assert got.json()["nodes"][0]["agent_version_id"] == str(version_id)

    draft_node = _sandbox_node(draft_id, agent_id=agent_id)
    rejected = await integration_client.put(
        f"/api/v1/pipelines/{pipeline_id}/graph",
        json={"nodes": [draft_node], "edges": []},
        headers=headers,
        timeout=30.0,
    )
    assert rejected.status_code == 422, rejected.text
    assert "agent_version_not_published" in rejected.text

    patched = await integration_client.patch(
        f"/api/v1/pipelines/{pipeline_id}/graph/nodes/{NODE_ID}",
        json={"agent_version_id": None},
        headers=headers,
        timeout=30.0,
    )
    assert patched.status_code == 200, patched.text
    cleared = await integration_client.get(f"/api/v1/pipelines/{pipeline_id}/graph", headers=headers, timeout=30.0)
    assert cleared.status_code == 200, cleared.text
    assert cleared.json()["nodes"][0].get("agent_version_id") is None

    patched_set = await integration_client.patch(
        f"/api/v1/pipelines/{pipeline_id}/graph/nodes/{NODE_ID}",
        json={"agent_version_id": str(version_id)},
        headers=headers,
        timeout=30.0,
    )
    assert patched_set.status_code == 200, patched_set.text

    snapshot = await _mint(db_engine, org_id, account_id, pipeline_id)
    assert snapshot is not None
    detail = await integration_client.get(
        f"/api/v1/pipelines/{pipeline_id}/snapshots/{snapshot.id}",
        headers=headers,
        timeout=30.0,
    )
    assert detail.status_code == 200, detail.text
    body = detail.json()
    assert body["agent_pins_json"]["nodes"][NODE_ID]["agent_version_id"] == str(version_id)


async def test_save_as_composite_rejects_invalid_agent_version(
    integration_client: AsyncClient,
    db_engine: AsyncEngine,
) -> None:
    org_id = await _seed_org(db_engine)
    account_id = await _seed_account(db_engine, org_id)
    headers = _auth_headers(org_id, account_id)
    agent_id = await _seed_agent(db_engine, org_id, account_id)
    draft_id = await _seed_agent_version(db_engine, org_id, agent_id, version_no=1, status="draft")
    archived_id = await _seed_agent_version(db_engine, org_id, agent_id, version_no=2, status="archived")
    for version_id in (draft_id, archived_id):
        pipeline_id = await _seed_pipeline(db_engine, org_id, account_id, [_sandbox_node(version_id)])
        resp = await integration_client.post(
            f"/api/v1/pipelines/{pipeline_id}/save-as-composite",
            json={"name": "Pinned Invalid Composite", "selected_node_ids": [NODE_ID]},
            headers=headers,
            timeout=30.0,
        )
        assert resp.status_code == 422, resp.text
        assert "agent_version_not_published" in resp.text


async def test_legacy_snapshot_detail_agent_pins_null(
    integration_client: AsyncClient,
    db_engine: AsyncEngine,
    tmp_path: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(get_settings(), "model_class_registry_path", _registry(tmp_path))
    org_id = await _seed_org(db_engine)
    account_id = await _seed_account(db_engine, org_id)
    headers = _auth_headers(org_id, account_id)
    agent_id = await _seed_agent(db_engine, org_id, account_id, kind="inline_llm")
    pipeline_id = await _seed_pipeline(db_engine, org_id, account_id, [_sandbox_node(None, agent_id=agent_id)])
    snapshot = await _mint(db_engine, org_id, account_id, pipeline_id)
    assert snapshot is not None
    detail = await integration_client.get(
        f"/api/v1/pipelines/{pipeline_id}/snapshots/{snapshot.id}",
        headers=headers,
        timeout=30.0,
    )
    assert detail.status_code == 200, detail.text
    assert detail.json()["agent_pins_json"] is None


async def test_from_template_rejects_invalid_agent_version_pins(
    integration_client: AsyncClient,
    db_engine: AsyncEngine,
) -> None:
    from farna.db.models.library_primitive import LibraryPrimitive

    org_id = await _seed_org(db_engine)
    account_id = await _seed_account(db_engine, org_id)
    headers = _auth_headers(org_id, account_id)
    agent_id = await _seed_agent(db_engine, org_id, account_id)
    draft_id = await _seed_agent_version(db_engine, org_id, agent_id, version_no=1, status="draft")
    archived_id = await _seed_agent_version(db_engine, org_id, agent_id, version_no=2, status="archived")
    harness_id = await _seed_agent_version(db_engine, org_id, agent_id, version_no=3)
    inline_id = await _seed_agent_version(
        db_engine,
        org_id,
        agent_id,
        version_no=4,
        kind="inline_llm",
        harness=None,
        model_class=None,
        resolved_json={"requiredEnvironmentCapabilities": []},
        required_environment_capabilities=[],
    )

    org_b = await _seed_org(db_engine)
    account_b = await _seed_account(db_engine, org_b)
    agent_b = await _seed_agent(db_engine, org_b, account_b)
    foreign_id = await _seed_agent_version(db_engine, org_b, agent_b, version_no=1)

    cases = [
        {"id": NODE_ID, "node_type": "sandbox_agent", "position": {"x": 0, "y": 0}, "template_id": "opencode", "agent_prompt": "do work", "agent_commands": ["opencode run"], "agent_version_id": str(draft_id)},
        {"id": NODE_ID, "node_type": "sandbox_agent", "position": {"x": 0, "y": 0}, "template_id": "opencode", "agent_prompt": "do work", "agent_commands": ["opencode run"], "agent_version_id": str(archived_id)},
        {"id": NODE_ID, "node_type": "sandbox_agent", "position": {"x": 0, "y": 0}, "template_id": "opencode", "agent_prompt": "do work", "agent_commands": ["opencode run"], "agent_version_id": str(foreign_id)},
        {"id": NODE_ID, "node_type": "sandbox_agent", "position": {"x": 0, "y": 0}, "template_id": "opencode", "agent_prompt": "do work", "agent_commands": ["opencode run"], "agent_version_id": str(uuid.uuid4())},
        {"id": NODE_ID, "node_type": "sandbox_agent", "position": {"x": 0, "y": 0}, "template_id": "opencode", "agent_prompt": "do work", "agent_commands": ["opencode run"], "agent_version_id": str(inline_id)},
        {"id": NODE_ID, "node_type": "agent", "position": {"x": 0, "y": 0}, "agent_id": str(agent_id), "agent_version_id": str(harness_id)},
        {"id": NODE_ID, "node_type": "manual", "position": {"x": 0, "y": 0}, "label": "m", "output_schema_json": {"type": "object"}, "agent_version_id": str(harness_id)},
    ]
    factory = async_sessionmaker(db_engine, expire_on_commit=False)
    for index, node in enumerate(cases):
        primitive_id = uuid.uuid4()
        async with factory() as session:
            primitive = LibraryPrimitive(
                id=primitive_id,
                organisation_id=org_id,
                source="local",
                primitive_type="pipeline_template",
                name=f"Pinned Template {index}",
                slug=f"pinned-template-{primitive_id.hex}",
                author="pins-test",
                version="1.0.0",
                content_json={"agents": [], "graph_nodes": [node], "edges": []},
                account_id=account_id,
            )
            session.add(primitive)
            await session.commit()
        resp = await integration_client.post(f"/api/v1/pipelines/from-template/{primitive_id}", headers=headers, timeout=30.0)
        assert resp.status_code == 422, resp.text
        assert "agent_version" in resp.text
