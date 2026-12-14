"""Real-Postgres coverage for per-account first-run onboarding dismissal (FAR-3284).

The wizard's dismissal used to be one organisation-unique boolean, so any member
(even a read-only viewer) dismissing it suppressed the wizard for the whole
organisation, including the owner. This module drives the shipped routes through
the ASGI app against testcontainers Postgres under the app's RLS-enforced role
and proves the correct isolation:

* a viewer's ``POST /onboarding/dismiss`` marks only the viewer's own status and
  first-run readiness dismissed; a second member of the same organisation still
  reads ``dismissed = false``;
* the owner's own dismissal then flips only the owner;
* dismissing twice is idempotent for one account.

RLS is enforced by the migration's ``rls_org_isolation`` policy (organisation AND
account), so the cross-account assertion fails closed at the database, not only in
the route's WHERE clause.
"""

from __future__ import annotations

import uuid
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from unittest.mock import patch

import pytest
from httpx import AsyncClient
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine

from farna.auth.jwt import create_access_token

pytestmark = pytest.mark.integration

_VALID_32 = "a" * 32
_STATUS_PATH = "/api/v1/onboarding/status"
_DISMISS_PATH = "/api/v1/onboarding/dismiss"
_FIRST_RUN_PATH = "/api/v1/onboarding/first-run"


@asynccontextmanager
async def _org_with_members(db_engine: AsyncEngine, roles: tuple[str, ...]) -> AsyncIterator[tuple[uuid.UUID, list[uuid.UUID]]]:
    org_id = uuid.uuid4()
    account_ids = [uuid.uuid4() for _ in roles]
    async with db_engine.connect() as conn, conn.begin():
        await conn.execute(
            text("INSERT INTO organisations (id, name, slug, settings_json) VALUES (:id, :name, :slug, '{}'::json)"),
            {"id": str(org_id), "name": f"Onboarding Dismissal {org_id.hex[:8]}", "slug": f"onboarding-dismissal-{org_id.hex[:8]}"},
        )
        for account_id, role in zip(account_ids, roles, strict=True):
            await conn.execute(
                text("INSERT INTO accounts (id, email, display_name, password_hash, auth_provider, active) VALUES (:id, :email, 'Member', 'hash', 'local', true)"),
                {"id": str(account_id), "email": f"member-{account_id.hex[:8]}@example.com"},
            )
            await conn.execute(
                text("INSERT INTO org_memberships (id, account_id, organisation_id, role) VALUES (:mid, :aid, :oid, :role)"),
                {"mid": str(uuid.uuid4()), "aid": str(account_id), "oid": str(org_id), "role": role},
            )
    yield org_id, account_ids


def _token(org_id: uuid.UUID, account_id: uuid.UUID, role: str) -> str:
    return create_access_token(
        subject=f"user-{account_id.hex[:8]}",
        secret_key=_VALID_32,
        organisation_id=str(org_id),
        account_id=str(account_id),
        org_role=role,
        is_system_admin=False,
        client_kind="browser",
    )


async def _status(client: AsyncClient, token: str) -> dict[str, object]:
    response = await client.get(_STATUS_PATH, headers={"Authorization": f"Bearer {token}"})
    assert response.status_code == 200, f"GET {_STATUS_PATH} -> {response.status_code}: {response.text}"
    body: dict[str, object] = response.json()
    return body


async def _dismiss(client: AsyncClient, token: str) -> None:
    response = await client.post(_DISMISS_PATH, headers={"Authorization": f"Bearer {token}"})
    assert response.status_code == 200, f"POST {_DISMISS_PATH} -> {response.status_code}: {response.text}"


async def _first_run(client: AsyncClient, token: str) -> dict[str, object]:
    with patch("farna.api.routes.onboarding.docker_engine_configured", return_value=False):
        response = await client.get(_FIRST_RUN_PATH, headers={"Authorization": f"Bearer {token}"})
    assert response.status_code == 200, f"GET {_FIRST_RUN_PATH} -> {response.status_code}: {response.text}"
    body: dict[str, object] = response.json()
    return body


async def test_a_viewers_dismissal_does_not_suppress_the_owners_wizard(integration_client: AsyncClient, db_engine: AsyncEngine) -> None:
    async with _org_with_members(db_engine, ("viewer", "admin")) as (org_id, account_ids):
        viewer_id, owner_id = account_ids
        viewer_token = _token(org_id, viewer_id, "viewer")
        owner_token = _token(org_id, owner_id, "admin")

        before = await _status(integration_client, owner_token)
        await _dismiss(integration_client, viewer_token)
        owner_after = await _status(integration_client, owner_token)
        viewer_after = await _status(integration_client, viewer_token)

    assert before["dismissed"] is False
    assert before["is_first_run"] is True
    assert owner_after["dismissed"] is False
    assert owner_after["is_first_run"] is True
    assert viewer_after["dismissed"] is True
    assert viewer_after["is_first_run"] is False


async def test_each_caller_reads_only_their_own_dismissal_in_first_run(integration_client: AsyncClient, db_engine: AsyncEngine) -> None:
    async with _org_with_members(db_engine, ("viewer", "admin")) as (org_id, account_ids):
        viewer_id, owner_id = account_ids
        viewer_token = _token(org_id, viewer_id, "viewer")
        owner_token = _token(org_id, owner_id, "admin")

        await _dismiss(integration_client, viewer_token)
        viewer_readiness = await _first_run(integration_client, viewer_token)
        owner_readiness = await _first_run(integration_client, owner_token)

    assert viewer_readiness["dismissed"] is True
    assert owner_readiness["dismissed"] is False


async def test_the_owner_can_dismiss_their_own_wizard(integration_client: AsyncClient, db_engine: AsyncEngine) -> None:
    async with _org_with_members(db_engine, ("admin",)) as (org_id, account_ids):
        owner_id = account_ids[0]
        owner_token = _token(org_id, owner_id, "admin")

        await _dismiss(integration_client, owner_token)
        first = await _status(integration_client, owner_token)
        await _dismiss(integration_client, owner_token)
        second = await _status(integration_client, owner_token)

    assert first["dismissed"] is True
    assert second["dismissed"] is True


async def _direct_dismissal_account_ids(app_engine: AsyncEngine, org_id: uuid.UUID, account_id: uuid.UUID | None) -> list[str]:
    async with app_engine.connect() as conn, conn.begin():
        await conn.execute(text("SELECT set_config('app.organisation_id', :oid, true)"), {"oid": str(org_id)})
        if account_id is not None:
            await conn.execute(text("SELECT set_config('app.user_id', :uid, true)"), {"uid": str(account_id)})
        rows = (await conn.execute(text("SELECT account_id FROM onboarding_dismissal"))).scalars().all()
    return sorted(str(row) for row in rows)


async def test_onboarding_dismissal_rls_fails_closed_across_accounts(
    integration_client: AsyncClient,
    db_engine: AsyncEngine,
    app_engine: AsyncEngine,
) -> None:
    async with _org_with_members(db_engine, ("viewer", "admin")) as (org_id, account_ids):
        viewer_id, owner_id = account_ids
        viewer_token = _token(org_id, viewer_id, "viewer")
        await _dismiss(integration_client, viewer_token)

        async with db_engine.connect() as conn:
            stored = (await conn.execute(text("SELECT count(*) FROM onboarding_dismissal WHERE organisation_id = :oid"), {"oid": str(org_id)})).scalar_one()
        assert stored == 1

        assert await _direct_dismissal_account_ids(app_engine, org_id, viewer_id) == [str(viewer_id)]
        assert await _direct_dismissal_account_ids(app_engine, org_id, owner_id) == []
        assert await _direct_dismissal_account_ids(app_engine, org_id, None) == []

        async with _org_with_members(db_engine, ("admin",)) as (other_org_id, _other_accounts):
            assert await _direct_dismissal_account_ids(app_engine, other_org_id, viewer_id) == []
