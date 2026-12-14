"""Real-Postgres SCIM conformance suite (FAR-3236).

Runs the REAL SCIM 2.0 routes against a REAL migrated Postgres with the REAL
schema and RLS. The unit suite replaces the session with ``AsyncMock`` and the
BDD feature replaces the database with a mock, which is exactly how a
``team_memberships`` CHECK violation and a global-active autoflush stayed
invisible. These tests exercise the SQL, the constraints, the SECURITY DEFINER
and the audit chain for real.

Covered behaviours (all merged on main via #4274 / #4275):

* break-glass accounts are not SCIM-addressable (404 like an unknown id, absent
  from the list, collision-safe, untouched by a full sweep);
* SCIM never writes the operator-only global ``accounts.active`` ban;
* a mutation writes one machine-principal audit event inside its transaction,
  and a forced append failure rolls the mutation back;
* a broken/unmigrated database never answers a read with an empty collection
  (ProgrammingError -> 501, SQLAlchemyError -> 503);
* ``active`` is membership-scoped: PUT/PATCH echo it, GET reports it, an
  ``active=true`` revives a tombstoned membership without lifting a ban;
* a cross-org member and a break-glass member are not applied to a group, and a
  break-glass id is not disclosed;
* a valid member is persisted with the DB-valid default role (``viewer``), and
  a PATCH ``remove`` deletes the membership.
"""

import uuid
from collections.abc import AsyncGenerator
from typing import Any

import pytest
from httpx import AsyncClient
from sqlalchemy import text
from sqlalchemy.exc import ProgrammingError, SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker
from tests.integration.scim.conftest import ScimSeed, scim_headers

pytestmark = pytest.mark.integration

_USER_SCHEMA = "urn:ietf:params:scim:schemas:core:2.0:User"
_GROUP_SCHEMA = "urn:ietf:params:scim:schemas:core:2.0:Group"
_PATCH_SCHEMA = "urn:ietf:params:scim:api:messages:2.0:PatchOp"


# ── payload builders ─────────────────────────────────────────────────


def _user_body(user_name: str, *, active: bool = True) -> dict[str, Any]:
    return {
        "schemas": [_USER_SCHEMA],
        "userName": user_name,
        "name": {"formatted": user_name},
        "emails": [{"value": user_name, "primary": True}],
        "active": active,
    }


def _group_body(display_name: str, members: list[uuid.UUID]) -> dict[str, Any]:
    return {
        "schemas": [_GROUP_SCHEMA],
        "displayName": display_name,
        "members": [{"value": str(member), "type": "User"} for member in members],
    }


def _patch_active(active: bool) -> dict[str, Any]:
    return {
        "schemas": [_PATCH_SCHEMA],
        "Operations": [{"op": "replace", "path": "active", "value": active}],
    }


def _unique_email(prefix: str) -> str:
    return f"{prefix}-{uuid.uuid4().hex[:10]}@example.com"


def _unique_group_name() -> str:
    return f"SCIM Group {uuid.uuid4().hex[:10]}"


# ── database readers (superuser connection, bypasses RLS for assertions) ──


async def _account_row(engine: AsyncEngine, account_id: uuid.UUID) -> dict[str, Any]:
    async with engine.connect() as conn:
        row = (
            await conn.execute(
                text(
                    "SELECT active, password_hash, break_glass_expires_at, break_glass_deactivated_at FROM accounts WHERE id = :id",
                ),
                {"id": str(account_id)},
            )
        ).one()
    return {
        "active": row[0],
        "password_hash": row[1],
        "break_glass_expires_at": row[2],
        "break_glass_deactivated_at": row[3],
    }


async def _account_email(engine: AsyncEngine, account_id: uuid.UUID) -> str:
    async with engine.connect() as conn:
        return (await conn.execute(text("SELECT email FROM accounts WHERE id = :id"), {"id": str(account_id)})).scalar_one()


async def _account_by_email(engine: AsyncEngine, email: str) -> dict[str, Any] | None:
    async with engine.connect() as conn:
        row = (
            await conn.execute(
                text("SELECT id, active FROM accounts WHERE email = :email"),
                {"email": email},
            )
        ).first()
    if row is None:
        return None
    return {"id": row[0], "active": row[1]}


async def _membership_deactivated(engine: AsyncEngine, org_id: uuid.UUID, account_id: uuid.UUID) -> bool | None:
    """``deactivated_at IS NOT NULL`` for the membership, or None when absent."""
    async with engine.connect() as conn:
        row = (
            await conn.execute(
                text(
                    "SELECT deactivated_at IS NOT NULL FROM org_memberships WHERE account_id = :aid AND organisation_id = :oid",
                ),
                {"aid": str(account_id), "oid": str(org_id)},
            )
        ).first()
    return None if row is None else bool(row[0])


async def _audit_events(
    engine: AsyncEngine,
    org_id: uuid.UUID,
    event_type: str,
    resource_id: uuid.UUID,
) -> list[dict[str, Any]]:
    """The org's audit events of ``event_type`` about ``resource_id``."""
    async with engine.connect() as conn, conn.begin():
        # The superuser bypasses FORCE RLS, but set the tenant explicitly so the
        # read is scoped the same way the app scopes it.
        await conn.execute(
            text("SELECT set_config('app.organisation_id', :oid, true)"),
            {"oid": str(org_id)},
        )
        rows = (
            await conn.execute(
                text(
                    "SELECT account_id, resource_type, resource_id, "
                    "payload_json ->> 'channel' AS channel, "
                    "payload_json ->> 'principal_kind' AS principal_kind, "
                    "payload_json ->> 'outcome' AS outcome, "
                    "payload_json ->> 'http_method' AS http_method, "
                    "payload_json ->> 'reason' AS reason "
                    "FROM audit_events "
                    "WHERE organisation_id = :oid AND event_type = :et AND resource_id = :rid "
                    "ORDER BY created_at",
                ),
                {"oid": str(org_id), "et": event_type, "rid": str(resource_id)},
            )
        ).all()
    return [
        {
            "account_id": row[0],
            "resource_type": row[1],
            "resource_id": row[2],
            "channel": row[3],
            "principal_kind": row[4],
            "outcome": row[5],
            "http_method": row[6],
            "reason": row[7],
        }
        for row in rows
    ]


async def _team_member_count(engine: AsyncEngine, team_id: uuid.UUID) -> int:
    async with engine.connect() as conn:
        return int(
            (
                await conn.execute(
                    text("SELECT count(*) FROM team_memberships WHERE team_id = :tid"),
                    {"tid": str(team_id)},
                )
            ).scalar_one(),
        )


async def _team_member_roles(engine: AsyncEngine, team_id: uuid.UUID) -> dict[str, str]:
    """``account_id -> role`` for the team's persisted memberships."""
    async with engine.connect() as conn:
        rows = (
            await conn.execute(
                text("SELECT account_id, role FROM team_memberships WHERE team_id = :tid"),
                {"tid": str(team_id)},
            )
        ).all()
    return {str(row[0]): row[1] for row in rows}


# ── break-glass: not SCIM-addressable ────────────────────────────────


async def test_list_users_excludes_break_glass(
    scim_client: AsyncClient,
    scim_seed: ScimSeed,
) -> None:
    resp = await scim_client.get("/scim/v2/Users", params={"count": 100}, headers=scim_headers())

    assert resp.status_code == 200, resp.text
    body = resp.json()
    returned = {resource["id"] for resource in body["Resources"]}
    assert str(scim_seed.break_glass_id) not in returned
    assert str(scim_seed.admin_id) in returned
    assert body["totalResults"] == len(body["Resources"])


async def test_get_break_glass_is_404_like_an_unknown_id(
    scim_client: AsyncClient,
    scim_seed: ScimSeed,
) -> None:
    unknown_id = uuid.uuid4()

    break_glass = await scim_client.get(f"/scim/v2/Users/{scim_seed.break_glass_id}", headers=scim_headers())
    unknown = await scim_client.get(f"/scim/v2/Users/{unknown_id}", headers=scim_headers())

    assert break_glass.status_code == 404, break_glass.text
    assert unknown.status_code == 404, unknown.text
    # The refusal must not distinguish a break-glass account from an unknown id.
    assert break_glass.json()["detail"] == f"User {scim_seed.break_glass_id} not found"
    assert unknown.json()["detail"] == f"User {unknown_id} not found"


async def test_full_sweep_leaves_break_glass_row_unchanged(
    scim_client: AsyncClient,
    scim_seed: ScimSeed,
    db_engine: AsyncEngine,
) -> None:
    """A deterministic SCIM sweep against the break-glass id must be a no-op."""
    break_glass_id = scim_seed.break_glass_id
    before = await _account_row(db_engine, break_glass_id)

    put = await scim_client.put(
        f"/scim/v2/Users/{break_glass_id}",
        json=_user_body("attacker-renamed@example.com", active=True),
        headers=scim_headers(),
    )
    patch = await scim_client.patch(
        f"/scim/v2/Users/{break_glass_id}",
        json=_patch_active(False),
        headers=scim_headers(),
    )
    delete = await scim_client.delete(f"/scim/v2/Users/{break_glass_id}", headers=scim_headers())
    get = await scim_client.get(f"/scim/v2/Users/{break_glass_id}", headers=scim_headers())

    for response in (put, patch, delete, get):
        assert response.status_code == 404, response.text

    after = await _account_row(db_engine, break_glass_id)
    assert after == before


async def test_create_with_break_glass_email_is_a_generic_conflict(
    scim_client: AsyncClient,
    scim_seed: ScimSeed,
    db_engine: AsyncEngine,
) -> None:
    break_glass_id = scim_seed.break_glass_id
    email = await _account_email(db_engine, break_glass_id)
    before = await _account_row(db_engine, break_glass_id)

    resp = await scim_client.post("/scim/v2/Users", json=_user_body(email, active=True), headers=scim_headers())

    assert resp.status_code == 409, resp.text
    assert resp.json()["detail"] == f"User with userName {email} already exists"
    # The refusal must not disclose the break-glass reason (the email itself may
    # legitimately contain the words "break-glass" because the client sent it).
    assert "break_glass_protected" not in resp.text
    assert await _account_row(db_engine, break_glass_id) == before


# ── global ``accounts.active`` is never written by SCIM ──────────────


async def test_create_active_false_leaves_accounts_active_true(
    scim_client: AsyncClient,
    scim_seed: ScimSeed,
    db_engine: AsyncEngine,
) -> None:
    email = _unique_email("create-inactive")

    resp = await scim_client.post("/scim/v2/Users", json=_user_body(email, active=False), headers=scim_headers())

    assert resp.status_code == 201, resp.text
    assert resp.json()["active"] is False
    account = await _account_by_email(db_engine, email)
    assert account is not None
    # The global flag stays TRUE; the deactivation is the membership tombstone.
    assert account["active"] is True
    assert await _membership_deactivated(db_engine, scim_seed.org_id, account["id"]) is True


async def test_full_cycle_leaves_accounts_active_unchanged(
    scim_client: AsyncClient,
    scim_seed: ScimSeed,
    db_engine: AsyncEngine,
) -> None:
    email = _unique_email("cycle")

    created = await scim_client.post("/scim/v2/Users", json=_user_body(email, active=True), headers=scim_headers())
    assert created.status_code == 201, created.text
    account_id = uuid.UUID(created.json()["id"])
    assert (await _account_row(db_engine, account_id))["active"] is True

    put = await scim_client.put(f"/scim/v2/Users/{account_id}", json=_user_body(email, active=False), headers=scim_headers())
    assert put.status_code == 200, put.text
    assert put.json()["active"] is False
    assert (await _account_row(db_engine, account_id))["active"] is True

    patch = await scim_client.patch(f"/scim/v2/Users/{account_id}", json=_patch_active(False), headers=scim_headers())
    assert patch.status_code == 200, patch.text
    assert patch.json()["active"] is False
    assert (await _account_row(db_engine, account_id))["active"] is True

    delete = await scim_client.delete(f"/scim/v2/Users/{account_id}", headers=scim_headers())
    assert delete.status_code == 204, delete.text
    assert (await _account_row(db_engine, account_id))["active"] is True
    assert await _membership_deactivated(db_engine, scim_seed.org_id, account_id) is True


async def test_operator_ban_survives_a_full_cycle(
    scim_client: AsyncClient,
    scim_seed: ScimSeed,
    db_engine: AsyncEngine,
) -> None:
    banned_id = scim_seed.banned_id
    assert (await _account_row(db_engine, banned_id))["active"] is False

    put = await scim_client.put(
        f"/scim/v2/Users/{banned_id}",
        json=_user_body(_unique_email("banned-put"), active=False),
        headers=scim_headers(),
    )
    assert put.status_code == 200, put.text
    assert put.json()["active"] is False
    assert (await _account_row(db_engine, banned_id))["active"] is False

    # A revive re-enables the membership; it must not lift the operator ban.
    patch = await scim_client.patch(f"/scim/v2/Users/{banned_id}", json=_patch_active(True), headers=scim_headers())
    assert patch.status_code == 200, patch.text
    assert patch.json()["active"] is True
    assert (await _account_row(db_engine, banned_id))["active"] is False

    delete = await scim_client.delete(f"/scim/v2/Users/{banned_id}", headers=scim_headers())
    assert delete.status_code == 204, delete.text
    assert (await _account_row(db_engine, banned_id))["active"] is False


# ── audit: machine principal, atomic append ──────────────────────────


async def test_create_writes_one_machine_principal_event(
    scim_client: AsyncClient,
    scim_seed: ScimSeed,
    db_engine: AsyncEngine,
) -> None:
    email = _unique_email("audited")

    resp = await scim_client.post("/scim/v2/Users", json=_user_body(email, active=True), headers=scim_headers())

    assert resp.status_code == 201, resp.text
    account_id = uuid.UUID(resp.json()["id"])

    events = await _audit_events(db_engine, scim_seed.org_id, "scim_user_created", account_id)
    assert len(events) == 1
    event = events[0]
    assert event["account_id"] is None
    assert event["resource_type"] == "scim_user"
    assert event["channel"] == "scim"
    assert event["principal_kind"] == "machine"
    assert event["outcome"] == "success"
    assert event["http_method"] == "POST"


async def test_forced_audit_append_failure_rolls_back_the_mutation(
    scim_client: AsyncClient,
    db_engine: AsyncEngine,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    email = _unique_email("audit-failure")

    async def _boom(*_args: Any, **_kwargs: Any) -> None:
        raise SQLAlchemyError("audit store unavailable")

    monkeypatch.setattr("farna.api.routes.scim.append_machine_audit_event", _boom)

    resp = await scim_client.post("/scim/v2/Users", json=_user_body(email, active=True), headers=scim_headers())

    assert resp.status_code == 503, resp.text
    # The account row must not survive: the append is inside the transaction.
    assert await _account_by_email(db_engine, email) is None


# ── fail-closed reads ────────────────────────────────────────────────


class _FailingSession:
    """A real session whose first post-RLS ``execute`` raises a chosen error.

    Delegates every other attribute (``begin``, ``flush``, ``refresh`` ...) to
    the real session, so the route's real ``async with session.begin()`` and
    rollback run — only the list query itself is forced to fail. This exercises
    the CRUD's ``except ProgrammingError: raise`` (the empty-collection
    regression) and the route's error taxonomy against real Postgres.
    """

    def __init__(self, inner: AsyncSession, error: Exception) -> None:
        self._inner = inner
        self._error = error
        self._rls_done = False

    def __getattr__(self, name: str) -> Any:
        return getattr(self._inner, name)

    async def execute(self, statement: Any, *args: Any, **kwargs: Any) -> Any:
        if self._rls_done:
            raise self._error
        result = await self._inner.execute(statement, *args, **kwargs)
        if "set_config" in str(statement):
            self._rls_done = True
        return result


def _install_failing_session(app_engine: AsyncEngine, error: Exception) -> None:
    from farna.api.dependencies import get_db_session
    from farna.api.main import app

    async def _provider() -> AsyncGenerator[_FailingSession, None]:
        factory = async_sessionmaker(app_engine, expire_on_commit=False, autobegin=False)
        async with factory() as session:
            yield _FailingSession(session, error)

    app.dependency_overrides[get_db_session] = _provider


async def test_list_users_programming_error_maps_to_501(
    scim_client: AsyncClient,
    app_engine: AsyncEngine,
) -> None:
    # A real ProgrammingError shape (SQLSTATE-bearing DBAPI error), not a bare mock.
    _install_failing_session(app_engine, ProgrammingError("SELECT ...", {}, Exception("relation does not exist")))

    resp = await scim_client.get("/scim/v2/Users", headers=scim_headers())

    assert resp.status_code == 501, resp.text
    assert "migration" in resp.text.lower()


async def test_list_users_sqlalchemy_error_maps_to_503(
    scim_client: AsyncClient,
    app_engine: AsyncEngine,
) -> None:
    _install_failing_session(app_engine, SQLAlchemyError("connection lost"))

    resp = await scim_client.get("/scim/v2/Users", headers=scim_headers())

    assert resp.status_code == 503, resp.text


# ── membership-scoped ``active`` ─────────────────────────────────────


async def test_put_active_false_echoes_false_and_get_reports_false(
    scim_client: AsyncClient,
    scim_seed: ScimSeed,
    db_engine: AsyncEngine,
) -> None:
    live_id = scim_seed.live_id
    email = await _account_email(db_engine, live_id)

    put = await scim_client.put(f"/scim/v2/Users/{live_id}", json=_user_body(email, active=False), headers=scim_headers())
    assert put.status_code == 200, put.text
    assert put.json()["active"] is False

    get = await scim_client.get(f"/scim/v2/Users/{live_id}", headers=scim_headers())
    assert get.status_code == 200, get.text
    assert get.json()["active"] is False
    assert await _membership_deactivated(db_engine, scim_seed.org_id, live_id) is True


async def test_patch_active_false_echoes_false_and_get_reports_false(
    scim_client: AsyncClient,
    scim_seed: ScimSeed,
    db_engine: AsyncEngine,
) -> None:
    live_id = scim_seed.live_id

    patch = await scim_client.patch(f"/scim/v2/Users/{live_id}", json=_patch_active(False), headers=scim_headers())
    assert patch.status_code == 200, patch.text
    assert patch.json()["active"] is False

    get = await scim_client.get(f"/scim/v2/Users/{live_id}", headers=scim_headers())
    assert get.status_code == 200, get.text
    assert get.json()["active"] is False
    assert await _membership_deactivated(db_engine, scim_seed.org_id, live_id) is True


async def test_put_active_true_revives_a_tombstoned_membership(
    scim_client: AsyncClient,
    scim_seed: ScimSeed,
    db_engine: AsyncEngine,
) -> None:
    suspended_id = scim_seed.suspended_id
    assert await _membership_deactivated(db_engine, scim_seed.org_id, suspended_id) is True
    email = await _account_email(db_engine, suspended_id)

    put = await scim_client.put(f"/scim/v2/Users/{suspended_id}", json=_user_body(email, active=True), headers=scim_headers())
    assert put.status_code == 200, put.text
    assert put.json()["active"] is True

    get = await scim_client.get(f"/scim/v2/Users/{suspended_id}", headers=scim_headers())
    assert get.status_code == 200, get.text
    assert get.json()["active"] is True
    assert await _membership_deactivated(db_engine, scim_seed.org_id, suspended_id) is False


async def test_patch_active_true_revives_a_tombstoned_membership(
    scim_client: AsyncClient,
    scim_seed: ScimSeed,
    db_engine: AsyncEngine,
) -> None:
    suspended_id = scim_seed.suspended_id
    assert await _membership_deactivated(db_engine, scim_seed.org_id, suspended_id) is True

    patch = await scim_client.patch(f"/scim/v2/Users/{suspended_id}", json=_patch_active(True), headers=scim_headers())
    assert patch.status_code == 200, patch.text
    assert patch.json()["active"] is True
    assert await _membership_deactivated(db_engine, scim_seed.org_id, suspended_id) is False


async def test_revive_does_not_lift_an_operator_ban(
    scim_client: AsyncClient,
    scim_seed: ScimSeed,
    db_engine: AsyncEngine,
) -> None:
    banned_id = scim_seed.banned_id
    # Tombstone the membership, keep the global ban.
    first = await scim_client.patch(f"/scim/v2/Users/{banned_id}", json=_patch_active(False), headers=scim_headers())
    assert first.status_code == 200, first.text

    revive = await scim_client.patch(f"/scim/v2/Users/{banned_id}", json=_patch_active(True), headers=scim_headers())

    assert revive.status_code == 200, revive.text
    assert revive.json()["active"] is True
    assert (await _account_row(db_engine, banned_id))["active"] is False


# ── cross-org and break-glass group membership ───────────────────────


async def test_group_creation_skips_foreign_org_and_break_glass_members(
    scim_client: AsyncClient,
    scim_seed: ScimSeed,
    db_engine: AsyncEngine,
) -> None:
    resp = await scim_client.post(
        "/scim/v2/Groups",
        json=_group_body(_unique_group_name(), [scim_seed.foreign_account_id, scim_seed.break_glass_id]),
        headers=scim_headers(),
    )

    assert resp.status_code == 201, resp.text
    group_id = uuid.UUID(resp.json()["id"])

    fetched = await scim_client.get(f"/scim/v2/Groups/{group_id}", headers=scim_headers())
    assert fetched.status_code == 200, fetched.text
    assert not fetched.json()["members"]
    # Neither a foreign-org id nor a break-glass id was persisted as a member.
    assert await _team_member_count(db_engine, group_id) == 0


async def test_group_creation_persists_a_valid_member(
    scim_client: AsyncClient,
    scim_seed: ScimSeed,
    db_engine: AsyncEngine,
) -> None:
    """A provisionable human member is added with the DB-valid default role.

    This is the SQL-constraint path the mocked tests never ran: adding a member
    inserts a ``team_memberships`` row, which is constrained to
    ``role IN ('viewer','runner','operator')``. FAR-3230 set the SCIM default to
    ``viewer``; a PATCH remove deletes the membership again.
    """
    resp = await scim_client.post(
        "/scim/v2/Groups",
        json=_group_body(_unique_group_name(), [scim_seed.live_id]),
        headers=scim_headers(),
    )

    assert resp.status_code == 201, resp.text
    group_id = uuid.UUID(resp.json()["id"])
    fetched = await scim_client.get(f"/scim/v2/Groups/{group_id}", headers=scim_headers())
    assert fetched.status_code == 200, fetched.text
    member_ids = {member["value"] for member in fetched.json()["members"]}
    assert str(scim_seed.live_id) in member_ids
    assert await _team_member_count(db_engine, group_id) == 1
    assert await _team_member_roles(db_engine, group_id) == {str(scim_seed.live_id): "viewer"}

    removed = await scim_client.patch(
        f"/scim/v2/Groups/{group_id}",
        json={
            "schemas": [_PATCH_SCHEMA],
            "Operations": [{"op": "remove", "path": f'members[value eq "{scim_seed.live_id}"]'}],
        },
        headers=scim_headers(),
    )
    assert removed.status_code == 200, removed.text
    assert not removed.json()["members"]
    after_remove = await scim_client.get(f"/scim/v2/Groups/{group_id}", headers=scim_headers())
    assert after_remove.status_code == 200, after_remove.text
    assert not after_remove.json()["members"]
    assert await _team_member_count(db_engine, group_id) == 0
