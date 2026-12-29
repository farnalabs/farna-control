"""FAR-3570: real snapshot persistence of the pipeline onboarding_job policy.

Drives ``create_snapshot_from_live_graph`` against a real in-memory SQLite
pipeline row (no injected snapshot config on a MagicMock) and validates the
resulting snapshot through ``GraphValidator.validate_for_run``.
"""

from __future__ import annotations

import uuid
from collections.abc import AsyncGenerator
from typing import Any
from unittest.mock import MagicMock, patch

import pytest
from sqlalchemy.ext.asyncio import AsyncEngine, async_sessionmaker, create_async_engine
from sqlalchemy.pool import StaticPool

from farna.core.graph_validator import GraphValidator
from farna.db.crud.pipeline_snapshot import create_snapshot_from_live_graph
from farna.db.models.base import Base
from farna.db.models.organisation import Organisation
from farna.db.models.pipeline import Pipeline

_ORG_ID = uuid.UUID("00000000-0000-0000-0000-000000000101")
_PIPELINE_ID = uuid.UUID("00000000-0000-0000-0000-000000000102")
_NODE_ID = uuid.UUID("00000000-0000-0000-0000-000000000103")

_TABLE_NAMES = {
    "accounts",
    "agents",
    "audit_chain_heads",
    "audit_events",
    "checks",
    "connector_instances",
    "organisations",
    "org_memberships",
    "pipeline_edges",
    "pipeline_snapshots",
    "pipelines",
    "policy_gates",
    "schemas",
    "snapshot_schema_pins",
}

_VALID_POLICY: dict[str, Any] = {
    "onboarding_job": {
        "job": "review-a-pr",
        "credential_scopes": ["pr.review"],
    }
}
_OVER_SCOPED_POLICY: dict[str, Any] = {
    "onboarding_job": {
        "job": "review-a-pr",
        "credential_scopes": ["pr.review", "push"],
    }
}


@pytest.fixture
async def engine() -> AsyncGenerator[AsyncEngine, None]:
    eng = create_async_engine(
        "sqlite+aiosqlite://",
        poolclass=StaticPool,
        connect_args={"check_same_thread": False},
        echo=False,
    )
    async with eng.begin() as conn:
        tables = [table for table in Base.metadata.sorted_tables if table.name in _TABLE_NAMES]
        await conn.run_sync(lambda sync_conn: Base.metadata.create_all(sync_conn, tables=tables))
        await conn.exec_driver_sql("PRAGMA foreign_keys = OFF")
    yield eng
    await eng.dispose()


def _patch_snapshot_locks():
    async def _acquire(*_args: Any, **_kwargs: Any) -> MagicMock:
        return MagicMock()

    async def _release(*_args: Any, **_kwargs: Any) -> None:
        return None

    return (
        patch("farna.db.crud.pipeline_snapshot._acquire_snapshot_lock", _acquire),
        patch("farna.db.crud.pipeline_snapshot._release_snapshot_lock", _release),
    )


async def _seed_pipeline(engine: AsyncEngine, config_json: dict[str, Any] | None = None) -> None:
    maker = async_sessionmaker(engine, expire_on_commit=False)
    async with maker() as session, session.begin():
        session.add(Organisation(id=_ORG_ID, name="Onboarding Org", slug="onboarding-org"))
        await session.flush()
        pipeline_kwargs: dict[str, Any] = {
            "id": _PIPELINE_ID,
            "organisation_id": _ORG_ID,
            "name": "Onboarding pipeline",
            "account_id": uuid.uuid4(),
            "visibility": "org",
            "graph_nodes_json": [{"id": str(_NODE_ID), "node_type": "manual", "output_schema_json": {"type": "object"}}],
            "workspace_id": uuid.uuid4(),
        }
        if config_json is not None:
            pipeline_kwargs["config_json"] = config_json
        session.add(Pipeline(**pipeline_kwargs))


async def _create_and_validate(engine: AsyncEngine) -> tuple[Any, Any]:
    maker = async_sessionmaker(engine, expire_on_commit=False)
    lock_patch, release_patch = _patch_snapshot_locks()
    with lock_patch, release_patch:
        async with maker() as session, session.begin():
            snapshot = await create_snapshot_from_live_graph(session, pipeline_id=_PIPELINE_ID)
    assert snapshot is not None
    async with maker() as session:
        result = await GraphValidator().validate_for_run(snapshot, {}, session)
    return snapshot, result


async def test_real_snapshot_freezes_over_scoped_policy_and_blocks_run(engine: AsyncEngine) -> None:
    await _seed_pipeline(engine, config_json=dict(_OVER_SCOPED_POLICY))
    snapshot, result = await _create_and_validate(engine)
    assert snapshot.config_json == _OVER_SCOPED_POLICY
    assert any(issue.code == "ONBOARDING_JOB_POLICY_INVALID" for issue in result.issues)


async def test_real_snapshot_freezes_policy_at_creation_not_live_row(engine: AsyncEngine) -> None:
    await _seed_pipeline(engine, config_json=dict(_VALID_POLICY))
    lock_patch, release_patch = _patch_snapshot_locks()
    with lock_patch, release_patch:
        async with async_sessionmaker(engine, expire_on_commit=False)() as session, session.begin():
            snapshot = await create_snapshot_from_live_graph(session, pipeline_id=_PIPELINE_ID)
    assert snapshot is not None
    assert snapshot.config_json == _VALID_POLICY

    async with async_sessionmaker(engine, expire_on_commit=False)() as session, session.begin():
        row = await session.get(Pipeline, _PIPELINE_ID)
        assert row is not None
        row.config_json = dict(_OVER_SCOPED_POLICY)

    async with async_sessionmaker(engine, expire_on_commit=False)() as session:
        result = await GraphValidator().validate_for_run(snapshot, {}, session)
    assert not any(issue.code == "ONBOARDING_JOB_POLICY_INVALID" for issue in result.issues)


async def test_real_snapshot_without_policy_has_empty_config(engine: AsyncEngine) -> None:
    await _seed_pipeline(engine)
    snapshot, result = await _create_and_validate(engine)
    assert isinstance(snapshot.config_json, dict)
    assert not snapshot.config_json
    assert not any(issue.code == "ONBOARDING_JOB_POLICY_INVALID" for issue in result.issues)


async def test_snapshot_creation_queries_empty_guardrail_and_policy_gate_sets(engine: AsyncEngine) -> None:
    """The snapshot path still runs its pin loads successfully with no rows."""
    await _seed_pipeline(engine, config_json=dict(_VALID_POLICY))
    snapshot, _result = await _create_and_validate(engine)
    assert snapshot.guardrail_pins_json is None
    assert isinstance(snapshot.policy_gate_pins_json, list)
    assert not snapshot.policy_gate_pins_json
