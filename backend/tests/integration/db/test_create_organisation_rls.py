"""FAR-3002: a new organisation keeps its RLS-scoped seed rows.

``create_organisation`` seeds the mandatory evidence-redaction catch-all rule
(``evidence_redaction_rules``, protected by ``rls_org_isolation``) immediately
after inserting the organisation. Before this change the seed ran before the
session was bound to the NEW org's RLS context, so the INSERT violated the
policy. The broad ``except`` swallowed the Python exception but PostgreSQL had
already aborted the transaction: the caller's commit then failed (or, on the
reported 0.3.333 install, a success envelope was returned for an organisation
that was never persisted).

A mocked/SQLite session cannot reproduce this - no policy and no transaction
abort. These tests run against the migrated Postgres testcontainer as the real
``farna_control_app`` role, exactly the runtime path.
"""

from __future__ import annotations

import uuid
from typing import Any
from unittest.mock import AsyncMock

import pytest
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine, async_sessionmaker

from farna.auth.jwt import create_access_token
from farna.db.crud.organisation import create_organisation
from farna.db.models.evidence_redaction_rule import (
    EVIDENCE_REDACTION_CATCH_ALL_PATTERN,
    EVIDENCE_REDACTION_CATCH_ALL_ROLE,
)
from farna.db.rls import set_rls_org
from farna.settings import Settings

pytestmark = pytest.mark.integration

_TOKEN_SECRET = "a" * 32


def _multi_org_settings(db_url: str) -> Settings:
    return Settings(
        database_url=db_url,
        secret_key=_TOKEN_SECRET,
        fernet_key=_TOKEN_SECRET,
        csrf_enabled=False,
        auth_rate_limit_enabled=False,
        redis_url="",
        admin_password="",
        multi_org_enabled=True,
    )


def _system_admin_token(account_id: uuid.UUID) -> str:
    return create_access_token(
        subject=f"far3002-{account_id.hex[:8]}",
        secret_key=_TOKEN_SECRET,
        organisation_id="",
        account_id=str(account_id),
        org_role="system_admin",
        is_system_admin=True,
        client_kind="browser",
    )


async def _insert_org(db_engine: AsyncEngine, slug: str) -> uuid.UUID:
    org_id = uuid.uuid4()
    async with db_engine.connect() as conn, conn.begin():
        await conn.execute(
            text("INSERT INTO organisations (id, name, slug, settings_json) VALUES (:id, :name, :slug, '{}'::json)"),
            {"id": str(org_id), "name": slug, "slug": slug},
        )
    return org_id


async def _insert_account(db_engine: AsyncEngine) -> uuid.UUID:
    account_id = uuid.uuid4()
    async with db_engine.connect() as conn, conn.begin():
        await conn.execute(
            text("INSERT INTO accounts (id, email, display_name, password_hash, auth_provider, active) VALUES (:id, :email, 'FAR-3002', 'hash', 'local', true)"),
            {"id": str(account_id), "email": f"far3002-{account_id.hex[:8]}@example.com"},
        )
    return account_id


async def _org_exists(db_engine: AsyncEngine, org_id: uuid.UUID) -> bool:
    async with db_engine.connect() as conn:
        result = await conn.execute(text("SELECT 1 FROM organisations WHERE id = :oid"), {"oid": str(org_id)})
        return result.first() is not None


async def _catch_all_rule_count_as_app(farna_control_app_engine: AsyncEngine, org_id: uuid.UUID) -> int:
    """Count the catch-all rule through the RLS-bound runtime role."""
    factory = async_sessionmaker(farna_control_app_engine, expire_on_commit=False)
    async with factory() as session, session.begin():
        await set_rls_org(session, org_id)
        result = await session.execute(
            text("SELECT count(*) FROM evidence_redaction_rules WHERE organisation_id = :oid AND key_pattern = :kp AND role = :role"),
            {"oid": str(org_id), "kp": EVIDENCE_REDACTION_CATCH_ALL_PATTERN, "role": EVIDENCE_REDACTION_CATCH_ALL_ROLE},
        )
        return int(result.scalar_one())


async def test_create_organisation_persists_org_and_catch_all_rule_under_rls(
    farna_control_app_engine: AsyncEngine,
    db_engine: AsyncEngine,
) -> None:
    """The creation path must rebind RLS to the new org before seeding it.

    The caller is deliberately bound to a DIFFERENT, pre-existing org - the
    shape of an admin request whose JWT carries its own org claim. Without the
    fix the evidence-redaction INSERT is rejected by the policy and the whole
    transaction (including the organisation row) is lost.
    """
    unrelated_org_id = await _insert_org(db_engine, f"far3002-other-{uuid.uuid4().hex[:8]}")
    slug = f"far3002-create-{uuid.uuid4().hex[:8]}"
    factory = async_sessionmaker(farna_control_app_engine, expire_on_commit=False)

    async with factory() as session, session.begin():
        await set_rls_org(session, unrelated_org_id)
        org = await create_organisation(session, name="FAR-3002 Org", slug=slug)
        org_id = org.id
    # The commit above must have succeeded and persisted the organisation.

    assert await _org_exists(db_engine, org_id)
    assert await _catch_all_rule_count_as_app(farna_control_app_engine, org_id) == 1


async def test_admin_create_org_returns_created_and_persists_rows(
    integration_client: Any,
    db_url: str,
    db_engine: AsyncEngine,
    farna_control_app_engine: AsyncEngine,
) -> None:
    """End-to-end: the 201 must correspond to a readable org and its seed rows."""
    from farna.api.dependencies import get_settings
    from farna.api.main import app

    account_id = await _insert_account(db_engine)
    token = _system_admin_token(account_id)
    settings = _multi_org_settings(db_url)
    app.dependency_overrides[get_settings] = lambda: settings

    slug = f"far3002-route-{uuid.uuid4().hex[:8]}"
    response = await integration_client.post(
        "/api/v1/admin/orgs",
        headers={"Authorization": f"Bearer {token}"},
        json={"name": "FAR-3002 Route Org", "slug": slug},
    )

    assert response.status_code == 201, response.text
    org_id = uuid.UUID(response.json()["id"])
    assert await _org_exists(db_engine, org_id)
    assert await _catch_all_rule_count_as_app(farna_control_app_engine, org_id) == 1


async def test_admin_create_org_does_not_report_created_when_required_seed_fails(
    integration_client: Any,
    db_url: str,
    db_engine: AsyncEngine,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A failed mandatory seed must roll back, never yield a 201 for a missing row."""
    from farna.api.dependencies import get_settings
    from farna.api.main import app

    account_id = await _insert_account(db_engine)
    token = _system_admin_token(account_id)
    settings = _multi_org_settings(db_url)
    app.dependency_overrides[get_settings] = lambda: settings
    monkeypatch.setattr(
        "farna.db.crud.organisation._seed_evidence_redaction_catch_all",
        AsyncMock(side_effect=RuntimeError("FAR-3002 forced seed failure")),
    )

    slug = f"far3002-fail-{uuid.uuid4().hex[:8]}"
    response = await integration_client.post(
        "/api/v1/admin/orgs",
        headers={"Authorization": f"Bearer {token}"},
        json={"name": "FAR-3002 Failed Org", "slug": slug},
    )

    assert response.status_code >= 400, response.text
    async with db_engine.connect() as conn:
        result = await conn.execute(text("SELECT 1 FROM organisations WHERE slug = :slug"), {"slug": slug})
        assert result.first() is None
