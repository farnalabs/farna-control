"""The POST deactivation route re-runs the team lock set before the advisory lock.

A team membership attached after the first SCIM team guard must still have its
team row locked in ascending team-id order before ``assert_not_last_admin``
takes the last-admin advisory lock, so the canonical membership -> team row ->
advisory lock order holds even when the membership arrives mid-request.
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
from fastapi import HTTPException
from sqlalchemy import func, select, update
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker, create_async_engine

from farna.api.routes import admin as admin_routes
from farna.auth.jwt import TenantPrincipal
from farna.core import scim_managed
from farna.core.feature_flags import DbPlanContext, FeatureFlagRegistry
from farna.core.scim_managed import SCIM_MANAGED_TEAM_MEMBERSHIP_DETAIL
from farna.db.models.account import Account
from farna.db.models.base import Base
from farna.db.models.invitation import Invitation
from farna.db.models.org_membership import OrgMembership
from farna.db.models.organisation import Organisation
from farna.db.models.team import Team
from farna.db.models.team_membership import TeamMembership
from farna.settings import Settings
from tests.unit.scim.helpers import ORG_ID, make_settings

_ADMIN_ID = uuid.UUID("00000000-0000-0000-0000-0000000000c1")
_MEMBER_ID = uuid.UUID("00000000-0000-0000-0000-0000000000c2")
_TEAM_ID = uuid.UUID("00000000-0000-0000-0000-0000000000c3")
_LATE_TEAM_ID = uuid.UUID("00000000-0000-0000-0000-0000000000c0")

_TABLES = [
    Organisation.__table__,
    Account.__table__,
    OrgMembership.__table__,
    Team.__table__,
    TeamMembership.__table__,
    Invitation.__table__,
]


def _settings(**overrides: object) -> Settings:
    values: dict[str, object] = {"scim_enabled": True, "scim_default_org_id": str(ORG_ID)}
    values.update(overrides)
    return make_settings(**values)


def _team_plan() -> DbPlanContext:
    return DbPlanContext(FeatureFlagRegistry(current_tier="team"))


async def _seed(engine: AsyncEngine) -> None:
    async with engine.begin() as conn:
        await conn.run_sync(lambda sync_conn: Base.metadata.create_all(sync_conn, tables=_TABLES))
    async with async_sessionmaker(engine)() as session, session.begin():
        session.add(Organisation(id=ORG_ID, name="Org", slug="org"))
        for account_id, email in ((_ADMIN_ID, "admin@example.com"), (_MEMBER_ID, "member@example.com")):
            session.add(
                Account(
                    id=account_id,
                    email=email,
                    display_name=email,
                    kind="human",
                    auth_provider="local",
                    preferences={},
                    active=True,
                    must_change_password=False,
                    is_system_admin=False,
                    is_break_glass=False,
                )
            )
        session.add(OrgMembership(organisation_id=ORG_ID, account_id=_ADMIN_ID, role="admin"))
        session.add(OrgMembership(organisation_id=ORG_ID, account_id=_MEMBER_ID, role="runner"))
        session.add(Team(id=_TEAM_ID, organisation_id=ORG_ID, name="Platform", account_id=_ADMIN_ID))
        session.add(
            TeamMembership(
                id=uuid.uuid4(),
                organisation_id=ORG_ID,
                team_id=_TEAM_ID,
                account_id=_MEMBER_ID,
                role="viewer",
            )
        )


class _Database:
    def __init__(self, engine: AsyncEngine) -> None:
        self.maker = async_sessionmaker(engine, expire_on_commit=False, autobegin=False)

    async def session(self) -> AsyncGenerator[AsyncSession, None]:
        async with self.maker() as session:
            yield session

    def execute(self, statement: Any) -> None:
        async def _go() -> Any:
            async with self.maker() as session, session.begin():
                return await session.execute(statement)

        asyncio.run(_go())

    def member(self) -> OrgMembership:
        async def _go() -> OrgMembership:
            async with self.maker() as session, session.begin():
                return (await session.execute(select(OrgMembership).where(OrgMembership.account_id == _MEMBER_ID))).scalar_one()

        return asyncio.run(_go())

    def count_team_memberships(self) -> int:
        async def _go() -> int:
            async with self.maker() as session, session.begin():
                return int((await session.execute(select(func.count()).select_from(TeamMembership))).scalar_one())

        return asyncio.run(_go())


class _SQLiteDefinerSession:
    """Forward to a real SQLite session, replacing only the Postgres definer."""

    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    def __getattr__(self, name: str) -> Any:
        return getattr(self._session, name)

    async def execute(self, statement: Any, params: dict[str, Any] | None = None) -> Any:
        if str(statement) == "SELECT public.deactivate_break_glass(:caller, :target, false)" and params is not None:
            return await self._session.execute(update(OrgMembership).where(OrgMembership.account_id == params["target"]).values(deactivated_at=datetime.now(UTC)))
        if params is None:
            return await self._session.execute(statement)
        return await self._session.execute(statement, params)


@pytest.fixture
def database(tmp_path: Path) -> Generator[_Database, None, None]:
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'deactivation-team-lock.db'}")
    asyncio.run(_seed(engine))
    yield _Database(engine)
    asyncio.run(engine.dispose())


@pytest.fixture
def config() -> dict[str, Any]:
    return {"settings": _settings(), "plan": _team_plan()}


def _org_admin() -> TenantPrincipal:
    return TenantPrincipal(
        username="admin@example.com",
        organisation_id=ORG_ID,
        account_id=_ADMIN_ID,
        org_role="admin",
    )


def _late_team_membership_insert(session: AsyncSession, org_id: uuid.UUID, *, scim_managed_team: bool) -> None:
    session.add(
        Team(
            id=_LATE_TEAM_ID,
            organisation_id=org_id,
            name="Late",
            account_id=_ADMIN_ID,
            scim_managed=scim_managed_team,
        )
    )
    session.add(
        TeamMembership(
            id=uuid.uuid4(),
            organisation_id=org_id,
            team_id=_LATE_TEAM_ID,
            account_id=_MEMBER_ID,
            role="viewer",
        )
    )


def test_deactivate_route_runs_team_lock_pass_twice_before_advisory_lock(
    database: _Database,
    config: dict[str, Any],
) -> None:
    calls: list[str] = []

    async def _team_guard(*_args: Any, **_kwargs: Any) -> None:
        calls.append("team")

    async def _advisory(*_args: Any, **_kwargs: Any) -> None:
        calls.append("advisory")

    async def _deactivate() -> None:
        async with database.maker() as session:
            await admin_routes.admin_deactivate_user(
                _MEMBER_ID,
                _org_admin(),
                session=session,
                settings=config["settings"],
            )

    with (
        patch.object(admin_routes, "_refuse_scim_managed_team_membership", new=_team_guard),
        patch.object(admin_routes, "assert_not_last_admin", new=_advisory),
        patch.object(admin_routes, "_deactivate_target_membership", new=AsyncMock(return_value="runner")),
        patch("farna.core.scim_managed.resolve_plan_context", new=AsyncMock(return_value=_team_plan())),
    ):
        asyncio.run(_deactivate())

    assert calls == ["team", "team", "advisory"]


def test_late_team_membership_is_locked_by_rerun_before_advisory_lock(
    database: _Database,
    config: dict[str, Any],
) -> None:
    events: list[tuple[str, str, uuid.UUID | None]] = []
    phase = ["pre_guard"]
    guard_calls = 0
    real_guard = admin_routes._refuse_scim_managed_team_membership
    real_admin_team_lock = admin_routes.get_team_for_update
    real_scim_team_lock = scim_managed.get_team_for_update

    async def _record_admin_team_lock(session: Any, team_id: uuid.UUID) -> Any:
        events.append((phase[0], "team_lock", team_id))
        return await real_admin_team_lock(session, team_id)

    async def _record_scim_team_lock(session: Any, team_id: uuid.UUID) -> Any:
        events.append((phase[0], "team_lock", team_id))
        return await real_scim_team_lock(session, team_id)

    async def _team_guard_with_late_membership(
        session: AsyncSession,
        settings: Settings,
        org_id: uuid.UUID,
        account: Account,
    ) -> None:
        nonlocal guard_calls
        guard_calls += 1
        current = f"guard_{guard_calls}"
        phase[0] = current
        events.append((current, "guard_start", None))
        await real_guard(session, settings, org_id, account)
        events.append((current, "guard_end", None))
        if guard_calls == 1:
            _late_team_membership_insert(session, org_id, scim_managed_team=False)
            await session.flush()
            phase[0] = "between_guards"
        else:
            phase[0] = "after_guards"

    async def _advisory(*_args: Any, **_kwargs: Any) -> None:
        events.append(("advisory", "lock", None))

    async def _deactivate() -> None:
        async with database.maker() as session:
            await admin_routes.admin_deactivate_user(
                _MEMBER_ID,
                _org_admin(),
                session=_SQLiteDefinerSession(session),  # type: ignore[arg-type]  # wrapper forwards the real AsyncSession with a SQLite definer stub
                settings=config["settings"],
            )

    with (
        patch.object(admin_routes, "_refuse_scim_managed_team_membership", new=_team_guard_with_late_membership),
        patch.object(admin_routes, "assert_not_last_admin", new=_advisory),
        patch.object(admin_routes, "get_team_for_update", new=_record_admin_team_lock),
        patch.object(scim_managed, "get_team_for_update", new=_record_scim_team_lock),
        patch("farna.core.scim_managed.resolve_plan_context", new=AsyncMock(return_value=_team_plan())),
        patch("farna.core.audit_logger.append_audit_event", new=AsyncMock()),
    ):
        asyncio.run(_deactivate())

    guard_starts = [event for event in events if event[1] == "guard_start"]
    assert len(guard_starts) == 2
    rerun_locks = [event[2] for event in events if event[0] == "guard_2" and event[1] == "team_lock"]
    assert rerun_locks == [_LATE_TEAM_ID, _TEAM_ID]
    advisory_index = events.index(("advisory", "lock", None))
    late_lock_index = events.index(("guard_2", "team_lock", _LATE_TEAM_ID))
    assert late_lock_index < advisory_index
    rerun_end_index = events.index(("guard_2", "guard_end", None))
    assert rerun_end_index == advisory_index - 1
    assert database.member().deactivated_at is not None


def test_late_scim_managed_team_membership_is_refused_by_rerun_before_advisory_lock(
    database: _Database,
    config: dict[str, Any],
) -> None:
    events: list[tuple[str, str, uuid.UUID | None]] = []
    guard_calls = 0
    real_guard = admin_routes._refuse_scim_managed_team_membership
    real_scim_team_lock = scim_managed.get_team_for_update

    async def _record_scim_team_lock(session: Any, team_id: uuid.UUID) -> Any:
        events.append(("guard", "team_lock", team_id))
        return await real_scim_team_lock(session, team_id)

    async def _team_guard_with_late_membership(
        session: AsyncSession,
        settings: Settings,
        org_id: uuid.UUID,
        account: Account,
    ) -> None:
        nonlocal guard_calls
        guard_calls += 1
        await real_guard(session, settings, org_id, account)
        if guard_calls == 1:
            _late_team_membership_insert(session, org_id, scim_managed_team=True)
            await session.flush()

    async def _deactivate() -> None:
        async with database.maker() as session:
            await admin_routes.admin_deactivate_user(
                _MEMBER_ID,
                _org_admin(),
                session=session,
                settings=config["settings"],
            )

    with (
        patch.object(admin_routes, "_refuse_scim_managed_team_membership", new=_team_guard_with_late_membership),
        patch.object(admin_routes, "assert_not_last_admin", new=AsyncMock()) as advisory,
        patch.object(scim_managed, "get_team_for_update", new=_record_scim_team_lock),
        patch("farna.core.scim_managed.resolve_plan_context", new=AsyncMock(return_value=_team_plan())),
        pytest.raises(HTTPException) as refused,
    ):
        asyncio.run(_deactivate())

    assert refused.value.status_code == 409
    assert refused.value.detail == SCIM_MANAGED_TEAM_MEMBERSHIP_DETAIL
    assert guard_calls == 2
    advisory.assert_not_awaited()
    locked_team_ids = [event[2] for event in events if event[1] == "team_lock"]
    assert _LATE_TEAM_ID in locked_team_ids
    assert _TEAM_ID in locked_team_ids
    assert database.member().deactivated_at is None
    assert database.count_team_memberships() == 1
