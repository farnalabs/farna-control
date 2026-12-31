"""Category-definition deletion and tenancy tests.

Node categories are org-scoped definitions. Deletion is governed by the
category row's own org scope; a legacy ``node_category_id`` left in pipeline
graph JSON no longer blocks it.
"""

import uuid
from collections.abc import AsyncGenerator
from datetime import UTC, datetime

import pytest
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker, create_async_engine

from farna.db.crud.node_category import (
    delete_node_category,
    get_node_category,
    soft_delete_node_category,
)
from farna.db.models.base import Base
from farna.db.models.node_category import NodeCategory
from farna.db.models.pipeline import Pipeline

_ORG_A = uuid.UUID("00000000-0000-0000-0000-00000000000a")
_ORG_B = uuid.UUID("00000000-0000-0000-0000-00000000000b")
_ACCOUNT = uuid.UUID("00000000-0000-0000-0000-0000000000a1")

_TABLES = {"node_categories", "pipelines"}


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


async def _seed_pipeline(
    session: AsyncSession,
    *,
    name: str,
    nodes: list[object],
    org_id: uuid.UUID = _ORG_A,
    deleted: bool = False,
) -> Pipeline:
    pipeline = Pipeline(
        organisation_id=org_id,
        name=name,
        account_id=_ACCOUNT,
        graph_nodes_json=nodes,
        deleted_at=datetime.now(UTC) if deleted else None,
        workspace_id=uuid.uuid4(),
    )
    session.add(pipeline)
    await session.flush()
    return pipeline


async def test_category_definition_is_org_scoped(session: AsyncSession) -> None:
    category = await _seed_category(session)

    assert await get_node_category(session, category.id, org_id=_ORG_A) is category
    assert await get_node_category(session, category.id, org_id=_ORG_B) is None


async def test_soft_delete_succeeds_with_legacy_pipeline_reference(session: AsyncSession) -> None:
    category = await _seed_category(session)
    pipeline = await _seed_pipeline(
        session,
        name="legacy reference",
        nodes=[{"id": "n1", "type": "agent", "node_category_id": str(category.id)}],
    )

    deleted = await soft_delete_node_category(session, category.id, org_id=_ORG_A)

    assert deleted is category
    assert await get_node_category(session, category.id, org_id=_ORG_A) is None
    assert await session.get(Pipeline, pipeline.id) is not None


async def test_soft_delete_ignores_malformed_legacy_graph_nodes(session: AsyncSession) -> None:
    category = await _seed_category(session)
    await _seed_pipeline(
        session,
        name="malformed nodes",
        nodes=[{"id": "n1"}, "not-a-dict", None, {"node_category_id": 12345}],
    )

    deleted = await soft_delete_node_category(session, category.id, org_id=_ORG_A)

    assert deleted is category


async def test_soft_delete_ignores_soft_deleted_pipeline_reference(session: AsyncSession) -> None:
    category = await _seed_category(session)
    await _seed_pipeline(
        session,
        name="archived pipeline",
        deleted=True,
        nodes=[{"id": "n1", "type": "agent", "node_category_id": str(category.id)}],
    )

    deleted = await soft_delete_node_category(session, category.id, org_id=_ORG_A)

    assert deleted is category


async def test_soft_delete_ignores_other_org_pipeline_reference(session: AsyncSession) -> None:
    category = await _seed_category(session)
    await _seed_pipeline(
        session,
        name="other org pipeline",
        org_id=_ORG_B,
        nodes=[{"id": "n1", "type": "agent", "node_category_id": str(category.id)}],
    )

    deleted = await soft_delete_node_category(session, category.id, org_id=_ORG_A)

    assert deleted is category


async def test_legacy_reference_to_other_category_does_not_block_delete(session: AsyncSession) -> None:
    category = await _seed_category(session)
    other = await _seed_category(session, name="Other Category")
    pipeline = await _seed_pipeline(
        session,
        name="uses other category",
        nodes=[{"id": "n1", "type": "agent", "node_category_id": str(other.id)}],
    )

    deleted = await soft_delete_node_category(session, category.id, org_id=_ORG_A)

    assert deleted is category
    assert await get_node_category(session, other.id, org_id=_ORG_A) is other
    assert await session.get(Pipeline, pipeline.id) is not None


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
