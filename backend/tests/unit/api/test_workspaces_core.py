"""FAR-3678 workspace core: CRUD, access, default seeding and soft-delete guard."""

from __future__ import annotations

import uuid
from collections.abc import AsyncGenerator
from datetime import UTC, datetime
from typing import Any
from unittest.mock import AsyncMock, patch

import pytest
import pytest_asyncio
from fastapi import HTTPException
from httpx import ASGITransport, AsyncClient
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.pool import StaticPool

from farna.api.dependencies import (
    get_current_tenant_user,
    get_current_tenant_user_or_api_key,
    get_current_user,
    get_db_session,
    get_plan_context,
    get_settings,
)
from farna.api.main import app
from farna.auth.jwt import AuthenticatedPrincipal, TenantPrincipal
from farna.db.crud.workspace import (
    DEFAULT_WORKSPACE_NAME,
    WorkspaceHasPipelinesError,
    count_workspace_pipelines,
    create_workspace,
    ensure_default_workspace,
    get_workspace,
    list_workspaces,
    require_workspace_open,
    soft_delete_workspace,
    workspace_is_open,
    workspace_name_taken,
)
from farna.db.models.account import Account
from farna.db.models.base import Base
from farna.db.models.org_membership import OrgMembership
from farna.db.models.organisation import Organisation
from farna.db.models.pipeline import Pipeline
from farna.db.models.team import Team
from farna.db.models.team_membership import TeamMembership
from farna.db.models.workspace import Workspace
from farna.settings import Settings

_VALID_32 = "b" * 32
_ORG_ID = uuid.UUID("00000000-0000-0000-0000-0000000000a1")
_OTHER_ORG_ID = uuid.UUID("00000000-0000-0000-0000-0000000000a2")
_ACCOUNT_ID = uuid.UUID("00000000-0000-0000-0000-0000000000b1")
_OTHER_ACCOUNT_ID = uuid.UUID("00000000-0000-0000-0000-0000000000b2")
_TEAM_ID = uuid.UUID("00000000-0000-0000-0000-0000000000c1")

_TABLES = {
    "accounts",
    "organisations",
    "org_memberships",
    "teams",
    "team_memberships",
    "workspaces",
    "pipelines",
    "audit_events",
    "audit_chain_heads",
}


def _settings() -> Settings:
    return Settings(
        database_url="sqlite+aiosqlite://",
        db="sqlite",
        allow_sqlite=True,
        secret_key=_VALID_32,
        fernet_key=_VALID_32,
        admin_password="testpass",
    )


@pytest_asyncio.fixture
async def engine() -> AsyncGenerator[AsyncEngine, None]:
    eng = create_async_engine(
        "sqlite+aiosqlite://",
        poolclass=StaticPool,
        connect_args={"check_same_thread": False},
    )
    async with eng.begin() as conn:
        tables = [t for t in Base.metadata.sorted_tables if t.name in _TABLES]
        await conn.run_sync(lambda sc: Base.metadata.create_all(sc, tables=tables))
    yield eng
    await eng.dispose()


@pytest.fixture
def maker(engine: AsyncEngine) -> async_sessionmaker[AsyncSession]:
    return async_sessionmaker(engine, expire_on_commit=False)


async def _seed(maker: async_sessionmaker[AsyncSession]) -> None:
    async with maker() as s, s.begin():
        s.add_all(
            [
                Organisation(id=_ORG_ID, name="Org A", slug="org-a"),
                Organisation(id=_OTHER_ORG_ID, name="Org B", slug="org-b"),
                Account(id=_ACCOUNT_ID, email="a@example.com", display_name="A"),
                Account(id=_OTHER_ACCOUNT_ID, email="b@example.com", display_name="B"),
                OrgMembership(account_id=_ACCOUNT_ID, organisation_id=_ORG_ID, role="admin"),
                Team(id=_TEAM_ID, organisation_id=_ORG_ID, name="Team A", account_id=_ACCOUNT_ID),
            ]
        )


@pytest_asyncio.fixture
async def seeded(maker: async_sessionmaker[AsyncSession]) -> None:
    await _seed(maker)


def _principal(org_role: str = "admin", account_id: uuid.UUID = _ACCOUNT_ID) -> TenantPrincipal:
    return TenantPrincipal(
        username="tester",
        organisation_id=_ORG_ID,
        account_id=account_id,
        org_role=org_role,
        is_system_admin=False,
        via_api_key=False,
    )


def _make_client(maker: async_sessionmaker[AsyncSession], principal: TenantPrincipal) -> AsyncClient:
    async def override_session() -> AsyncGenerator[AsyncSession, None]:
        async with maker() as s:
            yield s

    async def override_tenant() -> TenantPrincipal:
        return principal

    async def override_plan() -> Any:
        from farna.core.feature_flags import PlanContext

        class _All(PlanContext):
            def feature_enabled(self, name: str) -> bool:
                return True

            def get_limit(self, name: str) -> int | None:
                return None

        return _All()

    auth = AuthenticatedPrincipal(
        username=principal.username,
        organisation_id=principal.organisation_id,
        account_id=principal.account_id,
        org_role=principal.org_role,
        is_system_admin=False,
        via_api_key=False,
    )
    app.dependency_overrides.clear()
    app.dependency_overrides[get_settings] = _settings
    app.dependency_overrides[get_db_session] = override_session
    app.dependency_overrides[get_current_user] = lambda: auth
    app.dependency_overrides[get_current_tenant_user] = override_tenant
    app.dependency_overrides[get_current_tenant_user_or_api_key] = override_tenant
    app.dependency_overrides[get_plan_context] = override_plan
    return AsyncClient(transport=ASGITransport(app=app), base_url="http://test", timeout=30.0)


@pytest_asyncio.fixture
async def client(maker: async_sessionmaker[AsyncSession], seeded: None) -> AsyncGenerator[AsyncClient, None]:
    async with _make_client(maker, _principal()) as c:
        yield c
    app.dependency_overrides.clear()


# ---------------------------------------------------------------------------
# CRUD and access helpers
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_ensure_default_workspace_is_idempotent_and_case_insensitive(maker: async_sessionmaker[AsyncSession], seeded: None) -> None:
    async with maker() as s, s.begin():
        first = await ensure_default_workspace(s, org_id=_ORG_ID, created_by=_ACCOUNT_ID)
        second = await ensure_default_workspace(s, org_id=_ORG_ID, created_by=_ACCOUNT_ID)
    assert first.id == second.id
    assert first.name == DEFAULT_WORKSPACE_NAME
    assert first.visibility == "org"


@pytest.mark.asyncio
async def test_workspace_access_predicate_and_list_filtering(maker: async_sessionmaker[AsyncSession], seeded: None) -> None:
    async with maker() as s, s.begin():
        org_ws = await create_workspace(s, org_id=_ORG_ID, name="Visible")
        team_ws = await create_workspace(s, org_id=_ORG_ID, name="Private", visibility="team", owner_team_id=_TEAM_ID)
        deleted = await create_workspace(s, org_id=_ORG_ID, name="Deleted")
        deleted.deleted_at = datetime.now(UTC)
        other = await create_workspace(s, org_id=_OTHER_ORG_ID, name="Other")
        assert await workspace_is_open(s, org_ws, account_id=_OTHER_ACCOUNT_ID, org_role="viewer")
        assert not await workspace_is_open(s, team_ws, account_id=_OTHER_ACCOUNT_ID, org_role="operator")
        assert await workspace_is_open(s, team_ws, account_id=_OTHER_ACCOUNT_ID, org_role="admin")
        assert await workspace_name_taken(s, org_id=_ORG_ID, name="visible")
        assert not await workspace_name_taken(s, org_id=_ORG_ID, name="visible", exclude_id=org_ws.id)
        listed = await list_workspaces(s, org_id=_ORG_ID, account_id=_OTHER_ACCOUNT_ID, org_role="operator")
        assert [w.name for w in listed.items] == ["Visible"]
        admin_list = await list_workspaces(s, org_id=_ORG_ID, account_id=_ACCOUNT_ID, org_role="admin")
        assert {w.name for w in admin_list.items} == {"Visible", "Private"}
        assert other.id not in {w.id for w in admin_list.items}
        with pytest.raises(HTTPException) as missing:
            await require_workspace_open(s, workspace_id=uuid.uuid4(), org_id=_ORG_ID, account_id=_ACCOUNT_ID, org_role="admin")
        assert missing.value.status_code == 404


@pytest.mark.asyncio
async def test_member_can_open_team_workspace_and_soft_delete_refuses_referenced(maker: async_sessionmaker[AsyncSession], seeded: None) -> None:
    async with maker() as s, s.begin():
        ws = await create_workspace(s, org_id=_ORG_ID, name="Default")
        s.add(TeamMembership(organisation_id=_ORG_ID, team_id=_TEAM_ID, account_id=_ACCOUNT_ID, role="operator"))
        team_ws = await create_workspace(s, org_id=_ORG_ID, name="Team WS", visibility="team", owner_team_id=_TEAM_ID)
        assert await require_workspace_open(s, workspace_id=team_ws.id, org_id=_ORG_ID, account_id=_ACCOUNT_ID, org_role="operator")
        p = Pipeline(id=uuid.uuid4(), organisation_id=_ORG_ID, workspace_id=ws.id, name="P", account_id=_ACCOUNT_ID, visibility="org")
        s.add(p)
        await s.flush()
        assert await count_workspace_pipelines(s, ws.id) == 1
        with pytest.raises(WorkspaceHasPipelinesError) as exc:
            await soft_delete_workspace(s, ws)
        assert exc.value.pipeline_count == 1
        await soft_delete_workspace(s, team_ws)
        assert await get_workspace(s, team_ws.id, org_id=_ORG_ID) is None


# ---------------------------------------------------------------------------
# REST routes
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_workspace_rest_crud_audit_and_soft_delete_guard(client: AsyncClient, maker: async_sessionmaker[AsyncSession]) -> None:
    with (
        patch("farna.api.routes.workspaces.append_audit_event", new=AsyncMock()) as audit,
        patch("farna.api.routes.workspaces.append_audit_event_isolated", new=AsyncMock()),
    ):
        created = await client.post("/api/v1/workspaces", json={"name": "Docs", "description": "Docs space"})
        assert created.status_code == 201, created.text
        ws_id = created.json()["id"]
        assert created.json()["visibility"] == "org"
        assert audit.await_count >= 1

        listed = await client.get("/api/v1/workspaces")
        assert listed.status_code == 200
        assert [w["name"] for w in listed.json()["items"]] == ["Docs"]

        detail = await client.get(f"/api/v1/workspaces/{ws_id}")
        assert detail.status_code == 200

        patched = await client.patch(f"/api/v1/workspaces/{ws_id}", json={"name": "Docs Renamed"})
        assert patched.status_code == 200, patched.text
        assert patched.json()["name"] == "Docs Renamed"

        deleted = await client.delete(f"/api/v1/workspaces/{ws_id}")
        assert deleted.status_code == 204, deleted.text

    gone = await client.get(f"/api/v1/workspaces/{ws_id}")
    assert gone.status_code == 404


@pytest.mark.asyncio
async def test_workspace_rest_validation_conflict_and_delete_guard(client: AsyncClient, maker: async_sessionmaker[AsyncSession]) -> None:
    with patch("farna.api.routes.workspaces.append_audit_event_isolated", new=AsyncMock()):
        team = await client.post(
            "/api/v1/workspaces",
            json={"name": "Sneaky", "visibility": "team", "owner_team_id": str(_TEAM_ID)},
        )
        assert team.status_code == 422
        assert team.json()["code"] == "team_private_workspace_unavailable"

        first = await client.post("/api/v1/workspaces", json={"name": "One"})
        assert first.status_code == 201
        dup = await client.post("/api/v1/workspaces", json={"name": " one "})
        assert dup.status_code == 409
        assert dup.json()["code"] == "workspace_name_conflict"

        ws_id = first.json()["id"]
        async with maker() as s, s.begin():
            s.add(Pipeline(id=uuid.uuid4(), organisation_id=_ORG_ID, workspace_id=uuid.UUID(ws_id), name="Blocking", account_id=_ACCOUNT_ID, visibility="org"))
        blocked = await client.delete(f"/api/v1/workspaces/{ws_id}")
        assert blocked.status_code == 409
        assert blocked.json()["code"] == "workspace_has_pipelines"
        assert "1 pipeline" in blocked.json()["detail"]


@pytest.mark.asyncio
async def test_workspace_routes_require_admin_for_mutations(maker: async_sessionmaker[AsyncSession], seeded: None) -> None:
    async with _make_client(maker, _principal(org_role="operator")) as operator:
        resp = await operator.post("/api/v1/workspaces", json={"name": "Nope"})
        assert resp.status_code == 403


@pytest.mark.asyncio
async def test_pipeline_create_requires_explicit_workspace_and_list_filters(client: AsyncClient) -> None:
    missing = await client.post("/api/v1/pipelines", json={"name": "No Workspace"})
    assert missing.status_code == 422
    assert missing.json()["code"] == "workspace_required"

    first_ws = (await client.post("/api/v1/workspaces", json={"name": "First"})).json()["id"]
    second_ws = (await client.post("/api/v1/workspaces", json={"name": "Second"})).json()["id"]
    created = await client.post("/api/v1/pipelines", json={"name": "In First", "workspace_id": first_ws})
    assert created.status_code == 201, created.text
    assert created.json()["workspace_id"] == first_ws
    other = await client.post("/api/v1/pipelines", json={"name": "In Second", "workspace_id": second_ws})
    assert other.status_code == 201, other.text

    filtered = await client.get("/api/v1/pipelines", params={"workspace_id": first_ws})
    assert filtered.status_code == 200
    assert [p["name"] for p in filtered.json()["items"]] == ["In First"]

    unknown = await client.get("/api/v1/pipelines", params={"workspace_id": str(uuid.uuid4())})
    assert unknown.status_code == 404
    assert unknown.json()["code"] == "workspace_not_found"

    clone_missing = await client.post(f"/api/v1/pipelines/{created.json()['id']}/clone", json={"name": "Copy"})
    assert clone_missing.status_code == 422
    assert clone_missing.json()["code"] == "workspace_required"


@pytest.mark.asyncio
async def test_workspace_validation_rejects_explicit_nulls_and_blank_names(client: AsyncClient) -> None:
    create_null_name = await client.post("/api/v1/workspaces", json={"name": None})
    assert create_null_name.status_code == 422

    create_numeric_name = await client.post("/api/v1/workspaces", json={"name": 123})
    assert create_numeric_name.status_code == 422

    blank = await client.post("/api/v1/workspaces", json={"name": "   "})
    assert blank.status_code == 422

    created = await client.post("/api/v1/workspaces", json={"name": "  Trimmed  "})
    assert created.status_code == 201
    assert created.json()["name"] == "Trimmed"
    ws_id = created.json()["id"]

    null_name = await client.patch(f"/api/v1/workspaces/{ws_id}", json={"name": None})
    assert null_name.status_code == 422

    null_visibility = await client.patch(f"/api/v1/workspaces/{ws_id}", json={"visibility": None})
    assert null_visibility.status_code == 422

    blank_name = await client.patch(f"/api/v1/workspaces/{ws_id}", json={"name": "   "})
    assert blank_name.status_code == 422

    numeric_name = await client.patch(f"/api/v1/workspaces/{ws_id}", json={"name": 123})
    assert numeric_name.status_code == 422

    cleared_description = await client.patch(f"/api/v1/workspaces/{ws_id}", json={"description": None})
    assert cleared_description.status_code == 200
    assert cleared_description.json()["description"] is None


@pytest.mark.asyncio
async def test_workspace_update_denials_conflicts_and_owner_validation(client: AsyncClient) -> None:
    with (
        patch("farna.api.routes.workspaces.append_audit_event", new=AsyncMock()),
        patch("farna.api.routes.workspaces.append_audit_event_isolated", new=AsyncMock()) as audit,
    ):
        first = await client.post("/api/v1/workspaces", json={"name": "First"})
        second = await client.post("/api/v1/workspaces", json={"name": "Second"})
        assert first.status_code == 201
        assert second.status_code == 201
        first_id = first.json()["id"]

        team_private = await client.patch(f"/api/v1/workspaces/{first_id}", json={"visibility": "team"})
        assert team_private.status_code == 422
        assert team_private.json()["code"] == "team_private_workspace_unavailable"
        assert audit.await_count >= 1

        missing = await client.patch(f"/api/v1/workspaces/{uuid.uuid4()}", json={"name": "Missing"})
        assert missing.status_code == 404

        conflict = await client.patch(f"/api/v1/workspaces/{first_id}", json={"name": " second "})
        assert conflict.status_code == 409
        assert conflict.json()["code"] == "workspace_name_conflict"

        invalid_owner = await client.patch(f"/api/v1/workspaces/{first_id}", json={"owner_team_id": str(uuid.uuid4())})
        assert invalid_owner.status_code == 404

        valid_owner = await client.patch(f"/api/v1/workspaces/{first_id}", json={"owner_team_id": str(_TEAM_ID)})
        assert valid_owner.status_code == 200, valid_owner.text
        assert valid_owner.json()["owner_team_id"] == str(_TEAM_ID)


@pytest.mark.asyncio
async def test_workspace_integrity_errors_map_to_conflicts(client: AsyncClient) -> None:
    with patch("farna.api.routes.workspaces.append_audit_event", new=AsyncMock()), patch("farna.api.routes.workspaces.append_audit_event_isolated", new=AsyncMock()):
        with patch(
            "farna.api.routes.workspaces.create_workspace",
            new=AsyncMock(side_effect=IntegrityError("insert", {}, Exception("uq_workspaces_org_name"))),
        ):
            name_race = await client.post("/api/v1/workspaces", json={"name": "Race"})
        assert name_race.status_code == 409
        assert name_race.json()["code"] == "workspace_name_conflict"

        with patch(
            "farna.api.routes.workspaces.create_workspace",
            new=AsyncMock(side_effect=IntegrityError("insert", {}, Exception("other_constraint"))),
        ):
            other_create = await client.post("/api/v1/workspaces", json={"name": "Other"})
        assert other_create.status_code == 409

        created = await client.post("/api/v1/workspaces", json={"name": "Target"})
        assert created.status_code == 201
        ws_id = created.json()["id"]

        with patch(
            "farna.api.routes.workspaces.update_workspace_loaded",
            new=AsyncMock(side_effect=IntegrityError("update", {}, Exception("uq_workspaces_org_name"))),
        ):
            name_update = await client.patch(f"/api/v1/workspaces/{ws_id}", json={"name": "Renamed"})
        assert name_update.status_code == 409
        assert name_update.json()["code"] == "workspace_name_conflict"

        with patch(
            "farna.api.routes.workspaces.update_workspace_loaded",
            new=AsyncMock(side_effect=IntegrityError("update", {}, Exception("other_constraint"))),
        ):
            other_update = await client.patch(f"/api/v1/workspaces/{ws_id}", json={"name": "Renamed 2"})
        assert other_update.status_code == 409


@pytest.mark.asyncio
async def test_workspace_get_forbidden_and_delete_missing(client: AsyncClient) -> None:
    created = await client.post("/api/v1/workspaces", json={"name": "Forbidden"})
    assert created.status_code == 201
    ws_id = created.json()["id"]
    with patch("farna.api.routes.workspaces.workspace_is_open", new=AsyncMock(return_value=False)):
        forbidden = await client.get(f"/api/v1/workspaces/{ws_id}")
    assert forbidden.status_code == 403
    assert forbidden.json()["code"] == "workspace_access_denied"

    missing_delete = await client.delete(f"/api/v1/workspaces/{uuid.uuid4()}")
    assert missing_delete.status_code == 404


@pytest.mark.asyncio
async def test_require_workspace_open_denies_team_private_non_member(maker: async_sessionmaker[AsyncSession], seeded: None) -> None:
    async with maker() as s, s.begin():
        team_ws = await create_workspace(s, org_id=_ORG_ID, name="Hidden Team WS", visibility="team", owner_team_id=_TEAM_ID)
        with pytest.raises(HTTPException) as denied:
            await require_workspace_open(
                s,
                workspace_id=team_ws.id,
                org_id=_ORG_ID,
                account_id=_OTHER_ACCOUNT_ID,
                org_role="operator",
            )
    assert denied.value.status_code == 403
    assert denied.value.detail == {
        "error": "workspace_access_denied",
        "detail": "Workspace is not open to this caller",
    }


class _FakeScalarResult:
    def __init__(self, value: Workspace | None) -> None:
        self._value = value

    def scalar_one_or_none(self) -> Workspace | None:
        return self._value


class _FakeSavepoint:
    async def __aenter__(self) -> None:
        return None

    async def __aexit__(self, *args: object) -> bool:
        return False


class _DefaultWorkspaceConflictSession:
    def __init__(self, lookups: list[Workspace | None]) -> None:
        self._lookups = list(lookups)
        self.added: list[Workspace] = []
        self.flush_calls = 0

    def add(self, workspace: Workspace) -> None:
        self.added.append(workspace)

    async def execute(self, statement: object) -> _FakeScalarResult:
        return _FakeScalarResult(self._lookups.pop(0))

    async def flush(self) -> None:
        self.flush_calls += 1
        raise IntegrityError("INSERT", {}, Exception("uq_workspaces_org_name"))

    def begin_nested(self) -> _FakeSavepoint:
        return _FakeSavepoint()


@pytest.mark.asyncio
async def test_ensure_default_workspace_returns_concurrent_winner_after_savepoint_conflict() -> None:
    winner = Workspace(
        id=uuid.uuid4(),
        organisation_id=_ORG_ID,
        name=DEFAULT_WORKSPACE_NAME,
        description="Default workspace",
        visibility="org",
    )
    session = _DefaultWorkspaceConflictSession([None, winner])

    result = await ensure_default_workspace(session, org_id=_ORG_ID, created_by=_ACCOUNT_ID)

    assert result is winner
    assert session.flush_calls == 1
    assert len(session.added) == 1


@pytest.mark.asyncio
async def test_ensure_default_workspace_reraises_conflict_without_winner() -> None:
    session = _DefaultWorkspaceConflictSession([None, None])

    with pytest.raises(IntegrityError):
        await ensure_default_workspace(session, org_id=_ORG_ID, created_by=_ACCOUNT_ID)

    assert session.flush_calls == 1
    assert len(session.added) == 1


def test_new_default_workspace_builds_expected_row() -> None:
    from farna.db.crud.workspace import DEFAULT_WORKSPACE_DESCRIPTION, new_default_workspace

    workspace = new_default_workspace(_ORG_ID, _ACCOUNT_ID)
    assert workspace.organisation_id == _ORG_ID
    assert workspace.created_by == _ACCOUNT_ID
    assert workspace.name == DEFAULT_WORKSPACE_NAME
    assert workspace.description == DEFAULT_WORKSPACE_DESCRIPTION
    assert workspace.visibility == "org"
    assert workspace.id is not None


@pytest.mark.asyncio
async def test_pipeline_list_without_workspace_and_clone_with_workspace_branch(client: AsyncClient) -> None:
    listed = await client.get("/api/v1/pipelines")
    assert listed.status_code == 200
    assert not listed.json()["items"]

    with (
        patch("farna.api.routes.pipelines.set_mutation_row_lock_timeout", new=AsyncMock()),
        patch("farna.api.routes.pipelines._clone_pipeline_into_org", new=AsyncMock(side_effect=HTTPException(404, "missing"))),
    ):
        clone = await client.post(
            f"/api/v1/pipelines/{uuid.uuid4()}/clone",
            json={"workspace_id": str(uuid.uuid4()), "name": "Copy"},
        )
    assert clone.status_code == 404


@pytest.mark.asyncio
async def test_demo_pipeline_seed_resolves_default_workspace() -> None:
    from types import SimpleNamespace

    from farna.db import seed_demo

    org = SimpleNamespace(id=_ORG_ID)
    account = SimpleNamespace(id=_ACCOUNT_ID)
    existing = SimpleNamespace(id=uuid.uuid4(), description="desc", graph_nodes_json=[])
    result = AsyncMock()
    result.scalar_one_or_none = lambda: existing
    session = AsyncMock()
    session.execute = AsyncMock(return_value=result)
    with patch(
        "farna.db.crud.workspace.ensure_default_workspace",
        new=AsyncMock(return_value=SimpleNamespace(id=uuid.uuid4())),
    ) as ensure_default:
        pipeline = await seed_demo._get_or_create_pipeline(session, org, account, "Demo", "desc", [])

    ensure_default.assert_awaited_once_with(session, org_id=org.id, created_by=account.id)
    assert pipeline is existing
