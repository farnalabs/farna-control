"""FAR-2987: organisation creation must isolate a failing Bundled Runner seed.

``create_organisation`` seeds the Bundled Runner profile for a new org. Before
this change it called ``seed_bundled_runner_profile`` directly inside a broad
``except``: on PostgreSQL the failed INSERT aborts the surrounding transaction,
so the caller's commit fails and the organisation creation is lost — swallowing
the exception in Python does NOT make the transaction usable again.

The shared ``seed_bundled_runner_profile_guarded`` helper wraps the insert in a
SAVEPOINT (``begin_nested``), so a failure rolls back only the seed and the
organisation can still commit. These tests pin both halves:

* the org-creation path delegates to the guarded helper, and
* a real session actually enters a savepoint around the failing seed, after
  which the organisation is still committed.
"""

from __future__ import annotations

import logging
import uuid
from collections.abc import AsyncGenerator
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from farna.db.crud.organisation import create_organisation
from farna.db.models.base import Base
from farna.db.models.organisation import Organisation
from farna.db.models.workspace import Workspace


async def test_create_organisation_delegates_the_runner_seed_to_the_guarded_helper(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The org-creation path must call the guarded helper, never the raw seed."""
    session = AsyncMock()
    session.add = MagicMock()  # sync call — not awaitable
    created_by = uuid.uuid4()

    guarded = AsyncMock()
    monkeypatch.setattr("farna.db.crud.organisation._seed_evidence_redaction_catch_all", AsyncMock())
    monkeypatch.setattr("farna.db.crud.organisation.seed_system_schemas", AsyncMock())
    monkeypatch.setattr("farna.db.crud.organisation.seed_bundled_runner_profile_guarded", guarded)

    org = await create_organisation(session, name="Fresh Org", slug="fresh-org", created_by=created_by)

    guarded.assert_awaited_once_with(
        session,
        org.id,
        created_by,
        log_key="seed.bundled_runner_profile_failed_for_new_org",
    )


@pytest.fixture
async def maker(tmp_path: Path) -> AsyncGenerator[async_sessionmaker[AsyncSession], None]:
    """A real SQLite session factory carrying just the ``organisations`` table."""
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'org-seed-isolation.db'}")
    try:
        async with engine.begin() as conn:
            await conn.run_sync(lambda sync_conn: Base.metadata.create_all(sync_conn, tables=[Organisation.__table__, Workspace.__table__]))
        yield async_sessionmaker(engine, expire_on_commit=False)
    finally:
        await engine.dispose()


async def test_create_organisation_survives_a_failed_runner_profile_seed(
    maker: async_sessionmaker[AsyncSession],
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A failing seed is rolled back to its savepoint; the org still commits."""
    entered_savepoints: list[Any] = []
    original_begin_nested = AsyncSession.begin_nested

    def spy_begin_nested(self: AsyncSession) -> Any:
        entered_savepoints.append(self)
        return original_begin_nested(self)

    monkeypatch.setattr(AsyncSession, "begin_nested", spy_begin_nested)
    monkeypatch.setattr("farna.db.crud.organisation._seed_evidence_redaction_catch_all", AsyncMock())
    monkeypatch.setattr("farna.db.crud.organisation.seed_system_schemas", AsyncMock())
    monkeypatch.setattr(
        "farna.db.seed.seed_bundled_runner_profile",
        AsyncMock(side_effect=RuntimeError("runner seed failed")),
    )

    created_by = uuid.uuid4()
    with caplog.at_level(logging.WARNING, logger="farna.db.seed"):
        async with maker() as session, session.begin():
            org = await create_organisation(session, name="Isolated Org", slug="isolated-org", created_by=created_by)
            org_id = org.id
        # The outer transaction must be able to COMMIT after the seed failure.

    assert entered_savepoints, "the guarded seed must wrap the profile seed in a SAVEPOINT"
    assert any("bundled_runner_profile_failed_for_new_org" in record.getMessage() for record in caplog.records)

    async with maker() as check:
        persisted = (await check.execute(select(Organisation).where(Organisation.id == org_id))).scalar_one_or_none()

    assert persisted is not None
    assert persisted.slug == "isolated-org"
    assert persisted.created_by == created_by
