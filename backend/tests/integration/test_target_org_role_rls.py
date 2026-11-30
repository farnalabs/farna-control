"""Real-RLS proof for ``require_target_org_role`` (FAR-2800).

The route dependency reads a target organisation's live membership before the
route body runs. ``org_memberships`` has a fail-closed RLS policy requiring the
session's ``app.organisation_id`` setting, so the dependency must bind the target
org before reading the role. A mocked session cannot expose this: it returns the
role regardless of RLS. This test uses the migrated Postgres testcontainer and a
NOBYPASSRLS role, matching production.
"""

from __future__ import annotations

import uuid
from unittest.mock import MagicMock

import pytest
from fastapi import HTTPException
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine, async_sessionmaker

from farna.api.dependencies import require_target_org_role
from farna.auth.jwt import AuthenticatedPrincipal


def _request(org_id: uuid.UUID) -> MagicMock:
    request = MagicMock()
    request.path_params = {"org_id": str(org_id)}
    return request


async def _seed_operator_account(engine: AsyncEngine, org_id: uuid.UUID) -> uuid.UUID:
    """Create a DEDICATED account with an ``operator`` membership in *org_id*.

    A dedicated account is used instead of the session-scoped ``test_user`` so
    this module never mutates a shared fixture's role. Raising ``test_user`` to
    ``operator`` and leaving it there is the same shared-state leak class the
    conftest already guards against with its ``triggers_paused`` teardown, and
    later integration modules reuse ``test_user`` expecting an org admin.
    """
    account_id = uuid.uuid4()
    async with engine.begin() as connection:
        await connection.execute(
            text(
                "INSERT INTO accounts (id, email, display_name, password_hash, auth_provider, active) VALUES (:id, :email, :name, 'hash', 'local', true)",
            ),
            {
                "id": str(account_id),
                "email": f"target-org-role-{account_id.hex[:8]}@example.com",
                "name": "Target Org Role User",
            },
        )
        await connection.execute(
            text("INSERT INTO org_memberships (id, account_id, organisation_id, role) VALUES (:mid, :aid, :oid, 'operator')"),
            {"mid": str(uuid.uuid4()), "aid": str(account_id), "oid": str(org_id)},
        )
    return account_id


@pytest.mark.integration
@pytest.mark.asyncio
async def test_a_live_member_can_read_their_own_target_org_under_real_rls(
    app_engine: AsyncEngine,
    db_engine: AsyncEngine,
    test_org: uuid.UUID,
) -> None:
    """The dependency returns the principal, not 403, for the caller's own org."""
    dep = require_target_org_role("org.email.view", "operator")
    account_id = await _seed_operator_account(db_engine, test_org)

    principal = AuthenticatedPrincipal(
        username="target-org-role@example.com",
        organisation_id=test_org,
        account_id=account_id,
        org_role="operator",
        is_system_admin=False,
    )
    session_factory = async_sessionmaker(app_engine, expire_on_commit=False)
    async with session_factory() as session:
        outcome = await dep.dependency(_request(test_org), current_user=principal, session=session)

    assert outcome.account_id == account_id


@pytest.mark.integration
@pytest.mark.asyncio
async def test_a_live_member_is_refused_a_foreign_target_org_under_real_rls(
    app_engine: AsyncEngine,
    db_engine: AsyncEngine,
    test_org: uuid.UUID,
) -> None:
    dep = require_target_org_role("org.email.view", "operator")
    account_id = await _seed_operator_account(db_engine, test_org)
    foreign_org = uuid.uuid4()
    async with db_engine.begin() as connection:
        await connection.execute(
            text("INSERT INTO organisations (id, name, slug, settings_json) VALUES (:id, :name, :slug, '{}'::json)"),
            {"id": str(foreign_org), "name": "Foreign org", "slug": f"foreign-{foreign_org.hex[:8]}"},
        )

    principal = AuthenticatedPrincipal(
        username="target-org-role@example.com",
        organisation_id=test_org,
        account_id=account_id,
        org_role="operator",
        is_system_admin=False,
    )
    session_factory = async_sessionmaker(app_engine, expire_on_commit=False)
    async with session_factory() as session:
        with pytest.raises(HTTPException) as exc_info:
            await dep.dependency(_request(foreign_org), current_user=principal, session=session)

    assert exc_info.value.status_code == 403
