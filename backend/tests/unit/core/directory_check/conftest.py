"""A SQLite organisation with one linked team for the runner and route tests."""

from __future__ import annotations

import asyncio
import uuid
from collections.abc import AsyncGenerator, Callable, Coroutine, Generator
from pathlib import Path
from typing import Any

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker, create_async_engine

from farna.db.models.account import Account
from farna.db.models.base import Base
from farna.db.models.directory_check import DirectoryCheckRun, DirectoryConnection, DirectoryGroupLink
from farna.db.models.org_membership import OrgMembership
from farna.db.models.organisation import Organisation
from farna.db.models.team import Team
from farna.db.models.team_membership import TeamMembership

ORG_ID = uuid.UUID(int=0xA)
ADMIN_ID = uuid.UUID(int=0xA1)
MEMBER_ID = uuid.UUID(int=0xA2)
TEAM_ID = uuid.UUID(int=0xA3)

_TABLES = [model.__table__ for model in (Organisation, Account, OrgMembership, Team, TeamMembership, DirectoryConnection, DirectoryGroupLink, DirectoryCheckRun)]


async def _seed(engine: AsyncEngine) -> None:
    async with engine.begin() as conn:
        await conn.run_sync(lambda sync_conn: Base.metadata.create_all(sync_conn, tables=_TABLES))
    async with async_sessionmaker(engine)() as session, session.begin():
        session.add(Organisation(id=ORG_ID, name="Org", slug="org"))
        for account_id, email in ((ADMIN_ID, "admin@x.io"), (MEMBER_ID, "member@x.io")):
            session.add(Account(id=account_id, email=email, display_name=email, kind="human", auth_provider="local", preferences={}, active=True, is_break_glass=False, is_system_admin=False))
        session.add(OrgMembership(organisation_id=ORG_ID, account_id=ADMIN_ID, role="admin"))
        session.add(OrgMembership(organisation_id=ORG_ID, account_id=MEMBER_ID, role="runner", scim_external_id="u-member"))
        session.add(Team(id=TEAM_ID, organisation_id=ORG_ID, name="Platform", account_id=ADMIN_ID))
        session.add(TeamMembership(organisation_id=ORG_ID, team_id=TEAM_ID, account_id=MEMBER_ID))


class Database:
    def __init__(self, engine: AsyncEngine) -> None:
        self.maker = async_sessionmaker(engine, expire_on_commit=False, autobegin=False)

    async def session(self) -> AsyncGenerator[AsyncSession, None]:
        async with self.maker() as session:
            yield session

    def run(self, work: Callable[[AsyncSession], Coroutine[Any, Any, Any]]) -> Any:
        async def _go() -> Any:
            async with self.maker() as session, session.begin():
                return await work(session)

        return asyncio.run(_go())

    def add(self, *rows: Any) -> None:
        async def _add(session: AsyncSession) -> None:
            session.add_all(rows)

        self.run(_add)

    def all(self, model: Any) -> list[Any]:
        async def _read(session: AsyncSession) -> list[Any]:
            return list((await session.execute(select(model))).scalars().all())

        return self.run(_read)


@pytest.fixture
def database(tmp_path: Path) -> Generator[Database, None, None]:
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'directory.db'}")
    asyncio.run(_seed(engine))
    yield Database(engine)
    asyncio.run(engine.dispose())
