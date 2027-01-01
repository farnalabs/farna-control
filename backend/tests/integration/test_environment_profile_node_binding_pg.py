"""FAR-3512 real-Postgres integration coverage for per-node environment-profile binding.

Proves the contracts unit doubles cannot:
- migration 0388 added the nullable JSONB pin column and snapshot mint writes it;
- the shared team-blind guard reads a team-private profile owned by another team
  under real RLS (template validation accepts it; pipeline team mismatch refuses it);
- pipeline clone copies the pins and rollback strips server-only node stamps;
- the composed snapshot -> node pin -> dispatch path refuses a changed profile
  with EnvironmentProfilePinMismatchError;
- the REST run route converts mint-time EnvironmentProfileBindingError to a typed
  422 and leaves no snapshot or run row (missing/deleted/team-mismatch/flag-off).
"""

from __future__ import annotations

import json
import uuid
from typing import Any
from unittest.mock import AsyncMock

import pytest
from fastapi import HTTPException
from httpx import AsyncClient
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine, async_sessionmaker

from farna.api.routes.composite_templates import _validate_sub_graph_environment_profiles
from farna.api.routes.pipelines import PipelineGraphNode, _validate_node_environment_profile_bindings
from farna.auth.jwt import create_access_token
from farna.core.bundled_runner.runner_dispatch import EnvironmentProfilePinMismatchError
from farna.core.environment_profile_pinning import (
    ENVIRONMENT_PROFILE_PIN_MISMATCH,
    NodeProfileBindingContext,
    canonical_profile_runtime_digest,
    reset_node_profile_binding_context,
    set_node_profile_binding_context,
)
from farna.core.feature_flags import NODE_ENVIRONMENT_PROFILE_BINDING_FLAG, get_registry
from farna.db.crud.environment_profile import create_environment_profile, get_environment_profile
from farna.db.crud.pipeline import clone_pipeline
from farna.db.crud.pipeline_snapshot import create_snapshot_from_live_graph
from farna.db.crud.pipeline_snapshot_versioning import rollback_to_snapshot
from farna.db.rls import set_rls_org, set_rls_user_context
from tests.integration._workspace import ensure_workspace_id

pytestmark = pytest.mark.integration

_VALID_32 = "a" * 32


def _auth_headers(org_id: uuid.UUID, account_id: uuid.UUID, role: str = "admin") -> dict[str, str]:
    token = create_access_token(
        subject=f"user-{account_id.hex[:8]}",
        secret_key=_VALID_32,
        organisation_id=str(org_id),
        account_id=str(account_id),
        org_role=role,
        client_kind="browser",
    )
    return {"Authorization": f"Bearer {token}"}


@pytest.fixture(autouse=True)
def _reset_flag_override() -> Any:
    get_registry().clear_override(NODE_ENVIRONMENT_PROFILE_BINDING_FLAG)
    yield
    get_registry().clear_override(NODE_ENVIRONMENT_PROFILE_BINDING_FLAG)
    set_node_profile_binding_context(None)


async def _seed_org(db_engine: AsyncEngine, *, flag_enabled: bool | None = None) -> uuid.UUID:
    org_id = uuid.uuid4()
    settings: dict[str, Any] = {}
    if flag_enabled is not None:
        settings["feature_overrides"] = {NODE_ENVIRONMENT_PROFILE_BINDING_FLAG: flag_enabled}
    async with db_engine.begin() as conn:
        await conn.execute(
            text("INSERT INTO organisations (id, name, slug, settings_json) VALUES (:id, :name, :slug, CAST(:settings AS json))"),
            {
                "id": str(org_id),
                "name": f"node-binding-{org_id.hex[:6]}",
                "slug": f"node-binding-{org_id.hex[:8]}",
                "settings": json.dumps(settings),
            },
        )
    return org_id


async def _seed_account(db_engine: AsyncEngine, org_id: uuid.UUID, *, role: str = "admin") -> uuid.UUID:
    account_id = uuid.uuid4()
    async with db_engine.begin() as conn:
        await conn.execute(
            text("INSERT INTO accounts (id, email, display_name, password_hash, auth_provider, active) VALUES (:id, :email, :name, 'hash', 'local', true)"),
            {"id": str(account_id), "email": f"node-binding-{account_id.hex[:10]}@example.com", "name": f"node-binding {account_id.hex[:6]}"},
        )
        await conn.execute(
            text("INSERT INTO org_memberships (id, account_id, organisation_id, role) VALUES (:mid, :aid, :oid, :role)"),
            {"mid": str(uuid.uuid4()), "aid": str(account_id), "oid": str(org_id), "role": role},
        )
    return account_id


async def _seed_team(db_engine: AsyncEngine, org_id: uuid.UUID, owner_id: uuid.UUID, label: str) -> uuid.UUID:
    from farna.db.crud.team import create_team

    factory = async_sessionmaker(db_engine, expire_on_commit=False)
    async with factory() as session, session.begin():
        await session.execute(text("SELECT set_config('app.organisation_id', :oid, true)"), {"oid": str(org_id)})
        team = await create_team(session, org_id=org_id, name=f"nb-{label}-{uuid.uuid4().hex[:6]}", account_id=owner_id)
        return team.id


async def _seed_profile(
    db_engine: AsyncEngine,
    org_id: uuid.UUID,
    account_id: uuid.UUID,
    *,
    visibility: str = "org",
    owner_team_id: uuid.UUID | None = None,
    provider_type: str = "e2b",
) -> uuid.UUID:
    factory = async_sessionmaker(db_engine, expire_on_commit=False)
    async with factory() as session, session.begin():
        await session.execute(text("SELECT set_config('app.organisation_id', :oid, true)"), {"oid": str(org_id)})
        profile = await create_environment_profile(
            session,
            workspace_id=await ensure_workspace_id(session, org_id),
            org_id=org_id,
            name=f"nb-profile-{uuid.uuid4().hex[:8]}",
            account_id=account_id,
            provider_type=provider_type,
            image_ref="python:3.12-slim",
            visibility=visibility,
            owner_team_id=owner_team_id,
        )
        return profile.id


async def _seed_pipeline(
    db_engine: AsyncEngine,
    org_id: uuid.UUID,
    account_id: uuid.UUID,
    nodes: list[dict[str, Any]],
    *,
    owner_team_id: uuid.UUID | None = None,
    visibility: str = "org",
    environment_profile_id: uuid.UUID | None = None,
) -> uuid.UUID:
    pipeline_id = uuid.uuid4()
    async with db_engine.begin() as conn:
        await conn.execute(
            text(
                "INSERT INTO pipelines (id, organisation_id, name, account_id, max_concurrent_runs, lock_wait_timeout_seconds, "
                "node_timeout_seconds, run_context_defaults, graph_nodes_json, default_autonomy_level, visibility, owner_team_i"
                "d, environment_profile_id, workspace_id) VALUES (:id, :oid, :name, :aid, 10, 30, 300, '{}'::json, CAST(:graph "
                "AS json), 'manual_approval', :vis, :tid, :eid, test_default_workspace(:oid))"
            ),
            {
                "id": str(pipeline_id),
                "oid": str(org_id),
                "aid": str(account_id),
                "name": f"nb-pipeline-{pipeline_id.hex[:8]}",
                "graph": json.dumps(nodes),
                "vis": visibility,
                "tid": str(owner_team_id) if owner_team_id else None,
                "eid": str(environment_profile_id) if environment_profile_id else None,
            },
        )
    return pipeline_id


def _sandbox_node(profile_id: uuid.UUID | str, node_id: str = "11111111-1111-1111-1111-111111111111") -> dict[str, Any]:
    return {
        "id": node_id,
        "node_type": "sandbox_agent",
        "position": {"x": 0, "y": 0},
        "template_id": "opencode",
        "agent_prompt": "do work",
        "agent_commands": ["opencode run --auto"],
        "environment_profile_id": str(profile_id),
    }


async def _count_pipeline_rows(db_engine: AsyncEngine, table: str, pipeline_id: uuid.UUID) -> int:
    sql = {
        "pipeline_snapshots": "SELECT count(*) FROM pipeline_snapshots WHERE pipeline_id = :id",
        "runs": "SELECT count(*) FROM runs WHERE pipeline_id = :id",
    }[table]
    async with db_engine.connect() as conn:
        return int((await conn.execute(text(sql), {"id": str(pipeline_id)})).scalar_one())


async def _count_org_rows(db_engine: AsyncEngine, table: str, org_id: uuid.UUID) -> int:
    sql = {
        "pipelines": "SELECT count(*) FROM pipelines WHERE organisation_id = :id",
        "composite_templates": "SELECT count(*) FROM composite_templates WHERE organisation_id = :id",
    }[table]
    async with db_engine.connect() as conn:
        return int((await conn.execute(text(sql), {"id": str(org_id)})).scalar_one())


async def test_migration_pin_column_and_snapshot_mint_writes_pins(db_engine: AsyncEngine, migrated_db_url: str) -> None:
    org_id = await _seed_org(db_engine, flag_enabled=True)
    account_id = await _seed_account(db_engine, org_id)
    profile_id = await _seed_profile(db_engine, org_id, account_id)
    pipeline_id = await _seed_pipeline(db_engine, org_id, account_id, [_sandbox_node(profile_id)])

    async with db_engine.connect() as conn:
        column_type = (await conn.execute(text("SELECT data_type FROM information_schema.columns WHERE table_name = 'pipeline_snapshots' AND column_name = 'environment_profile_pins_json'"))).scalar_one_or_none()
    assert column_type == "jsonb"

    factory = async_sessionmaker(db_engine, expire_on_commit=False)
    async with factory() as session, session.begin():
        await set_rls_org(session, org_id)
        await set_rls_user_context(session, account_id, "admin")
        snapshot = await create_snapshot_from_live_graph(session, pipeline_id=pipeline_id, account_id=account_id)
    assert snapshot is not None
    assert snapshot.environment_profile_pins_json is not None
    pin = snapshot.environment_profile_pins_json["leaves"]["11111111-1111-1111-1111-111111111111"]
    assert pin["effective_profile_id"] == str(profile_id)
    assert pin["scope_source"] == "node"
    assert pin["profile_runtime_digest"]
    node = snapshot.graph_json["nodes"][0]
    assert node["_resolved_environment_profile_id"] == str(profile_id)
    assert "_environment_profile_scope_source" not in node

    async with factory() as session, session.begin():
        await set_rls_org(session, org_id)
        await set_rls_user_context(session, account_id, "admin")
        await session.execute(text("DELETE FROM pipeline_snapshots WHERE pipeline_id = :pid"), {"pid": str(pipeline_id)})


async def test_rls_team_blind_template_validation_and_pipeline_mismatch(db_engine: AsyncEngine, app_engine: AsyncEngine) -> None:
    org_id = await _seed_org(db_engine, flag_enabled=True)
    account_a = await _seed_account(db_engine, org_id, role="operator")
    account_b = await _seed_account(db_engine, org_id, role="operator")
    team_a = await _seed_team(db_engine, org_id, account_a, "a")
    team_b = await _seed_team(db_engine, org_id, account_b, "b")
    profile_id = await _seed_profile(db_engine, org_id, account_a, visibility="team", owner_team_id=team_a)

    factory = async_sessionmaker(app_engine, expire_on_commit=False)
    async with factory() as session, session.begin():
        await set_rls_org(session, org_id)
        await set_rls_user_context(session, account_b, "operator")
        # Premise: the caller's plain RLS context cannot see team A's profile.
        plain = (await session.execute(text("SELECT id FROM environment_profiles WHERE id = :pid"), {"pid": str(profile_id)})).scalar_one_or_none()
        assert plain is None
        # Template validation is team-blind: it sees team A's private profile
        # and refuses it with the typed mismatch for org-wide templates.
        with pytest.raises(HTTPException) as template_exc_info:
            await _validate_sub_graph_environment_profiles(
                session,
                org_id=org_id,
                graph={"nodes": [{"id": "n1", "node_type": "sandbox_agent", "environment_profile_id": str(profile_id)}]},
            )
        assert "environment_profile_team_mismatch" in str(template_exc_info.value.detail)
        # Pipeline writer sees the foreign team-private profile and refuses with the typed mismatch.
        with pytest.raises(HTTPException) as exc_info:
            await _validate_node_environment_profile_bindings(
                session,
                [{"id": "n1", "node_type": "sandbox_agent", "environment_profile_id": str(profile_id)}],
                org_id,
                team_b,
            )
        assert "environment_profile_team_mismatch" in str(exc_info.value.detail)


async def test_clone_preserves_pins_and_rollback_strips_internal_stamps(db_engine: AsyncEngine) -> None:
    org_id = await _seed_org(db_engine, flag_enabled=True)
    account_id = await _seed_account(db_engine, org_id)
    profile_id = await _seed_profile(db_engine, org_id, account_id)
    node_id = "11111111-1111-1111-1111-111111111111"
    pipeline_id = await _seed_pipeline(db_engine, org_id, account_id, [_sandbox_node(profile_id, node_id)])

    factory = async_sessionmaker(db_engine, expire_on_commit=False)
    async with factory() as session, session.begin():
        await set_rls_org(session, org_id)
        await set_rls_user_context(session, account_id, "admin")
        source_snapshot = await create_snapshot_from_live_graph(session, pipeline_id=pipeline_id, account_id=account_id)
    assert source_snapshot is not None
    expected_pins = source_snapshot.environment_profile_pins_json
    assert expected_pins is not None

    async with factory() as session, session.begin():
        await set_rls_org(session, org_id)
        await set_rls_user_context(session, account_id, "admin")
        cloned = await clone_pipeline(session, org_id=org_id, pipeline_id=pipeline_id, account_id=account_id, org_role="admin")
        assert cloned is not None
        cloned_id = cloned.id
        await session.flush()
    async with factory() as session, session.begin():
        await set_rls_org(session, org_id)
        row = (
            await session.execute(
                text("SELECT environment_profile_pins_json FROM pipeline_snapshots WHERE pipeline_id = :pid ORDER BY snapshot_version LIMIT 1"),
                {"pid": str(cloned_id)},
            )
        ).scalar_one()
    assert row == expected_pins

    # Rollback a snapshot whose graph nodes carry server-only environment stamps.
    snapshot_id = uuid.uuid4()
    stamped_node = {**_sandbox_node(profile_id, node_id), "_resolved_environment_profile_id": str(profile_id), "_environment_profile_scope_source": "node"}
    async with db_engine.begin() as conn:
        await conn.execute(
            text(
                "INSERT INTO pipeline_snapshots (id, pipeline_id, organisation_id, snapshot_version, account_id, graph_json, "
                "connector_bindings_json, schema_pins_json, prompt_pins_json, model_backend_pins_json, run_context_defaults, config_json) "
                "VALUES (:id, :pid, :oid, 99, :aid, CAST(:graph AS json), '[]'::json, '[]'::json, '[]'::json, '[]'::json, '{}'::json, '{}'::json)"
            ),
            {"id": str(snapshot_id), "pid": str(pipeline_id), "oid": str(org_id), "aid": str(account_id), "graph": json.dumps({"nodes": [stamped_node], "edges": []})},
        )
    async with factory() as session, session.begin():
        await set_rls_org(session, org_id)
        await set_rls_user_context(session, account_id, "admin")
        took = await rollback_to_snapshot(
            session,
            pipeline_id,
            snapshot_id,
            account_id=account_id,
            is_privileged=True,
            caller_type="rest",
        )
        assert took is not None
        await session.flush()
    async with factory() as session, session.begin():
        await set_rls_org(session, org_id)
        live = (await session.execute(text("SELECT graph_nodes_json FROM pipelines WHERE id = :pid"), {"pid": str(pipeline_id)})).scalar_one()
    live_node = live[0]
    assert "_resolved_environment_profile_id" not in live_node
    assert "_environment_profile_scope_source" not in live_node
    parsed = PipelineGraphNode.model_validate(live_node)
    assert str(parsed.id) == node_id


async def test_requested_dispatch_pin_mismatch_after_profile_change(db_engine: AsyncEngine, app_engine: AsyncEngine) -> None:
    from farna.core.pipeline_engine import node_runner
    from farna.db.crud.environment_profile import update_environment_profile

    org_id = await _seed_org(db_engine, flag_enabled=True)
    account_id = await _seed_account(db_engine, org_id)
    profile_id = await _seed_profile(db_engine, org_id, account_id)
    pipeline_id = await _seed_pipeline(db_engine, org_id, account_id, [_sandbox_node(profile_id)])

    factory = async_sessionmaker(db_engine, expire_on_commit=False)
    async with factory() as session, session.begin():
        await set_rls_org(session, org_id)
        await set_rls_user_context(session, account_id, "admin")
        snapshot = await create_snapshot_from_live_graph(session, pipeline_id=pipeline_id, account_id=account_id)
        profile_orm = await get_environment_profile(session, profile_id)
    assert snapshot is not None
    assert profile_orm is not None
    pin = snapshot.environment_profile_pins_json["leaves"]["11111111-1111-1111-1111-111111111111"]
    assert pin["profile_runtime_digest"] == canonical_profile_runtime_digest(profile_orm)

    app_factory = async_sessionmaker(app_engine, expire_on_commit=False)
    node_runner.set_conformance_ctx(app_factory, org_id, profile_id, pipeline_id, [], False)
    token = set_node_profile_binding_context(
        NodeProfileBindingContext(
            node_id="11111111-1111-1111-1111-111111111111",
            effective_profile_id=str(profile_id),
            scope_source=pin["scope_source"],
            pinned_digest=pin["profile_runtime_digest"],
            has_pin=True,
        )
    )
    try:
        # Mutate a runtime-relevant profile field after mint.
        async with factory() as session, session.begin():
            await set_rls_org(session, org_id)
            await set_rls_user_context(session, account_id, "admin")
            await update_environment_profile(session, profile_id, {"image_ref": "python:3.12-bullseye"})
        with pytest.raises(EnvironmentProfilePinMismatchError) as exc_info:
            await node_runner._resolve_sandbox_dispatch_route_for_run({"_org_id": str(org_id), "_pipeline_id": str(pipeline_id)}, app_factory)
        assert exc_info.value.error_code == ENVIRONMENT_PROFILE_PIN_MISMATCH
        assert exc_info.value.node_id == "11111111-1111-1111-1111-111111111111"
    finally:
        reset_node_profile_binding_context(token)
        node_runner._conformance_ctx_cv.set(None)


async def test_rest_trigger_binding_errors_are_typed_422_without_rows(
    integration_client: AsyncClient,
    db_engine: AsyncEngine,
) -> None:
    org_id = await _seed_org(db_engine, flag_enabled=True)
    account_id = await _seed_account(db_engine, org_id)
    team_a = await _seed_team(db_engine, org_id, account_id, "a")
    team_b = await _seed_team(db_engine, org_id, account_id, "b")
    headers = _auth_headers(org_id, account_id)

    org_profile = await _seed_profile(db_engine, org_id, account_id)
    missing_pipeline = await _seed_pipeline(db_engine, org_id, account_id, [_sandbox_node(uuid.uuid4())])
    deleted_profile = await _seed_profile(db_engine, org_id, account_id)
    async with db_engine.begin() as conn:
        await conn.execute(text("UPDATE environment_profiles SET deleted_at = CURRENT_TIMESTAMP WHERE id = :pid"), {"pid": str(deleted_profile)})
    deleted_pipeline = await _seed_pipeline(db_engine, org_id, account_id, [_sandbox_node(deleted_profile)])
    team_profile = await _seed_profile(db_engine, org_id, account_id, visibility="team", owner_team_id=team_a)
    mismatch_pipeline = await _seed_pipeline(db_engine, org_id, account_id, [_sandbox_node(team_profile)], owner_team_id=team_b)
    valid_profile = await _seed_profile(db_engine, org_id, account_id)
    flag_off_pipeline = await _seed_pipeline(db_engine, org_id, account_id, [_sandbox_node(valid_profile)])

    for pipeline_id, code in (
        (missing_pipeline, "node_environment_profile_invalid"),
        (deleted_pipeline, "node_environment_profile_invalid"),
        (mismatch_pipeline, "team-private"),
    ):
        resp = await integration_client.post("/api/v1/runs", json={"pipeline_id": str(pipeline_id)}, headers=headers)
        assert resp.status_code == 422, resp.text
        assert code in resp.json()["detail"]
        assert await _count_pipeline_rows(db_engine, "pipeline_snapshots", pipeline_id) == 0
        assert await _count_pipeline_rows(db_engine, "runs", pipeline_id) == 0

    # Flag rollout OFF: a valid profile binding is refused at mint (422), no rows.
    async with db_engine.begin() as conn:
        await conn.execute(
            text("UPDATE organisations SET settings_json = CAST(:settings AS json) WHERE id = :oid"),
            {"settings": json.dumps({"feature_overrides": {NODE_ENVIRONMENT_PROFILE_BINDING_FLAG: False}}), "oid": str(org_id)},
        )
    resp = await integration_client.post("/api/v1/runs", json={"pipeline_id": str(flag_off_pipeline)}, headers=headers)
    assert resp.status_code == 422, resp.text
    assert "node_environment_profile_binding" in resp.json()["detail"]
    assert await _count_pipeline_rows(db_engine, "pipeline_snapshots", flag_off_pipeline) == 0
    assert await _count_pipeline_rows(db_engine, "runs", flag_off_pipeline) == 0
    assert org_profile is not None


async def _seed_template_primitive(
    db_engine: AsyncEngine,
    org_id: uuid.UUID,
    account_id: uuid.UUID,
    *,
    node: dict[str, Any],
    name: str,
) -> uuid.UUID:
    from farna.db.models.library_primitive import LibraryPrimitive

    factory = async_sessionmaker(db_engine, expire_on_commit=False)
    async with factory() as session:
        primitive = LibraryPrimitive(
            organisation_id=org_id,
            source="local",
            primitive_type="pipeline_template",
            name=name,
            slug=f"nb-template-{uuid.uuid4().hex}",
            author="node-binding-test",
            version="1.0.0",
            content_json={"agents": [], "graph_nodes": [node], "edges": []},
            account_id=account_id,
        )
        session.add(primitive)
        await session.commit()
        return primitive.id


async def test_template_library_and_save_as_composite_writers_validate_bindings(
    integration_client: AsyncClient,
    db_engine: AsyncEngine,
) -> None:
    org_id = await _seed_org(db_engine, flag_enabled=True)
    account_id = await _seed_account(db_engine, org_id)
    profile_id = await _seed_profile(db_engine, org_id, account_id)
    headers = _auth_headers(org_id, account_id)
    node = _sandbox_node(profile_id)

    template_id = await _seed_template_primitive(db_engine, org_id, account_id, node=node, name="NB Template")
    resp = await integration_client.post(f"/api/v1/pipelines/from-template/{template_id}", headers=headers)
    assert resp.status_code == 201, resp.text
    pipeline_id = resp.json()["pipeline_id"]
    async with db_engine.connect() as conn:
        live_nodes = (await conn.execute(text("SELECT graph_nodes_json FROM pipelines WHERE id = :pid"), {"pid": str(pipeline_id)})).scalar_one()
    selected_node_id = live_nodes[0]["id"]

    # The library writer (library.py) also validates through the shared helper.
    resp = await integration_client.post(
        f"/api/v1/libraries/{template_id}/create-pipeline",
        json={"name": "NB Library Pipeline"},
        headers=headers,
    )
    assert resp.status_code == 201, resp.text

    # save-as-composite validates node bindings and writes the template.
    resp = await integration_client.post(
        f"/api/v1/pipelines/{pipeline_id}/save-as-composite",
        json={"name": "NB Composite", "selected_node_ids": [selected_node_id]},
        headers=headers,
    )
    assert resp.status_code == 201, resp.text

    # With the flag OFF all three writers refuse the same graph, and no new
    # pipeline / composite rows persist.
    async with db_engine.begin() as conn:
        await conn.execute(
            text("UPDATE organisations SET settings_json = CAST(:settings AS json) WHERE id = :oid"),
            {"settings": json.dumps({"feature_overrides": {NODE_ENVIRONMENT_PROFILE_BINDING_FLAG: False}}), "oid": str(org_id)},
        )
    before_pipelines = await _count_org_rows(db_engine, "pipelines", org_id)
    before_templates = await _count_org_rows(db_engine, "composite_templates", org_id)

    resp = await integration_client.post(f"/api/v1/pipelines/from-template/{template_id}", headers=headers)
    assert resp.status_code == 422, resp.text
    resp = await integration_client.post(
        f"/api/v1/libraries/{template_id}/create-pipeline",
        json={"name": "NB Library Refused"},
        headers=headers,
    )
    assert resp.status_code == 422, resp.text
    resp = await integration_client.post(
        f"/api/v1/pipelines/{pipeline_id}/save-as-composite",
        json={"name": "NB Composite Refused", "selected_node_ids": [selected_node_id]},
        headers=headers,
    )
    assert resp.status_code == 422, resp.text
    assert await _count_org_rows(db_engine, "pipelines", org_id) == before_pipelines
    assert await _count_org_rows(db_engine, "composite_templates", org_id) == before_templates


async def test_team_private_profile_on_team_owned_pipeline_mints_for_non_member_operator(
    integration_client: AsyncClient,
    db_engine: AsyncEngine,
    app_engine: AsyncEngine,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """FAR-3512 review round 3: the mint lookup is team-blind, so a non-member
    operator triggering an org-visible pipeline owned by team A can use team A's
    team-private profile (the explicit owner-team match still passes)."""
    org_id = await _seed_org(db_engine, flag_enabled=True)
    owner_account = await _seed_account(db_engine, org_id, role="operator")
    operator_account = await _seed_account(db_engine, org_id, role="operator")
    team_a = await _seed_team(db_engine, org_id, owner_account, "a")
    profile_id = await _seed_profile(db_engine, org_id, owner_account, visibility="team", owner_team_id=team_a, provider_type="local")
    default_profile_id = await _seed_profile(db_engine, org_id, owner_account, provider_type="local")
    pipeline_id = await _seed_pipeline(
        db_engine,
        org_id,
        owner_account,
        [_sandbox_node(profile_id)],
        owner_team_id=team_a,
        visibility="org",
        environment_profile_id=default_profile_id,
    )
    # Confirm the caller's own team context cannot see the profile.
    app_factory = async_sessionmaker(app_engine, expire_on_commit=False)
    async with app_factory() as session, session.begin():
        await set_rls_org(session, org_id)
        await set_rls_user_context(session, operator_account, "operator")
        visible = (
            await session.execute(
                text("SELECT id FROM environment_profiles WHERE id = :pid"),
                {"pid": str(profile_id)},
            )
        ).scalar_one_or_none()
    assert visible is None

    monkeypatch.setattr("farna.api.routes.runs.dispatch_run", AsyncMock())
    resp = await integration_client.post(
        "/api/v1/runs",
        json={"pipeline_id": str(pipeline_id)},
        headers=_auth_headers(org_id, operator_account, role="operator"),
    )
    assert resp.status_code == 202, resp.text
    run_id = resp.json()["run_id"]
    async with db_engine.connect() as conn:
        pins = (
            await conn.execute(
                text("SELECT ps.environment_profile_pins_json FROM pipeline_snapshots ps JOIN runs r ON r.snapshot_id = ps.id WHERE r.id = :rid"),
                {"rid": run_id},
            )
        ).scalar_one()
    leaf_pin = pins["leaves"]["11111111-1111-1111-1111-111111111111"]
    assert leaf_pin["effective_profile_id"] == str(profile_id)
    assert leaf_pin["scope_source"] == "node"
    assert leaf_pin["profile_runtime_digest"]


async def test_archived_pipeline_resolves_owner_team_for_team_private_profile_validation(
    db_engine: AsyncEngine,
    app_engine: AsyncEngine,
) -> None:
    """FAR-3512 review round 4: an archived (soft-deleted) pipeline's recorded
    owner team still resolves for in-flight validation of a team-private
    profile, even when the validating caller is not a member of that team."""
    from farna.core.graph_validator import GraphValidator, ValidationResult

    org_id = await _seed_org(db_engine, flag_enabled=True)
    owner_account = await _seed_account(db_engine, org_id, role="operator")
    operator_account = await _seed_account(db_engine, org_id, role="operator")
    team_a = await _seed_team(db_engine, org_id, owner_account, "a")
    profile_id = await _seed_profile(db_engine, org_id, owner_account, visibility="team", owner_team_id=team_a, provider_type="local")
    pipeline_id = await _seed_pipeline(
        db_engine,
        org_id,
        owner_account,
        [_sandbox_node(profile_id)],
        owner_team_id=team_a,
        visibility="org",
    )
    async with db_engine.begin() as conn:
        await conn.execute(
            text("UPDATE pipelines SET deleted_at = CURRENT_TIMESTAMP WHERE id = :pid"),
            {"pid": str(pipeline_id)},
        )

    app_factory = async_sessionmaker(app_engine, expire_on_commit=False)
    async with app_factory() as session, session.begin():
        await set_rls_org(session, org_id)
        await set_rls_user_context(session, operator_account, "operator")
        result = ValidationResult()
        await GraphValidator()._check_environment_capabilities(
            None,
            {"nodes": [_sandbox_node(profile_id)]},
            session,
            result,
            pipeline_id=pipeline_id,
            org_id=org_id,
        )
    codes = {issue.code for issue in result.issues}
    assert "ENVIRONMENT_PROFILE_TEAM_MISMATCH" not in codes
    assert "ENV_PROFILE_NOT_FOUND" not in codes
    assert result.is_valid


async def test_graph_save_rejects_team_private_profile_inside_composite_template(
    integration_client: AsyncClient,
    db_engine: AsyncEngine,
) -> None:
    """FAR-3512 review round 5: saving a team-B pipeline graph referencing a
    template whose leaf binds team A's team-private profile is a 422 at save."""
    org_id = await _seed_org(db_engine, flag_enabled=True)
    account_id = await _seed_account(db_engine, org_id)
    team_a = await _seed_team(db_engine, org_id, account_id, "a")
    team_b = await _seed_team(db_engine, org_id, account_id, "b")
    profile_id = await _seed_profile(db_engine, org_id, account_id, visibility="team", owner_team_id=team_a, provider_type="local")
    template_id = uuid.uuid4()
    async with db_engine.begin() as conn:
        await conn.execute(
            text("INSERT INTO composite_templates (id, organisation_id, workspace_id, name, description, sub_pipeline_graph_json, parameter_ports_json, version, account_id) VALUES (:id, :oid, test_default_workspace(:oid), :name, NULL, CAST(:graph AS json), '[]'::json, '1.0.0', :aid)"),
            {
                "id": str(template_id),
                "oid": str(org_id),
                "name": f"nb-template-{template_id.hex[:6]}",
                "graph": json.dumps({"nodes": [_sandbox_node(profile_id, "tpl-leaf")], "edges": []}),
                "aid": str(account_id),
            },
        )
    pipeline_id = await _seed_pipeline(db_engine, org_id, account_id, [], owner_team_id=team_b, visibility="org")
    composite_node = {
        "id": str(uuid.uuid4()),
        "node_type": "composite",
        "composite_ref": str(template_id),
        "position": {"x": 0, "y": 0},
    }
    resp = await integration_client.put(
        f"/api/v1/pipelines/{pipeline_id}/graph",
        json={"nodes": [composite_node], "edges": []},
        headers=_auth_headers(org_id, account_id),
    )
    assert resp.status_code == 422, resp.text
    assert "environment_profile_team_mismatch" in resp.json()["detail"]
    async with db_engine.connect() as conn:
        graph = (await conn.execute(text("SELECT graph_nodes_json FROM pipelines WHERE id = :pid"), {"pid": str(pipeline_id)})).scalar_one()
    assert not graph
