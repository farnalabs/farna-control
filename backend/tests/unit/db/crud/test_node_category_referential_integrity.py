"""Category-definition deletion and tenancy tests.

Node categories are org-scoped definitions. They no longer have a per-node
``node_category_id`` reference, so deletion is governed by the category row's
own org scope rather than by scanning pipeline graph JSON.
"""

import uuid
from collections.abc import AsyncGenerator

import pytest
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker, create_async_engine

from farna.db.crud.node_category import (
    delete_node_category,
    get_node_category,
    soft_delete_node_category,
)
from farna.db.models.base import Base
from farna.db.models.node_category import NodeCategory

_ORG_A = uuid.UUID("00000000-0000-0000-0000-00000000000a")
_ORG_B = uuid.UUID("00000000-0000-0000-0000-00000000000b")
_ACCOUNT = uuid.UUID("00000000-0000-0000-0000-0000000000a1")

_TABLES = {"node_categories"}


@pytest.fixture
async def engine() -> AsyncGenerator[AsyncEngine, None]:
    eng = create_async_engine("sqlite+aiosqlite://", echo=False)
    async with eng.begin() as conn:
        tables = [t for t in Base.metadata.sorted_tables if t.name in _TABLES]
        await conn.run_sync(lambda sync_conn: Base.metadata.create_all(sync_conn, tables=tables))
        await conn.exec_driver_sql("PRAGMA foreign_keys = OFF")
    yield eng
    await eng.dispose()


@pytest.fixture
async def session(engine: AsyncEngine) -> AsyncGenerator[AsyncSession, None]:
    maker = async_sessionmaker(engine, expire_on_commit=False)
    async with maker() as s:
        yield s


async def _seed_category(
    session: AsyncSession,
    *,
    org_id: uuid.UUID = _ORG_A,
    name: str = "LLM Call",
) -> NodeCategory:
    category = NodeCategory(organisation_id=org_id, name=name, account_id=_ACCOUNT)
    session.add(category)
    await session.flush()
    return category


async def test_category_definition_is_org_scoped(session: AsyncSession) -> None:
    category = await _seed_category(session)

    assert await get_node_category(session, category.id, org_id=_ORG_A) is category
    assert await get_node_category(session, category.id, org_id=_ORG_B) is None


async def test_soft_delete_deletes_unreferenced_definition(session: AsyncSession) -> None:
    category = await _seed_category(session)

    deleted = await soft_delete_node_category(session, category.id, org_id=_ORG_A)

    assert deleted is category
    assert await get_node_category(session, category.id, org_id=_ORG_A) is None


async def test_soft_delete_is_org_scoped(session: AsyncSession) -> None:
    category = await _seed_category(session)

    assert await soft_delete_node_category(session, category.id, org_id=_ORG_B) is None
    assert await get_node_category(session, category.id, org_id=_ORG_A) is category


async def test_hard_delete_is_org_scoped(session: AsyncSession) -> None:
    category = await _seed_category(session)

    assert await delete_node_category(session, category.id, org_id=_ORG_B) is False
    assert await delete_node_category(session, category.id, org_id=_ORG_A) is True
    assert await get_node_category(session, category.id, org_id=_ORG_A) is None
