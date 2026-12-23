"""Real-Postgres lifecycle and pagination coverage for SCIM (FAR-3228).

Runs the REAL SCIM routes against a REAL migrated Postgres (RLS, the
SECURITY DEFINER, the audit chain) to prove:

* DELETE stamps both ``deactivated_at`` and ``scim_deleted_at``, GET then
  answers 404 ``noTarget``, LIST and its filters exclude the user, and a repeat
  DELETE is an idempotent 204;
* PUT/PATCH ``active=false`` keeps the user VISIBLE with ``active=false``
  (GET 200, LIST and active-eq-false filter include it), not hidden;
* PUT/PATCH ``active=true`` revives a deactivated membership; a SCIM-deleted
  membership is absent for GET/PUT/PATCH by id and only revived by POST (which
  clears both markers); an operator ban (``accounts.active=false``) keeps the
  effective active false and break-glass stays 404;
* list pagination excludes tombstones, service principals and break-glass
  accounts before paging: ``itemsPerPage`` is the number returned,
  ``totalResults`` is exact, and page one is not underfilled;
* Groups list pagination obeys the same rules.
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime
from typing import Any

import pytest
from httpx import AsyncClient
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine
from tests.integration.scim.conftest import ScimSeed, scim_headers

pytestmark = pytest.mark.integration

_USER_SCHEMA = "urn:ietf:params:scim:schemas:core:2.0:User"
_GROUP_SCHEMA = "urn:ietf:params:scim:schemas:core:2.0:Group"
_PATCH_SCHEMA = "urn:ietf:params:scim:api:messages:2.0:PatchOp"


def _unique_email(prefix: str) -> str:
    return f"{prefix}-{uuid.uuid4().hex[:10]}@example.com"


def _unique_group_name() -> str:
    return f"SCIM Lifecycle Group {uuid.uuid4().hex[:10]}"


def _user_body(user_name: str, *, active: bool = True) -> dict[str, Any]:
    return {
        "schemas": [_USER_SCHEMA],
        "userName": user_name,
        "name": {"formatted": user_name},
        "emails": [{"value": user_name, "primary": True}],
        "active": active,
    }


def _patch_active(active: bool) -> dict[str, Any]:
    return {
        "schemas": [_PATCH_SCHEMA],
        "Operations": [{"op": "replace", "path": "active", "value": active}],
    }


async def _account_active(engine: AsyncEngine, account_id: uuid.UUID) -> bool:
    async with engine.connect() as conn:
        value = (await conn.execute(text("SELECT active FROM accounts WHERE id = :id"), {"id": str(account_id)})).scalar_one()
    return bool(value)


async def _account_email(engine: AsyncEngine, account_id: uuid.UUID) -> str:
    async with engine.connect() as conn:
        value = (await conn.execute(text("SELECT email FROM accounts WHERE id = :id"), {"id": str(account_id)})).scalar_one()
    return str(value)


async def _membership_deactivated(engine: AsyncEngine, org_id: uuid.UUID, account_id: uuid.UUID) -> bool:
    async with engine.connect() as conn:
        row = (
            await conn.execute(
                text("SELECT deactivated_at IS NOT NULL FROM org_memberships WHERE account_id = :aid AND organisation_id = :oid"),
                {"aid": str(account_id), "oid": str(org_id)},
            )
        ).one()
    return bool(row[0])


async def _membership_scim_deleted(engine: AsyncEngine, org_id: uuid.UUID, account_id: uuid.UUID) -> bool:
    async with engine.connect() as conn:
        row = (
            await conn.execute(
                text("SELECT scim_deleted_at IS NOT NULL FROM org_memberships WHERE account_id = :aid AND organisation_id = :oid"),
                {"aid": str(account_id), "oid": str(org_id)},
            )
        ).one()
    return bool(row[0])


async def _audit_event_count(engine: AsyncEngine, org_id: uuid.UUID, event_type: str, resource_id: uuid.UUID) -> int:
    async with engine.connect() as conn, conn.begin():
        await conn.execute(text("SELECT set_config('app.organisation_id', :oid, true)"), {"oid": str(org_id)})
        count = await conn.execute(
            text("SELECT count(*) FROM audit_events WHERE organisation_id = :oid AND event_type = :et AND resource_id = :rid"),
            {"oid": str(org_id), "et": event_type, "rid": str(resource_id)},
        )
        return int(count.scalar_one())


async def _create_user(client: AsyncClient, email: str, *, active: bool = True) -> str:
    created = await client.post("/scim/v2/Users", json=_user_body(email, active=active), headers=scim_headers())
    assert created.status_code == 201, created.text
    return str(created.json()["id"])


# ── DELETE lifecycle and idempotency ─────────────────────────────────


async def test_delete_then_get_404_list_excludes_filter_never_resurrects_and_repeat_delete_is_idempotent(
    scim_client: AsyncClient,
    scim_seed: ScimSeed,
    db_engine: AsyncEngine,
) -> None:
    email = _unique_email("delete-lifecycle")
    user_id = uuid.UUID(await _create_user(scim_client, email))

    deleted = await scim_client.delete(f"/scim/v2/Users/{user_id}", headers=scim_headers())
    assert deleted.status_code == 204, deleted.text
    assert await _membership_deactivated(db_engine, scim_seed.org_id, user_id) is True
    assert await _membership_scim_deleted(db_engine, scim_seed.org_id, user_id) is True
    assert await _account_active(db_engine, user_id) is True

    fetched = await scim_client.get(f"/scim/v2/Users/{user_id}", headers=scim_headers())
    assert fetched.status_code == 404, fetched.text
    assert fetched.json()["scimType"] == "noTarget"

    filtered = await scim_client.get(
        "/scim/v2/Users",
        params={"filter": f'userName eq "{email}"'},
        headers=scim_headers(),
    )
    assert filtered.status_code == 200, filtered.text
    assert filtered.json()["totalResults"] == 0
    assert not filtered.json()["Resources"]

    listed = await scim_client.get("/scim/v2/Users", params={"count": 100}, headers=scim_headers())
    assert listed.status_code == 200, listed.text
    assert str(user_id) not in {resource["id"] for resource in listed.json()["Resources"]}

    repeat = await scim_client.delete(f"/scim/v2/Users/{user_id}", headers=scim_headers())
    assert repeat.status_code == 204, repeat.text
    assert await _membership_deactivated(db_engine, scim_seed.org_id, user_id) is True
    assert await _membership_scim_deleted(db_engine, scim_seed.org_id, user_id) is True
    events = await _audit_event_count(db_engine, scim_seed.org_id, "scim_user_deleted", user_id)
    assert events == 1


async def test_delete_unknown_user_is_404(
    scim_client: AsyncClient,
) -> None:
    response = await scim_client.delete(f"/scim/v2/Users/{uuid.uuid4()}", headers=scim_headers())
    assert response.status_code == 404, response.text
    assert response.json()["scimType"] == "noTarget"


# ── PUT/PATCH active=false ───────────────────────────────────────────


@pytest.mark.parametrize("method", ["PUT", "PATCH"])
async def test_active_false_keeps_the_user_visible_and_inactive(
    scim_client: AsyncClient,
    scim_seed: ScimSeed,
    db_engine: AsyncEngine,
    method: str,
) -> None:
    email = _unique_email(f"deactivate-{method.lower()}")
    user_id = uuid.UUID(await _create_user(scim_client, email))
    body = _user_body(email, active=False) if method == "PUT" else _patch_active(False)

    response = await scim_client.request(method, f"/scim/v2/Users/{user_id}", json=body, headers=scim_headers())
    assert response.status_code == 200, response.text
    assert response.json()["active"] is False
    # Access revoked (deactivated_at) but NOT SCIM-deleted (scim_deleted_at null).
    assert await _membership_deactivated(db_engine, scim_seed.org_id, user_id) is True
    assert await _membership_scim_deleted(db_engine, scim_seed.org_id, user_id) is False
    assert await _account_active(db_engine, user_id) is True

    fetched = await scim_client.get(f"/scim/v2/Users/{user_id}", headers=scim_headers())
    assert fetched.status_code == 200, fetched.text
    assert fetched.json()["active"] is False

    filtered = await scim_client.get(
        "/scim/v2/Users",
        params={"filter": f'userName eq "{email}"'},
        headers=scim_headers(),
    )
    assert filtered.status_code == 200, filtered.text
    assert filtered.json()["totalResults"] == 1
    assert filtered.json()["Resources"][0]["active"] is False

    inactive = await scim_client.get(
        "/scim/v2/Users",
        params={"filter": "active eq false"},
        headers=scim_headers(),
    )
    assert inactive.status_code == 200, inactive.text
    assert str(user_id) in {resource["id"] for resource in inactive.json()["Resources"]}

    active = await scim_client.get(
        "/scim/v2/Users",
        params={"filter": "active eq true"},
        headers=scim_headers(),
    )
    assert active.status_code == 200, active.text
    assert str(user_id) not in {resource["id"] for resource in active.json()["Resources"]}


# ── PUT/PATCH active=true revive ─────────────────────────────────────


@pytest.mark.parametrize("method", ["PUT", "PATCH"])
async def test_active_true_revives_a_deactivated_membership(
    scim_client: AsyncClient,
    scim_seed: ScimSeed,
    db_engine: AsyncEngine,
    method: str,
) -> None:
    suspended_id = scim_seed.suspended_id
    email = await _account_email(db_engine, suspended_id)
    assert await _membership_deactivated(db_engine, scim_seed.org_id, suspended_id) is True
    assert await _membership_scim_deleted(db_engine, scim_seed.org_id, suspended_id) is False

    visible = await scim_client.get(f"/scim/v2/Users/{suspended_id}", headers=scim_headers())
    assert visible.status_code == 200, visible.text
    assert visible.json()["active"] is False

    body = _user_body(email, active=True) if method == "PUT" else _patch_active(True)
    revived = await scim_client.request(method, f"/scim/v2/Users/{suspended_id}", json=body, headers=scim_headers())
    assert revived.status_code == 200, revived.text
    assert revived.json()["active"] is True
    assert await _membership_deactivated(db_engine, scim_seed.org_id, suspended_id) is False
    assert await _membership_scim_deleted(db_engine, scim_seed.org_id, suspended_id) is False

    fetched = await scim_client.get(f"/scim/v2/Users/{suspended_id}", headers=scim_headers())
    assert fetched.status_code == 200, fetched.text
    assert fetched.json()["active"] is True


async def test_deactivation_after_external_reactivation_keeps_the_user_visible(
    scim_client: AsyncClient,
    scim_seed: ScimSeed,
    db_engine: AsyncEngine,
) -> None:
    """Real Postgres: PATCH active=false clears a stale scim_deleted_at marker.

    A deleted membership reactivated outside SCIM (deactivated_at cleared,
    scim_deleted_at left set) is visible/live again. Deactivating it through
    SCIM must leave it in the readable deactivated state, never hidden as 404.
    """
    user_id = scim_seed.deleted_id
    assert await _membership_deactivated(db_engine, scim_seed.org_id, user_id) is True
    assert await _membership_scim_deleted(db_engine, scim_seed.org_id, user_id) is True
    async with db_engine.connect() as conn, conn.begin():
        await conn.execute(
            text("UPDATE org_memberships SET deactivated_at = NULL WHERE organisation_id = :oid AND account_id = :aid"),
            {"oid": str(scim_seed.org_id), "aid": str(user_id)},
        )
    visible = await scim_client.get(f"/scim/v2/Users/{user_id}", headers=scim_headers())
    assert visible.status_code == 200, visible.text
    assert visible.json()["active"] is True

    deactivated = await scim_client.patch(f"/scim/v2/Users/{user_id}", json=_patch_active(False), headers=scim_headers())
    assert deactivated.status_code == 200, deactivated.text
    assert deactivated.json()["active"] is False
    assert await _membership_deactivated(db_engine, scim_seed.org_id, user_id) is True
    assert await _membership_scim_deleted(db_engine, scim_seed.org_id, user_id) is False

    fetched = await scim_client.get(f"/scim/v2/Users/{user_id}", headers=scim_headers())
    assert fetched.status_code == 200, fetched.text
    assert fetched.json()["active"] is False


@pytest.mark.parametrize("method", ["PUT", "PATCH"])
async def test_scim_deleted_user_is_404_for_put_and_patch(
    scim_client: AsyncClient,
    scim_seed: ScimSeed,
    db_engine: AsyncEngine,
    method: str,
) -> None:
    deleted_id = scim_seed.deleted_id
    email = await _account_email(db_engine, deleted_id)
    assert await _membership_scim_deleted(db_engine, scim_seed.org_id, deleted_id) is True

    body = _user_body(email, active=True) if method == "PUT" else _patch_active(True)
    response = await scim_client.request(method, f"/scim/v2/Users/{deleted_id}", json=body, headers=scim_headers())
    assert response.status_code == 404, response.text
    assert response.json()["scimType"] == "noTarget"
    assert await _membership_scim_deleted(db_engine, scim_seed.org_id, deleted_id) is True
    fetched = await scim_client.get(f"/scim/v2/Users/{deleted_id}", headers=scim_headers())
    assert fetched.status_code == 404, fetched.text


async def test_recreate_with_external_id_clears_both_markers(
    scim_client: AsyncClient,
    scim_seed: ScimSeed,
    db_engine: AsyncEngine,
) -> None:
    """FAR-3549 real-Postgres round trip: DELETE then POST clears both markers."""
    email = _unique_email("recreate-roundtrip")
    external_id = f"ext-{uuid.uuid4().hex[:10]}"
    created = await scim_client.post(
        "/scim/v2/Users",
        json={**_user_body(email), "externalId": external_id},
        headers=scim_headers(),
    )
    assert created.status_code == 201, created.text
    user_id = uuid.UUID(created.json()["id"])

    deleted = await scim_client.delete(f"/scim/v2/Users/{user_id}", headers=scim_headers())
    assert deleted.status_code == 204, deleted.text
    assert await _membership_deactivated(db_engine, scim_seed.org_id, user_id) is True
    assert await _membership_scim_deleted(db_engine, scim_seed.org_id, user_id) is True
    assert (await scim_client.get(f"/scim/v2/Users/{user_id}", headers=scim_headers())).status_code == 404

    recreated = await scim_client.post(
        "/scim/v2/Users",
        json={**_user_body(email), "externalId": external_id},
        headers=scim_headers(),
    )
    assert recreated.status_code in (200, 201), recreated.text
    assert recreated.json()["id"] == str(user_id)
    assert recreated.json()["active"] is True
    assert await _membership_deactivated(db_engine, scim_seed.org_id, user_id) is False
    assert await _membership_scim_deleted(db_engine, scim_seed.org_id, user_id) is False
    assert await _account_active(db_engine, user_id) is True
    fetched = await scim_client.get(f"/scim/v2/Users/{user_id}", headers=scim_headers())
    assert fetched.status_code == 200, fetched.text
    assert fetched.json()["active"] is True


async def test_scim_deleted_at_migration_column_exists(
    db_engine: AsyncEngine,
) -> None:
    """FAR-3549 migration 0391 added the nullable scim_deleted_at column."""
    async with db_engine.connect() as conn:
        row = (
            await conn.execute(
                text(
                    "SELECT data_type, is_nullable FROM information_schema.columns WHERE table_name = 'org_memberships' AND column_name = 'scim_deleted_at'",
                )
            )
        ).one_or_none()
    assert row is not None, "org_memberships.scim_deleted_at missing after migration"
    assert row[0] == "timestamp with time zone"
    assert row[1] == "YES"


@pytest.mark.parametrize("method", ["PUT", "PATCH"])
async def test_revive_never_lifts_an_operator_ban(
    scim_client: AsyncClient,
    scim_seed: ScimSeed,
    db_engine: AsyncEngine,
    method: str,
) -> None:
    banned_id = scim_seed.banned_id
    email = await _account_email(db_engine, banned_id)
    assert await _account_active(db_engine, banned_id) is False

    tombstoned = await scim_client.patch(f"/scim/v2/Users/{banned_id}", json=_patch_active(False), headers=scim_headers())
    assert tombstoned.status_code == 200, tombstoned.text
    assert tombstoned.json()["active"] is False

    body = _user_body(email, active=True) if method == "PUT" else _patch_active(True)
    revived = await scim_client.request(method, f"/scim/v2/Users/{banned_id}", json=body, headers=scim_headers())
    assert revived.status_code == 200, revived.text
    # The membership is live, but the operator ban keeps effective active false.
    assert revived.json()["active"] is False
    assert await _account_active(db_engine, banned_id) is False


async def test_break_glass_stays_404_for_active_true_revive(
    scim_client: AsyncClient,
    scim_seed: ScimSeed,
    db_engine: AsyncEngine,
) -> None:
    break_glass_id = scim_seed.break_glass_id
    email = await _account_email(db_engine, break_glass_id)

    put = await scim_client.put(
        f"/scim/v2/Users/{break_glass_id}",
        json=_user_body(email, active=True),
        headers=scim_headers(),
    )
    assert put.status_code == 404, put.text
    assert put.json()["scimType"] == "noTarget"

    patch = await scim_client.patch(
        f"/scim/v2/Users/{break_glass_id}",
        json=_patch_active(True),
        headers=scim_headers(),
    )
    assert patch.status_code == 404, patch.text

    fetched = await scim_client.get(f"/scim/v2/Users/{break_glass_id}", headers=scim_headers())
    assert fetched.status_code == 404, fetched.text


# ── list paging truth ────────────────────────────────────────────────


async def test_list_users_paging_totals_partial_last_page_and_exclusions(
    scim_client: AsyncClient,
    scim_seed: ScimSeed,
    db_engine: AsyncEngine,
) -> None:
    # Seed has 4 visible human memberships (admin, live, suspended active=false,
    # banned active=false) plus hidden principals (SCIM-deleted, service,
    # break-glass). Add 3 more live humans => 7 visible.
    created_ids = {str(await _create_user(scim_client, _unique_email("paging"))) for _ in range(3)}
    expected_ids = {
        str(scim_seed.admin_id),
        str(scim_seed.live_id),
        str(scim_seed.suspended_id),
        str(scim_seed.banned_id),
    } | created_ids
    excluded_ids = {
        str(scim_seed.deleted_id),
        str(scim_seed.service_id),
        str(scim_seed.break_glass_id),
    }

    first = await scim_client.get(
        "/scim/v2/Users",
        params={"startIndex": 1, "count": 4},
        headers=scim_headers(),
    )
    assert first.status_code == 200, first.text
    first_body = first.json()
    first_ids = {resource["id"] for resource in first_body["Resources"]}
    assert first_body["totalResults"] == 7
    assert first_body["itemsPerPage"] == 4
    assert len(first_body["Resources"]) == 4
    assert first_ids <= expected_ids
    assert first_ids & excluded_ids == set()

    last = await scim_client.get(
        "/scim/v2/Users",
        params={"startIndex": 5, "count": 4},
        headers=scim_headers(),
    )
    assert last.status_code == 200, last.text
    last_body = last.json()
    last_ids = {resource["id"] for resource in last_body["Resources"]}
    assert last_body["totalResults"] == 7
    assert last_body["itemsPerPage"] == 3
    assert len(last_body["Resources"]) == 3
    assert first_ids | last_ids == expected_ids
    assert last_ids & excluded_ids == set()

    by_id = {resource["id"]: resource for resource in first_body["Resources"] + last_body["Resources"]}
    assert by_id[str(scim_seed.suspended_id)]["active"] is False
    assert by_id[str(scim_seed.banned_id)]["active"] is False

    for excluded_id in (scim_seed.deleted_id, scim_seed.break_glass_id):
        email = await _account_email(db_engine, excluded_id)
        filtered = await scim_client.get(
            "/scim/v2/Users",
            params={"filter": f'userName eq "{email}"'},
            headers=scim_headers(),
        )
        assert filtered.status_code == 200, filtered.text
        assert filtered.json()["totalResults"] == 0
        assert not filtered.json()["Resources"]


async def test_groups_list_paging_excludes_deleted_and_reports_returned_count(
    scim_client: AsyncClient,
    scim_seed: ScimSeed,
    db_engine: AsyncEngine,
) -> None:
    live_ids = []
    for _ in range(3):
        created = await scim_client.post(
            "/scim/v2/Groups",
            json={"schemas": [_GROUP_SCHEMA], "displayName": _unique_group_name(), "members": []},
            headers=scim_headers(),
        )
        assert created.status_code == 201, created.text
        live_ids.append(created.json()["id"])

    deleted_team_id = uuid.uuid4()
    async with db_engine.begin() as conn:
        await conn.execute(
            text(
                "INSERT INTO teams (id, organisation_id, name, account_id, notification_endpoints, settings, deleted_at, created_at) VALUES (:id, :oid, :name, :aid, '[]'::jsonb, '{}'::jsonb, CURRENT_TIMESTAMP, :created_at)",
            ),
            {
                "id": str(deleted_team_id),
                "oid": str(scim_seed.org_id),
                "name": _unique_group_name(),
                "aid": str(scim_seed.admin_id),
                "created_at": datetime(2020, 1, 1, tzinfo=UTC),
            },
        )

    first = await scim_client.get("/scim/v2/Groups", params={"startIndex": 1, "count": 2}, headers=scim_headers())
    assert first.status_code == 200, first.text
    first_body = first.json()
    assert first_body["totalResults"] == 3
    assert first_body["itemsPerPage"] == 2
    assert len(first_body["Resources"]) == 2
    assert str(deleted_team_id) not in {resource["id"] for resource in first_body["Resources"]}

    last = await scim_client.get("/scim/v2/Groups", params={"startIndex": 3, "count": 2}, headers=scim_headers())
    assert last.status_code == 200, last.text
    last_body = last.json()
    assert last_body["totalResults"] == 3
    assert last_body["itemsPerPage"] == 1
    assert len(last_body["Resources"]) == 1
    all_ids = {resource["id"] for resource in first_body["Resources"]} | {resource["id"] for resource in last_body["Resources"]}
    assert all_ids == set(live_ids)
