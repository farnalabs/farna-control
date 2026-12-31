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
* ``active`` is the conjunction of the global account flag and a live
  membership: PUT/PATCH echo it, GET reports it, ``active=false`` stays visible
  (200 active=false), ``active=true`` reactivates a deactivated membership
  without lifting a ban, and DELETE hides (404);
* a group member ref must resolve to a live human with a live membership in the
  caller's organisation: non-UUID, unknown, cross-org, tombstoned, service-
  principal and break-glass refs are all 400 ``invalidValue`` naming only the
  value, and a mixed valid/invalid request writes nothing;
* a valid member is persisted with the DB-valid default role (``viewer``), the
  response echoes only persisted members, and a PATCH ``remove`` deletes the
  membership.
"""

import uuid
from collections.abc import AsyncGenerator
from typing import Any

import pytest
from httpx import AsyncClient
from sqlalchemy import text
from sqlalchemy.exc import IntegrityError, ProgrammingError, SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker
from tests.integration.scim.conftest import ScimSeed, scim_headers

pytestmark = pytest.mark.integration

_USER_SCHEMA = "urn:ietf:params:scim:schemas:core:2.0:User"
_GROUP_SCHEMA = "urn:ietf:params:scim:schemas:core:2.0:Group"
_PATCH_SCHEMA = "urn:ietf:params:scim:api:messages:2.0:PatchOp"


# ── payload builders ─────────────────────────────────────────────────


def _user_body(user_name: str, *, active: bool = True, external_id: str | None = None) -> dict[str, Any]:
    body: dict[str, Any] = {
        "schemas": [_USER_SCHEMA],
        "userName": user_name,
        "name": {"formatted": user_name},
        "emails": [{"value": user_name, "primary": True}],
        "active": active,
    }
    if external_id is not None:
        body["externalId"] = external_id
    return body


def _group_body(display_name: str, members: list[uuid.UUID], *, external_id: str | None = None) -> dict[str, Any]:
    return _group_body_raw(display_name, [str(member) for member in members], external_id=external_id)


def _group_body_raw(display_name: str, member_values: list[str], *, external_id: str | None = None) -> dict[str, Any]:
    body: dict[str, Any] = {
        "schemas": [_GROUP_SCHEMA],
        "displayName": display_name,
        "members": [{"value": value, "type": "User"} for value in member_values],
    }
    if external_id is not None:
        body["externalId"] = external_id
    return body


def _unique_external_id(prefix: str) -> str:
    return f"{prefix}-ext-{uuid.uuid4().hex[:10]}"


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


async def _membership_scim_deleted(engine: AsyncEngine, org_id: uuid.UUID, account_id: uuid.UUID) -> bool | None:
    """``scim_deleted_at IS NOT NULL`` for the membership, or None when absent."""
    async with engine.connect() as conn:
        row = (
            await conn.execute(
                text(
                    "SELECT scim_deleted_at IS NOT NULL FROM org_memberships WHERE account_id = :aid AND organisation_id = :oid",
                ),
                {"aid": str(account_id), "oid": str(org_id)},
            )
        ).first()
    return None if row is None else bool(row[0])


async def _membership_role(engine: AsyncEngine, org_id: uuid.UUID, account_id: uuid.UUID) -> str | None:
    async with engine.connect() as conn:
        row = (
            await conn.execute(
                text(
                    "SELECT role FROM org_memberships WHERE account_id = :aid AND organisation_id = :oid",
                ),
                {"aid": str(account_id), "oid": str(org_id)},
            )
        ).first()
    return None if row is None else str(row[0])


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
                    "payload_json ->> 'reason' AS reason, "
                    "request_id "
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
            "request_id": row[8],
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


async def _team_count_named(engine: AsyncEngine, org_id: uuid.UUID, name: str) -> int:
    async with engine.connect() as conn:
        return int(
            (
                await conn.execute(
                    text("SELECT count(*) FROM teams WHERE organisation_id = :oid AND name = :name"),
                    {"oid": str(org_id), "name": name},
                )
            ).scalar_one(),
        )


def _assert_invalid_member(response: Any, member_value: str) -> None:
    """FAR-3230: a rejected member is a generic 400 invalidValue naming the value."""
    assert response.status_code == 400, response.text
    body = response.json()
    assert body["status"] == "400"
    assert body["scimType"] == "invalidValue"
    assert member_value in body["detail"]
    # Never disclose why the principal is not provisionable.
    assert "break" not in response.text.lower()
    assert "service" not in response.text.lower()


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
    assert await _membership_scim_deleted(db_engine, scim_seed.org_id, account_id) is True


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

    patch = await scim_client.patch(f"/scim/v2/Users/{banned_id}", json=_patch_active(True), headers=scim_headers())
    assert patch.status_code == 200, patch.text
    assert patch.json()["active"] is False
    assert (await _account_row(db_engine, banned_id))["active"] is False
    assert await _membership_deactivated(db_engine, scim_seed.org_id, banned_id) is False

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
    assert event["request_id"] == resp.headers["x-request-id"]
    assert event["request_id"]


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


async def test_put_active_false_echoes_false_and_get_is_200_inactive(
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
    assert await _membership_scim_deleted(db_engine, scim_seed.org_id, live_id) is False
    assert (await _account_row(db_engine, live_id))["active"] is True


async def test_patch_active_false_echoes_false_and_get_is_200_inactive(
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
    assert await _membership_scim_deleted(db_engine, scim_seed.org_id, live_id) is False


async def test_put_active_true_revives_a_deactivated_membership(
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
    assert await _membership_scim_deleted(db_engine, scim_seed.org_id, suspended_id) is False


async def test_patch_active_true_revives_a_deactivated_membership(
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
    assert await _membership_scim_deleted(db_engine, scim_seed.org_id, suspended_id) is False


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
    assert revive.json()["active"] is False
    assert (await _account_row(db_engine, banned_id))["active"] is False
    assert await _membership_deactivated(db_engine, scim_seed.org_id, banned_id) is False


# ── cross-org and break-glass group membership ───────────────────────


_INVALID_MEMBER_KINDS = (
    "non_uuid",
    "unknown",
    "out_of_org",
    "deactivated",
    "scim_deleted",
    "service_principal",
    "break_glass",
)


def _invalid_member_value(kind: str, seed: ScimSeed) -> str:
    """One client member ref rejected by the shared strict resolution policy."""
    if kind == "non_uuid":
        return "not-a-uuid"
    if kind == "unknown":
        return str(uuid.uuid4())
    if kind == "out_of_org":
        return str(seed.foreign_account_id)
    if kind == "deactivated":
        return str(seed.suspended_id)
    if kind == "scim_deleted":
        return str(seed.deleted_id)
    if kind == "service_principal":
        return str(seed.service_id)
    if kind == "break_glass":
        return str(seed.break_glass_id)
    raise AssertionError(f"unknown kind {kind}")


@pytest.mark.parametrize("kind", _INVALID_MEMBER_KINDS)
async def test_group_create_replace_and_patch_add_reject_every_invalid_member_kind(
    scim_client: AsyncClient,
    scim_seed: ScimSeed,
    db_engine: AsyncEngine,
    kind: str,
) -> None:
    """FAR-3230: create, replace and PATCH add share one strict resolver."""
    member_value = _invalid_member_value(kind, scim_seed)

    create_name = _unique_group_name()
    create_resp = await scim_client.post(
        "/scim/v2/Groups",
        json=_group_body_raw(create_name, [member_value]),
        headers=scim_headers(),
    )
    _assert_invalid_member(create_resp, member_value)
    # Validation runs before any write: neither the group nor a member row exists.
    assert await _team_count_named(db_engine, scim_seed.org_id, create_name) == 0

    valid = await scim_client.post(
        "/scim/v2/Groups",
        json=_group_body(_unique_group_name(), [scim_seed.live_id]),
        headers=scim_headers(),
    )
    assert valid.status_code == 201, valid.text
    group_id = uuid.UUID(valid.json()["id"])
    assert await _team_member_roles(db_engine, group_id) == {str(scim_seed.live_id): "viewer"}

    replace_resp = await scim_client.put(
        f"/scim/v2/Groups/{group_id}",
        json=_group_body_raw(_unique_group_name(), [member_value]),
        headers=scim_headers(),
    )
    _assert_invalid_member(replace_resp, member_value)
    assert await _team_member_roles(db_engine, group_id) == {str(scim_seed.live_id): "viewer"}

    patch_resp = await scim_client.patch(
        f"/scim/v2/Groups/{group_id}",
        json={
            "schemas": [_PATCH_SCHEMA],
            "Operations": [{"op": "add", "path": "members", "value": [{"value": member_value, "type": "User"}]}],
        },
        headers=scim_headers(),
    )
    _assert_invalid_member(patch_resp, member_value)
    assert await _team_member_roles(db_engine, group_id) == {str(scim_seed.live_id): "viewer"}


async def test_group_mutations_validate_every_member_before_writing(
    scim_client: AsyncClient,
    scim_seed: ScimSeed,
    db_engine: AsyncEngine,
) -> None:
    """FAR-3230: a mixed valid/invalid request adds none and returns the 400."""
    invalid = str(uuid.uuid4())

    create_name = _unique_group_name()
    create_resp = await scim_client.post(
        "/scim/v2/Groups",
        json=_group_body_raw(create_name, [str(scim_seed.admin_id), invalid]),
        headers=scim_headers(),
    )
    _assert_invalid_member(create_resp, invalid)
    assert await _team_count_named(db_engine, scim_seed.org_id, create_name) == 0

    valid = await scim_client.post(
        "/scim/v2/Groups",
        json=_group_body(_unique_group_name(), [scim_seed.live_id]),
        headers=scim_headers(),
    )
    assert valid.status_code == 201, valid.text
    group_id = uuid.UUID(valid.json()["id"])
    unchanged = {str(scim_seed.live_id): "viewer"}

    replace_resp = await scim_client.put(
        f"/scim/v2/Groups/{group_id}",
        json=_group_body_raw(_unique_group_name(), [str(scim_seed.admin_id), invalid]),
        headers=scim_headers(),
    )
    _assert_invalid_member(replace_resp, invalid)
    assert await _team_member_roles(db_engine, group_id) == unchanged

    patch_add_resp = await scim_client.patch(
        f"/scim/v2/Groups/{group_id}",
        json={
            "schemas": [_PATCH_SCHEMA],
            "Operations": [
                {
                    "op": "add",
                    "path": "members",
                    "value": [{"value": str(scim_seed.admin_id), "type": "User"}, {"value": invalid, "type": "User"}],
                }
            ],
        },
        headers=scim_headers(),
    )
    _assert_invalid_member(patch_add_resp, invalid)
    assert await _team_member_roles(db_engine, group_id) == unchanged

    patch_replace_resp = await scim_client.patch(
        f"/scim/v2/Groups/{group_id}",
        json={
            "schemas": [_PATCH_SCHEMA],
            "Operations": [
                {
                    "op": "replace",
                    "value": {
                        "displayName": _unique_group_name(),
                        "members": [{"value": str(scim_seed.admin_id), "type": "User"}, {"value": invalid, "type": "User"}],
                    },
                }
            ],
        },
        headers=scim_headers(),
    )
    _assert_invalid_member(patch_replace_resp, invalid)
    assert await _team_member_roles(db_engine, group_id) == unchanged


async def test_group_valid_members_persist_viewer_and_echo_only_persisted(
    scim_client: AsyncClient,
    scim_seed: ScimSeed,
    db_engine: AsyncEngine,
) -> None:
    """FAR-3230: response echoes persisted members only, every role is viewer."""
    created = await scim_client.post(
        "/scim/v2/Groups",
        json=_group_body(_unique_group_name(), [scim_seed.live_id]),
        headers=scim_headers(),
    )
    assert created.status_code == 201, created.text
    group_id = uuid.UUID(created.json()["id"])
    assert {member["value"] for member in created.json()["members"]} == {str(scim_seed.live_id)}

    replaced = await scim_client.put(
        f"/scim/v2/Groups/{group_id}",
        json=_group_body(_unique_group_name(), [scim_seed.live_id, scim_seed.admin_id]),
        headers=scim_headers(),
    )
    assert replaced.status_code == 200, replaced.text
    assert {member["value"] for member in replaced.json()["members"]} == {
        str(scim_seed.live_id),
        str(scim_seed.admin_id),
    }
    assert await _team_member_roles(db_engine, group_id) == {
        str(scim_seed.live_id): "viewer",
        str(scim_seed.admin_id): "viewer",
    }

    empty_group = await scim_client.post(
        "/scim/v2/Groups",
        json=_group_body(_unique_group_name(), []),
        headers=scim_headers(),
    )
    assert empty_group.status_code == 201, empty_group.text
    empty_group_id = uuid.UUID(empty_group.json()["id"])
    added = await scim_client.patch(
        f"/scim/v2/Groups/{empty_group_id}",
        json={
            "schemas": [_PATCH_SCHEMA],
            "Operations": [{"op": "add", "path": "members", "value": [{"value": str(scim_seed.admin_id)}]}],
        },
        headers=scim_headers(),
    )
    assert added.status_code == 200, added.text
    assert {member["value"] for member in added.json()["members"]} == {str(scim_seed.admin_id)}
    assert await _team_member_roles(db_engine, empty_group_id) == {str(scim_seed.admin_id): "viewer"}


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


async def test_get_and_list_groups_honour_attribute_projection(
    scim_client: AsyncClient,
    scim_seed: ScimSeed,
) -> None:
    group_name = _unique_group_name()
    created = await scim_client.post(
        "/scim/v2/Groups",
        json=_group_body(group_name, [scim_seed.live_id], external_id=_unique_external_id("projection")),
        headers=scim_headers(),
    )
    assert created.status_code == 201, created.text
    group_id = created.json()["id"]

    included = await scim_client.get(
        f"/scim/v2/Groups/{group_id}",
        params={"attributes": "displayName,members.value"},
        headers=scim_headers(),
    )
    assert included.status_code == 200, included.text
    payload = included.json()
    assert set(payload) == {"schemas", "id", "meta", "displayName", "members"}
    assert payload["displayName"] == group_name
    assert payload["members"] == [{"value": str(scim_seed.live_id)}]
    assert payload["meta"]["resourceType"] == "Group"
    assert "externalId" not in payload

    excluded = await scim_client.get(
        f"/scim/v2/Groups/{group_id}",
        params={"excludedAttributes": "displayName,members,externalId"},
        headers=scim_headers(),
    )
    assert excluded.status_code == 200, excluded.text
    excluded_payload = excluded.json()
    assert set(excluded_payload) == {"schemas", "id", "meta"}
    assert excluded_payload["meta"]["resourceType"] == "Group"

    listed = await scim_client.get(
        "/scim/v2/Groups",
        params={"attributes": "displayName,members.value"},
        headers=scim_headers(),
    )
    assert listed.status_code == 200, listed.text
    list_payload = listed.json()
    assert list_payload["schemas"] == ["urn:ietf:params:scim:api:messages:2.0:ListResponse"]
    assert list_payload["totalResults"] == 1
    assert list_payload["itemsPerPage"] == 1
    assert list_payload["startIndex"] == 1
    resource = list_payload["Resources"][0]
    assert set(resource) == {"schemas", "id", "meta", "displayName", "members"}
    assert resource["members"] == [{"value": str(scim_seed.live_id)}]
    assert resource["meta"]["resourceType"] == "Group"

    listed_excluded = await scim_client.get(
        "/scim/v2/Groups",
        params={"excludedAttributes": "displayName,members"},
        headers=scim_headers(),
    )
    assert listed_excluded.status_code == 200, listed_excluded.text
    excluded_list_payload = listed_excluded.json()
    assert excluded_list_payload["totalResults"] == 1
    assert excluded_list_payload["itemsPerPage"] == 1
    assert excluded_list_payload["startIndex"] == 1
    excluded_resource = excluded_list_payload["Resources"][0]
    assert set(excluded_resource) == {"schemas", "id", "meta", "externalId"}
    assert excluded_resource["meta"]["resourceType"] == "Group"


# ── externalId (FAR-3226) ────────────────────────────────────────────


async def _count_rows_with_external_id(engine: AsyncEngine, table: str, org_id: uuid.UUID, external_id: str) -> int:
    statement = text("SELECT count(*) FROM teams WHERE organisation_id = :oid AND scim_external_id = :ext") if table == "teams" else text("SELECT count(*) FROM org_memberships WHERE organisation_id = :oid AND scim_external_id = :ext")
    async with engine.connect() as conn:
        return int(
            (
                await conn.execute(
                    statement,
                    {"oid": str(org_id), "ext": external_id},
                )
            ).scalar_one()
        )


async def test_user_external_id_is_persisted_echoed_filtered_and_patchable(
    scim_client: AsyncClient,
    scim_seed: ScimSeed,
) -> None:
    external_id = _unique_external_id("user")
    email = _unique_email("external-id")

    created = await scim_client.post(
        "/scim/v2/Users",
        json=_user_body(email, external_id=external_id),
        headers=scim_headers(),
    )
    assert created.status_code == 201, created.text
    assert created.json()["externalId"] == external_id
    user_id = created.json()["id"]

    fetched = await scim_client.get(f"/scim/v2/Users/{user_id}", headers=scim_headers())
    assert fetched.status_code == 200, fetched.text
    assert fetched.json()["externalId"] == external_id

    listed = await scim_client.get(
        "/scim/v2/Users",
        params={"filter": f'externalId eq "{external_id}"'},
        headers=scim_headers(),
    )
    assert listed.status_code == 200, listed.text
    assert listed.json()["totalResults"] == 1
    assert [resource["id"] for resource in listed.json()["Resources"]] == [user_id]

    replaced = await scim_client.put(
        f"/scim/v2/Users/{user_id}",
        json=_user_body(email, external_id="replaced-" + external_id),
        headers=scim_headers(),
    )
    assert replaced.status_code == 200, replaced.text
    assert replaced.json()["externalId"] == "replaced-" + external_id

    patched = await scim_client.patch(
        f"/scim/v2/Users/{user_id}",
        json={
            "schemas": [_PATCH_SCHEMA],
            "Operations": [{"op": "replace", "path": "externalId", "value": "patched-" + external_id}],
        },
        headers=scim_headers(),
    )
    assert patched.status_code == 200, patched.text
    assert patched.json()["externalId"] == "patched-" + external_id

    removed = await scim_client.patch(
        f"/scim/v2/Users/{user_id}",
        json={"schemas": [_PATCH_SCHEMA], "Operations": [{"op": "remove", "path": "externalId"}]},
        headers=scim_headers(),
    )
    assert removed.status_code == 200, removed.text
    assert "externalId" not in removed.json()
    after_remove = await scim_client.get(f"/scim/v2/Users/{user_id}", headers=scim_headers())
    assert "externalId" not in after_remove.json()


async def test_user_create_is_idempotent_on_external_id(
    scim_client: AsyncClient,
    scim_seed: ScimSeed,
    db_engine: AsyncEngine,
) -> None:
    external_id = _unique_external_id("idem-user")
    email = _unique_email("idem-user")
    body = _user_body(email, external_id=external_id)

    first = await scim_client.post("/scim/v2/Users", json=body, headers=scim_headers())
    assert first.status_code == 201, first.text
    second = await scim_client.post("/scim/v2/Users", json=body, headers=scim_headers())
    assert second.status_code == 200, second.text
    assert second.json()["id"] == first.json()["id"]
    assert await _count_rows_with_external_id(db_engine, "org_memberships", scim_seed.org_id, external_id) == 1

    other = await scim_client.post(
        "/scim/v2/Users",
        json=_user_body(_unique_email("other-user"), external_id=_unique_external_id("other-user")),
        headers=scim_headers(),
    )
    assert other.status_code == 201, other.text
    assert other.json()["id"] != first.json()["id"]

    deleted = await scim_client.delete(f"/scim/v2/Users/{first.json()['id']}", headers=scim_headers())
    assert deleted.status_code == 204, deleted.text
    recreated = await scim_client.post("/scim/v2/Users", json=body, headers=scim_headers())
    assert recreated.status_code == 201, recreated.text
    assert recreated.json()["id"] == first.json()["id"]
    assert recreated.json()["active"] is True
    assert await _membership_deactivated(db_engine, scim_seed.org_id, uuid.UUID(first.json()["id"])) is False
    assert await _count_rows_with_external_id(db_engine, "org_memberships", scim_seed.org_id, external_id) == 1


async def test_recreate_with_external_id_and_new_user_name_revives_membership(
    scim_client: AsyncClient,
    scim_seed: ScimSeed,
    db_engine: AsyncEngine,
) -> None:
    """Re-posting a tombstoned externalId under a new userName revives the same membership."""
    external_id = _unique_external_id("revive-rename")
    original_email = _unique_email("revive-old")
    created = await scim_client.post(
        "/scim/v2/Users",
        json=_user_body(original_email, external_id=external_id),
        headers=scim_headers(),
    )
    assert created.status_code == 201, created.text
    user_id = created.json()["id"]

    async with db_engine.begin() as conn:
        await conn.execute(
            text("UPDATE org_memberships SET role = 'operator' WHERE organisation_id = :oid AND account_id = :aid"),
            {"oid": str(scim_seed.org_id), "aid": user_id},
        )

    deleted = await scim_client.delete(f"/scim/v2/Users/{user_id}", headers=scim_headers())
    assert deleted.status_code == 204, deleted.text
    assert await _membership_deactivated(db_engine, scim_seed.org_id, uuid.UUID(user_id)) is True

    new_email = _unique_email("revive-new")
    recreated = await scim_client.post(
        "/scim/v2/Users",
        json=_user_body(new_email, external_id=external_id),
        headers=scim_headers(),
    )
    assert recreated.status_code == 201, recreated.text
    assert recreated.json()["id"] == user_id
    assert recreated.json()["userName"] == new_email
    assert recreated.json()["externalId"] == external_id
    assert recreated.json()["active"] is True
    assert await _membership_deactivated(db_engine, scim_seed.org_id, uuid.UUID(user_id)) is False
    assert await _membership_role(db_engine, scim_seed.org_id, uuid.UUID(user_id)) == "operator"
    assert await _account_email(db_engine, uuid.UUID(user_id)) == new_email
    assert await _count_rows_with_external_id(db_engine, "org_memberships", scim_seed.org_id, external_id) == 1


async def test_group_external_id_persists_is_idempotent_filtered_and_patchable(
    scim_client: AsyncClient,
    scim_seed: ScimSeed,
    db_engine: AsyncEngine,
) -> None:
    external_id = _unique_external_id("group")
    name = _unique_group_name()
    body = _group_body(name, [scim_seed.live_id], external_id=external_id)

    created = await scim_client.post("/scim/v2/Groups", json=body, headers=scim_headers())
    assert created.status_code == 201, created.text
    assert created.json()["externalId"] == external_id
    group_id = created.json()["id"]

    fetched = await scim_client.get(f"/scim/v2/Groups/{group_id}", headers=scim_headers())
    assert fetched.status_code == 200, fetched.text
    assert fetched.json()["externalId"] == external_id

    listed = await scim_client.get(
        "/scim/v2/Groups",
        params={"filter": f'externalId eq "{external_id}"'},
        headers=scim_headers(),
    )
    assert listed.status_code == 200, listed.text
    assert listed.json()["totalResults"] == 1
    assert [resource["id"] for resource in listed.json()["Resources"]] == [group_id]

    duplicate = await scim_client.post("/scim/v2/Groups", json=body, headers=scim_headers())
    assert duplicate.status_code == 200, duplicate.text
    assert duplicate.json()["id"] == group_id
    assert await _count_rows_with_external_id(db_engine, "teams", scim_seed.org_id, external_id) == 1

    patched = await scim_client.patch(
        f"/scim/v2/Groups/{group_id}",
        json={
            "schemas": [_PATCH_SCHEMA],
            "Operations": [{"op": "replace", "path": "externalId", "value": "patched-" + external_id}],
        },
        headers=scim_headers(),
    )
    assert patched.status_code == 200, patched.text
    assert patched.json()["externalId"] == "patched-" + external_id

    replaced = await scim_client.put(
        f"/scim/v2/Groups/{group_id}",
        json=_group_body(name, [], external_id="replaced-" + external_id),
        headers=scim_headers(),
    )
    assert replaced.status_code == 200, replaced.text
    assert replaced.json()["externalId"] == "replaced-" + external_id


async def test_same_external_id_in_a_different_org_does_not_collide(
    scim_client: AsyncClient,
    scim_seed: ScimSeed,
) -> None:
    from farna.api.main import app
    from farna.auth.scim_auth import ScimPrincipal, get_scim_principal

    user_external_id = _unique_external_id("cross-user")
    group_external_id = _unique_external_id("cross-group")

    user = await scim_client.post(
        "/scim/v2/Users",
        json=_user_body(_unique_email("cross-a"), external_id=user_external_id),
        headers=scim_headers(),
    )
    assert user.status_code == 201, user.text
    group = await scim_client.post(
        "/scim/v2/Groups",
        json=_group_body(_unique_group_name(), [], external_id=group_external_id),
        headers=scim_headers(),
    )
    assert group.status_code == 201, group.text

    app.dependency_overrides[get_scim_principal] = lambda: ScimPrincipal(organisation_id=scim_seed.foreign_org_id)

    foreign_user = await scim_client.post(
        "/scim/v2/Users",
        json=_user_body(_unique_email("cross-b"), external_id=user_external_id),
        headers=scim_headers(),
    )
    assert foreign_user.status_code == 201, foreign_user.text
    assert foreign_user.json()["id"] != user.json()["id"]
    foreign_group = await scim_client.post(
        "/scim/v2/Groups",
        json=_group_body(_unique_group_name(), [], external_id=group_external_id),
        headers=scim_headers(),
    )
    assert foreign_group.status_code == 201, foreign_group.text
    assert foreign_group.json()["id"] != group.json()["id"]


async def test_partial_unique_indexes_enforce_per_org_external_id(
    db_engine: AsyncEngine,
    scim_seed: ScimSeed,
) -> None:
    external_id = _unique_external_id("uniq")

    async with db_engine.begin() as conn:
        await conn.execute(
            text("UPDATE org_memberships SET scim_external_id = :ext WHERE organisation_id = :oid AND account_id = :aid"),
            {"ext": external_id, "oid": str(scim_seed.org_id), "aid": str(scim_seed.admin_id)},
        )
    with pytest.raises(IntegrityError):
        async with db_engine.begin() as conn:
            await conn.execute(
                text("UPDATE org_memberships SET scim_external_id = :ext WHERE organisation_id = :oid AND account_id = :aid"),
                {"ext": external_id, "oid": str(scim_seed.org_id), "aid": str(scim_seed.live_id)},
            )

    team_a = uuid.uuid4()
    team_b = uuid.uuid4()
    team_deleted = uuid.uuid4()
    async with db_engine.begin() as conn:
        await conn.execute(
            text("INSERT INTO teams (id, organisation_id, name, account_id, notification_endpoints, settings, scim_external_id) VALUES (:id, :oid, :name, :aid, '[]'::jsonb, '{}'::jsonb, :ext)"),
            {
                "id": str(team_a),
                "oid": str(scim_seed.org_id),
                "name": _unique_group_name(),
                "aid": str(scim_seed.admin_id),
                "ext": external_id,
            },
        )
        await conn.execute(
            text("INSERT INTO teams (id, organisation_id, name, account_id, notification_endpoints, settings, scim_external_id, deleted_at) VALUES (:id, :oid, :name, :aid, '[]'::jsonb, '{}'::jsonb, :ext, CURRENT_TIMESTAMP)"),
            {
                "id": str(team_deleted),
                "oid": str(scim_seed.org_id),
                "name": _unique_group_name(),
                "aid": str(scim_seed.admin_id),
                "ext": external_id,
            },
        )
    with pytest.raises(IntegrityError):
        async with db_engine.begin() as conn:
            await conn.execute(
                text("INSERT INTO teams (id, organisation_id, name, account_id, notification_endpoints, settings, scim_external_id) VALUES (:id, :oid, :name, :aid, '[]'::jsonb, '{}'::jsonb, :ext)"),
                {
                    "id": str(team_b),
                    "oid": str(scim_seed.org_id),
                    "name": _unique_group_name(),
                    "aid": str(scim_seed.admin_id),
                    "ext": external_id,
                },
            )


async def test_group_mixed_case_write_payloads_round_trip_canonical(
    scim_client: AsyncClient,
    scim_seed: ScimSeed,
) -> None:
    group_name = _unique_group_name()
    created_resp = await scim_client.post(
        "/scim/v2/Groups",
        json={
            "SCHEMAS": [_GROUP_SCHEMA],
            "DISPLAYNAME": group_name,
            "MEMBERS": [{"VALUE": str(scim_seed.admin_id), "TYPE": "User", "$REF": f"http://test/scim/v2/Users/{scim_seed.admin_id}"}],
            "EXTERNALID": f"case-group-{uuid.uuid4().hex[:10]}",
        },
        headers=scim_headers(),
    )
    assert created_resp.status_code == 201, created_resp.text
    created = created_resp.json()
    assert created["displayName"] == group_name
    assert created["members"] == [
        {
            "value": str(scim_seed.admin_id),
            "$ref": f"http://test/scim/v2/Users/{scim_seed.admin_id}",
            "type": "User",
        }
    ]
    group_id = created["id"]

    replaced_resp = await scim_client.put(
        f"/scim/v2/Groups/{group_id}",
        json={
            "SCHEMAS": [_GROUP_SCHEMA],
            "DISPLAYNAME": f"{group_name} Replaced",
            "MEMBERS": [{"Value": str(scim_seed.live_id), "Type": "User"}],
            "externalid": f"case-group-{uuid.uuid4().hex[:10]}",
        },
        headers=scim_headers(),
    )
    assert replaced_resp.status_code == 200, replaced_resp.text
    replaced = replaced_resp.json()
    assert replaced["displayName"] == f"{group_name} Replaced"
    assert replaced["members"] == [
        {
            "value": str(scim_seed.live_id),
            "$ref": f"http://test/scim/v2/Users/{scim_seed.live_id}",
            "type": "User",
        }
    ]

    patched_resp = await scim_client.patch(
        f"/scim/v2/Groups/{group_id}",
        json={
            "SCHEMAS": [_PATCH_SCHEMA],
            "OPERATIONS": [
                {"OP": "replace", "PATH": "DISPLAYNAME", "VALUE": f"{group_name} Patched"},
                {
                    "OP": "add",
                    "PATH": "MEMBERS",
                    "VALUE": [{"VALUE": str(scim_seed.admin_id), "TYPE": "User"}],
                },
            ],
        },
        headers=scim_headers(),
    )
    assert patched_resp.status_code == 200, patched_resp.text
    patched = patched_resp.json()
    assert patched["displayName"] == f"{group_name} Patched"
    member_ids = {member["value"] for member in patched["members"]}
    assert member_ids == {str(scim_seed.live_id), str(scim_seed.admin_id)}

    fetched = await scim_client.get(f"/scim/v2/Groups/{group_id}", headers=scim_headers())
    assert fetched.status_code == 200, fetched.text
    assert fetched.json()["displayName"] == f"{group_name} Patched"
    assert {member["value"] for member in fetched.json()["members"]} == member_ids
