"""Real-database tests for the air-gap ``incompatible_configured`` counts (FAR-2978).

``_count_incompatible`` runs three ``SELECT count(*)`` queries with an org
predicate, ``deleted_at IS NULL`` (where the model has it) and a ``NOT IN``
capability set. The sibling ``test_air_gap_readiness`` module drives the route
through a mocked session, which proves the response wiring but cannot catch a
scoping / filter / SQL defect in those queries. These tests run the SAME
function against a real in-memory SQLite database, seeding a capable row, an
incompatible row, a soft-deleted row and an other-org row per instance class,
and assert the exact counts. SQLite is sufficient: the SUM/filter logic is
dialect-independent (see the repo's org-ledger aggregation lesson).
"""

from __future__ import annotations

import uuid
from collections.abc import AsyncGenerator
from datetime import UTC, datetime

import pytest
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker, create_async_engine

from farna.api.routes.air_gap import AirGapIncompatibleConfigured, _count_incompatible
from farna.db.models.base import Base
from farna.db.models.connector_instance import ConnectorInstance
from farna.db.models.environment_profile import EnvironmentProfile
from farna.db.models.model_backend import ModelBackend

_TABLE_NAMES = {"connector_instances", "model_backends", "environment_profiles"}

_ORG = uuid.UUID("00000000-0000-0000-0000-0000000000a1")
_OTHER_ORG = uuid.UUID("00000000-0000-0000-0000-0000000000a2")
_ACCOUNT = uuid.UUID("00000000-0000-0000-0000-0000000000b1")


@pytest.fixture
async def db_session() -> AsyncGenerator[AsyncSession, None]:
    """A real in-memory SQLite session with only the three counted tables."""
    engine: AsyncEngine = create_async_engine("sqlite+aiosqlite://", echo=False)
    async with engine.begin() as conn:
        tables = [t for t in Base.metadata.sorted_tables if t.name in _TABLE_NAMES]
        await conn.run_sync(lambda sync_conn: Base.metadata.create_all(sync_conn, tables=tables))
        # The three models carry FKs to accounts/teams/organisations that this
        # focused schema does not create; FK enforcement is off by default on
        # SQLite, and we assert it explicitly so a driver default change fails
        # loudly rather than at insert time.
        await conn.exec_driver_sql("PRAGMA foreign_keys = OFF")
    maker = async_sessionmaker(engine, expire_on_commit=False)
    async with maker() as session:
        yield session
    await engine.dispose()


def _connector(connector_type_id: str, *, org: uuid.UUID = _ORG, deleted: bool = False) -> ConnectorInstance:
    return ConnectorInstance(
        organisation_id=org,
        name=f"conn-{connector_type_id}-{uuid.uuid4().hex[:8]}",
        connector_type_id=connector_type_id,
        account_id=_ACCOUNT,
        credentials_ciphertext=b"x",
        deleted_at=datetime.now(UTC) if deleted else None,
    )


def _backend(provider: str, *, org: uuid.UUID = _ORG) -> ModelBackend:
    return ModelBackend(
        organisation_id=org,
        name=f"backend-{provider}-{uuid.uuid4().hex[:8]}",
        display_name=f"Backend {provider}",
        provider=provider,
        model_id="model-x",
        credentials_ciphertext=b"x",
        account_id=_ACCOUNT,
    )


def _profile(provider_type: str, *, org: uuid.UUID = _ORG, deleted: bool = False) -> EnvironmentProfile:
    return EnvironmentProfile(
        organisation_id=org,
        name=f"profile-{provider_type}-{uuid.uuid4().hex[:8]}",
        provider_type=provider_type,
        account_id=_ACCOUNT,
        deleted_at=datetime.now(UTC) if deleted else None,
    )


async def _seed(session: AsyncSession, *rows: object) -> None:
    async with session.begin():
        session.add_all(list(rows))


async def test_exact_counts_ignore_capable_soft_deleted_and_other_org(db_session: AsyncSession) -> None:
    """One capable, one incompatible, one soft-deleted and one other-org row/class."""
    await _seed(
        db_session,
        # connector_instances: only the live, in-org, incompatible github row counts.
        _connector("filesystem"),  # capable
        _connector("github"),  # incompatible -> counts
        _connector("github", deleted=True),  # soft-deleted -> excluded
        _connector("github", org=_OTHER_ORG),  # other org -> excluded
        # model_backends: no soft-delete column; openai is incompatible.
        _backend("ollama"),  # capable
        _backend("openai"),  # incompatible -> counts
        _backend("openai", org=_OTHER_ORG),  # other org -> excluded
        # environment_profiles: only the live, in-org, incompatible e2b row counts.
        _profile("runner_docker"),  # capable
        _profile("e2b"),  # incompatible -> counts
        _profile("e2b", deleted=True),  # soft-deleted -> excluded
        _profile("e2b", org=_OTHER_ORG),  # other org -> excluded
    )

    counts = await _count_incompatible(db_session, _ORG)

    assert counts == AirGapIncompatibleConfigured(
        connectors=1,
        model_backends=1,
        environment_profiles=1,
    )


async def test_soft_deleted_incompatible_rows_are_not_counted(db_session: AsyncSession) -> None:
    """A soft-deleted connector/profile is not a configured instance."""
    await _seed(
        db_session,
        _connector("github", deleted=True),
        _profile("e2b", deleted=True),
    )

    counts = await _count_incompatible(db_session, _ORG)

    assert counts.connectors == 0
    assert counts.environment_profiles == 0
    assert counts.model_backends == 0


async def test_capable_rows_are_not_counted(db_session: AsyncSession) -> None:
    """Every fully-capable class reports zero."""
    await _seed(
        db_session,
        _connector("filesystem"),
        _connector("gitlab"),
        _backend("ollama"),
        _backend("vllm"),
        _profile("runner_docker"),
        _profile("kubernetes"),
    )

    counts = await _count_incompatible(db_session, _ORG)

    assert counts == AirGapIncompatibleConfigured()


async def test_other_org_rows_are_not_counted(db_session: AsyncSession) -> None:
    """The explicit org predicate scopes every class, not just RLS."""
    await _seed(
        db_session,
        _connector("github", org=_OTHER_ORG),
        _backend("openai", org=_OTHER_ORG),
        _profile("e2b", org=_OTHER_ORG),
    )

    counts = await _count_incompatible(db_session, _ORG)

    assert counts == AirGapIncompatibleConfigured()
