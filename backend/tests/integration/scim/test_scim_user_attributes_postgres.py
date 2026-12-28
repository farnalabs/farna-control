"""Real-Postgres coverage for SCIM User attribute coverage (FAR-3227).

Runs the REAL SCIM routes against the REAL migrated Postgres schema (RLS,
the 0387 migration columns, team memberships) to prove displayName, the name
sub-attributes, multi-valued emails, the enterprise User extension, the
computed read-only groups projection and the meta block round-trip.
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime
from typing import Any

import pytest
from httpx import AsyncClient
from sqlalchemy import event, text
from sqlalchemy.ext.asyncio import AsyncEngine
from tests.integration.scim.conftest import ScimSeed, scim_headers

pytestmark = pytest.mark.integration

_USER_SCHEMA = "urn:ietf:params:scim:schemas:core:2.0:User"
_ENTERPRISE_SCHEMA = "urn:ietf:params:scim:schemas:extension:enterprise:2.0:User"
_PATCH_SCHEMA = "urn:ietf:params:scim:api:messages:2.0:PatchOp"


def _unique_email(prefix: str) -> str:
    return f"{prefix}-{uuid.uuid4().hex[:10]}@example.com"


def _full_user_body(user_name: str, *, manager_value: str | None, active: bool = True) -> dict[str, Any]:
    enterprise: dict[str, Any] = {
        "department": "Platform",
        "division": "Engineering",
        "organization": "Farnalabs",
        "employeeNumber": "E-42",
    }
    if manager_value is not None:
        enterprise["manager"] = {"value": manager_value}
    return {
        "schemas": [_USER_SCHEMA, _ENTERPRISE_SCHEMA],
        "userName": user_name,
        "displayName": "Jane Q. Doe",
        "name": {"formatted": "Jane Q. Doe", "givenName": "Jane", "middleName": "Q", "familyName": "Doe"},
        "emails": [
            {"value": user_name, "type": "work", "primary": True},
            {"value": f"home-{user_name}", "type": "home", "primary": False},
        ],
        _ENTERPRISE_SCHEMA: enterprise,
        "active": active,
    }


async def _insert_team(
    engine: AsyncEngine,
    *,
    org_id: uuid.UUID,
    owner_id: uuid.UUID,
    name: str,
    deleted: bool = False,
) -> uuid.UUID:
    team_id = uuid.uuid4()
    async with engine.begin() as conn:
        await conn.execute(
            text("INSERT INTO teams (id, organisation_id, name, account_id, notification_endpoints, settings, deleted_at) VALUES (:id, :oid, :name, :owner, '[]'::jsonb, '{}'::jsonb, :deleted_at)"),
            {
                "id": str(team_id),
                "oid": str(org_id),
                "name": name,
                "owner": str(owner_id),
                "deleted_at": datetime.now(UTC) if deleted else None,
            },
        )
    return team_id


async def _add_team_member(engine: AsyncEngine, *, org_id: uuid.UUID, team_id: uuid.UUID, account_id: uuid.UUID) -> None:
    async with engine.begin() as conn:
        await conn.execute(
            text("INSERT INTO team_memberships (id, organisation_id, team_id, account_id, role) VALUES (:id, :oid, :tid, :aid, 'viewer')"),
            {"id": str(uuid.uuid4()), "oid": str(org_id), "tid": str(team_id), "aid": str(account_id)},
        )


async def _membership_scim_row(engine: AsyncEngine, org_id: uuid.UUID, account_id: uuid.UUID) -> dict[str, Any]:
    async with engine.connect() as conn:
        row = (
            await conn.execute(
                text(
                    "SELECT scim_display_name, scim_name_given, scim_name_middle, scim_name_family, "
                    "scim_name_formatted, scim_emails, scim_department, scim_division, scim_organization, "
                    "scim_employee_number, scim_manager_value, created_at, updated_at, scim_unassigned, deactivated_at "
                    "FROM org_memberships WHERE organisation_id = :oid AND account_id = :aid"
                ),
                {"oid": str(org_id), "aid": str(account_id)},
            )
        ).one()
    return {
        "scim_display_name": row[0],
        "scim_name_given": row[1],
        "scim_name_middle": row[2],
        "scim_name_family": row[3],
        "scim_name_formatted": row[4],
        "scim_emails": row[5],
        "scim_department": row[6],
        "scim_division": row[7],
        "scim_organization": row[8],
        "scim_employee_number": row[9],
        "scim_manager_value": row[10],
        "created_at": row[11],
        "updated_at": row[12],
        "scim_unassigned": row[13],
        "deactivated_at": row[14],
    }


async def test_create_persists_and_echoes_every_user_attribute(
    scim_client: AsyncClient,
    scim_seed: ScimSeed,
    db_engine: AsyncEngine,
) -> None:
    user_name = _unique_email("attrs-create")
    body = _full_user_body(user_name, manager_value=str(scim_seed.admin_id))

    resp = await scim_client.post("/scim/v2/Users", json=body, headers=scim_headers())

    assert resp.status_code == 201, resp.text
    created = resp.json()
    assert created["displayName"] == "Jane Q. Doe"
    assert created["name"] == {
        "formatted": "Jane Q. Doe",
        "givenName": "Jane",
        "middleName": "Q",
        "familyName": "Doe",
    }
    assert created["emails"] == [
        {"value": user_name, "type": "work", "primary": True},
        {"value": f"home-{user_name}", "type": "home", "primary": False},
    ]
    assert set(created["schemas"]) == {_USER_SCHEMA, _ENTERPRISE_SCHEMA}
    assert created[_ENTERPRISE_SCHEMA] == {
        "department": "Platform",
        "division": "Engineering",
        "organization": "Farnalabs",
        "employeeNumber": "E-42",
        "manager": {
            "value": str(scim_seed.admin_id),
            "$ref": f"http://test/scim/v2/Users/{scim_seed.admin_id}",
            "displayName": "SCIM Admin",
        },
    }
    assert not created["groups"]

    stored = await _membership_scim_row(db_engine, scim_seed.org_id, uuid.UUID(created["id"]))
    assert stored["scim_display_name"] == "Jane Q. Doe"
    assert stored["scim_name_given"] == "Jane"
    assert stored["scim_name_middle"] == "Q"
    assert stored["scim_name_family"] == "Doe"
    assert stored["scim_name_formatted"] == "Jane Q. Doe"
    assert stored["scim_emails"][1]["type"] == "home"
    assert stored["scim_department"] == "Platform"
    assert stored["scim_division"] == "Engineering"
    assert stored["scim_organization"] == "Farnalabs"
    assert stored["scim_employee_number"] == "E-42"
    assert stored["scim_manager_value"] == str(scim_seed.admin_id)

    fetched = await scim_client.get(f"/scim/v2/Users/{created['id']}", headers=scim_headers())
    assert fetched.status_code == 200, fetched.text
    assert fetched.json() == created


async def test_get_and_list_users_honour_attribute_projection(
    scim_client: AsyncClient,
    scim_seed: ScimSeed,
) -> None:
    user_name = _unique_email("projection")
    body = _full_user_body(user_name, manager_value=str(scim_seed.admin_id))
    created = await scim_client.post("/scim/v2/Users", json=body, headers=scim_headers())
    assert created.status_code == 201, created.text
    user_id = created.json()["id"]

    included = await scim_client.get(
        f"/scim/v2/Users/{user_id}",
        params={"attributes": f"displayName,name.givenName,emails.value,{_ENTERPRISE_SCHEMA}:department"},
        headers=scim_headers(),
    )
    assert included.status_code == 200, included.text
    payload = included.json()
    assert set(payload) == {"schemas", "id", "meta", "displayName", "name", "emails", _ENTERPRISE_SCHEMA}
    assert payload["name"] == {"givenName": "Jane"}
    assert payload["emails"] == [{"value": user_name}, {"value": f"home-{user_name}"}]
    assert payload[_ENTERPRISE_SCHEMA] == {"department": "Platform"}
    assert payload["schemas"] == [_USER_SCHEMA, _ENTERPRISE_SCHEMA]
    assert payload["meta"]["resourceType"] == "User"
    assert "userName" not in payload
    assert "active" not in payload

    excluded = await scim_client.get(
        f"/scim/v2/Users/{user_id}",
        params={"excludedAttributes": "name,emails,active,groups"},
        headers=scim_headers(),
    )
    assert excluded.status_code == 200, excluded.text
    excluded_payload = excluded.json()
    assert "name" not in excluded_payload
    assert "emails" not in excluded_payload
    assert "active" not in excluded_payload
    assert "groups" not in excluded_payload
    assert excluded_payload["userName"] == user_name
    assert excluded_payload["displayName"] == "Jane Q. Doe"
    assert excluded_payload["id"] == user_id

    listed = await scim_client.get(
        "/scim/v2/Users",
        params={"filter": f'userName eq "{user_name}"', "attributes": "userName,emails.value"},
        headers=scim_headers(),
    )
    assert listed.status_code == 200, listed.text
    list_payload = listed.json()
    assert list_payload["schemas"] == ["urn:ietf:params:scim:api:messages:2.0:ListResponse"]
    assert list_payload["totalResults"] == 1
    assert list_payload["itemsPerPage"] == 1
    assert list_payload["startIndex"] == 1
    resource = list_payload["Resources"][0]
    assert set(resource) == {"schemas", "id", "meta", "userName", "emails"}
    assert resource["emails"] == [{"value": user_name}, {"value": f"home-{user_name}"}]
    assert resource["meta"]["resourceType"] == "User"

    listed_excluded = await scim_client.get(
        "/scim/v2/Users",
        params={"filter": f'userName eq "{user_name}"', "excludedAttributes": "name,emails,active,groups"},
        headers=scim_headers(),
    )
    assert listed_excluded.status_code == 200, listed_excluded.text
    excluded_list_payload = listed_excluded.json()
    assert excluded_list_payload["totalResults"] == 1
    assert excluded_list_payload["itemsPerPage"] == 1
    assert excluded_list_payload["startIndex"] == 1
    excluded_resource = excluded_list_payload["Resources"][0]
    assert set(excluded_resource) == {"schemas", "id", "meta", "userName", "displayName", _ENTERPRISE_SCHEMA}
    assert excluded_resource["userName"] == user_name
    assert excluded_resource["displayName"] == "Jane Q. Doe"
    assert excluded_resource["meta"]["resourceType"] == "User"


async def test_meta_block_is_accurate_and_carries_no_version(
    scim_client: AsyncClient,
    scim_seed: ScimSeed,
    db_engine: AsyncEngine,
) -> None:
    user_name = _unique_email("meta")
    resp = await scim_client.post(
        "/scim/v2/Users",
        json={"schemas": [_USER_SCHEMA], "userName": user_name, "name": {"givenName": "Meta"}},
        headers=scim_headers(),
    )
    assert resp.status_code == 201, resp.text
    created = resp.json()
    user_id = uuid.UUID(created["id"])
    stored = await _membership_scim_row(db_engine, scim_seed.org_id, user_id)

    fetched = await scim_client.get(f"/scim/v2/Users/{user_id}", headers=scim_headers())
    assert fetched.status_code == 200, fetched.text
    meta = fetched.json()["meta"]
    assert meta["resourceType"] == "User"
    assert meta["location"] == f"http://test/scim/v2/Users/{user_id}"
    assert datetime.fromisoformat(meta["created"]) == stored["created_at"]
    assert datetime.fromisoformat(meta["lastModified"]) == stored["updated_at"]
    assert "version" not in meta


async def test_patch_advances_last_modified_and_matches_follow_up_get(
    scim_client: AsyncClient,
    scim_seed: ScimSeed,
) -> None:
    user_name = _unique_email("meta-patch")
    created = await scim_client.post(
        "/scim/v2/Users",
        json={"schemas": [_USER_SCHEMA], "userName": user_name, "active": True},
        headers=scim_headers(),
    )
    assert created.status_code == 201, created.text
    user_id = created.json()["id"]
    previous = datetime.fromisoformat(created.json()["meta"]["lastModified"])
    mutations = [
        ([{"op": "replace", "path": "userName", "value": _unique_email("meta-renamed")}], True),
        ([{"op": "replace", "path": "externalId", "value": f"ext-{uuid.uuid4().hex[:8]}"}], True),
        ([{"op": "replace", "path": "active", "value": False}], False),
        ([{"op": "replace", "path": "active", "value": True}], True),
    ]
    for operations, live_after in mutations:
        patched = await scim_client.patch(
            f"/scim/v2/Users/{user_id}",
            json={"schemas": [_PATCH_SCHEMA], "Operations": operations},
            headers=scim_headers(),
        )
        assert patched.status_code == 200, patched.text
        updated = datetime.fromisoformat(patched.json()["meta"]["lastModified"])
        assert updated > previous
        fetched = await scim_client.get(f"/scim/v2/Users/{user_id}", headers=scim_headers())
        assert fetched.status_code == 200, fetched.text
        assert fetched.json()["active"] is live_after
        assert datetime.fromisoformat(fetched.json()["meta"]["lastModified"]) == updated
        previous = updated


async def test_replace_replaces_and_clears_absent_attributes(
    scim_client: AsyncClient,
    scim_seed: ScimSeed,
) -> None:
    user_name = _unique_email("replace")
    created_resp = await scim_client.post(
        "/scim/v2/Users",
        json=_full_user_body(user_name, manager_value=str(scim_seed.admin_id)),
        headers=scim_headers(),
    )
    assert created_resp.status_code == 201, created_resp.text
    user_id = created_resp.json()["id"]

    replacement = {
        "schemas": [_USER_SCHEMA],
        "userName": user_name,
        "displayName": "Replacement Name",
        "name": {"givenName": "OnlyGiven"},
        "active": True,
    }
    replaced = await scim_client.put(f"/scim/v2/Users/{user_id}", json=replacement, headers=scim_headers())

    assert replaced.status_code == 200, replaced.text
    body = replaced.json()
    assert body["displayName"] == "Replacement Name"
    assert body["name"] == {
        "formatted": "OnlyGiven",
        "givenName": "OnlyGiven",
        "middleName": None,
        "familyName": "",
    }
    assert body["emails"] == [{"value": user_name, "type": "work", "primary": True}]
    assert _ENTERPRISE_SCHEMA not in body
    assert body["schemas"] == [_USER_SCHEMA]


async def test_patch_round_trips_attributes_and_extension_paths(
    scim_client: AsyncClient,
    scim_seed: ScimSeed,
) -> None:
    user_name = _unique_email("patch")
    created_resp = await scim_client.post(
        "/scim/v2/Users",
        json={"schemas": [_USER_SCHEMA], "userName": user_name, "name": {"givenName": "Initial"}},
        headers=scim_headers(),
    )
    assert created_resp.status_code == 201, created_resp.text
    user_id = created_resp.json()["id"]

    patch_body = {
        "schemas": [_PATCH_SCHEMA],
        "Operations": [
            {"op": "replace", "path": "displayName", "value": "Patched Name"},
            {"op": "replace", "path": "name.givenName", "value": "Janet"},
            {"op": "replace", "path": "name.middleName", "value": "Q"},
            {"op": "replace", "path": "name.familyName", "value": "Doe"},
            {"op": "replace", "path": "name.formatted", "value": "Janet Q. Doe"},
            {
                "op": "replace",
                "path": "emails",
                "value": [
                    {"value": user_name, "type": "work", "primary": True},
                    {"value": f"alt-{user_name}", "type": "other"},
                ],
            },
            {"op": "replace", "path": f"{_ENTERPRISE_SCHEMA}:department", "value": "Platform"},
            {"op": "replace", "path": "division", "value": "Engineering"},
            {"op": "replace", "path": "organization", "value": "Farnalabs"},
            {"op": "replace", "path": "employeeNumber", "value": "E-99"},
            {"op": "replace", "path": "manager", "value": {"value": str(scim_seed.admin_id)}},
        ],
    }
    patched = await scim_client.patch(f"/scim/v2/Users/{user_id}", json=patch_body, headers=scim_headers())

    assert patched.status_code == 200, patched.text
    body = patched.json()
    assert body["displayName"] == "Patched Name"
    assert body["name"] == {
        "formatted": "Janet Q. Doe",
        "givenName": "Janet",
        "middleName": "Q",
        "familyName": "Doe",
    }
    assert body["emails"] == [
        {"value": user_name, "type": "work", "primary": True},
        {"value": f"alt-{user_name}", "type": "other", "primary": False},
    ]
    assert body[_ENTERPRISE_SCHEMA]["department"] == "Platform"
    assert body[_ENTERPRISE_SCHEMA]["division"] == "Engineering"
    assert body[_ENTERPRISE_SCHEMA]["organization"] == "Farnalabs"
    assert body[_ENTERPRISE_SCHEMA]["employeeNumber"] == "E-99"
    assert body[_ENTERPRISE_SCHEMA]["manager"] == {
        "value": str(scim_seed.admin_id),
        "$ref": f"http://test/scim/v2/Users/{scim_seed.admin_id}",
        "displayName": "SCIM Admin",
    }

    remove_body = {
        "schemas": [_PATCH_SCHEMA],
        "Operations": [
            {"op": "remove", "path": "department"},
            {"op": "remove", "path": "manager"},
            {"op": "remove", "path": "displayName"},
        ],
    }
    removed = await scim_client.patch(f"/scim/v2/Users/{user_id}", json=remove_body, headers=scim_headers())
    assert removed.status_code == 200, removed.text
    removed_body = removed.json()
    assert "manager" not in removed_body[_ENTERPRISE_SCHEMA]
    assert removed_body[_ENTERPRISE_SCHEMA]["division"] == "Engineering"
    assert "displayName" not in removed_body
    fetched = await scim_client.get(f"/scim/v2/Users/{user_id}", headers=scim_headers())
    assert fetched.status_code == 200, fetched.text
    assert "displayName" not in fetched.json()


async def test_patch_remove_unassigns_optional_user_attributes_and_restores_them(
    scim_client: AsyncClient,
    scim_seed: ScimSeed,
    db_engine: AsyncEngine,
) -> None:
    user_name = _unique_email("remove-unassign")
    created = await scim_client.post(
        "/scim/v2/Users",
        json=_full_user_body(user_name, manager_value=str(scim_seed.admin_id)),
        headers=scim_headers(),
    )
    assert created.status_code == 201, created.text
    user_id = uuid.UUID(created.json()["id"])

    removed = await scim_client.patch(
        f"/scim/v2/Users/{user_id}",
        json={
            "schemas": [_PATCH_SCHEMA],
            "Operations": [
                {"op": "remove", "path": "displayName"},
                {"op": "remove", "path": "name"},
                {"op": "remove", "path": "emails"},
                {"op": "remove", "path": "active"},
            ],
        },
        headers=scim_headers(),
    )
    assert removed.status_code == 200, removed.text
    removed_body = removed.json()
    assert "displayName" not in removed_body
    assert "name" not in removed_body
    assert "emails" not in removed_body
    assert "active" not in removed_body

    fetched = await scim_client.get(f"/scim/v2/Users/{user_id}", headers=scim_headers())
    assert fetched.status_code == 200, fetched.text
    fetched_body = fetched.json()
    assert "displayName" not in fetched_body
    assert "name" not in fetched_body
    assert "emails" not in fetched_body
    assert "active" not in fetched_body

    listed = await scim_client.get(
        "/scim/v2/Users",
        params={"filter": f'userName eq "{user_name}"'},
        headers=scim_headers(),
    )
    assert listed.status_code == 200, listed.text
    resources = listed.json()["Resources"]
    assert len(resources) == 1
    assert "displayName" not in resources[0]
    assert "name" not in resources[0]
    assert "emails" not in resources[0]
    assert "active" not in resources[0]

    stored = await _membership_scim_row(db_engine, scim_seed.org_id, user_id)
    assert stored["scim_unassigned"] == ["active", "displayName", "emails", "name"]
    assert stored["scim_display_name"] is None
    assert stored["scim_name_given"] is None
    assert stored["scim_name_family"] is None
    assert stored["scim_emails"] is None
    assert stored["deactivated_at"] is None

    restored = await scim_client.patch(
        f"/scim/v2/Users/{user_id}",
        json={
            "schemas": [_PATCH_SCHEMA],
            "Operations": [
                {"op": "replace", "path": "displayName", "value": "Restored Display"},
                {"op": "replace", "path": "name", "value": {"givenName": "Restored", "familyName": "Name"}},
                {"op": "replace", "path": "emails", "value": [{"value": user_name, "type": "work", "primary": True}]},
                {"op": "replace", "path": "active", "value": True},
            ],
        },
        headers=scim_headers(),
    )
    assert restored.status_code == 200, restored.text
    restored_body = restored.json()
    assert restored_body["displayName"] == "Restored Display"
    assert restored_body["name"]["givenName"] == "Restored"
    assert restored_body["name"]["familyName"] == "Name"
    assert restored_body["emails"] == [{"value": user_name, "type": "work", "primary": True}]
    assert restored_body["active"] is True
    after_restore = await _membership_scim_row(db_engine, scim_seed.org_id, user_id)
    assert after_restore["scim_unassigned"] is None


async def test_patch_remove_name_sub_attribute_keeps_it_unassigned_after_other_part_change(
    scim_client: AsyncClient,
    scim_seed: ScimSeed,
    db_engine: AsyncEngine,
) -> None:
    user_name = _unique_email("name-sub-remove")
    created = await scim_client.post(
        "/scim/v2/Users",
        json={"schemas": [_USER_SCHEMA], "userName": user_name, "name": {"givenName": "Jane", "familyName": "Doe"}},
        headers=scim_headers(),
    )
    assert created.status_code == 201, created.text
    user_id = uuid.UUID(created.json()["id"])

    removed = await scim_client.patch(
        f"/scim/v2/Users/{user_id}",
        json={"schemas": [_PATCH_SCHEMA], "Operations": [{"op": "remove", "path": "name.givenName"}]},
        headers=scim_headers(),
    )
    assert removed.status_code == 200, removed.text
    assert removed.json()["name"]["givenName"] is None
    assert removed.json()["name"]["familyName"] == "Doe"

    changed = await scim_client.patch(
        f"/scim/v2/Users/{user_id}",
        json={"schemas": [_PATCH_SCHEMA], "Operations": [{"op": "replace", "path": "name.familyName", "value": "Smith"}]},
        headers=scim_headers(),
    )
    assert changed.status_code == 200, changed.text
    assert changed.json()["name"]["givenName"] is None
    assert changed.json()["name"]["familyName"] == "Smith"

    fetched = await scim_client.get(f"/scim/v2/Users/{user_id}", headers=scim_headers())
    assert fetched.status_code == 200, fetched.text
    assert fetched.json()["name"]["givenName"] is None
    assert fetched.json()["name"]["familyName"] == "Smith"
    stored = await _membership_scim_row(db_engine, scim_seed.org_id, user_id)
    assert stored["scim_unassigned"] == ["name.givenName"]
    assert stored["scim_name_family"] == "Smith"


async def test_removed_attributes_do_not_match_filters(
    scim_client: AsyncClient,
    scim_seed: ScimSeed,
) -> None:
    user_name = _unique_email("filter-remove")
    display_name = f"Filter Removed {uuid.uuid4().hex[:8]}"
    created = await scim_client.post(
        "/scim/v2/Users",
        json={
            "schemas": [_USER_SCHEMA],
            "userName": user_name,
            "displayName": display_name,
            "emails": [{"value": user_name, "type": "work", "primary": True}],
            "active": True,
        },
        headers=scim_headers(),
    )
    assert created.status_code == 201, created.text
    user_id = created.json()["id"]

    before = await scim_client.get(
        "/scim/v2/Users",
        params={"filter": f'userName eq "{user_name}" and displayName eq "{display_name}"'},
        headers=scim_headers(),
    )
    assert before.status_code == 200, before.text
    assert [resource["id"] for resource in before.json()["Resources"]] == [user_id]

    removed = await scim_client.patch(
        f"/scim/v2/Users/{user_id}",
        json={
            "schemas": [_PATCH_SCHEMA],
            "Operations": [
                {"op": "remove", "path": "displayName"},
                {"op": "remove", "path": "emails"},
                {"op": "remove", "path": "active"},
            ],
        },
        headers=scim_headers(),
    )
    assert removed.status_code == 200, removed.text

    still_named = await scim_client.get(
        "/scim/v2/Users",
        params={"filter": f'userName eq "{user_name}"'},
        headers=scim_headers(),
    )
    assert still_named.status_code == 200, still_named.text
    assert [resource["id"] for resource in still_named.json()["Resources"]] == [user_id]

    for filter_text in (
        f'displayName eq "{display_name}"',
        f'userName eq "{user_name}" and emails.value eq "{user_name}"',
        f'userName eq "{user_name}" and active eq true',
        f'userName eq "{user_name}" and active eq false',
        f'userName eq "{user_name}" and active pr',
        f'userName eq "{user_name}" and displayName pr',
    ):
        response = await scim_client.get("/scim/v2/Users", params={"filter": filter_text}, headers=scim_headers())
        assert response.status_code == 200, response.text
        assert response.json()["totalResults"] == 0, filter_text


async def test_manager_display_name_omitted_after_manager_removes_display_name(
    scim_client: AsyncClient,
    scim_seed: ScimSeed,
) -> None:
    manager_name = _unique_email("manager-remove")
    subordinate_name = _unique_email("subordinate")
    manager = await scim_client.post(
        "/scim/v2/Users",
        json={"schemas": [_USER_SCHEMA], "userName": manager_name, "displayName": "Visible Manager"},
        headers=scim_headers(),
    )
    assert manager.status_code == 201, manager.text
    manager_id = manager.json()["id"]
    subordinate = await scim_client.post(
        "/scim/v2/Users",
        json={
            "schemas": [_USER_SCHEMA, _ENTERPRISE_SCHEMA],
            "userName": subordinate_name,
            _ENTERPRISE_SCHEMA: {"manager": {"value": manager_id}},
        },
        headers=scim_headers(),
    )
    assert subordinate.status_code == 201, subordinate.text
    subordinate_id = subordinate.json()["id"]
    assert subordinate.json()[_ENTERPRISE_SCHEMA]["manager"] == {
        "value": manager_id,
        "$ref": f"http://test/scim/v2/Users/{manager_id}",
        "displayName": "Visible Manager",
    }

    removed = await scim_client.patch(
        f"/scim/v2/Users/{manager_id}",
        json={"schemas": [_PATCH_SCHEMA], "Operations": [{"op": "remove", "path": "displayName"}]},
        headers=scim_headers(),
    )
    assert removed.status_code == 200, removed.text

    fetched = await scim_client.get(f"/scim/v2/Users/{subordinate_id}", headers=scim_headers())
    assert fetched.status_code == 200, fetched.text
    assert fetched.json()[_ENTERPRISE_SCHEMA]["manager"] == {
        "value": manager_id,
        "$ref": f"http://test/scim/v2/Users/{manager_id}",
    }


async def test_patch_extension_root_add_replace_remove_round_trips(
    scim_client: AsyncClient,
    scim_seed: ScimSeed,
    db_engine: AsyncEngine,
) -> None:
    user_name = _unique_email("extension-root")
    created = await scim_client.post(
        "/scim/v2/Users",
        json={"schemas": [_USER_SCHEMA], "userName": user_name},
        headers=scim_headers(),
    )
    assert created.status_code == 201, created.text
    user_id = uuid.UUID(created.json()["id"])

    added = await scim_client.patch(
        f"/scim/v2/Users/{user_id}",
        json={
            "schemas": [_PATCH_SCHEMA],
            "Operations": [
                {
                    "op": "add",
                    "path": _ENTERPRISE_SCHEMA,
                    "value": {"department": "Platform", "manager": {"value": str(scim_seed.admin_id)}},
                }
            ],
        },
        headers=scim_headers(),
    )
    assert added.status_code == 200, added.text
    added_body = added.json()
    assert added_body[_ENTERPRISE_SCHEMA]["department"] == "Platform"
    assert added_body[_ENTERPRISE_SCHEMA]["manager"]["value"] == str(scim_seed.admin_id)
    assert _ENTERPRISE_SCHEMA in added_body["schemas"]

    replaced = await scim_client.patch(
        f"/scim/v2/Users/{user_id}",
        json={"schemas": [_PATCH_SCHEMA], "Operations": [{"op": "replace", "path": _ENTERPRISE_SCHEMA, "value": {"organization": "Only Org"}}]},
        headers=scim_headers(),
    )
    assert replaced.status_code == 200, replaced.text
    replaced_body = replaced.json()
    assert replaced_body[_ENTERPRISE_SCHEMA] == {"organization": "Only Org"}
    assert _ENTERPRISE_SCHEMA in replaced_body["schemas"]

    removed = await scim_client.patch(
        f"/scim/v2/Users/{user_id}",
        json={"schemas": [_PATCH_SCHEMA], "Operations": [{"op": "remove", "path": _ENTERPRISE_SCHEMA}]},
        headers=scim_headers(),
    )
    assert removed.status_code == 200, removed.text
    removed_body = removed.json()
    assert _ENTERPRISE_SCHEMA not in removed_body
    assert removed_body["schemas"] == [_USER_SCHEMA]

    fetched = await scim_client.get(f"/scim/v2/Users/{user_id}", headers=scim_headers())
    assert fetched.status_code == 200, fetched.text
    assert _ENTERPRISE_SCHEMA not in fetched.json()
    assert fetched.json()["schemas"] == [_USER_SCHEMA]

    listed = await scim_client.get(
        "/scim/v2/Users",
        params={"filter": f'userName eq "{user_name}"'},
        headers=scim_headers(),
    )
    assert listed.status_code == 200, listed.text
    resource = listed.json()["Resources"][0]
    assert _ENTERPRISE_SCHEMA not in resource
    assert resource["schemas"] == [_USER_SCHEMA]

    stored = await _membership_scim_row(db_engine, scim_seed.org_id, user_id)
    assert stored["scim_department"] is None
    assert stored["scim_division"] is None
    assert stored["scim_organization"] is None
    assert stored["scim_employee_number"] is None
    assert stored["scim_manager_value"] is None


async def test_patch_extension_root_manager_ref_excludes_user_name_fallback_display_name(
    scim_client: AsyncClient,
) -> None:
    manager_name = _unique_email("manager-derived")
    manager = await scim_client.post(
        "/scim/v2/Users",
        json={"schemas": [_USER_SCHEMA], "userName": manager_name},
        headers=scim_headers(),
    )
    assert manager.status_code == 201, manager.text
    manager_id = manager.json()["id"]
    assert manager.json()["displayName"] == manager_name

    subordinate_name = _unique_email("subordinate-derived")
    subordinate = await scim_client.post(
        "/scim/v2/Users",
        json={
            "schemas": [_USER_SCHEMA, _ENTERPRISE_SCHEMA],
            "userName": subordinate_name,
            _ENTERPRISE_SCHEMA: {"manager": {"value": manager_id}},
        },
        headers=scim_headers(),
    )
    assert subordinate.status_code == 201, subordinate.text
    subordinate_id = subordinate.json()["id"]
    expected_manager = {
        "value": manager_id,
        "$ref": f"http://test/scim/v2/Users/{manager_id}",
    }
    assert subordinate.json()[_ENTERPRISE_SCHEMA]["manager"] == expected_manager

    added = await scim_client.patch(
        f"/scim/v2/Users/{subordinate_id}",
        json={
            "schemas": [_PATCH_SCHEMA],
            "Operations": [
                {
                    "op": "add",
                    "path": _ENTERPRISE_SCHEMA,
                    "value": {"department": "Platform", "manager": {"value": manager_id}},
                }
            ],
        },
        headers=scim_headers(),
    )
    assert added.status_code == 200, added.text
    assert added.json()[_ENTERPRISE_SCHEMA]["manager"] == expected_manager

    replaced = await scim_client.patch(
        f"/scim/v2/Users/{subordinate_id}",
        json={
            "schemas": [_PATCH_SCHEMA],
            "Operations": [
                {
                    "op": "replace",
                    "path": _ENTERPRISE_SCHEMA,
                    "value": {"department": "Platform", "manager": {"value": manager_id}},
                }
            ],
        },
        headers=scim_headers(),
    )
    assert replaced.status_code == 200, replaced.text
    assert replaced.json()[_ENTERPRISE_SCHEMA]["manager"] == expected_manager

    fetched = await scim_client.get(f"/scim/v2/Users/{subordinate_id}", headers=scim_headers())
    assert fetched.status_code == 200, fetched.text
    assert fetched.json()[_ENTERPRISE_SCHEMA]["manager"] == expected_manager

    named = await scim_client.patch(
        f"/scim/v2/Users/{manager_id}",
        json={"schemas": [_PATCH_SCHEMA], "Operations": [{"op": "replace", "path": "displayName", "value": "Real Manager"}]},
        headers=scim_headers(),
    )
    assert named.status_code == 200, named.text
    renamed = await scim_client.get(f"/scim/v2/Users/{subordinate_id}", headers=scim_headers())
    assert renamed.status_code == 200, renamed.text
    assert renamed.json()[_ENTERPRISE_SCHEMA]["manager"]["displayName"] == "Real Manager"


async def test_patch_emails_add_without_stored_list_uses_only_added_values(
    scim_client: AsyncClient,
    scim_seed: ScimSeed,
    db_engine: AsyncEngine,
) -> None:
    user_name = _unique_email("emails-add")
    created = await scim_client.post(
        "/scim/v2/Users",
        json={"schemas": [_USER_SCHEMA], "userName": user_name},
        headers=scim_headers(),
    )
    assert created.status_code == 201, created.text
    assert created.json()["emails"] == [{"value": user_name, "type": "work", "primary": True}]
    user_id = uuid.UUID(created.json()["id"])

    patched = await scim_client.patch(
        f"/scim/v2/Users/{user_id}",
        json={
            "schemas": [_PATCH_SCHEMA],
            "Operations": [{"op": "add", "path": "emails", "value": [{"value": f"added-{user_name}", "type": "other", "primary": True}]}],
        },
        headers=scim_headers(),
    )
    assert patched.status_code == 200, patched.text
    assert patched.json()["emails"] == [{"value": f"added-{user_name}", "type": "other", "primary": True}]

    fetched = await scim_client.get(f"/scim/v2/Users/{user_id}", headers=scim_headers())
    assert fetched.status_code == 200, fetched.text
    assert fetched.json()["emails"] == [{"value": f"added-{user_name}", "type": "other", "primary": True}]
    stored = await _membership_scim_row(db_engine, scim_seed.org_id, user_id)
    assert stored["scim_emails"] == [{"value": f"added-{user_name}", "type": "other", "primary": True}]


async def test_case_varied_attribute_names_round_trip_on_create_and_replace(
    scim_client: AsyncClient,
    scim_seed: ScimSeed,
    db_engine: AsyncEngine,
) -> None:
    user_name = _unique_email("case-varied")
    secondary = _unique_email("case-secondary")
    create_body = {
        "SCHEMAS": [_USER_SCHEMA, _ENTERPRISE_SCHEMA],
        "USERNAME": user_name,
        "displayname": "Case Created",
        "NAME": {"GIVENNAME": "Case", "FAMILYNAME": "Created"},
        "EMAILS": [
            {"VALUE": user_name, "Type": "work", "PRIMARY": True},
            {"VALUE": secondary, "TYPE": "home", "Primary": False},
        ],
        "ACTIVE": True,
        "EXTERNALID": "case-ext-created",
        _ENTERPRISE_SCHEMA.upper(): {
            "DEPARTMENT": "Platform",
            "MANAGER": {"VALUE": str(scim_seed.admin_id)},
        },
    }
    created_resp = await scim_client.post("/scim/v2/Users", json=create_body, headers=scim_headers())
    assert created_resp.status_code == 201, created_resp.text
    created = created_resp.json()
    assert created["displayName"] == "Case Created"
    assert created["name"]["givenName"] == "Case"
    assert created["name"]["familyName"] == "Created"
    assert created["emails"] == [
        {"value": user_name, "type": "work", "primary": True},
        {"value": secondary, "type": "home", "primary": False},
    ]
    assert created["active"] is True
    assert created["externalId"] == "case-ext-created"
    assert created["schemas"] == [_USER_SCHEMA, _ENTERPRISE_SCHEMA]
    assert created[_ENTERPRISE_SCHEMA] == {
        "department": "Platform",
        "manager": {
            "value": str(scim_seed.admin_id),
            "$ref": f"http://test/scim/v2/Users/{scim_seed.admin_id}",
            "displayName": "SCIM Admin",
        },
    }
    stored = await _membership_scim_row(db_engine, scim_seed.org_id, uuid.UUID(created["id"]))
    assert stored["scim_emails"] == [
        {"value": user_name, "type": "work", "primary": True},
        {"value": secondary, "type": "home", "primary": False},
    ]
    assert stored["scim_department"] == "Platform"
    assert stored["scim_manager_value"] == str(scim_seed.admin_id)

    replace_body = {
        "SCHEMAS": [_USER_SCHEMA, _ENTERPRISE_SCHEMA],
        "USERNAME": user_name,
        "displayname": "Case Replaced",
        "NAME": {"GIVENNAME": "Case", "FAMILYNAME": "Replaced"},
        "EMAILS": [{"VALUE": user_name, "Type": "work", "PRIMARY": True}],
        "ACTIVE": True,
        "EXTERNALID": "case-ext-replaced",
        _ENTERPRISE_SCHEMA: {"Division": "Engineering", "MANAGER": {"VALUE": str(scim_seed.admin_id)}},
    }
    replaced_resp = await scim_client.put(f"/scim/v2/Users/{created['id']}", json=replace_body, headers=scim_headers())
    assert replaced_resp.status_code == 200, replaced_resp.text
    replaced = replaced_resp.json()
    assert replaced["displayName"] == "Case Replaced"
    assert replaced["name"]["givenName"] == "Case"
    assert replaced["name"]["familyName"] == "Replaced"
    assert replaced["emails"] == [{"value": user_name, "type": "work", "primary": True}]
    assert replaced["externalId"] == "case-ext-replaced"
    assert replaced["schemas"] == [_USER_SCHEMA, _ENTERPRISE_SCHEMA]
    assert replaced[_ENTERPRISE_SCHEMA]["division"] == "Engineering"
    assert replaced[_ENTERPRISE_SCHEMA]["manager"]["value"] == str(scim_seed.admin_id)
    replaced_stored = await _membership_scim_row(db_engine, scim_seed.org_id, uuid.UUID(created["id"]))
    assert replaced_stored["scim_emails"] == [{"value": user_name, "type": "work", "primary": True}]
    assert replaced_stored["scim_division"] == "Engineering"

    patched_resp = await scim_client.patch(
        f"/scim/v2/Users/{created['id']}",
        json={
            "SCHEMAS": [_PATCH_SCHEMA],
            "OPERATIONS": [
                {"OP": "replace", "PATH": "displayName", "VALUE": "Case Patched"},
                {"OP": "replace", "PATH": "NAME", "VALUE": {"GIVENNAME": "Case", "FAMILYNAME": "Patched"}},
                {
                    "OP": "replace",
                    "PATH": "EMAILS",
                    "VALUE": [{"VALUE": secondary, "TYPE": "home", "PRIMARY": True}],
                },
                {"OP": "replace", "PATH": "MANAGER", "VALUE": {"VALUE": str(scim_seed.admin_id)}},
                {"OP": "replace", "PATH": f"{_ENTERPRISE_SCHEMA}:DEPARTMENT", "VALUE": "Case Dept"},
            ],
        },
        headers=scim_headers(),
    )
    assert patched_resp.status_code == 200, patched_resp.text
    patched = patched_resp.json()
    assert patched["displayName"] == "Case Patched"
    assert patched["name"]["givenName"] == "Case"
    assert patched["name"]["familyName"] == "Patched"
    assert patched["emails"] == [{"value": secondary, "type": "home", "primary": True}]
    assert patched[_ENTERPRISE_SCHEMA]["department"] == "Case Dept"
    assert patched[_ENTERPRISE_SCHEMA]["manager"]["value"] == str(scim_seed.admin_id)
    patched_stored = await _membership_scim_row(db_engine, scim_seed.org_id, uuid.UUID(created["id"]))
    assert patched_stored["scim_emails"] == [{"value": secondary, "type": "home", "primary": True}]
    assert patched_stored["scim_department"] == "Case Dept"
    assert patched_stored["scim_manager_value"] == str(scim_seed.admin_id)


async def test_patch_external_id_only_updates_meta_timestamp(
    scim_client: AsyncClient,
    scim_seed: ScimSeed,
    db_engine: AsyncEngine,
) -> None:
    user_name = _unique_email("external-id-meta")
    created_resp = await scim_client.post(
        "/scim/v2/Users",
        json={"schemas": [_USER_SCHEMA], "userName": user_name},
        headers=scim_headers(),
    )
    assert created_resp.status_code == 201, created_resp.text
    user_id = created_resp.json()["id"]
    patched = await scim_client.patch(
        f"/scim/v2/Users/{user_id}",
        json={
            "schemas": [_PATCH_SCHEMA],
            "Operations": [{"op": "replace", "path": "externalId", "value": "idp-ext-meta-1"}],
        },
        headers=scim_headers(),
    )
    assert patched.status_code == 200, patched.text
    patched_meta = patched.json()["meta"]
    stored = await _membership_scim_row(db_engine, scim_seed.org_id, uuid.UUID(user_id))
    assert datetime.fromisoformat(patched_meta["lastModified"]) == stored["updated_at"]

    fetched = await scim_client.get(f"/scim/v2/Users/{user_id}", headers=scim_headers())
    assert fetched.status_code == 200, fetched.text
    assert fetched.json()["externalId"] == "idp-ext-meta-1"
    assert fetched.json()["meta"]["lastModified"] == patched_meta["lastModified"]


async def test_groups_are_computed_from_team_memberships_and_read_only(
    scim_client: AsyncClient,
    scim_seed: ScimSeed,
    db_engine: AsyncEngine,
) -> None:
    team_id = await _insert_team(db_engine, org_id=scim_seed.org_id, owner_id=scim_seed.admin_id, name="Platform Team")
    deleted_team_id = await _insert_team(db_engine, org_id=scim_seed.org_id, owner_id=scim_seed.admin_id, name="Deleted Team", deleted=True)
    foreign_team_id = await _insert_team(db_engine, org_id=scim_seed.foreign_org_id, owner_id=scim_seed.foreign_account_id, name="Foreign Team")
    await _add_team_member(db_engine, org_id=scim_seed.org_id, team_id=team_id, account_id=scim_seed.live_id)
    await _add_team_member(db_engine, org_id=scim_seed.org_id, team_id=deleted_team_id, account_id=scim_seed.live_id)
    await _add_team_member(db_engine, org_id=scim_seed.foreign_org_id, team_id=foreign_team_id, account_id=scim_seed.foreign_account_id)

    fetched = await scim_client.get(f"/scim/v2/Users/{scim_seed.live_id}", headers=scim_headers())

    assert fetched.status_code == 200, fetched.text
    assert fetched.json()["groups"] == [
        {
            "value": str(team_id),
            "$ref": f"http://test/scim/v2/Groups/{team_id}",
            "display": "Platform Team",
        }
    ]

    put_resp = await scim_client.put(
        f"/scim/v2/Users/{scim_seed.live_id}",
        json={
            "schemas": [_USER_SCHEMA],
            "userName": "live-user@example.com",
            "groups": [{"value": str(team_id)}],
            "active": True,
        },
        headers=scim_headers(),
    )
    assert put_resp.status_code == 200, put_resp.text
    assert put_resp.json()["groups"] == fetched.json()["groups"]

    patch_resp = await scim_client.patch(
        f"/scim/v2/Users/{scim_seed.live_id}",
        json={
            "schemas": [_PATCH_SCHEMA],
            "Operations": [{"op": "replace", "path": "groups", "value": [{"value": str(team_id)}]}],
        },
        headers=scim_headers(),
    )
    assert patch_resp.status_code == 400, patch_resp.text
    assert patch_resp.json()["scimType"] == "mutability"


async def test_list_users_resolves_groups_in_one_bulk_query(
    scim_client: AsyncClient,
    scim_seed: ScimSeed,
    db_engine: AsyncEngine,
    app_engine: AsyncEngine,
) -> None:
    team_id = await _insert_team(db_engine, org_id=scim_seed.org_id, owner_id=scim_seed.admin_id, name="Bulk Team")
    await _add_team_member(db_engine, org_id=scim_seed.org_id, team_id=team_id, account_id=scim_seed.admin_id)
    await _add_team_member(db_engine, org_id=scim_seed.org_id, team_id=team_id, account_id=scim_seed.live_id)

    team_queries: list[str] = []

    def _capture(_conn: object, _cursor: object, statement: str, _params: object, _context: object, _executemany: object) -> None:
        if "FROM team_memberships" in statement:
            team_queries.append(statement)

    event.listen(app_engine.sync_engine, "before_cursor_execute", _capture)
    try:
        resp = await scim_client.get("/scim/v2/Users", params={"count": 100}, headers=scim_headers())
    finally:
        event.remove(app_engine.sync_engine, "before_cursor_execute", _capture)

    assert resp.status_code == 200, resp.text
    resources = {resource["id"]: resource for resource in resp.json()["Resources"]}
    for account_id in (scim_seed.admin_id, scim_seed.live_id):
        groups = resources[str(account_id)]["groups"]
        assert [entry["value"] for entry in groups] == [str(team_id)]
    assert len(team_queries) == 1


async def test_manager_display_name_omitted_when_manager_is_not_an_org_member(
    scim_client: AsyncClient,
    scim_seed: ScimSeed,
) -> None:
    user_name = _unique_email("manager-foreign")
    body = {
        "schemas": [_USER_SCHEMA, _ENTERPRISE_SCHEMA],
        "userName": user_name,
        _ENTERPRISE_SCHEMA: {"manager": {"value": str(scim_seed.foreign_account_id)}},
        "active": True,
    }
    created = await scim_client.post("/scim/v2/Users", json=body, headers=scim_headers())

    assert created.status_code == 201, created.text
    manager = created.json()[_ENTERPRISE_SCHEMA]["manager"]
    assert manager == {
        "value": str(scim_seed.foreign_account_id),
        "$ref": f"http://test/scim/v2/Users/{scim_seed.foreign_account_id}",
    }

    unknown_manager = uuid.uuid4()
    body[_ENTERPRISE_SCHEMA] = {"manager": {"value": str(unknown_manager)}}
    body["userName"] = _unique_email("manager-unknown")
    second = await scim_client.post("/scim/v2/Users", json=body, headers=scim_headers())
    assert second.status_code == 201, second.text
    assert second.json()[_ENTERPRISE_SCHEMA]["manager"] == {
        "value": str(unknown_manager),
        "$ref": f"http://test/scim/v2/Users/{unknown_manager}",
    }


async def _account_identity_row(engine: AsyncEngine, account_id: uuid.UUID) -> dict[str, str]:
    async with engine.connect() as conn:
        row = (
            await conn.execute(
                text("SELECT display_name, email FROM accounts WHERE id = :id"),
                {"id": str(account_id)},
            )
        ).one()
    return {"display_name": row[0], "email": row[1]}


async def _account_count_for_email(engine: AsyncEngine, email: str) -> int:
    async with engine.connect() as conn:
        return (await conn.execute(text("SELECT count(*) FROM accounts WHERE email = :email"), {"email": email})).scalar_one()


async def test_create_rejects_combined_name_parts_over_bound_without_writing(
    scim_client: AsyncClient,
    scim_seed: ScimSeed,
    db_engine: AsyncEngine,
) -> None:
    user_name = _unique_email("combined-over")
    body = {
        "schemas": [_USER_SCHEMA],
        "userName": user_name,
        "name": {"givenName": "x" * 255, "familyName": "y" * 255},
    }
    resp = await scim_client.post("/scim/v2/Users", json=body, headers=scim_headers())

    assert resp.status_code == 400, resp.text
    assert resp.json()["scimType"] == "invalidValue"
    assert await _account_count_for_email(db_engine, user_name) == 0


async def test_replace_rejects_combined_name_parts_over_bound_without_changing_display_name(
    scim_client: AsyncClient,
    scim_seed: ScimSeed,
    db_engine: AsyncEngine,
) -> None:
    user_name = _unique_email("replace-over")
    created = await scim_client.post(
        "/scim/v2/Users",
        json={"schemas": [_USER_SCHEMA], "userName": user_name, "displayName": "Original Name"},
        headers=scim_headers(),
    )
    assert created.status_code == 201, created.text
    user_id = uuid.UUID(created.json()["id"])

    replaced = await scim_client.put(
        f"/scim/v2/Users/{user_id}",
        json={
            "schemas": [_USER_SCHEMA],
            "userName": user_name,
            "name": {"givenName": "x" * 255, "familyName": "y" * 255},
            "active": True,
        },
        headers=scim_headers(),
    )

    assert replaced.status_code == 400, replaced.text
    assert replaced.json()["scimType"] == "invalidValue"
    stored = await _account_identity_row(db_engine, user_id)
    assert stored["display_name"] == "Original Name"


async def test_patch_rejects_combined_name_parts_over_bound_without_changing_display_name(
    scim_client: AsyncClient,
    scim_seed: ScimSeed,
    db_engine: AsyncEngine,
) -> None:
    user_name = _unique_email("patch-over")
    created = await scim_client.post(
        "/scim/v2/Users",
        json={"schemas": [_USER_SCHEMA], "userName": user_name, "displayName": "Original Name"},
        headers=scim_headers(),
    )
    assert created.status_code == 201, created.text
    user_id = uuid.UUID(created.json()["id"])

    patched = await scim_client.patch(
        f"/scim/v2/Users/{user_id}",
        json={
            "schemas": [_PATCH_SCHEMA],
            "Operations": [
                {"op": "replace", "path": "name.givenName", "value": "x" * 255},
                {"op": "replace", "path": "name.familyName", "value": "y" * 255},
            ],
        },
        headers=scim_headers(),
    )

    assert patched.status_code == 400, patched.text
    assert patched.json()["scimType"] == "invalidValue"
    stored = await _account_identity_row(db_engine, user_id)
    assert stored["display_name"] == "Original Name"


async def test_boundary_255_character_name_is_accepted_and_persisted(
    scim_client: AsyncClient,
    scim_seed: ScimSeed,
    db_engine: AsyncEngine,
) -> None:
    user_name = _unique_email("boundary")
    given = "x" * 127
    family = "y" * 127
    combined = f"{given} {family}"
    created = await scim_client.post(
        "/scim/v2/Users",
        json={
            "schemas": [_USER_SCHEMA],
            "userName": user_name,
            "name": {"givenName": given, "familyName": family},
        },
        headers=scim_headers(),
    )

    assert created.status_code == 201, created.text
    assert len(combined) == 255
    assert created.json()["displayName"] == combined
    user_id = uuid.UUID(created.json()["id"])
    stored = await _account_identity_row(db_engine, user_id)
    assert stored["display_name"] == combined

    patched_given = "a" * 127
    patched_family = "b" * 127
    patched_combined = f"{patched_given} {patched_family}"
    patched = await scim_client.patch(
        f"/scim/v2/Users/{user_id}",
        json={
            "schemas": [_PATCH_SCHEMA],
            "Operations": [
                {
                    "op": "replace",
                    "path": "name",
                    "value": {"givenName": patched_given, "familyName": patched_family},
                }
            ],
        },
        headers=scim_headers(),
    )

    assert patched.status_code == 200, patched.text
    assert patched.json()["displayName"] == patched_combined
    updated = await _account_identity_row(db_engine, user_id)
    assert updated["display_name"] == patched_combined


async def test_long_user_name_fallback_is_bounded_and_patch_remove_omits_display_name(
    scim_client: AsyncClient,
    scim_seed: ScimSeed,
    db_engine: AsyncEngine,
) -> None:
    local = "u" + uuid.uuid4().hex + "-" + "a" * 320
    user_name = local[: 320 - len("@example.com")] + "@example.com"
    assert len(user_name) == 320
    expected_display = user_name[:255]

    created = await scim_client.post(
        "/scim/v2/Users",
        json={"schemas": [_USER_SCHEMA], "userName": user_name},
        headers=scim_headers(),
    )

    assert created.status_code == 201, created.text
    assert created.json()["userName"] == user_name
    assert created.json()["displayName"] == expected_display
    user_id = uuid.UUID(created.json()["id"])
    stored = await _account_identity_row(db_engine, user_id)
    assert stored["email"] == user_name
    assert stored["display_name"] == expected_display

    named = await scim_client.patch(
        f"/scim/v2/Users/{user_id}",
        json={
            "schemas": [_PATCH_SCHEMA],
            "Operations": [{"op": "replace", "path": "displayName", "value": "Named Display"}],
        },
        headers=scim_headers(),
    )
    assert named.status_code == 200, named.text
    assert named.json()["displayName"] == "Named Display"

    removed = await scim_client.patch(
        f"/scim/v2/Users/{user_id}",
        json={"schemas": [_PATCH_SCHEMA], "Operations": [{"op": "remove", "path": "displayName"}]},
        headers=scim_headers(),
    )

    assert removed.status_code == 200, removed.text
    assert "displayName" not in removed.json()
    fetched = await scim_client.get(f"/scim/v2/Users/{user_id}", headers=scim_headers())
    assert fetched.status_code == 200, fetched.text
    assert "displayName" not in fetched.json()
    after_remove = await _account_identity_row(db_engine, user_id)
    assert after_remove["display_name"] == "Named Display"


async def test_emails_filter_matches_every_stored_email_value(
    scim_client: AsyncClient,
    scim_seed: ScimSeed,
) -> None:
    user_name = _unique_email("emailfilter")
    secondary = _unique_email("secondary")
    third = _unique_email("third")
    body = {
        "schemas": [_USER_SCHEMA],
        "userName": user_name,
        "emails": [
            {"value": user_name, "type": "work", "primary": True},
            {"value": secondary, "type": "home", "primary": False},
            {"value": third, "type": "other", "primary": False},
        ],
    }
    created = await scim_client.post("/scim/v2/Users", json=body, headers=scim_headers())
    assert created.status_code == 201, created.text
    user_id = created.json()["id"]

    for filter_text in (
        f'emails.value eq "{user_name}"',
        f'emails.value eq "{secondary}"',
        f'emails.value eq "{secondary.upper()}"',
        f'emails.value eq "{third}"',
        f'emails.value co "{secondary.split("@")[0].upper()}"',
        f'emails.value sw "{secondary[:8]}"',
        f'emails.value ew "{third[-12:]}"',
    ):
        matching = await scim_client.get(
            "/scim/v2/Users",
            params={"filter": f'userName eq "{user_name}" and {filter_text}'},
            headers=scim_headers(),
        )
        assert matching.status_code == 200, matching.text
        assert [resource["id"] for resource in matching.json()["Resources"]] == [user_id], filter_text

    for filter_text in (
        "emails.value pr",
        f'emails.value ne "{user_name}"',
    ):
        matching = await scim_client.get(
            "/scim/v2/Users",
            params={"filter": f'userName eq "{user_name}" and {filter_text}'},
            headers=scim_headers(),
        )
        assert matching.status_code == 200, matching.text
        assert [resource["id"] for resource in matching.json()["Resources"]] == [user_id], filter_text

    fallback_name = _unique_email("emailfallback")
    fallback = await scim_client.post(
        "/scim/v2/Users",
        json={"schemas": [_USER_SCHEMA], "userName": fallback_name},
        headers=scim_headers(),
    )
    assert fallback.status_code == 201, fallback.text
    fallback_match = await scim_client.get(
        "/scim/v2/Users",
        params={"filter": f'userName eq "{fallback_name}" and emails.value eq "{fallback_name}"'},
        headers=scim_headers(),
    )
    assert fallback_match.status_code == 200, fallback_match.text
    assert [resource["id"] for resource in fallback_match.json()["Resources"]] == [fallback.json()["id"]]

    removed = await scim_client.patch(
        f"/scim/v2/Users/{user_id}",
        json={
            "schemas": [_PATCH_SCHEMA],
            "Operations": [{"op": "replace", "path": "emails", "value": [{"value": third, "type": "work", "primary": True}]}],
        },
        headers=scim_headers(),
    )
    assert removed.status_code == 200, removed.text
    replaced = await scim_client.get(
        "/scim/v2/Users",
        params={"filter": f'userName eq "{user_name}" and emails.value eq "{user_name}"'},
        headers=scim_headers(),
    )
    assert replaced.status_code == 200, replaced.text
    assert replaced.json()["totalResults"] == 0


async def test_unassigned_emails_match_no_emails_value_filter(
    scim_client: AsyncClient,
    scim_seed: ScimSeed,
) -> None:
    user_name = _unique_email("email-unassigned")
    stored = _unique_email("stored-unassigned")
    created = await scim_client.post(
        "/scim/v2/Users",
        json={
            "schemas": [_USER_SCHEMA],
            "userName": user_name,
            "emails": [{"value": stored, "type": "work", "primary": True}],
        },
        headers=scim_headers(),
    )
    assert created.status_code == 201, created.text
    user_id = created.json()["id"]
    removed = await scim_client.patch(
        f"/scim/v2/Users/{user_id}",
        json={"schemas": [_PATCH_SCHEMA], "Operations": [{"op": "remove", "path": "emails"}]},
        headers=scim_headers(),
    )
    assert removed.status_code == 200, removed.text

    for filter_text in (
        f'emails.value eq "{stored}"',
        f'emails.value eq "{user_name}"',
        'emails.value co "unassigned"',
        'emails.value ne "someone@example.com"',
        "emails.value pr",
    ):
        response = await scim_client.get(
            "/scim/v2/Users",
            params={"filter": f'userName eq "{user_name}" and {filter_text}'},
            headers=scim_headers(),
        )
        assert response.status_code == 200, response.text
        assert response.json()["totalResults"] == 0, filter_text


async def test_emails_filter_survives_a_put_that_clears_stored_emails(
    scim_client: AsyncClient,
    scim_seed: ScimSeed,
) -> None:
    user_name = _unique_email("email-put-clear")
    created = await scim_client.post(
        "/scim/v2/Users",
        json={
            "schemas": [_USER_SCHEMA],
            "userName": user_name,
            "emails": [{"value": user_name, "type": "work", "primary": True}],
        },
        headers=scim_headers(),
    )
    assert created.status_code == 201, created.text
    user_id = created.json()["id"]

    cleared = await scim_client.put(
        f"/scim/v2/Users/{user_id}",
        json={"schemas": [_USER_SCHEMA], "userName": user_name},
        headers=scim_headers(),
    )
    assert cleared.status_code == 200, cleared.text

    for filter_text in (
        f'emails.value eq "{user_name}"',
        "emails.value pr",
        'emails.value ne "nobody@example.com"',
    ):
        response = await scim_client.get(
            "/scim/v2/Users",
            params={"filter": f'userName eq "{user_name}" and {filter_text}'},
            headers=scim_headers(),
        )
        assert response.status_code == 200, response.text
        assert [resource["id"] for resource in response.json()["Resources"]] == [user_id], filter_text
