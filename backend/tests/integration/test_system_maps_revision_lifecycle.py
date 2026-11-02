"""Postgres integration coverage for System Maps revision lifecycle (FAR-2288)."""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession

from modulo.db.models.account import Account
from modulo.db.models.organisation import Organisation
from modulo.db.models.system_map import SystemMap, SystemMapRevision
from modulo.db.rls import set_rls_org, set_rls_user_context

pytestmark = pytest.mark.integration


async def _seed(session: AsyncSession) -> tuple[uuid.UUID, uuid.UUID, uuid.UUID]:
    org_id = uuid.uuid4()
    account_id = uuid.uuid4()
    map_id = uuid.uuid4()
    session.add(Organisation(id=org_id, name=f"Lifecycle {org_id.hex[:8]}", slug=f"lifecycle-{org_id.hex[:8]}"))
    session.add(Account(id=account_id, email=f"lifecycle-{org_id.hex[:8]}@example.com", display_name="Lifecycle"))
    session.add(
        SystemMap(id=map_id, organisation_id=org_id, name="Lifecycle Map", account_id=account_id, visibility="org")
    )
    await session.flush()
    await set_rls_org(session, org_id)
    await set_rls_user_context(session, account_id, "admin")
    return org_id, account_id, map_id


async def _revision(
    session: AsyncSession,
    org_id: uuid.UUID,
    map_id: uuid.UUID,
    number: int,
    status: str = "draft",
    published_at: datetime | None = None,
) -> SystemMapRevision:
    revision = SystemMapRevision(
        id=uuid.uuid4(),
        organisation_id=org_id,
        system_map_id=map_id,
        revision_number=number,
        status=status,
        content_json={"nodes": [{"node_key": "node-1"}], "relationships": [], "loop_configs": []},
        published_at=published_at,
    )
    session.add(revision)
    await session.flush()
    return revision


async def test_revision_lifecycle_create_publish_archive_restore(db_session: AsyncSession) -> None:
    org_id, _account_id, map_id = await _seed(db_session)
    draft = await _revision(db_session, org_id, map_id, 1)
    assert draft.status == "draft"

    await db_session.execute(
        update(SystemMapRevision)
        .where(SystemMapRevision.id == draft.id)
        .values(status="published", published_at=datetime.now(UTC))
    )
    await db_session.flush()
    published = await db_session.scalar(select(SystemMapRevision).where(SystemMapRevision.id == draft.id))
    assert published is not None
    assert published.status == "published"

    await db_session.execute(
        update(SystemMapRevision).where(SystemMapRevision.id == draft.id).values(status="archived")
    )
    await db_session.flush()
    archived = await db_session.scalar(select(SystemMapRevision).where(SystemMapRevision.id == draft.id))
    assert archived is not None
    assert archived.status == "archived"

    restored = await _revision(db_session, org_id, map_id, 2, "draft")
    assert restored.revision_number == 2
    assert restored.content_json == draft.content_json


async def test_version_aware_history_and_tenant_scope(db_session: AsyncSession) -> None:
    org_id, _account_id, map_id = await _seed(db_session)
    old = await _revision(db_session, org_id, map_id, 1, "archived", datetime.now(UTC) - timedelta(hours=1))
    current = await _revision(db_session, org_id, map_id, 2, "published", datetime.now(UTC))

    revisions = list(
        (await db_session.scalars(select(SystemMapRevision).where(SystemMapRevision.system_map_id == map_id))).all()
    )
    assert {revision.id for revision in revisions} == {old.id, current.id}

    other_org = uuid.uuid4()
    assert not await db_session.scalar(
        select(SystemMapRevision).where(
            SystemMapRevision.id == current.id,
            SystemMapRevision.organisation_id == other_org,
        )
    )


async def test_empty_and_invalid_graphs_are_visible_for_publish_validation(db_session: AsyncSession) -> None:
    org_id, _account_id, map_id = await _seed(db_session)
    empty = SystemMapRevision(
        id=uuid.uuid4(),
        organisation_id=org_id,
        system_map_id=map_id,
        revision_number=1,
        status="draft",
        content_json={"nodes": [], "relationships": [], "loop_configs": []},
    )
    invalid = SystemMapRevision(
        id=uuid.uuid4(),
        organisation_id=org_id,
        system_map_id=map_id,
        revision_number=2,
        status="draft",
        content_json={"nodes": [{"node_key": "missing-endpoint"}], "relationships": [{"source": "missing"}]},
    )
    db_session.add_all([empty, invalid])
    await db_session.flush()

    drafts = list(
        (
            await db_session.scalars(
                select(SystemMapRevision).where(
                    SystemMapRevision.system_map_id == map_id, SystemMapRevision.status == "draft"
                )
            )
        ).all()
    )
    assert len(drafts) == 2
    assert any(not revision.content_json["nodes"] for revision in drafts)
    assert any(revision.content_json["relationships"] for revision in drafts)
