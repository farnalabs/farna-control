from collections.abc import AsyncGenerator, AsyncIterator
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock
from uuid import UUID, uuid4

import pytest
from httpx import ASGITransport, AsyncClient
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError, ProgrammingError, SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

import farna.api.routes.admin_orgs as admin_orgs
from farna.api.dependencies import get_db_session, get_plan_context, get_system_db_session
from farna.api.main import app
from farna.auth.dependencies import get_current_user, get_current_user_or_api_key
from farna.auth.jwt import AuthenticatedPrincipal
from farna.db.crud.last_admin_guard import LastAdminLockoutUnavailableError
from farna.db.crud.organisation import count_organisations, list_organisations
from farna.db.models.account import Account
from farna.db.models.api_key import OrgApiKey
from farna.db.models.base import Base
from farna.db.models.org_membership import OrgMembership
from farna.db.models.organisation import REGISTRY_ORG_ID, SYSTEM_ORG_ID, Organisation
from farna.db.models.team_membership import TeamMembership
from farna.db.models.token_family import TokenFamily

ORG_A = UUID("11111111-1111-1111-1111-111111111111")
ORG_B = UUID("22222222-2222-2222-2222-222222222222")
TARGET_ACCOUNT = UUID("33333333-3333-3333-3333-333333333333")

SYS_ADMIN = AuthenticatedPrincipal(
    username="sysadmin@test",
    organisation_id=ORG_A,
    account_id=uuid4(),
    org_role="admin",
    is_system_admin=True,
)
ORG_ADMIN = AuthenticatedPrincipal(
    username="admin@test",
    organisation_id=ORG_A,
    account_id=uuid4(),
    org_role="admin",
)


@pytest.fixture
async def sqlite_session() -> AsyncGenerator[AsyncSession, None]:
    engine = create_async_engine("sqlite+aiosqlite://", echo=False)
    tables = [
        Organisation.__table__,
        Account.__table__,
        OrgMembership.__table__,
        TeamMembership.__table__,
        TokenFamily.__table__,
        OrgApiKey.__table__,
    ]
    async with engine.begin() as conn:
        await conn.run_sync(lambda sync_conn: Base.metadata.create_all(sync_conn, tables=tables))
    maker = async_sessionmaker(engine, expire_on_commit=False, autobegin=False)
    try:
        async with maker() as session:
            yield session
    finally:
        await engine.dispose()


@asynccontextmanager
async def _client(session: AsyncSession, principal: AuthenticatedPrincipal) -> AsyncIterator[AsyncClient]:
    async def override_session() -> AsyncGenerator[AsyncSession, None]:
        yield session

    mock_plan = MagicMock()
    mock_plan.feature_enabled.return_value = True
    app.dependency_overrides[get_plan_context] = lambda: mock_plan
    app.dependency_overrides[get_db_session] = override_session
    app.dependency_overrides[get_system_db_session] = override_session
    app.dependency_overrides[get_current_user] = lambda: principal
    app.dependency_overrides[get_current_user_or_api_key] = lambda: principal
    client = AsyncClient(transport=ASGITransport(app=app), base_url="http://test")
    try:
        yield client
    finally:
        await client.aclose()
        app.dependency_overrides.clear()


async def _seed_org(
    session: AsyncSession,
    *,
    org_id: UUID = ORG_A,
    name: str = "Acme",
    slug: str = "acme",
    plan_id: str | None = "team",
) -> Organisation:
    org = Organisation(
        id=org_id,
        name=name,
        slug=slug,
        status="active",
        plan_id=plan_id,
        created_at=datetime(2026, 1, 1, tzinfo=UTC),
    )
    session.add(org)
    await session.flush()
    return org


async def _seed_account(
    session: AsyncSession,
    *,
    account_id: UUID | None = None,
    email: str | None,
    display_name: str = "Test User",
    active: bool = True,
    offset_seconds: int = 0,
    kind: str = "human",
    is_break_glass: bool = False,
) -> Account:
    account = Account(
        id=account_id or uuid4(),
        email=email,
        display_name=display_name,
        active=active,
        kind=kind,
        is_system_admin=False,
        is_break_glass=is_break_glass,
        break_glass_expires_at=datetime(2027, 1, 1, tzinfo=UTC) if is_break_glass else None,
        created_at=datetime(2026, 1, 1, tzinfo=UTC) + timedelta(seconds=offset_seconds),
    )
    session.add(account)
    await session.flush()
    return account


async def _seed_member(
    session: AsyncSession,
    *,
    org_id: UUID,
    account: Account,
    role: str = "runner",
    deactivated: bool = False,
    scim_deleted_at: datetime | None = None,
) -> OrgMembership:
    membership = OrgMembership(
        account_id=account.id,
        organisation_id=org_id,
        role=role,
        deactivated_at=datetime(2026, 2, 1, tzinfo=UTC) if deactivated else None,
        scim_deleted_at=scim_deleted_at,
    )
    session.add(membership)
    await session.flush()
    return membership


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("method", "path", "body"),
    [
        ("patch", f"/api/v1/admin/orgs/{ORG_A}", {"name": "Renamed"}),
        ("get", f"/api/v1/admin/orgs/{ORG_A}/members", None),
        ("put", f"/api/v1/admin/orgs/{ORG_A}/members/{TARGET_ACCOUNT}", {"role": "viewer"}),
        ("delete", f"/api/v1/admin/orgs/{ORG_A}/members/{TARGET_ACCOUNT}", None),
        ("post", f"/api/v1/admin/orgs/{ORG_A}/members/{TARGET_ACCOUNT}/restore", None),
    ],
)
async def test_regular_org_admin_is_forbidden(
    sqlite_session: AsyncSession,
    method: str,
    path: str,
    body: dict[str, str] | None,
) -> None:
    async with _client(sqlite_session, ORG_ADMIN) as client:
        resp = await client.request(method, path, json=body)
    assert resp.status_code == 403


@pytest.mark.anyio
async def test_members_read_rejects_an_api_key_principal(sqlite_session: AsyncSession) -> None:
    api_key_principal = AuthenticatedPrincipal(
        username="org-api-key",
        organisation_id=ORG_A,
        account_id=uuid4(),
        org_role="admin",
        is_system_admin=False,
        via_api_key=True,
    )
    async with sqlite_session.begin():
        await _seed_org(sqlite_session, org_id=ORG_A, name="Acme", slug="acme")

    async with _client(sqlite_session, api_key_principal) as client:
        resp = await client.get(f"/api/v1/admin/orgs/{ORG_A}/members")

    assert resp.status_code == 403


@pytest.mark.anyio
async def test_members_read_accepts_org_less_system_admin(sqlite_session: AsyncSession) -> None:
    orgless_admin = AuthenticatedPrincipal(
        username="sysadmin@test",
        organisation_id=None,
        account_id=uuid4(),
        org_role=None,
        is_system_admin=True,
    )
    async with sqlite_session.begin():
        await _seed_org(sqlite_session, org_id=ORG_A, name="Acme", slug="acme")
        member = await _seed_account(sqlite_session, email="member@example.com")
        await _seed_member(sqlite_session, org_id=ORG_A, account=member, role="admin")

    async with _client(sqlite_session, orgless_admin) as client:
        resp = await client.get(f"/api/v1/admin/orgs/{ORG_A}/members")

    assert resp.status_code == 200, resp.text
    assert resp.json()["total"] == 1


@pytest.mark.anyio
async def test_get_current_user_or_api_key_requires_credentials() -> None:
    from farna.auth.dependencies import InvalidToken

    with pytest.raises(InvalidToken):
        await get_current_user_or_api_key(credentials=None, settings=MagicMock(), request=None)


@pytest.mark.anyio
async def test_get_current_user_or_api_key_resolves_mk_key(monkeypatch: pytest.MonkeyPatch) -> None:
    import farna.auth.dependencies as auth_dependencies

    settings = MagicMock()
    credentials = SimpleNamespace(credentials="mk_test_key")
    resolver = AsyncMock(return_value=SYS_ADMIN)
    monkeypatch.setattr(auth_dependencies, "_resolve_api_key_principal", resolver)

    result = await get_current_user_or_api_key(credentials=credentials, settings=settings, request=None)

    assert result is SYS_ADMIN
    resolver.assert_awaited_once_with("mk_test_key", settings, None)


@pytest.mark.anyio
async def test_get_current_user_or_api_key_decodes_jwt(monkeypatch: pytest.MonkeyPatch) -> None:
    import farna.auth.dependencies as auth_dependencies

    settings = MagicMock()
    credentials = SimpleNamespace(credentials="jwt-token")
    decoder = AsyncMock(return_value=ORG_ADMIN)
    monkeypatch.setattr(auth_dependencies, "get_current_user", decoder)

    result = await get_current_user_or_api_key(credentials=credentials, settings=settings, request=None)

    assert result is ORG_ADMIN
    decoder.assert_awaited_once_with(credentials=credentials, settings=settings, request=None)


@pytest.mark.anyio
async def test_list_orgs_reports_active_member_counts(sqlite_session: AsyncSession) -> None:
    async with sqlite_session.begin():
        await _seed_org(sqlite_session, org_id=ORG_A, name="Acme", slug="acme")
        await _seed_org(sqlite_session, org_id=ORG_B, name="Beta", slug="beta")
        await _seed_org(sqlite_session, org_id=SYSTEM_ORG_ID, name="System", slug="system")
        await _seed_org(sqlite_session, org_id=REGISTRY_ORG_ID, name="Registry", slug="registry")
        first = await _seed_account(sqlite_session, email="a@example.com")
        second = await _seed_account(sqlite_session, email="b@example.com")
        departed = await _seed_account(sqlite_session, email="c@example.com")
        disabled = await _seed_account(sqlite_session, email="d@example.com", active=False)
        service = await _seed_account(sqlite_session, email=None, kind="service")
        system_user = await _seed_account(sqlite_session, email="s@example.com")
        await _seed_member(sqlite_session, org_id=ORG_A, account=first, role="admin")
        await _seed_member(sqlite_session, org_id=ORG_A, account=second, role="runner")
        await _seed_member(sqlite_session, org_id=ORG_A, account=departed, role="viewer", deactivated=True)
        await _seed_member(sqlite_session, org_id=ORG_A, account=disabled, role="viewer")
        await _seed_member(sqlite_session, org_id=ORG_A, account=service, role="runner")
        await _seed_member(sqlite_session, org_id=SYSTEM_ORG_ID, account=system_user, role="admin")

    async with _client(sqlite_session, SYS_ADMIN) as client:
        resp = await client.get("/api/v1/admin/orgs")

    assert resp.status_code == 200
    body = resp.json()
    items = {item["slug"]: item for item in body["items"]}
    assert set(items) == {"acme", "beta"}
    assert body["total"] == 2
    assert body["page"] == 1
    assert body["page_size"] == 20
    assert items["acme"]["member_count"] == 2
    assert items["beta"]["member_count"] == 0


@pytest.mark.anyio
async def test_list_and_count_organisations_without_exclusions_include_reserved(sqlite_session: AsyncSession) -> None:
    async with sqlite_session.begin():
        await _seed_org(sqlite_session, org_id=ORG_A, name="Acme", slug="acme")
        await _seed_org(sqlite_session, org_id=SYSTEM_ORG_ID, name="System", slug="system")

    async with sqlite_session.begin():
        rows = await list_organisations(sqlite_session, limit=10, offset=0)
        total = await count_organisations(sqlite_session)

    assert {row.slug for row in rows} == {"acme", "system"}
    assert total == 2


@pytest.mark.anyio
async def test_list_orgs_paginates_beyond_the_first_hundred(sqlite_session: AsyncSession) -> None:
    async with sqlite_session.begin():
        for index in range(105):
            await _seed_org(
                sqlite_session,
                org_id=uuid4(),
                name=f"Org {index:03d}",
                slug=f"org-{index:03d}",
            )

    async with _client(sqlite_session, SYS_ADMIN) as client:
        first = await client.get("/api/v1/admin/orgs")
        beyond = await client.get("/api/v1/admin/orgs?page=6&page_size=20")

    assert first.status_code == 200
    first_body = first.json()
    assert first_body["total"] == 105
    assert first_body["page"] == 1
    assert len(first_body["items"]) == 20

    assert beyond.status_code == 200
    beyond_body = beyond.json()
    assert beyond_body["total"] == 105
    assert beyond_body["page"] == 6
    assert len(beyond_body["items"]) == 5


@pytest.mark.anyio
async def test_list_orgs_fails_loud_when_system_role_is_unavailable(
    sqlite_session: AsyncSession,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(admin_orgs, "system_engine_is_fallback", lambda: True)

    async with _client(sqlite_session, SYS_ADMIN) as client:
        resp = await client.get("/api/v1/admin/orgs")

    assert resp.status_code == 503


@pytest.mark.anyio
async def test_list_orgs_with_only_reserved_orgs_returns_empty(sqlite_session: AsyncSession) -> None:
    async with sqlite_session.begin():
        await _seed_org(sqlite_session, org_id=SYSTEM_ORG_ID, name="System", slug="system")

    async with _client(sqlite_session, SYS_ADMIN) as client:
        resp = await client.get("/api/v1/admin/orgs")

    assert resp.status_code == 200
    body = resp.json()
    assert not body["items"]
    assert body["total"] == 0


@pytest.mark.anyio
async def test_rename_org_updates_name_and_slug(sqlite_session: AsyncSession) -> None:
    async with sqlite_session.begin():
        await _seed_org(sqlite_session, org_id=ORG_A, name="Acme", slug="acme")
        member = await _seed_account(sqlite_session, email="a@example.com")
        await _seed_member(sqlite_session, org_id=ORG_A, account=member, role="admin")

    async with _client(sqlite_session, SYS_ADMIN) as client:
        resp = await client.patch(f"/api/v1/admin/orgs/{ORG_A}", json={"name": "Acme Two", "slug": "acme-two"})

    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["name"] == "Acme Two"
    assert body["slug"] == "acme-two"
    assert body["member_count"] == 1

    async with _client(sqlite_session, SYS_ADMIN) as client:
        listed = await client.get("/api/v1/admin/orgs")
    assert [item["slug"] for item in listed.json()["items"]] == ["acme-two"]


@pytest.mark.anyio
async def test_rename_org_same_slug_and_name_is_a_noop(sqlite_session: AsyncSession) -> None:
    async with sqlite_session.begin():
        await _seed_org(sqlite_session, org_id=ORG_A, name="Acme", slug="acme")

    async with _client(sqlite_session, SYS_ADMIN) as client:
        resp = await client.patch(f"/api/v1/admin/orgs/{ORG_A}", json={"slug": "acme"})

    assert resp.status_code == 200, resp.text
    assert resp.json()["name"] == "Acme"
    assert resp.json()["slug"] == "acme"


@pytest.mark.anyio
async def test_rename_org_slug_conflict_returns_409(sqlite_session: AsyncSession) -> None:
    async with sqlite_session.begin():
        await _seed_org(sqlite_session, org_id=ORG_A, name="Acme", slug="acme")
        await _seed_org(sqlite_session, org_id=ORG_B, name="Beta", slug="beta")

    async with _client(sqlite_session, SYS_ADMIN) as client:
        resp = await client.patch(f"/api/v1/admin/orgs/{ORG_A}", json={"slug": "beta"})

    assert resp.status_code == 409
    assert "beta" in resp.json()["detail"]


@pytest.mark.anyio
async def test_rename_org_slug_race_returns_409(sqlite_session: AsyncSession, monkeypatch: pytest.MonkeyPatch) -> None:
    async with sqlite_session.begin():
        await _seed_org(sqlite_session, org_id=ORG_A, name="Acme", slug="acme")

    monkeypatch.setattr(
        admin_orgs,
        "update_organisation",
        AsyncMock(side_effect=IntegrityError("stmt", {}, Exception("dup"))),
    )

    async with _client(sqlite_session, SYS_ADMIN) as client:
        resp = await client.patch(f"/api/v1/admin/orgs/{ORG_A}", json={"slug": "acme-two"})

    assert resp.status_code == 409


@pytest.mark.anyio
async def test_rename_org_name_only_conflict_uses_generic_message(
    sqlite_session: AsyncSession,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async with sqlite_session.begin():
        await _seed_org(sqlite_session, org_id=ORG_A, name="Acme", slug="acme")

    monkeypatch.setattr(
        admin_orgs,
        "update_organisation",
        AsyncMock(side_effect=IntegrityError("stmt", {}, Exception("dup"))),
    )

    async with _client(sqlite_session, SYS_ADMIN) as client:
        resp = await client.patch(f"/api/v1/admin/orgs/{ORG_A}", json={"name": "New Name"})

    assert resp.status_code == 409
    assert resp.json()["detail"] == "Organisation update conflicted with a concurrent change"


@pytest.mark.anyio
async def test_rename_org_requires_at_least_one_field(sqlite_session: AsyncSession) -> None:
    async with _client(sqlite_session, SYS_ADMIN) as client:
        resp = await client.patch(f"/api/v1/admin/orgs/{ORG_A}", json={})

    assert resp.status_code == 422


@pytest.mark.anyio
async def test_rename_org_rejects_invalid_slug(sqlite_session: AsyncSession) -> None:
    async with _client(sqlite_session, SYS_ADMIN) as client:
        resp = await client.patch(f"/api/v1/admin/orgs/{ORG_A}", json={"slug": "Not A Slug"})

    assert resp.status_code == 422


@pytest.mark.anyio
async def test_rename_missing_org_returns_404(sqlite_session: AsyncSession) -> None:
    async with _client(sqlite_session, SYS_ADMIN) as client:
        resp = await client.patch(f"/api/v1/admin/orgs/{ORG_A}", json={"name": "Ghost"})

    assert resp.status_code == 404


@pytest.mark.anyio
async def test_rename_reserved_org_returns_404(sqlite_session: AsyncSession) -> None:
    async with _client(sqlite_session, SYS_ADMIN) as client:
        resp = await client.patch(f"/api/v1/admin/orgs/{SYSTEM_ORG_ID}", json={"name": "Hijacked"})

    assert resp.status_code == 404


@pytest.mark.anyio
async def test_rename_org_missing_after_update_returns_404(
    sqlite_session: AsyncSession,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async with sqlite_session.begin():
        await _seed_org(sqlite_session, org_id=ORG_A, name="Acme", slug="acme")

    monkeypatch.setattr(admin_orgs, "update_organisation", AsyncMock(return_value=None))

    async with _client(sqlite_session, SYS_ADMIN) as client:
        resp = await client.patch(f"/api/v1/admin/orgs/{ORG_A}", json={"name": "New"})

    assert resp.status_code == 404


_DB_ERROR_ARMS: list[Any] = [
    pytest.param(ProgrammingError("stmt", {}, Exception("missing table")), 501, id="programming-501"),
    pytest.param(SQLAlchemyError("boom"), 503, id="sqlalchemy-503"),
    pytest.param(RuntimeError("boom"), 500, id="unexpected-500"),
]


@pytest.mark.anyio
@pytest.mark.parametrize(("crud_error", "expected_status"), _DB_ERROR_ARMS)
async def test_rename_org_db_error_mapping(
    sqlite_session: AsyncSession,
    monkeypatch: pytest.MonkeyPatch,
    crud_error: Exception,
    expected_status: int,
) -> None:
    async with sqlite_session.begin():
        await _seed_org(sqlite_session, org_id=ORG_A, name="Acme", slug="acme")

    monkeypatch.setattr(admin_orgs, "update_organisation", AsyncMock(side_effect=crud_error))

    async with _client(sqlite_session, SYS_ADMIN) as client:
        resp = await client.patch(f"/api/v1/admin/orgs/{ORG_A}", json={"name": "New"})

    assert resp.status_code == expected_status


@pytest.mark.anyio
@pytest.mark.parametrize(("crud_error", "expected_status"), _DB_ERROR_ARMS)
async def test_list_org_members_db_error_mapping(
    sqlite_session: AsyncSession,
    monkeypatch: pytest.MonkeyPatch,
    crud_error: Exception,
    expected_status: int,
) -> None:
    async with sqlite_session.begin():
        await _seed_org(sqlite_session, org_id=ORG_A, name="Acme", slug="acme")

    monkeypatch.setattr(admin_orgs, "list_members_for_org_page", AsyncMock(side_effect=crud_error))

    async with _client(sqlite_session, SYS_ADMIN) as client:
        resp = await client.get(f"/api/v1/admin/orgs/{ORG_A}/members")

    assert resp.status_code == expected_status


@pytest.mark.anyio
@pytest.mark.parametrize(("crud_error", "expected_status"), _DB_ERROR_ARMS)
async def test_update_org_member_db_error_mapping(
    sqlite_session: AsyncSession,
    monkeypatch: pytest.MonkeyPatch,
    crud_error: Exception,
    expected_status: int,
) -> None:
    async with sqlite_session.begin():
        await _seed_org(sqlite_session, org_id=ORG_A, name="Acme", slug="acme")
        member = await _seed_account(sqlite_session, email="a@example.com")
        await _seed_member(sqlite_session, org_id=ORG_A, account=member, role="runner")

    monkeypatch.setattr(admin_orgs, "assert_not_last_admin", AsyncMock(side_effect=crud_error))

    async with _client(sqlite_session, SYS_ADMIN) as client:
        resp = await client.put(f"/api/v1/admin/orgs/{ORG_A}/members/{member.id}", json={"role": "operator"})

    assert resp.status_code == expected_status


@pytest.mark.anyio
@pytest.mark.parametrize(("crud_error", "expected_status"), _DB_ERROR_ARMS)
async def test_delete_org_member_db_error_mapping(
    sqlite_session: AsyncSession,
    monkeypatch: pytest.MonkeyPatch,
    crud_error: Exception,
    expected_status: int,
) -> None:
    async with sqlite_session.begin():
        await _seed_org(sqlite_session, org_id=ORG_A, name="Acme", slug="acme")
        member = await _seed_account(sqlite_session, email="a@example.com")
        await _seed_member(sqlite_session, org_id=ORG_A, account=member, role="runner")

    monkeypatch.setattr(admin_orgs, "assert_not_last_admin", AsyncMock(side_effect=crud_error))

    async with _client(sqlite_session, SYS_ADMIN) as client:
        resp = await client.delete(f"/api/v1/admin/orgs/{ORG_A}/members/{member.id}")

    assert resp.status_code == expected_status


@pytest.mark.anyio
@pytest.mark.parametrize(("crud_error", "expected_status"), _DB_ERROR_ARMS)
async def test_restore_org_member_db_error_mapping(
    sqlite_session: AsyncSession,
    monkeypatch: pytest.MonkeyPatch,
    crud_error: Exception,
    expected_status: int,
) -> None:
    async with sqlite_session.begin():
        await _seed_org(sqlite_session, org_id=ORG_A, name="Acme", slug="acme")
        member = await _seed_account(sqlite_session, email="a@example.com")
        await _seed_member(sqlite_session, org_id=ORG_A, account=member, role="runner", deactivated=True)

    monkeypatch.setattr(admin_orgs, "get_org_member", AsyncMock(side_effect=crud_error))

    async with _client(sqlite_session, SYS_ADMIN) as client:
        resp = await client.post(f"/api/v1/admin/orgs/{ORG_A}/members/{member.id}/restore")

    assert resp.status_code == expected_status


@pytest.mark.anyio
async def test_update_member_role_rejects_deactivated_membership(sqlite_session: AsyncSession) -> None:
    async with sqlite_session.begin():
        await _seed_org(sqlite_session, org_id=ORG_A, name="Acme", slug="acme")
        admin = await _seed_account(sqlite_session, email="admin@example.com")
        departed = await _seed_account(sqlite_session, email="gone@example.com", offset_seconds=1)
        await _seed_member(sqlite_session, org_id=ORG_A, account=admin, role="admin")
        await _seed_member(sqlite_session, org_id=ORG_A, account=departed, role="runner", deactivated=True)

    async with _client(sqlite_session, SYS_ADMIN) as client:
        resp = await client.put(f"/api/v1/admin/orgs/{ORG_A}/members/{departed.id}", json={"role": "operator"})

    assert resp.status_code == 404


@pytest.mark.anyio
async def test_delete_member_rejects_deactivated_membership(sqlite_session: AsyncSession) -> None:
    async with sqlite_session.begin():
        await _seed_org(sqlite_session, org_id=ORG_A, name="Acme", slug="acme")
        admin = await _seed_account(sqlite_session, email="admin@example.com")
        departed = await _seed_account(sqlite_session, email="gone@example.com", offset_seconds=1)
        await _seed_member(sqlite_session, org_id=ORG_A, account=admin, role="admin")
        await _seed_member(sqlite_session, org_id=ORG_A, account=departed, role="runner", deactivated=True)

    async with _client(sqlite_session, SYS_ADMIN) as client:
        resp = await client.delete(f"/api/v1/admin/orgs/{ORG_A}/members/{departed.id}")

    assert resp.status_code == 404


@pytest.mark.anyio
async def test_restore_member_reactivates_membership(sqlite_session: AsyncSession) -> None:
    async with sqlite_session.begin():
        await _seed_org(sqlite_session, org_id=ORG_A, name="Acme", slug="acme")
        admin = await _seed_account(sqlite_session, email="admin@example.com")
        departed = await _seed_account(sqlite_session, email="gone@example.com", offset_seconds=1)
        await _seed_member(sqlite_session, org_id=ORG_A, account=admin, role="admin")
        await _seed_member(sqlite_session, org_id=ORG_A, account=departed, role="runner", deactivated=True)

    async with _client(sqlite_session, SYS_ADMIN) as client:
        resp = await client.post(f"/api/v1/admin/orgs/{ORG_A}/members/{departed.id}/restore")

    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["is_active"] is True
    assert body["deactivated_at"] is None
    assert body["role"] == "runner"
    async with _client(sqlite_session, SYS_ADMIN) as client:
        listed = await client.get(f"/api/v1/admin/orgs/{ORG_A}/members")
    by_email = {item["email"]: item for item in listed.json()["items"]}
    assert by_email["gone@example.com"]["is_active"] is True
    assert by_email["gone@example.com"]["deactivated_at"] is None
    async with _client(sqlite_session, SYS_ADMIN) as client:
        orgs = await client.get("/api/v1/admin/orgs")
    assert orgs.json()["items"][0]["member_count"] == 2


@pytest.mark.anyio
async def test_restore_member_reports_inactive_account_after_restore(sqlite_session: AsyncSession) -> None:
    async with sqlite_session.begin():
        await _seed_org(sqlite_session, org_id=ORG_A, name="Acme", slug="acme")
        admin = await _seed_account(sqlite_session, email="admin@example.com")
        disabled = await _seed_account(sqlite_session, email="disabled@example.com", offset_seconds=1, active=False)
        await _seed_member(sqlite_session, org_id=ORG_A, account=admin, role="admin")
        await _seed_member(sqlite_session, org_id=ORG_A, account=disabled, role="runner", deactivated=True)

    async with _client(sqlite_session, SYS_ADMIN) as client:
        resp = await client.post(f"/api/v1/admin/orgs/{ORG_A}/members/{disabled.id}/restore")

    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["is_active"] is False
    assert body["deactivated_at"] is None
    assert body["role"] == "runner"
    async with _client(sqlite_session, SYS_ADMIN) as client:
        listed = await client.get(f"/api/v1/admin/orgs/{ORG_A}/members")
    by_email = {item["email"]: item for item in listed.json()["items"]}
    assert by_email["disabled@example.com"]["is_active"] is False
    assert by_email["disabled@example.com"]["deactivated_at"] is None


@pytest.mark.anyio
async def test_restore_member_missing_member_returns_404(sqlite_session: AsyncSession) -> None:
    async with sqlite_session.begin():
        await _seed_org(sqlite_session, org_id=ORG_A, name="Acme", slug="acme")

    async with _client(sqlite_session, SYS_ADMIN) as client:
        resp = await client.post(f"/api/v1/admin/orgs/{ORG_A}/members/{TARGET_ACCOUNT}/restore")

    assert resp.status_code == 404


@pytest.mark.anyio
async def test_restore_member_missing_org_returns_404(sqlite_session: AsyncSession) -> None:
    async with _client(sqlite_session, SYS_ADMIN) as client:
        resp = await client.post(f"/api/v1/admin/orgs/{ORG_A}/members/{TARGET_ACCOUNT}/restore")

    assert resp.status_code == 404


@pytest.mark.anyio
async def test_restore_member_reserved_org_returns_404(sqlite_session: AsyncSession) -> None:
    async with _client(sqlite_session, SYS_ADMIN) as client:
        resp = await client.post(f"/api/v1/admin/orgs/{SYSTEM_ORG_ID}/members/{TARGET_ACCOUNT}/restore")

    assert resp.status_code == 404


@pytest.mark.anyio
async def test_restore_member_rejects_service_account(sqlite_session: AsyncSession) -> None:
    async with sqlite_session.begin():
        await _seed_org(sqlite_session, org_id=ORG_A, name="Acme", slug="acme")
        admin = await _seed_account(sqlite_session, email="admin@example.com")
        service = await _seed_account(sqlite_session, email=None, display_name="Service Bot", kind="service", offset_seconds=1)
        await _seed_member(sqlite_session, org_id=ORG_A, account=admin, role="admin")
        await _seed_member(sqlite_session, org_id=ORG_A, account=service, role="runner", deactivated=True)

    async with _client(sqlite_session, SYS_ADMIN) as client:
        resp = await client.post(f"/api/v1/admin/orgs/{ORG_A}/members/{service.id}/restore")

    assert resp.status_code == 422


@pytest.mark.anyio
async def test_list_members_returns_account_fields_and_liveness(sqlite_session: AsyncSession) -> None:
    async with sqlite_session.begin():
        await _seed_org(sqlite_session, org_id=ORG_A, name="Acme", slug="acme")
        active = await _seed_account(sqlite_session, email="active@example.com", display_name="Active User", offset_seconds=0)
        departed = await _seed_account(sqlite_session, email="departed@example.com", display_name="Departed User", offset_seconds=1)
        disabled = await _seed_account(sqlite_session, email="disabled@example.com", display_name="Disabled User", active=False, offset_seconds=2)
        service = await _seed_account(sqlite_session, email=None, display_name="Service Bot", kind="service", offset_seconds=3)
        await _seed_member(sqlite_session, org_id=ORG_A, account=active, role="admin")
        await _seed_member(sqlite_session, org_id=ORG_A, account=departed, role="runner", deactivated=True)
        await _seed_member(sqlite_session, org_id=ORG_A, account=disabled, role="viewer")
        await _seed_member(sqlite_session, org_id=ORG_A, account=service, role="runner")

    async with _client(sqlite_session, SYS_ADMIN) as client:
        resp = await client.get(f"/api/v1/admin/orgs/{ORG_A}/members")

    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["total"] == 3
    assert body["page"] == 1
    assert body["page_size"] == 20
    by_email = {item["email"]: item for item in body["items"]}
    assert by_email["active@example.com"]["account_id"] == str(active.id)
    assert by_email["active@example.com"]["display_name"] == "Active User"
    assert by_email["active@example.com"]["role"] == "admin"
    assert by_email["active@example.com"]["is_active"] is True
    assert by_email["active@example.com"]["deactivated_at"] is None
    assert by_email["departed@example.com"]["is_active"] is False
    assert by_email["departed@example.com"]["deactivated_at"].startswith("2026-02-01T00:00:00")
    # A globally inactive account with a live membership is revoked (is_active
    # False) but its membership is NOT tombstoned: the admin routes gate role
    # changes and removal on the tombstone, so the fact must be distinguishable.
    assert by_email["disabled@example.com"]["is_active"] is False
    assert by_email["disabled@example.com"]["deactivated_at"] is None


@pytest.mark.anyio
async def test_list_members_paginates(sqlite_session: AsyncSession) -> None:
    async with sqlite_session.begin():
        await _seed_org(sqlite_session, org_id=ORG_A, name="Acme", slug="acme")
        first = await _seed_account(sqlite_session, email="first@example.com", offset_seconds=0)
        second = await _seed_account(sqlite_session, email="second@example.com", offset_seconds=1)
        await _seed_member(sqlite_session, org_id=ORG_A, account=first, role="admin")
        await _seed_member(sqlite_session, org_id=ORG_A, account=second, role="runner")

    async with _client(sqlite_session, SYS_ADMIN) as client:
        resp = await client.get(f"/api/v1/admin/orgs/{ORG_A}/members?page=2&page_size=1")

    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["total"] == 2
    assert body["page"] == 2
    assert body["page_size"] == 1
    assert [item["email"] for item in body["items"]] == ["second@example.com"]


@pytest.mark.anyio
async def test_list_members_missing_org_returns_404(sqlite_session: AsyncSession) -> None:
    async with _client(sqlite_session, SYS_ADMIN) as client:
        resp = await client.get(f"/api/v1/admin/orgs/{ORG_A}/members")

    assert resp.status_code == 404


@pytest.mark.anyio
async def test_list_members_reserved_org_returns_404(sqlite_session: AsyncSession) -> None:
    async with _client(sqlite_session, SYS_ADMIN) as client:
        resp = await client.get(f"/api/v1/admin/orgs/{SYSTEM_ORG_ID}/members")

    assert resp.status_code == 404


@pytest.mark.anyio
async def test_update_member_role_changes_role(sqlite_session: AsyncSession) -> None:
    async with sqlite_session.begin():
        await _seed_org(sqlite_session, org_id=ORG_A, name="Acme", slug="acme")
        admin = await _seed_account(sqlite_session, email="admin@example.com")
        member = await _seed_account(sqlite_session, email="a@example.com", offset_seconds=1)
        await _seed_member(sqlite_session, org_id=ORG_A, account=admin, role="admin")
        await _seed_member(sqlite_session, org_id=ORG_A, account=member, role="viewer")

    async with _client(sqlite_session, SYS_ADMIN) as client:
        resp = await client.put(f"/api/v1/admin/orgs/{ORG_A}/members/{member.id}", json={"role": "operator"})

    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["role"] == "operator"
    assert body["account_id"] == str(member.id)
    assert body["is_active"] is True

    async with _client(sqlite_session, SYS_ADMIN) as client:
        listed = await client.get(f"/api/v1/admin/orgs/{ORG_A}/members")
    roles = {item["account_id"]: item["role"] for item in listed.json()["items"]}
    assert roles[str(member.id)] == "operator"
    assert roles[str(admin.id)] == "admin"


@pytest.mark.anyio
async def test_update_member_role_rejects_invalid_role(sqlite_session: AsyncSession) -> None:
    async with sqlite_session.begin():
        await _seed_org(sqlite_session, org_id=ORG_A, name="Acme", slug="acme")
        member = await _seed_account(sqlite_session, email="a@example.com")
        await _seed_member(sqlite_session, org_id=ORG_A, account=member, role="viewer")

    async with _client(sqlite_session, SYS_ADMIN) as client:
        resp = await client.put(f"/api/v1/admin/orgs/{ORG_A}/members/{member.id}", json={"role": "owner"})

    assert resp.status_code == 422


@pytest.mark.anyio
async def test_update_member_role_non_member_returns_404(sqlite_session: AsyncSession) -> None:
    async with sqlite_session.begin():
        await _seed_org(sqlite_session, org_id=ORG_A, name="Acme", slug="acme")
        stranger = await _seed_account(sqlite_session, email="stranger@example.com")

    async with _client(sqlite_session, SYS_ADMIN) as client:
        resp = await client.put(f"/api/v1/admin/orgs/{ORG_A}/members/{stranger.id}", json={"role": "operator"})

    assert resp.status_code == 404


@pytest.mark.anyio
async def test_update_member_role_missing_org_returns_404(sqlite_session: AsyncSession) -> None:
    async with _client(sqlite_session, SYS_ADMIN) as client:
        resp = await client.put(f"/api/v1/admin/orgs/{ORG_A}/members/{uuid4()}", json={"role": "operator"})

    assert resp.status_code == 404


@pytest.mark.anyio
async def test_update_member_role_reserved_org_returns_404(sqlite_session: AsyncSession) -> None:
    async with _client(sqlite_session, SYS_ADMIN) as client:
        resp = await client.put(f"/api/v1/admin/orgs/{SYSTEM_ORG_ID}/members/{uuid4()}", json={"role": "operator"})

    assert resp.status_code == 404


@pytest.mark.anyio
async def test_update_member_role_refuses_last_admin_demotion(sqlite_session: AsyncSession) -> None:
    async with sqlite_session.begin():
        await _seed_org(sqlite_session, org_id=ORG_A, name="Acme", slug="acme")
        admin = await _seed_account(sqlite_session, email="admin@example.com")
        await _seed_member(sqlite_session, org_id=ORG_A, account=admin, role="admin")

    async with _client(sqlite_session, SYS_ADMIN) as client:
        resp = await client.put(f"/api/v1/admin/orgs/{ORG_A}/members/{admin.id}", json={"role": "viewer"})

    assert resp.status_code == 422
    assert "last admin" in resp.json()["detail"].lower()

    async with _client(sqlite_session, SYS_ADMIN) as client:
        listed = await client.get(f"/api/v1/admin/orgs/{ORG_A}/members")
    assert listed.json()["items"][0]["role"] == "admin"


@pytest.mark.anyio
async def test_update_member_role_rejects_service_account(sqlite_session: AsyncSession) -> None:
    async with sqlite_session.begin():
        await _seed_org(sqlite_session, org_id=ORG_A, name="Acme", slug="acme")
        admin = await _seed_account(sqlite_session, email="admin@example.com")
        service = await _seed_account(sqlite_session, email=None, display_name="Service Bot", kind="service", offset_seconds=1)
        await _seed_member(sqlite_session, org_id=ORG_A, account=admin, role="admin")
        await _seed_member(sqlite_session, org_id=ORG_A, account=service, role="runner")

    async with _client(sqlite_session, SYS_ADMIN) as client:
        resp = await client.put(f"/api/v1/admin/orgs/{ORG_A}/members/{service.id}", json={"role": "operator"})

    assert resp.status_code == 422
    assert "Service accounts" in resp.json()["detail"]


@pytest.mark.anyio
async def test_update_member_role_rejects_break_glass_account(sqlite_session: AsyncSession) -> None:
    async with sqlite_session.begin():
        await _seed_org(sqlite_session, org_id=ORG_A, name="Acme", slug="acme")
        admin = await _seed_account(sqlite_session, email="admin@example.com")
        recovery = await _seed_account(sqlite_session, email="recovery@example.com", is_break_glass=True, offset_seconds=1)
        await _seed_member(sqlite_session, org_id=ORG_A, account=admin, role="admin")
        await _seed_member(sqlite_session, org_id=ORG_A, account=recovery, role="operator")

    async with _client(sqlite_session, SYS_ADMIN) as client:
        resp = await client.put(f"/api/v1/admin/orgs/{ORG_A}/members/{recovery.id}", json={"role": "admin"})

    assert resp.status_code == 422
    assert "Break-glass" in resp.json()["detail"]


@pytest.mark.anyio
async def test_update_member_role_guard_unavailable_returns_503(
    sqlite_session: AsyncSession,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async with sqlite_session.begin():
        await _seed_org(sqlite_session, org_id=ORG_A, name="Acme", slug="acme")
        member = await _seed_account(sqlite_session, email="a@example.com")
        await _seed_member(sqlite_session, org_id=ORG_A, account=member, role="viewer")

    monkeypatch.setattr(
        admin_orgs,
        "assert_not_last_admin",
        AsyncMock(side_effect=LastAdminLockoutUnavailableError(org_id=ORG_A)),
    )

    async with _client(sqlite_session, SYS_ADMIN) as client:
        resp = await client.put(f"/api/v1/admin/orgs/{ORG_A}/members/{member.id}", json={"role": "operator"})

    assert resp.status_code == 503


@pytest.mark.anyio
async def test_delete_member_deactivates_and_revokes_access(sqlite_session: AsyncSession) -> None:
    async with sqlite_session.begin():
        await _seed_org(sqlite_session, org_id=ORG_A, name="Acme", slug="acme")
        admin = await _seed_account(sqlite_session, email="admin@example.com")
        member = await _seed_account(sqlite_session, email="member@example.com", offset_seconds=1)
        await _seed_member(sqlite_session, org_id=ORG_A, account=admin, role="admin")
        await _seed_member(sqlite_session, org_id=ORG_A, account=member, role="runner")
        family = TokenFamily(family_id=uuid4(), account_id=member.id, organisation_id=ORG_A, is_blacklisted=False)
        api_key = OrgApiKey(
            id=uuid4(),
            account_id=member.id,
            organisation_id=ORG_A,
            name="member-key",
            lookup_prefix="abc12345",
            hashed_secret="h" * 64,
            role="operator",
            scope="org",
            expires_at=datetime(2027, 1, 1, tzinfo=UTC),
        )
        sqlite_session.add_all([family, api_key])

    async with _client(sqlite_session, SYS_ADMIN) as client:
        resp = await client.delete(f"/api/v1/admin/orgs/{ORG_A}/members/{member.id}")

    assert resp.status_code == 204
    async with _client(sqlite_session, SYS_ADMIN) as client:
        listed = await client.get(f"/api/v1/admin/orgs/{ORG_A}/members")
    assert listed.json()["total"] == 2
    by_email = {item["email"]: item for item in listed.json()["items"]}
    assert by_email["member@example.com"]["is_active"] is False
    assert by_email["member@example.com"]["deactivated_at"] is not None
    assert by_email["admin@example.com"]["is_active"] is True
    assert by_email["admin@example.com"]["deactivated_at"] is None
    async with _client(sqlite_session, SYS_ADMIN) as client:
        orgs = await client.get("/api/v1/admin/orgs")
    assert orgs.json()["items"][0]["member_count"] == 1

    async with sqlite_session.begin():
        blacklisted = (await sqlite_session.execute(select(TokenFamily.is_blacklisted).where(TokenFamily.family_id == family.family_id))).scalar_one()
        revoked = (await sqlite_session.execute(select(OrgApiKey.revoked_at, OrgApiKey.revocation_reason).where(OrgApiKey.id == api_key.id))).one()
    assert blacklisted is True
    assert revoked[0] is not None
    assert revoked[1] == "operator"


@pytest.mark.anyio
async def test_delete_member_removes_team_memberships(sqlite_session: AsyncSession) -> None:
    team_id = uuid4()
    async with sqlite_session.begin():
        await _seed_org(sqlite_session, org_id=ORG_A, name="Acme", slug="acme")
        admin = await _seed_account(sqlite_session, email="admin@example.com")
        member = await _seed_account(sqlite_session, email="member@example.com", offset_seconds=1)
        teammate = await _seed_account(sqlite_session, email="teammate@example.com", offset_seconds=2)
        await _seed_member(sqlite_session, org_id=ORG_A, account=admin, role="admin")
        await _seed_member(sqlite_session, org_id=ORG_A, account=member, role="runner")
        await _seed_member(sqlite_session, org_id=ORG_A, account=teammate, role="runner")
        sqlite_session.add_all(
            [
                TeamMembership(organisation_id=ORG_A, team_id=team_id, account_id=member.id, role="viewer"),
                TeamMembership(organisation_id=ORG_A, team_id=team_id, account_id=teammate.id, role="viewer"),
            ]
        )

    async with _client(sqlite_session, SYS_ADMIN) as client:
        resp = await client.delete(f"/api/v1/admin/orgs/{ORG_A}/members/{member.id}")

    assert resp.status_code == 204, resp.text
    async with sqlite_session.begin():
        remaining = (await sqlite_session.execute(select(TeamMembership.account_id).where(TeamMembership.team_id == team_id))).scalars().all()
    assert remaining == [teammate.id]


@pytest.mark.anyio
async def test_delete_member_clears_stale_scim_deleted_marker(sqlite_session: AsyncSession) -> None:
    async with sqlite_session.begin():
        await _seed_org(sqlite_session, org_id=ORG_A, name="Acme", slug="acme")
        admin = await _seed_account(sqlite_session, email="admin@example.com")
        member = await _seed_account(sqlite_session, email="member@example.com", offset_seconds=1)
        await _seed_member(sqlite_session, org_id=ORG_A, account=admin, role="admin")
        await _seed_member(
            sqlite_session,
            org_id=ORG_A,
            account=member,
            role="runner",
            scim_deleted_at=datetime(2026, 3, 1, tzinfo=UTC),
        )

    async with _client(sqlite_session, SYS_ADMIN) as client:
        resp = await client.delete(f"/api/v1/admin/orgs/{ORG_A}/members/{member.id}")

    assert resp.status_code == 204
    async with sqlite_session.begin():
        row = (
            await sqlite_session.execute(
                select(OrgMembership.deactivated_at, OrgMembership.scim_deleted_at).where(
                    OrgMembership.account_id == member.id,
                    OrgMembership.organisation_id == ORG_A,
                )
            )
        ).one()
    assert row[0] is not None
    assert row[1] is None


@pytest.mark.anyio
async def test_delete_member_rejects_service_account(sqlite_session: AsyncSession) -> None:
    async with sqlite_session.begin():
        await _seed_org(sqlite_session, org_id=ORG_A, name="Acme", slug="acme")
        admin = await _seed_account(sqlite_session, email="admin@example.com")
        service = await _seed_account(sqlite_session, email=None, display_name="Service Bot", kind="service", offset_seconds=1)
        await _seed_member(sqlite_session, org_id=ORG_A, account=admin, role="admin")
        await _seed_member(sqlite_session, org_id=ORG_A, account=service, role="runner")

    async with _client(sqlite_session, SYS_ADMIN) as client:
        resp = await client.delete(f"/api/v1/admin/orgs/{ORG_A}/members/{service.id}")

    assert resp.status_code == 422
    assert "Service accounts" in resp.json()["detail"]


@pytest.mark.anyio
async def test_delete_member_rejects_self_removal(sqlite_session: AsyncSession) -> None:
    async with sqlite_session.begin():
        await _seed_org(sqlite_session, org_id=ORG_A, name="Acme", slug="acme")
        admin = await _seed_account(
            sqlite_session,
            account_id=SYS_ADMIN.account_id,
            email="admin@example.com",
        )
        await _seed_member(sqlite_session, org_id=ORG_A, account=admin, role="admin")

    async with _client(sqlite_session, SYS_ADMIN) as client:
        resp = await client.delete(f"/api/v1/admin/orgs/{ORG_A}/members/{SYS_ADMIN.account_id}")

    assert resp.status_code == 422
    assert "yourself" in resp.json()["detail"]


@pytest.mark.anyio
async def test_delete_member_refuses_last_admin(sqlite_session: AsyncSession) -> None:
    async with sqlite_session.begin():
        await _seed_org(sqlite_session, org_id=ORG_A, name="Acme", slug="acme")
        admin = await _seed_account(sqlite_session, email="admin@example.com")
        await _seed_member(sqlite_session, org_id=ORG_A, account=admin, role="admin")

    async with _client(sqlite_session, SYS_ADMIN) as client:
        resp = await client.delete(f"/api/v1/admin/orgs/{ORG_A}/members/{admin.id}")

    assert resp.status_code == 422
    async with _client(sqlite_session, SYS_ADMIN) as client:
        listed = await client.get(f"/api/v1/admin/orgs/{ORG_A}/members")
    items = listed.json()["items"]
    assert len(items) == 1
    assert items[0]["is_active"] is True


@pytest.mark.anyio
async def test_delete_member_guard_unavailable_returns_503(
    sqlite_session: AsyncSession,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async with sqlite_session.begin():
        await _seed_org(sqlite_session, org_id=ORG_A, name="Acme", slug="acme")
        member = await _seed_account(sqlite_session, email="member@example.com")
        await _seed_member(sqlite_session, org_id=ORG_A, account=member, role="runner")

    monkeypatch.setattr(
        admin_orgs,
        "assert_not_last_admin",
        AsyncMock(side_effect=LastAdminLockoutUnavailableError(org_id=ORG_A)),
    )

    async with _client(sqlite_session, SYS_ADMIN) as client:
        resp = await client.delete(f"/api/v1/admin/orgs/{ORG_A}/members/{member.id}")

    assert resp.status_code == 503


@pytest.mark.anyio
async def test_delete_member_non_member_returns_404(sqlite_session: AsyncSession) -> None:
    async with sqlite_session.begin():
        await _seed_org(sqlite_session, org_id=ORG_A, name="Acme", slug="acme")
        stranger = await _seed_account(sqlite_session, email="stranger@example.com")

    async with _client(sqlite_session, SYS_ADMIN) as client:
        resp = await client.delete(f"/api/v1/admin/orgs/{ORG_A}/members/{stranger.id}")

    assert resp.status_code == 404


@pytest.mark.anyio
async def test_delete_member_missing_org_returns_404(sqlite_session: AsyncSession) -> None:
    async with _client(sqlite_session, SYS_ADMIN) as client:
        resp = await client.delete(f"/api/v1/admin/orgs/{ORG_A}/members/{uuid4()}")

    assert resp.status_code == 404


@pytest.mark.anyio
async def test_delete_member_reserved_org_returns_404(sqlite_session: AsyncSession) -> None:
    async with _client(sqlite_session, SYS_ADMIN) as client:
        resp = await client.delete(f"/api/v1/admin/orgs/{SYSTEM_ORG_ID}/members/{uuid4()}")

    assert resp.status_code == 404
