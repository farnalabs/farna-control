"""FAR-3694: HITL gate revision and coalescing against real Postgres.

Exercises the snapshot-governance join in ``_resolve_gate_revision``, the real
Postgres candidate query in ``evaluate_gate_coalescing`` and the resume
validation in ``_validate_approved_revision`` with two distinct snapshot rows
carrying identical governance content.
"""

from __future__ import annotations

import json
import uuid
from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine, async_sessionmaker

from farna.core.hitl_manager import HITLManager
from farna.core.hitl_manager.gate_coalescing import evaluate_gate_coalescing
from farna.core.hitl_manager.revision import revision_for_snapshot
from farna.core.pipeline_engine.node_hitl import ApprovalRevisionStaleError, _validate_approved_revision
from farna.db.crud.run import COALESCE_KEY_FIELD
from farna.db.models.pipeline_snapshot import PipelineSnapshot
from farna.db.rls import set_rls_org
from tests.integration.test_org_sandbox_capacity import _seed_org_account, _seed_pipeline

pytestmark = [
    pytest.mark.integration,
    pytest.mark.xdist_group(name="hitl_gate_coalescing"),
]

_GRAPH_BASE = {"nodes": [{"id": "n1", "agent_prompt": "base"}], "edges": []}
_GRAPH_CHANGED = {"nodes": [{"id": "n1", "agent_prompt": "changed"}], "edges": []}
_REVIEW_ID = "gate_review_1"
_COALESCE_KEY = "github:farnalabs/modulo:pr:42"


async def _seed_snapshot_row(
    engine: AsyncEngine,
    org_id: uuid.UUID,
    pipeline_id: uuid.UUID,
    *,
    version: int,
    graph: dict,
) -> uuid.UUID:
    snapshot_id = uuid.uuid4()
    async with engine.connect() as conn, conn.begin():
        await conn.execute(
            text(
                "INSERT INTO pipeline_snapshots (id, pipeline_id, organisation_id, "
                "snapshot_version, graph_json, connector_bindings_json, "
                "schema_pins_json, prompt_pins_json, model_backend_pins_json, "
                "run_context_defaults, config_json, default_autonomy_level, max_autonomy_level) "
                "VALUES (:id, :pid, :oid, :ver, CAST(:graph AS json), '[]'::json, "
                "'[]'::json, '[]'::json, '[]'::json, '{}'::json, '{}'::json, "
                "'manual_approval', 'manual_approval')"
            ),
            {
                "id": str(snapshot_id),
                "pid": str(pipeline_id),
                "oid": str(org_id),
                "ver": version,
                "graph": json.dumps(graph),
            },
        )
    return snapshot_id


async def _seed_run_row(
    engine: AsyncEngine,
    org_id: uuid.UUID,
    pipeline_id: uuid.UUID,
    snapshot_id: uuid.UUID,
    *,
    input_hash: str,
    run_number: int,
) -> uuid.UUID:
    run_id = uuid.uuid4()
    payload = {"input": "value", COALESCE_KEY_FIELD: _COALESCE_KEY}
    async with engine.connect() as conn, conn.begin():
        await conn.execute(
            text("INSERT INTO runs (id, organisation_id, pipeline_id, snapshot_id, trigger_type, input_hash, input_payload, langgraph_thread_id, run_number, status) VALUES (:id, :oid, :pid, :sid, 'manual', :ih, CAST(:payload AS json), :thread, :rn, 'awaiting_human')"),
            {
                "id": str(run_id),
                "oid": str(org_id),
                "pid": str(pipeline_id),
                "sid": str(snapshot_id),
                "ih": input_hash,
                "payload": json.dumps(payload),
                "thread": f"{org_id}:{run_id}",
                "rn": run_number,
            },
        )
    return run_id


async def _seed_claim_row(
    engine: AsyncEngine,
    org_id: uuid.UUID,
    pipeline_id: uuid.UUID,
    run_id: uuid.UUID,
    revision: str,
) -> uuid.UUID:
    claim_id = uuid.uuid4()
    async with engine.connect() as conn, conn.begin():
        await conn.execute(
            text("INSERT INTO hitl_claims (id, organisation_id, run_id, review_id, pipeline_id, expires_at, revision) VALUES (:id, :oid, :rid, :rev_id, :pid, :exp, :revision)"),
            {
                "id": str(claim_id),
                "oid": str(org_id),
                "rid": str(run_id),
                "rev_id": _REVIEW_ID,
                "pid": str(pipeline_id),
                "exp": datetime.now(UTC) + timedelta(hours=1),
                "revision": revision,
            },
        )
    return claim_id


async def _setup(
    db_engine: AsyncEngine,
    label: str,
) -> tuple[uuid.UUID, uuid.UUID, uuid.UUID, uuid.UUID, uuid.UUID]:
    org_id, user_id = await _seed_org_account(db_engine, label, cap=None)
    pipeline_id = await _seed_pipeline(db_engine, org_id, f"Pipe{label}", user_id)
    snapshot_a = await _seed_snapshot_row(db_engine, org_id, pipeline_id, version=1, graph=_GRAPH_BASE)
    snapshot_b = await _seed_snapshot_row(db_engine, org_id, pipeline_id, version=2, graph=_GRAPH_BASE)
    input_hash = "a" * 64
    old_run = await _seed_run_row(db_engine, org_id, pipeline_id, snapshot_a, input_hash=input_hash, run_number=1)
    return org_id, pipeline_id, snapshot_a, snapshot_b, old_run


async def _resolve_revision(db_engine: AsyncEngine, org_id: uuid.UUID, run_id: uuid.UUID) -> str | None:
    factory = async_sessionmaker(db_engine, expire_on_commit=False)
    async with factory() as session, session.begin():
        await set_rls_org(session, org_id)
        return await HITLManager._resolve_gate_revision(session, run_id=run_id, org_id=org_id, explicit=None)


async def test_identical_governance_in_distinct_snapshot_rows_reuses_the_open_gate(
    db_engine: AsyncEngine,
) -> None:
    org_id, pipeline_id, snapshot_a, snapshot_b, old_run = await _setup(db_engine, "CoalesceReuseOrg")
    assert snapshot_a != snapshot_b
    revision = await _resolve_revision(db_engine, org_id, old_run)
    factory = async_sessionmaker(db_engine, expire_on_commit=False, autobegin=False)
    async with factory() as session, session.begin():
        await set_rls_org(session, org_id)
        snapshot = (await session.execute(text("SELECT id FROM pipeline_snapshots WHERE id=:id"), {"id": str(snapshot_a)})).scalar_one()
        assert snapshot is not None
        orm_snapshot = await session.get(PipelineSnapshot, snapshot_a)
        assert orm_snapshot is not None
        assert revision == revision_for_snapshot("a" * 64, orm_snapshot)
    await _seed_claim_row(db_engine, org_id, pipeline_id, old_run, revision)
    new_run = await _seed_run_row(db_engine, org_id, pipeline_id, snapshot_b, input_hash="a" * 64, run_number=2)
    async with factory() as session, session.begin():
        await set_rls_org(session, org_id)
        outcome = await evaluate_gate_coalescing(
            session,
            run_id=new_run,
            review_id=_REVIEW_ID,
            pipeline_id=pipeline_id,
            org_id=org_id,
        )
    assert outcome == "reuse"


async def test_changed_governance_in_a_distinct_snapshot_row_supersedes(
    db_engine: AsyncEngine,
) -> None:
    org_id, pipeline_id, _snapshot_a, _snapshot_b, old_run = await _setup(db_engine, "CoalesceChangedOrg")
    revision = await _resolve_revision(db_engine, org_id, old_run)
    await _seed_claim_row(db_engine, org_id, pipeline_id, old_run, revision)
    changed_snapshot = await _seed_snapshot_row(db_engine, org_id, pipeline_id, version=3, graph=_GRAPH_CHANGED)
    new_run = await _seed_run_row(db_engine, org_id, pipeline_id, changed_snapshot, input_hash="a" * 64, run_number=2)
    factory = async_sessionmaker(db_engine, expire_on_commit=False, autobegin=False)
    async with factory() as session, session.begin():
        await set_rls_org(session, org_id)
        outcome = await evaluate_gate_coalescing(
            session,
            run_id=new_run,
            review_id=_REVIEW_ID,
            pipeline_id=pipeline_id,
            org_id=org_id,
        )
    assert outcome == "raise"
    async with db_engine.connect() as conn:
        decision = (
            await conn.execute(
                text("SELECT decision FROM hitl_claims WHERE run_id=:rid AND review_id=:review"),
                {"rid": str(old_run), "review": _REVIEW_ID},
            )
        ).scalar_one()
    assert decision == "rejected"


async def test_resume_is_stale_after_a_governance_change(
    db_engine: AsyncEngine,
) -> None:
    org_id, pipeline_id, _snapshot_a, snapshot_b, run_id = await _setup(db_engine, "ResumeGovernanceOrg")
    revision = await _resolve_revision(db_engine, org_id, run_id)
    await _seed_claim_row(db_engine, org_id, pipeline_id, run_id, revision)
    changed_snapshot = await _seed_snapshot_row(db_engine, org_id, pipeline_id, version=3, graph=_GRAPH_CHANGED)
    factory = async_sessionmaker(db_engine, expire_on_commit=False)
    async with db_engine.connect() as conn, conn.begin():
        await conn.execute(text("UPDATE runs SET snapshot_id=:sid WHERE id=:rid"), {"sid": str(snapshot_b), "rid": str(run_id)})
    await _validate_approved_revision(
        {"action": "approved", "review_id": _REVIEW_ID},
        _REVIEW_ID,
        {"_run_id": run_id},
        factory,
        org_id,
    )
    async with db_engine.connect() as conn, conn.begin():
        await conn.execute(text("UPDATE runs SET snapshot_id=:sid WHERE id=:rid"), {"sid": str(changed_snapshot), "rid": str(run_id)})
    with pytest.raises(ApprovalRevisionStaleError):
        await _validate_approved_revision(
            {"action": "approved", "review_id": _REVIEW_ID},
            _REVIEW_ID,
            {"_run_id": run_id},
            factory,
            org_id,
        )
