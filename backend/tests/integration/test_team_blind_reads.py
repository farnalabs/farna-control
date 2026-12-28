"""ADR 070: an org-wide audit read is team-blind under a caller's team GUC.

Runs against the real Postgres testcontainer as a NON-superuser role (RLS
applies). Seeds one organisation, two teams with one member each, and one audit
event acted by each of the two members. The reader sets a TEAM-scoped user
context (``app.user_id`` = team A's member) and calls ``list_audit_events``:
both teams' events must surface, and the read must widen the team clause via
``team_blind_org_scope`` (``app.execution_context`` flipped on for the read and
restored afterwards).
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

import pytest
import pytest_asyncio
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker

from farna.core.audit_logger import list_audit_events
from farna.db.rls import set_rls_org, set_rls_user_context

pytestmark = pytest.mark.integration

_ORGANISATION_INSERT = "INSERT INTO organisations (id, name, slug, settings_json) VALUES (:id, :name, :slug, '{}'::json)"
_ACCOUNT_INSERT = "INSERT INTO accounts (id, email, display_name, auth_provider, active, password_hash) VALUES (:id, :email, :name, 'local', true, 'hash')"
_ORG_MEMBERSHIP_INSERT = "INSERT INTO org_memberships (id, account_id, organisation_id, role) VALUES (:id, :aid, :oid, 'operator')"
_TEAM_INSERT = "INSERT INTO teams (id, organisation_id, name, account_id, notification_endpoints, settings) VALUES (:id, :oid, :name, :aid, '[]'::jsonb, '{}'::jsonb)"
_TEAM_MEMBERSHIP_INSERT = "INSERT INTO team_memberships (id, organisation_id, team_id, account_id, role) VALUES (:id, :oid, :tid, :aid, 'operator')"
_AUDIT_EVENT_INSERT = "INSERT INTO audit_events (id, organisation_id, event_type, account_id, payload_json, created_at) VALUES (:id, :oid, :event_type, :aid, '{}'::json, :created_at)"


@dataclass(frozen=True)
class _AuditSeed:
    org_id: uuid.UUID
    account_a: uuid.UUID
    account_b: uuid.UUID
    event_a: uuid.UUID
    event_b: uuid.UUID


async def _seed(db_engine: AsyncEngine) -> _AuditSeed:
    slug = f"team-blind-{uuid.uuid4().hex[:10]}"
    org_id = uuid.uuid4()
    account_a = uuid.uuid4()
    account_b = uuid.uuid4()
    team_a = uuid.uuid4()
    team_b = uuid.uuid4()
    event_a = uuid.uuid4()
    event_b = uuid.uuid4()
    async with db_engine.connect() as conn, conn.begin():
        await conn.execute(text(_ORGANISATION_INSERT), {"id": str(org_id), "name": "Team Blind", "slug": slug})
        for account_id, label in ((account_a, "a"), (account_b, "b")):
            await conn.execute(text(_ACCOUNT_INSERT), {"id": str(account_id), "email": f"{slug}-{label}@example.com", "name": f"{slug}-{label}"})
            await conn.execute(text(_ORG_MEMBERSHIP_INSERT), {"id": str(uuid.uuid4()), "aid": str(account_id), "oid": str(org_id)})
        for team_id, account_id, label in ((team_a, account_a, "a"), (team_b, account_b, "b")):
            await conn.execute(text(_TEAM_INSERT), {"id": str(team_id), "oid": str(org_id), "name": f"{slug}-team-{label}", "aid": str(account_id)})
            await conn.execute(text(_TEAM_MEMBERSHIP_INSERT), {"id": str(uuid.uuid4()), "oid": str(org_id), "tid": str(team_id), "aid": str(account_id)})
        for event_id, account_id in ((event_a, account_a), (event_b, account_b)):
            await conn.execute(
                text(_AUDIT_EVENT_INSERT),
                {"id": str(event_id), "oid": str(org_id), "event_type": "pipeline_created", "aid": str(account_id), "created_at": datetime.now(UTC)},
            )
    return _AuditSeed(org_id=org_id, account_a=account_a, account_b=account_b, event_a=event_a, event_b=event_b)


async def _cleanup(db_engine: AsyncEngine, seed: _AuditSeed) -> None:
    org = str(seed.org_id)
    accounts = [str(seed.account_a), str(seed.account_b)]
    async with db_engine.connect() as conn, conn.begin():
        # ``audit_events`` is append-only (a BEFORE DELETE trigger rejects a
        # plain DELETE). Teardown runs as the superuser test role and switches
        # the transaction to replica mode so the seeded rows can be removed;
        # SET LOCAL reverts at commit.
        await conn.execute(text("SET LOCAL session_replication_role = replica"))
        for statement in (
            "DELETE FROM audit_events WHERE organisation_id = :org",
            "DELETE FROM team_memberships WHERE organisation_id = :org",
            "DELETE FROM teams WHERE organisation_id = :org",
            "DELETE FROM org_memberships WHERE organisation_id = :org",
        ):
            await conn.execute(text(statement), {"org": org})
        await conn.execute(text("DELETE FROM accounts WHERE id = ANY(:ids)"), {"ids": accounts})
        await conn.execute(text("DELETE FROM organisations WHERE id = :org"), {"org": org})


@pytest_asyncio.fixture
async def audit_seed(db_engine: AsyncEngine) -> Any:
    seed = await _seed(db_engine)
    try:
        yield seed
    finally:
        await _cleanup(db_engine, seed)


async def test_list_audit_events_is_team_blind_under_a_team_guc(
    app_engine: AsyncEngine,
    audit_seed: _AuditSeed,
) -> None:
    """Both teams' audit events surface while a team-scoped user context is set."""
    factory = async_sessionmaker(app_engine, expire_on_commit=False, autobegin=False)
    async with factory() as session, session.begin():
        await set_rls_org(session, audit_seed.org_id)
        await set_rls_user_context(session, audit_seed.account_a, "operator")

        recorded = _record_execute(session)
        result = await list_audit_events(session, audit_seed.org_id)

        ids = {item["id"] for item in result["items"]}
        assert str(audit_seed.event_a) in ids
        assert str(audit_seed.event_b) in ids

        # The team clause was widened (execution_context=true) BEFORE the event
        # read and restored AFTER it — the observable proof of team-blindness.
        widen_index = _index_of(recorded.sql, "set_config('app.execution_context', 'true', true)")
        read_index = _index_of(recorded.sql, "FROM audit_events")
        restore_index = _index_of(recorded.sql, "set_config('app.execution_context', :exec_ctx, true)")
        assert widen_index != -1, recorded.sql
        assert read_index != -1, recorded.sql
        assert restore_index != -1, recorded.sql
        assert widen_index < read_index < restore_index

        restored = (await session.execute(text("SELECT current_setting('app.execution_context', true)"))).scalar()
        assert restored in ("", None), f"app.execution_context was not restored after the read: {restored!r}"


class _Recorded:
    def __init__(self) -> None:
        self.sql: list[str] = []


def _record_execute(session: AsyncSession) -> _Recorded:
    """Wrap *session.execute* to capture the SQLAlchemy statement texts."""
    recorded = _Recorded()
    original = session.execute

    async def _spy(statement: Any, *args: Any, **kwargs: Any) -> Any:
        recorded.sql.append(str(statement))
        return await original(statement, *args, **kwargs)

    session.execute = _spy  # type: ignore[method-assign]  # test spy capturing executed SQL text
    return recorded


def _index_of(statements: list[str], needle: str) -> int:
    for index, statement in enumerate(statements):
        if needle in statement:
            return index
    return -1
