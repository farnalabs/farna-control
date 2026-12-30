"""Real-session lifecycle and pagination coverage for SCIM (FAR-3228/FAR-3549).

Runs the REAL SCIM routes against a REAL SQLite session so the lifecycle
policy and the SQL paging/exclusion contract are exercised end to end in the
unit tier:

* a deactivated membership (``active=false`` through PUT/PATCH) stays a visible
  SCIM resource: GET is 200 with ``active=false``, LIST includes it, filters
  ``active eq false`` match it and ``active eq true`` do not, and userName /
  externalId lookups still find it;
* ``DELETE`` stamps BOTH ``deactivated_at`` and ``scim_deleted_at``: GET is 404
  ``noTarget``, LIST excludes it and a filter cannot resurrect it;
* ``active=true`` reactivates a deactivated membership; a SCIM-deleted
  membership is absent for GET/PUT/PATCH by id and is only revived by POST with
  the same externalId/userName, which clears both markers;
* a revive never lifts the operator-only ``accounts.active`` ban (effective
  ``active`` is the conjunction of the global flag and a live membership);
* DELETE is idempotent (204 on a repeat) and never touches a break-glass row;
* LIST excludes SCIM-deleted memberships, service principals and break-glass
  accounts before paging, so itemsPerPage is the number returned and
  totalResults is exact; a deactivated-but-visible user is not excluded;
* group member resolution requires a LIVE membership, so a deactivated
  membership is rejected as invalid.

The only replaced seam is the Postgres-only ``deactivate_break_glass`` SECURITY
DEFINER: the fakes perform the same raw UPDATE the function does (and the
delete fake also stamps ``scim_deleted_at``), so the identity-map and query
paths are exercised for real.
"""

from __future__ import annotations

import asyncio
import uuid
from collections.abc import AsyncGenerator, Generator
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, patch

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker, create_async_engine

from farna.api.dependencies import _get_engine, get_db_session
from farna.api.main import app
from farna.auth.scim_auth import ScimPrincipal, get_scim_plan_context, get_scim_principal
from farna.core.feature_flags import DbPlanContext, FeatureFlagRegistry
from farna.db.models.account import Account
from farna.db.models.base import Base
from farna.db.models.org_membership import OrgMembership
from farna.db.models.organisation import Organisation
from farna.db.models.team import Team
from farna.db.models.team_membership import TeamMembership
from farna.settings import get_settings
from tests.unit.scim.helpers import (
    AUTH_HEADERS,
    ORG_ID,
    PATCH_USER_ACTIVATE_BODY,
    PATCH_USER_BODY,
    assert_scim_error,
    make_settings,
)

_ADMIN_ID = uuid.UUID("00000000-0000-0000-0000-000000000010")
_SERVICE_ID = uuid.UUID("00000000-0000-0000-0000-000000000011")
_BREAK_GLASS_ID = uuid.UUID("00000000-0000-0000-0000-000000000012")
_TOMBSTONED_ID = uuid.UUID("00000000-0000-0000-0000-000000000013")
_BANNED_ID = uuid.UUID("00000000-0000-0000-0000-000000000014")
_LIVE_1_ID = uuid.UUID("00000000-0000-0000-0000-000000000015")
_LIVE_2_ID = uuid.UUID("00000000-0000-0000-0000-000000000016")
_LIVE_3_ID = uuid.UUID("00000000-0000-0000-0000-000000000017")
_SUSPENDED_ID = uuid.UUID("00000000-0000-0000-0000-000000000018")

_TEAM_1_ID = uuid.UUID("00000000-0000-0000-0000-000000000021")
_TEAM_2_ID = uuid.UUID("00000000-0000-0000-0000-000000000022")
_TEAM_3_ID = uuid.UUID("00000000-0000-0000-0000-000000000023")
_TEAM_DELETED_ID = uuid.UUID("00000000-0000-0000-0000-000000000024")

_LIVE_EMAILS = {
    _ADMIN_ID: "admin@example.com",
    _LIVE_1_ID: "live1@example.com",
    _LIVE_2_ID: "live2@example.com",
    _LIVE_3_ID: "live3@example.com",
}
_EMAILS = {
    **_LIVE_EMAILS,
    _SUSPENDED_ID: "suspended@example.com",
    _BANNED_ID: "banned@example.com",
    _TOMBSTONED_ID: "tombstoned@example.com",
    _BREAK_GLASS_ID: "break-glass@example.com",
}
_EXCLUDED_IDS = {
    str(_SERVICE_ID),
    str(_BREAK_GLASS_ID),
    str(_TOMBSTONED_ID),
}
_TABLES = [Organisation.__table__, Account.__table__, OrgMembership.__table__, Team.__table__, TeamMembership.__table__]


def _account(
    account_id: uuid.UUID,
    email: str | None,
    display_name: str,
    *,
    created_at: datetime,
    active: bool = True,
    kind: str = "human",
    is_break_glass: bool = False,
) -> Account:
    account = Account(
        id=account_id,
        email=email,
        display_name=display_name,
        kind=kind,
        auth_provider="local" if kind == "human" else None,
        password_hash=None,
        active=active,
        must_change_password=False,
        is_system_admin=False,
        is_break_glass=is_break_glass,
        preferences={},
        created_at=created_at,
        updated_at=created_at,
    )
    if is_break_glass:
        account.break_glass_expires_at = datetime(2030, 1, 1, tzinfo=UTC)
    return account


def _membership(
    account_id: uuid.UUID,
    *,
    role: str = "runner",
    deactivated_at: datetime | None = None,
    scim_deleted_at: datetime | None = None,
    scim_external_id: str | None = None,
) -> OrgMembership:
    return OrgMembership(
        organisation_id=ORG_ID,
        account_id=account_id,
        role=role,
        deactivated_at=deactivated_at,
        scim_deleted_at=scim_deleted_at,
        scim_external_id=scim_external_id,
    )


def _team(team_id: uuid.UUID, name: str, *, created_at: datetime, deleted_at: datetime | None = None) -> Team:
    return Team(
        id=team_id,
        organisation_id=ORG_ID,
        name=name,
        account_id=_ADMIN_ID,
        notification_endpoints=[],
        settings={},
        created_at=created_at,
        updated_at=created_at,
        deleted_at=deleted_at,
    )


async def _seed(engine: AsyncEngine) -> None:
    async with engine.begin() as conn:
        await conn.run_sync(lambda sync_conn: Base.metadata.create_all(sync_conn, tables=_TABLES))
    maker = async_sessionmaker(engine, expire_on_commit=False)
    async with maker() as session, session.begin():
        session.add(Organisation(id=ORG_ID, name="SCIM Lifecycle Org", slug="scim-lifecycle-org"))
        # Service and break-glass accounts get the EARLIEST timestamps so a
        session.add(_account(_SERVICE_ID, None, "SCIM Service", kind="service", created_at=datetime(2020, 1, 1, tzinfo=UTC)))
        session.add(
            _account(
                _BREAK_GLASS_ID,
                "break-glass@example.com",
                "Break Glass",
                is_break_glass=True,
                created_at=datetime(2020, 1, 2, tzinfo=UTC),
            )
        )
        session.add(_account(_TOMBSTONED_ID, "tombstoned@example.com", "Tombstoned", created_at=datetime(2020, 1, 3, tzinfo=UTC)))
        session.add(
            _account(
                _BANNED_ID,
                "banned@example.com",
                "Banned",
                active=False,
                created_at=datetime(2020, 1, 4, tzinfo=UTC),
            )
        )
        session.add(_account(_SUSPENDED_ID, "suspended@example.com", "Suspended", created_at=datetime(2020, 1, 5, tzinfo=UTC)))
        session.add(_account(_ADMIN_ID, "admin@example.com", "Admin", created_at=datetime(2020, 1, 6, tzinfo=UTC)))
        session.add(_account(_LIVE_1_ID, "live1@example.com", "Live One", created_at=datetime(2020, 1, 7, tzinfo=UTC)))
        session.add(_account(_LIVE_2_ID, "live2@example.com", "Live Two", created_at=datetime(2020, 1, 8, tzinfo=UTC)))
        session.add(_account(_LIVE_3_ID, "live3@example.com", "Live Three", created_at=datetime(2020, 1, 9, tzinfo=UTC)))

        session.add(_membership(_ADMIN_ID, role="admin"))
        session.add(_membership(_SERVICE_ID, role="viewer"))
        session.add(_membership(_BREAK_GLASS_ID, role="operator"))
        session.add(
            _membership(
                _TOMBSTONED_ID,
                deactivated_at=datetime(2025, 1, 1, tzinfo=UTC),
                scim_deleted_at=datetime(2025, 1, 1, tzinfo=UTC),
                scim_external_id="ext-deleted",
            )
        )
        session.add(_membership(_BANNED_ID))
        session.add(
            _membership(
                _SUSPENDED_ID,
                deactivated_at=datetime(2025, 1, 2, tzinfo=UTC),
                scim_external_id="ext-suspended",
            )
        )
        session.add(_membership(_LIVE_1_ID, scim_external_id="ext-live1"))
        session.add(_membership(_LIVE_2_ID, scim_external_id="ext-live2"))
        session.add(_membership(_LIVE_3_ID))

        session.add(_team(_TEAM_DELETED_ID, "Deleted Team", created_at=datetime(2020, 1, 1, tzinfo=UTC), deleted_at=datetime(2025, 1, 1, tzinfo=UTC)))
        session.add(_team(_TEAM_1_ID, "Alpha Team", created_at=datetime(2020, 1, 2, tzinfo=UTC)))
        session.add(_team(_TEAM_2_ID, "Beta Team", created_at=datetime(2020, 1, 3, tzinfo=UTC)))
        session.add(_team(_TEAM_3_ID, "Gamma Team", created_at=datetime(2020, 1, 4, tzinfo=UTC)))


async def _fake_deactivate(
    session: AsyncSession,
    org_id: uuid.UUID,
    user_id: uuid.UUID,
    *,
    caller_account_id: uuid.UUID,
) -> Account | None:
    """Mirror the SECURITY DEFINER's identity-map-blind membership tombstone."""
    from farna.db.crud.account import get_account_by_id

    account = await get_account_by_id(session, user_id)
    if account is None:
        return None
    await session.execute(
        text("UPDATE org_memberships SET deactivated_at = CURRENT_TIMESTAMP, scim_deleted_at = NULL WHERE account_id = :account_id AND organisation_id = :org_id"),
        {"account_id": user_id.hex, "org_id": org_id.hex},
    )
    await session.refresh(account)
    return account


async def _fake_delete(
    session: AsyncSession,
    org_id: uuid.UUID,
    user_id: uuid.UUID,
    *,
    caller_account_id: uuid.UUID,
) -> bool:
    await _fake_deactivate(session, org_id, user_id, caller_account_id=caller_account_id)
    await session.execute(
        text("UPDATE org_memberships SET scim_deleted_at = CURRENT_TIMESTAMP WHERE account_id = :account_id AND organisation_id = :org_id"),
        {"account_id": user_id.hex, "org_id": org_id.hex},
    )
    return True


def _read_account_active(engine: AsyncEngine, account_id: uuid.UUID) -> bool:
    async def _read() -> bool:
        async with engine.connect() as conn:
            row = await conn.execute(text("SELECT active FROM accounts WHERE id = :account_id"), {"account_id": account_id.hex})
            return bool(row.scalar_one())

    return asyncio.run(_read())


def _read_membership_markers(engine: AsyncEngine, account_id: uuid.UUID) -> tuple[bool, bool]:
    """Return ``(deactivated_at set, scim_deleted_at set)`` for the membership."""

    async def _read() -> tuple[bool, bool]:
        async with engine.connect() as conn:
            row = await conn.execute(
                text("SELECT deactivated_at, scim_deleted_at FROM org_memberships WHERE account_id = :account_id AND organisation_id = :org_id"),
                {"account_id": account_id.hex, "org_id": ORG_ID.hex},
            )
            deactivated_at, scim_deleted_at = row.one()
            return deactivated_at is not None, scim_deleted_at is not None

    return asyncio.run(_read())


def _read_membership_live(engine: AsyncEngine, account_id: uuid.UUID) -> bool:
    return _read_membership_markers(engine, account_id)[0] is False


def _read_membership_scim_deleted(engine: AsyncEngine, account_id: uuid.UUID) -> bool:
    return _read_membership_markers(engine, account_id)[1] is True


def _put_body(email: str, *, active: bool, external_id: str | None = None) -> dict[str, object]:
    body: dict[str, object] = {
        "schemas": ["urn:ietf:params:scim:schemas:core:2.0:User"],
        "userName": email,
        "name": {"givenName": "Test", "familyName": "User"},
        "active": active,
    }
    if external_id is not None:
        body["externalId"] = external_id
    return body


@pytest.fixture
def real_client(tmp_path: Path) -> Generator[tuple[TestClient, AsyncEngine], None, None]:
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'scim-lifecycle.db'}", echo=False)
    asyncio.run(_seed(engine))

    async def override_session() -> AsyncGenerator[AsyncSession, None]:
        maker = async_sessionmaker(engine, expire_on_commit=False, autobegin=False)
        async with maker() as session:
            yield session

    overrides = {
        get_settings: lambda: make_settings(),
        get_db_session: override_session,
        _get_engine: lambda: None,
        get_scim_principal: lambda: ScimPrincipal(organisation_id=ORG_ID),
        get_scim_plan_context: lambda: DbPlanContext(FeatureFlagRegistry(current_tier="team")),
    }
    for dependency, provider in overrides.items():
        app.dependency_overrides[dependency] = provider
    try:
        with (
            patch("farna.api.routes.scim.set_rls_org", new=AsyncMock()),
            patch("farna.api.routes.scim._resolve_scim_admin_caller", new=AsyncMock(return_value=_ADMIN_ID)),
        ):
            yield TestClient(app), engine
    finally:
        for dependency in overrides:
            app.dependency_overrides.pop(dependency, None)
        asyncio.run(engine.dispose())


# ── DELETE lifecycle and idempotency ─────────────────────────────────


def test_delete_then_get_is_404_no_target_and_list_excludes(
    real_client: tuple[TestClient, AsyncEngine],
) -> None:
    client, engine = real_client
    with patch("farna.api.routes.scim.scim_delete_user_by_id", new=AsyncMock(side_effect=_fake_delete)):
        deleted = client.delete(f"/scim/v2/Users/{_LIVE_3_ID}", headers=AUTH_HEADERS)
    assert deleted.status_code == 204, deleted.text
    assert _read_membership_markers(engine, _LIVE_3_ID) == (True, True)

    fetched = client.get(f"/scim/v2/Users/{_LIVE_3_ID}", headers=AUTH_HEADERS)
    assert_scim_error(fetched, 404, scim_type="noTarget")

    filtered = client.get(
        "/scim/v2/Users",
        params={"filter": f'userName eq "{_LIVE_EMAILS[_LIVE_3_ID]}"'},
        headers=AUTH_HEADERS,
    )
    assert filtered.status_code == 200, filtered.text
    assert filtered.json()["totalResults"] == 0
    assert not filtered.json()["Resources"]

    listed = client.get("/scim/v2/Users", params={"count": 100}, headers=AUTH_HEADERS)
    assert listed.status_code == 200, listed.text
    body = listed.json()
    assert body["totalResults"] == 5
    assert str(_LIVE_3_ID) not in {resource["id"] for resource in body["Resources"]}


def test_repeat_delete_is_an_idempotent_204_without_a_second_mutation(
    real_client: tuple[TestClient, AsyncEngine],
) -> None:
    client, engine = real_client
    delete_mock = AsyncMock(side_effect=_fake_delete)
    with patch("farna.api.routes.scim.scim_delete_user_by_id", new=delete_mock):
        first = client.delete(f"/scim/v2/Users/{_LIVE_2_ID}", headers=AUTH_HEADERS)
        second = client.delete(f"/scim/v2/Users/{_LIVE_2_ID}", headers=AUTH_HEADERS)
    assert first.status_code == 204, first.text
    assert second.status_code == 204, second.text
    assert delete_mock.await_count == 1
    assert _read_membership_markers(engine, _LIVE_2_ID) == (True, True)
    assert_scim_error(client.get(f"/scim/v2/Users/{_LIVE_2_ID}", headers=AUTH_HEADERS), 404, scim_type="noTarget")


def test_delete_of_deactivated_user_stamps_scim_deleted_and_hides_it(
    real_client: tuple[TestClient, AsyncEngine],
) -> None:
    client, engine = real_client
    assert _read_membership_markers(engine, _SUSPENDED_ID) == (True, False)

    delete_mock = AsyncMock(side_effect=_fake_delete)
    with patch("farna.api.routes.scim.scim_delete_user_by_id", new=delete_mock):
        response = client.delete(f"/scim/v2/Users/{_SUSPENDED_ID}", headers=AUTH_HEADERS)
    assert response.status_code == 204, response.text
    assert delete_mock.await_count == 1
    assert _read_membership_markers(engine, _SUSPENDED_ID) == (True, True)
    assert_scim_error(client.get(f"/scim/v2/Users/{_SUSPENDED_ID}", headers=AUTH_HEADERS), 404, scim_type="noTarget")

    listed = client.get("/scim/v2/Users", params={"filter": 'userName eq "suspended@example.com"'}, headers=AUTH_HEADERS)
    assert listed.status_code == 200, listed.text
    assert listed.json()["totalResults"] == 0


def test_delete_after_external_reactivation_re_runs_the_guarded_delete(
    real_client: tuple[TestClient, AsyncEngine],
) -> None:
    """A deleted membership later made live again must be deactivated by DELETE.

    An external (non-SCIM) reactivation clears ``deactivated_at`` but leaves
    ``scim_deleted_at`` set. DELETE must not short-circuit as an idempotent
    no-op: it has to run the guarded deactivation and re-revoke access.
    """
    client, engine = real_client

    async def _reactivate_externally() -> None:
        async with engine.begin() as conn:
            await conn.execute(
                text("UPDATE org_memberships SET deactivated_at = NULL WHERE account_id = :aid AND organisation_id = :oid"),
                {"aid": _TOMBSTONED_ID.hex, "oid": ORG_ID.hex},
            )

    asyncio.run(_reactivate_externally())
    assert _read_membership_markers(engine, _TOMBSTONED_ID) == (False, True)

    reactivated = client.get(f"/scim/v2/Users/{_TOMBSTONED_ID}", headers=AUTH_HEADERS)
    assert reactivated.status_code == 200, reactivated.text
    assert reactivated.json()["active"] is True
    listed = client.get("/scim/v2/Users", params={"count": 100}, headers=AUTH_HEADERS)
    assert listed.status_code == 200, listed.text
    assert str(_TOMBSTONED_ID) in {resource["id"] for resource in listed.json()["Resources"]}

    delete_mock = AsyncMock(side_effect=_fake_delete)
    with patch("farna.api.routes.scim.scim_delete_user_by_id", new=delete_mock):
        response = client.delete(f"/scim/v2/Users/{_TOMBSTONED_ID}", headers=AUTH_HEADERS)
    assert response.status_code == 204, response.text
    assert delete_mock.await_count == 1
    assert _read_membership_markers(engine, _TOMBSTONED_ID) == (True, True)
    assert_scim_error(client.get(f"/scim/v2/Users/{_TOMBSTONED_ID}", headers=AUTH_HEADERS), 404, scim_type="noTarget")


def test_migration_0391_backfill_hides_only_pre_existing_tombstones(
    real_client: tuple[TestClient, AsyncEngine],
) -> None:
    import importlib.util
    from pathlib import Path

    _client, engine = real_client
    migration_path = Path(__file__).resolve().parents[3] / "src" / "farna" / "db" / "migrations" / "versions" / "0391_scim_deleted_at.py"
    spec = importlib.util.spec_from_file_location("scim_deleted_at_migration_0391", migration_path)
    assert spec is not None
    assert spec.loader is not None
    migration = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(migration)

    executed: list[str] = []
    dropped: list[str] = []
    added: list[str] = []

    class _FakeOp:
        @staticmethod
        def add_column(table: str, _column: object) -> None:
            added.append(table)

        @staticmethod
        def execute(sql: str) -> None:
            executed.append(sql)

        @staticmethod
        def drop_column(table: str, column: str) -> None:
            dropped.append(f"{table}.{column}")

    original_op = migration.op
    migration.op = _FakeOp()
    try:
        migration.upgrade()
        migration.downgrade()
    finally:
        migration.op = original_op

    assert added == ["org_memberships"]
    assert len(executed) == 1
    assert dropped == ["org_memberships.scim_deleted_at"]

    async def _apply_backfill() -> None:
        async with engine.begin() as conn:
            await conn.execute(text(executed[0]))

    assert _read_membership_markers(engine, _SUSPENDED_ID) == (True, False)
    asyncio.run(_apply_backfill())
    assert _read_membership_markers(engine, _SUSPENDED_ID) == (True, True)
    assert _read_membership_markers(engine, _LIVE_1_ID) == (False, False)
    assert _read_membership_markers(engine, _BANNED_ID) == (False, False)
    asyncio.run(_apply_backfill())
    assert _read_membership_markers(engine, _SUSPENDED_ID) == (True, True)
    assert _read_membership_markers(engine, _LIVE_1_ID) == (False, False)


def test_delete_of_unknown_id_is_404(real_client: tuple[TestClient, AsyncEngine]) -> None:
    client, _engine = real_client
    response = client.delete(f"/scim/v2/Users/{uuid.uuid4()}", headers=AUTH_HEADERS)
    assert_scim_error(response, 404, scim_type="noTarget")


@pytest.mark.parametrize(
    ("method", "user_id", "body"),
    [
        pytest.param("PUT", _LIVE_1_ID, _put_body(_LIVE_EMAILS[_LIVE_1_ID], active=False), id="put"),
        pytest.param("PATCH", _LIVE_2_ID, PATCH_USER_BODY, id="patch"),
    ],
)
def test_active_false_keeps_the_user_visible_and_inactive(
    real_client: tuple[TestClient, AsyncEngine],
    method: str,
    user_id: uuid.UUID,
    body: dict[str, object],
) -> None:
    client, engine = real_client
    with patch("farna.api.routes.scim.scim_deactivate_user", new=AsyncMock(side_effect=_fake_deactivate)):
        response = client.request(method, f"/scim/v2/Users/{user_id}", json=body, headers=AUTH_HEADERS)
    assert response.status_code == 200, response.text
    assert response.json()["active"] is False
    assert _read_membership_markers(engine, user_id) == (True, False)
    assert _read_account_active(engine, user_id) is True

    fetched = client.get(f"/scim/v2/Users/{user_id}", headers=AUTH_HEADERS)
    assert fetched.status_code == 200, fetched.text
    assert fetched.json()["active"] is False

    listed = client.get("/scim/v2/Users", params={"count": 100}, headers=AUTH_HEADERS)
    assert listed.status_code == 200, listed.text
    by_id = {resource["id"]: resource for resource in listed.json()["Resources"]}
    assert by_id[str(user_id)]["active"] is False

    filtered = client.get(
        "/scim/v2/Users",
        params={"filter": f'userName eq "{_LIVE_EMAILS[user_id]}"'},
        headers=AUTH_HEADERS,
    )
    assert filtered.status_code == 200, filtered.text
    assert filtered.json()["totalResults"] == 1
    assert filtered.json()["Resources"][0]["active"] is False

    inactive = client.get(
        "/scim/v2/Users",
        params={"filter": "active eq false"},
        headers=AUTH_HEADERS,
    )
    assert inactive.status_code == 200, inactive.text
    inactive_ids = {resource["id"] for resource in inactive.json()["Resources"]}
    assert str(user_id) in inactive_ids

    active = client.get("/scim/v2/Users", params={"filter": "active eq true"}, headers=AUTH_HEADERS)
    assert active.status_code == 200, active.text
    active_ids = {resource["id"] for resource in active.json()["Resources"]}
    assert str(user_id) not in active_ids


def test_active_false_external_id_lookup_still_finds_the_visible_user(
    real_client: tuple[TestClient, AsyncEngine],
) -> None:
    client, engine = real_client
    with patch("farna.api.routes.scim.scim_deactivate_user", new=AsyncMock(side_effect=_fake_deactivate)):
        response = client.patch(f"/scim/v2/Users/{_LIVE_1_ID}", json=PATCH_USER_BODY, headers=AUTH_HEADERS)
    assert response.status_code == 200, response.text
    assert _read_membership_markers(engine, _LIVE_1_ID) == (True, False)

    fetched = client.get(
        "/scim/v2/Users",
        params={"filter": 'externalId eq "ext-live1"'},
        headers=AUTH_HEADERS,
    )
    assert fetched.status_code == 200, fetched.text
    assert fetched.json()["totalResults"] == 1
    assert fetched.json()["Resources"][0]["id"] == str(_LIVE_1_ID)
    assert fetched.json()["Resources"][0]["active"] is False


# ── PUT/PATCH active=true revive ─────────────────────────────────────


@pytest.mark.parametrize(
    ("method", "body"),
    [
        pytest.param("PUT", _put_body("suspended@example.com", active=True), id="put"),
        pytest.param("PATCH", PATCH_USER_ACTIVATE_BODY, id="patch"),
    ],
)
def test_active_true_revives_a_deactivated_membership(
    real_client: tuple[TestClient, AsyncEngine],
    method: str,
    body: dict[str, object],
) -> None:
    client, engine = real_client
    hidden = client.get(f"/scim/v2/Users/{_SUSPENDED_ID}", headers=AUTH_HEADERS)
    assert hidden.status_code == 200, hidden.text
    assert hidden.json()["active"] is False
    assert _read_membership_markers(engine, _SUSPENDED_ID) == (True, False)

    revived = client.request(method, f"/scim/v2/Users/{_SUSPENDED_ID}", json=body, headers=AUTH_HEADERS)
    assert revived.status_code == 200, revived.text
    assert revived.json()["active"] is True
    assert _read_membership_markers(engine, _SUSPENDED_ID) == (False, False)

    fetched = client.get(f"/scim/v2/Users/{_SUSPENDED_ID}", headers=AUTH_HEADERS)
    assert fetched.status_code == 200, fetched.text
    assert fetched.json()["active"] is True


@pytest.mark.parametrize(
    ("method", "body"),
    [
        pytest.param("PUT", _put_body("tombstoned@example.com", active=True), id="put"),
        pytest.param("PATCH", PATCH_USER_ACTIVATE_BODY, id="patch"),
    ],
)
def test_scim_deleted_user_is_absent_for_put_and_patch_by_id(
    real_client: tuple[TestClient, AsyncEngine],
    method: str,
    body: dict[str, object],
) -> None:
    """FAR-3549: PUT/PATCH cannot revive a SCIM-deleted user; only POST can."""
    client, engine = real_client
    assert _read_membership_scim_deleted(engine, _TOMBSTONED_ID) is True

    response = client.request(method, f"/scim/v2/Users/{_TOMBSTONED_ID}", json=body, headers=AUTH_HEADERS)
    assert_scim_error(response, 404, scim_type="noTarget")
    assert _read_membership_markers(engine, _TOMBSTONED_ID) == (True, True)
    assert_scim_error(client.get(f"/scim/v2/Users/{_TOMBSTONED_ID}", headers=AUTH_HEADERS), 404, scim_type="noTarget")


def test_recreate_with_external_id_clears_both_lifecycle_markers(
    real_client: tuple[TestClient, AsyncEngine],
) -> None:
    """FAR-3549/AC5 step 4: POST same externalId+userName revives a deleted user."""
    client, engine = real_client
    assert _read_membership_markers(engine, _TOMBSTONED_ID) == (True, True)

    recreated = client.post(
        "/scim/v2/Users",
        json=_put_body("tombstoned@example.com", active=True, external_id="ext-deleted"),
        headers=AUTH_HEADERS,
    )
    assert recreated.status_code in (200, 201), recreated.text
    assert recreated.json()["id"] == str(_TOMBSTONED_ID)
    assert recreated.json()["active"] is True
    assert _read_membership_markers(engine, _TOMBSTONED_ID) == (False, False)

    fetched = client.get(f"/scim/v2/Users/{_TOMBSTONED_ID}", headers=AUTH_HEADERS)
    assert fetched.status_code == 200, fetched.text
    assert fetched.json()["active"] is True


def test_recreate_with_user_name_without_external_id_clears_both_markers(
    real_client: tuple[TestClient, AsyncEngine],
) -> None:
    """FAR-3549: POST same userName after DELETE revives via the create path too."""
    client, engine = real_client
    assert _read_membership_markers(engine, _TOMBSTONED_ID) == (True, True)

    recreated = client.post(
        "/scim/v2/Users",
        json=_put_body("tombstoned@example.com", active=True),
        headers=AUTH_HEADERS,
    )
    assert recreated.status_code == 201, recreated.text
    assert recreated.json()["id"] == str(_TOMBSTONED_ID)
    assert recreated.json()["active"] is True
    assert "externalId" not in recreated.json()
    assert _read_membership_markers(engine, _TOMBSTONED_ID) == (False, False)

    fetched = client.get(f"/scim/v2/Users/{_TOMBSTONED_ID}", headers=AUTH_HEADERS)
    assert fetched.status_code == 200, fetched.text
    assert fetched.json()["active"] is True


def test_recreate_with_external_id_on_deactivated_visible_user_does_not_change_state(
    real_client: tuple[TestClient, AsyncEngine],
) -> None:
    """A deactivated user is a visible resource, so idempotent POST is 200 unchanged."""
    client, engine = real_client
    assert _read_membership_markers(engine, _SUSPENDED_ID) == (True, False)

    recreated = client.post(
        "/scim/v2/Users",
        json=_put_body("suspended@example.com", active=True, external_id="ext-suspended"),
        headers=AUTH_HEADERS,
    )
    assert recreated.status_code == 200, recreated.text
    assert recreated.json()["active"] is False
    assert _read_membership_markers(engine, _SUSPENDED_ID) == (True, False)


def test_deactivation_after_external_reactivation_keeps_the_user_visible(
    real_client: tuple[TestClient, AsyncEngine],
) -> None:
    """`active=false` after external reactivation must not re-conceal the user.

    A stale ``scim_deleted_at`` marker left by an earlier DELETE must be cleared
    by the deactivation, so the membership ends in the readable deactivated
    state (deactivated set, not SCIM-deleted) rather than hidden as 404.
    """
    client, engine = real_client

    async def _reactivate_externally() -> None:
        async with engine.begin() as conn:
            await conn.execute(
                text("UPDATE org_memberships SET deactivated_at = NULL WHERE account_id = :aid AND organisation_id = :oid"),
                {"aid": _TOMBSTONED_ID.hex, "oid": ORG_ID.hex},
            )

    asyncio.run(_reactivate_externally())
    assert _read_membership_markers(engine, _TOMBSTONED_ID) == (False, True)

    with patch("farna.api.routes.scim.scim_deactivate_user", new=AsyncMock(side_effect=_fake_deactivate)):
        response = client.patch(f"/scim/v2/Users/{_TOMBSTONED_ID}", json=PATCH_USER_BODY, headers=AUTH_HEADERS)
    assert response.status_code == 200, response.text
    assert response.json()["active"] is False
    assert _read_membership_markers(engine, _TOMBSTONED_ID) == (True, False)
    fetched = client.get(f"/scim/v2/Users/{_TOMBSTONED_ID}", headers=AUTH_HEADERS)
    assert fetched.status_code == 200, fetched.text
    assert fetched.json()["active"] is False


def test_recreate_with_external_id_on_externally_reactivated_deleted_user_returns_visible_resource(
    real_client: tuple[TestClient, AsyncEngine],
) -> None:
    """A deleted row reactivated externally is visible, so POST is a 200 no-op."""
    client, engine = real_client

    async def _reactivate_externally() -> None:
        async with engine.begin() as conn:
            await conn.execute(
                text("UPDATE org_memberships SET deactivated_at = NULL WHERE account_id = :aid AND organisation_id = :oid"),
                {"aid": _TOMBSTONED_ID.hex, "oid": ORG_ID.hex},
            )

    asyncio.run(_reactivate_externally())
    recreated = client.post(
        "/scim/v2/Users",
        json=_put_body("tombstoned@example.com", active=True, external_id="ext-deleted"),
        headers=AUTH_HEADERS,
    )
    assert recreated.status_code == 200, recreated.text
    assert recreated.json()["id"] == str(_TOMBSTONED_ID)
    assert recreated.json()["active"] is True
    assert _read_membership_markers(engine, _TOMBSTONED_ID) == (False, True)


def test_recreate_banned_user_after_delete_keeps_the_operator_ban(
    real_client: tuple[TestClient, AsyncEngine],
) -> None:
    """AC5 step 5: DELETE then POST re-push of a banned account never lifts the ban."""
    client, engine = real_client
    with patch("farna.api.routes.scim.scim_delete_user_by_id", new=AsyncMock(side_effect=_fake_delete)):
        deleted = client.delete(f"/scim/v2/Users/{_BANNED_ID}", headers=AUTH_HEADERS)
    assert deleted.status_code == 204, deleted.text
    assert _read_membership_markers(engine, _BANNED_ID) == (True, True)

    recreated = client.post(
        "/scim/v2/Users",
        json=_put_body("banned@example.com", active=True),
        headers=AUTH_HEADERS,
    )
    assert recreated.status_code in (200, 201), recreated.text
    assert recreated.json()["id"] == str(_BANNED_ID)
    assert recreated.json()["active"] is False
    assert _read_account_active(engine, _BANNED_ID) is False

    fetched = client.get(f"/scim/v2/Users/{_BANNED_ID}", headers=AUTH_HEADERS)
    assert fetched.status_code == 200, fetched.text
    assert fetched.json()["active"] is False


@pytest.mark.parametrize(
    ("method", "body"),
    [
        pytest.param("PUT", _put_body("banned@example.com", active=True), id="put"),
        pytest.param("PATCH", PATCH_USER_ACTIVATE_BODY, id="patch"),
    ],
)
def test_revive_never_lifts_the_operator_ban(
    real_client: tuple[TestClient, AsyncEngine],
    method: str,
    body: dict[str, object],
) -> None:
    client, engine = real_client
    banned = client.get(f"/scim/v2/Users/{_BANNED_ID}", headers=AUTH_HEADERS)
    assert banned.status_code == 200, banned.text
    assert banned.json()["active"] is False
    assert _read_account_active(engine, _BANNED_ID) is False
    assert _read_membership_markers(engine, _BANNED_ID) == (False, False)

    revived = client.request(method, f"/scim/v2/Users/{_BANNED_ID}", json=body, headers=AUTH_HEADERS)
    assert revived.status_code == 200, revived.text
    assert revived.json()["active"] is False
    assert _read_account_active(engine, _BANNED_ID) is False


def test_break_glass_stays_404_for_every_lifecycle_operation(
    real_client: tuple[TestClient, AsyncEngine],
) -> None:
    client, engine = real_client
    assert_scim_error(client.get(f"/scim/v2/Users/{_BREAK_GLASS_ID}", headers=AUTH_HEADERS), 404, scim_type="noTarget")
    put = client.put(
        f"/scim/v2/Users/{_BREAK_GLASS_ID}",
        json=_put_body("break-glass@example.com", active=True),
        headers=AUTH_HEADERS,
    )
    assert put.status_code == 404
    patch = client.patch(f"/scim/v2/Users/{_BREAK_GLASS_ID}", json=PATCH_USER_ACTIVATE_BODY, headers=AUTH_HEADERS)
    assert patch.status_code == 404
    delete = client.delete(f"/scim/v2/Users/{_BREAK_GLASS_ID}", headers=AUTH_HEADERS)
    assert delete.status_code == 404
    assert _read_account_active(engine, _BREAK_GLASS_ID) is True


def test_group_add_rejects_a_deactivated_member(
    real_client: tuple[TestClient, AsyncEngine],
) -> None:
    client, _engine = real_client
    body = {
        "schemas": ["urn:ietf:params:scim:api:messages:2.0:PatchOp"],
        "Operations": [{"op": "add", "path": "members", "value": [{"value": str(_SUSPENDED_ID)}]}],
    }
    response = client.patch(f"/scim/v2/Groups/{_TEAM_1_ID}", json=body, headers=AUTH_HEADERS)
    assert_scim_error(response, 400, scim_type="invalidValue")


# ── Group membership updates advance meta.lastModified ──────────────


def _group_patch(client: TestClient, group_id: uuid.UUID, operation: dict[str, Any]) -> dict[str, Any]:
    body = {
        "schemas": ["urn:ietf:params:scim:api:messages:2.0:PatchOp"],
        "Operations": [operation],
    }
    response = client.patch(f"/scim/v2/Groups/{group_id}", json=body, headers=AUTH_HEADERS)
    assert response.status_code == 200, response.text
    return response.json()


def _assert_group_last_modified_advanced(resource: dict[str, Any]) -> datetime:
    meta = resource["meta"]
    created = datetime.fromisoformat(meta["created"])
    modified = datetime.fromisoformat(meta["lastModified"])
    assert modified != created
    assert modified > created
    return modified


def test_group_member_add_patch_advances_meta_last_modified(
    real_client: tuple[TestClient, AsyncEngine],
) -> None:
    """FAR-3658: adding a member advances the group's meta.lastModified."""
    client, _engine = real_client
    added = _group_patch(
        client,
        _TEAM_1_ID,
        {"op": "add", "path": "members", "value": [{"value": str(_LIVE_1_ID)}]},
    )
    assert [member["value"] for member in added["members"]] == [str(_LIVE_1_ID)]
    added_modified = _assert_group_last_modified_advanced(added)

    fetched = client.get(f"/scim/v2/Groups/{_TEAM_1_ID}", headers=AUTH_HEADERS)
    assert fetched.status_code == 200, fetched.text
    assert fetched.json()["meta"]["lastModified"] == added["meta"]["lastModified"]

    # Adding an existing member changes nothing, so lastModified does not advance.
    repeated = _group_patch(
        client,
        _TEAM_1_ID,
        {"op": "add", "path": "members", "value": [{"value": str(_LIVE_1_ID)}]},
    )
    assert datetime.fromisoformat(repeated["meta"]["lastModified"]) == added_modified


def test_group_member_remove_patch_advances_meta_last_modified(
    real_client: tuple[TestClient, AsyncEngine],
) -> None:
    """FAR-3658: removing a member advances the group's meta.lastModified."""
    client, _engine = real_client
    added = _group_patch(
        client,
        _TEAM_1_ID,
        {"op": "add", "path": "members", "value": [{"value": str(_LIVE_1_ID)}]},
    )
    added_modified = _assert_group_last_modified_advanced(added)

    removed = _group_patch(
        client,
        _TEAM_1_ID,
        {"op": "remove", "path": f'members[value eq "{_LIVE_1_ID}"]'},
    )
    assert not removed["members"]
    removed_modified = _assert_group_last_modified_advanced(removed)
    assert removed_modified > added_modified

    fetched = client.get(f"/scim/v2/Groups/{_TEAM_1_ID}", headers=AUTH_HEADERS)
    assert fetched.status_code == 200, fetched.text
    assert fetched.json()["meta"]["lastModified"] == removed["meta"]["lastModified"]


def test_group_member_replace_patch_advances_meta_last_modified(
    real_client: tuple[TestClient, AsyncEngine],
) -> None:
    """FAR-3658: replace of members advances the group's meta.lastModified."""
    client, _engine = real_client
    replaced = _group_patch(
        client,
        _TEAM_1_ID,
        {
            "op": "replace",
            "path": "members",
            "value": [{"value": str(_LIVE_1_ID)}, {"value": str(_LIVE_2_ID)}],
        },
    )
    assert {member["value"] for member in replaced["members"]} == {str(_LIVE_1_ID), str(_LIVE_2_ID)}
    _assert_group_last_modified_advanced(replaced)

    fetched = client.get(f"/scim/v2/Groups/{_TEAM_1_ID}", headers=AUTH_HEADERS)
    assert fetched.status_code == 200, fetched.text
    assert fetched.json()["meta"]["lastModified"] == replaced["meta"]["lastModified"]


# ── listing and pagination truth ─────────────────────────────────────


def test_list_users_pagination_totals_and_exclusions_are_truthful(
    real_client: tuple[TestClient, AsyncEngine],
) -> None:
    client, _engine = real_client

    full = client.get("/scim/v2/Users", params={"count": 100}, headers=AUTH_HEADERS)
    assert full.status_code == 200, full.text
    full_body = full.json()
    full_ids = {resource["id"] for resource in full_body["Resources"]}
    visible_ids = {str(account_id) for account_id in (*_LIVE_EMAILS, _BANNED_ID, _SUSPENDED_ID)}
    assert full_body["totalResults"] == 6
    assert full_body["itemsPerPage"] == 6
    assert full_ids == visible_ids
    assert full_ids & _EXCLUDED_IDS == set()

    first = client.get("/scim/v2/Users", params={"startIndex": 1, "count": 2}, headers=AUTH_HEADERS)
    assert first.status_code == 200, first.text
    first_body = first.json()
    assert first_body["totalResults"] == 6
    assert first_body["itemsPerPage"] == 2
    assert len(first_body["Resources"]) == 2
    assert {resource["id"] for resource in first_body["Resources"]} == {str(_BANNED_ID), str(_SUSPENDED_ID)}

    # Partial last page: requested 2, returned 1, itemsPerPage reports 1.
    last = client.get("/scim/v2/Users", params={"startIndex": 6, "count": 2}, headers=AUTH_HEADERS)
    assert last.status_code == 200, last.text
    last_body = last.json()
    assert last_body["totalResults"] == 6
    assert last_body["itemsPerPage"] == 1
    assert len(last_body["Resources"]) == 1
    assert last_body["Resources"][0]["id"] == str(_LIVE_3_ID)

    middle = client.get("/scim/v2/Users", params={"startIndex": 3, "count": 2}, headers=AUTH_HEADERS)
    assert middle.status_code == 200, middle.text
    middle_body = middle.json()
    assert middle_body["itemsPerPage"] == 2
    assert {resource["id"] for resource in middle_body["Resources"]} == {str(_ADMIN_ID), str(_LIVE_1_ID)}

    for email in ("tombstoned@example.com", "break-glass@example.com"):
        filtered = client.get("/scim/v2/Users", params={"filter": f'userName eq "{email}"'}, headers=AUTH_HEADERS)
        assert filtered.status_code == 200, filtered.text
        assert filtered.json()["totalResults"] == 0
        assert not filtered.json()["Resources"]

    visible_inactive = client.get(
        "/scim/v2/Users",
        params={"filter": 'userName eq "suspended@example.com"'},
        headers=AUTH_HEADERS,
    )
    assert visible_inactive.status_code == 200, visible_inactive.text
    assert visible_inactive.json()["totalResults"] == 1
    assert visible_inactive.json()["Resources"][0]["active"] is False


def test_list_users_active_filter_matches_inactive_and_excludes_active(
    real_client: tuple[TestClient, AsyncEngine],
) -> None:
    client, _engine = real_client

    inactive = client.get("/scim/v2/Users", params={"filter": "active eq false"}, headers=AUTH_HEADERS)
    assert inactive.status_code == 200, inactive.text
    inactive_ids = {resource["id"] for resource in inactive.json()["Resources"]}
    assert inactive_ids == {str(_BANNED_ID), str(_SUSPENDED_ID)}

    active = client.get("/scim/v2/Users", params={"filter": "active eq true"}, headers=AUTH_HEADERS)
    assert active.status_code == 200, active.text
    active_ids = {resource["id"] for resource in active.json()["Resources"]}
    assert active_ids == {str(account_id) for account_id in _LIVE_EMAILS}


def test_groups_list_pagination_uses_returned_count_and_excludes_deleted(
    real_client: tuple[TestClient, AsyncEngine],
) -> None:
    client, _engine = real_client

    full = client.get("/scim/v2/Groups", params={"count": 100}, headers=AUTH_HEADERS)
    assert full.status_code == 200, full.text
    assert full.json()["totalResults"] == 3
    assert full.json()["itemsPerPage"] == 3
    assert {resource["displayName"] for resource in full.json()["Resources"]} == {"Alpha Team", "Beta Team", "Gamma Team"}

    last = client.get("/scim/v2/Groups", params={"startIndex": 3, "count": 2}, headers=AUTH_HEADERS)
    assert last.status_code == 200, last.text
    body = last.json()
    assert body["totalResults"] == 3
    assert body["itemsPerPage"] == 1
    assert len(body["Resources"]) == 1
    assert body["Resources"][0]["displayName"] == "Gamma Team"
    assert body["Resources"][0]["id"] == str(_TEAM_3_ID)
