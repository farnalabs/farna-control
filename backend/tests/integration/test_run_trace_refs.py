"""``run_trace_refs`` on real Postgres: round-trip and RLS isolation (FAR-3763)."""

from __future__ import annotations

import json
import uuid
from datetime import UTC, datetime

import pytest
from sqlalchemy import select, text, update
from sqlalchemy.exc import IntegrityError, ProgrammingError
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker

from farna.core.trace_refs import load_trace_refs, record_run_trace_refs, record_trace_ref, trace_ref_contract
from farna.db.models.account import Account
from farna.db.models.organisation import Organisation
from farna.db.models.pipeline import Pipeline
from farna.db.models.pipeline_snapshot import PipelineSnapshot
from farna.db.models.run import Run
from farna.db.models.run_trace_ref import RunTraceRef
from farna.db.models.workspace import Workspace
from farna.db.rls import set_rls_org

pytestmark = pytest.mark.integration

_HOST = "https://cloud.langfuse.com"
_PROJECT_ID = "proj-trace-refs"
_SESSION_ID = "ses_trace_refs_123"


async def _seed(db_engine: AsyncEngine) -> tuple[uuid.UUID, uuid.UUID, uuid.UUID]:
    """Seed org A with a pipeline/snapshot/run, and a second org B to isolate."""
    org_a, org_b, pipeline_id = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
    snapshot_id, run_id, account_id = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
    factory = async_sessionmaker(db_engine, expire_on_commit=False)
    async with factory() as session, session.begin():
        session.add(Organisation(id=org_a, name="Trace Refs A", slug=f"trace-refs-a-{org_a.hex[:8]}"))
        session.add(Organisation(id=org_b, name="Trace Refs B", slug=f"trace-refs-b-{org_b.hex[:8]}"))
        session.add(
            Account(
                id=account_id,
                email=f"trace-refs-{account_id.hex[:8]}@example.com",
                display_name="Trace Refs User",
                kind="human",
                auth_provider="local",
                active=True,
            ),
        )
        await session.flush()
        session.add(
            Pipeline(
                id=pipeline_id,
                organisation_id=org_a,
                name="Trace Refs Pipeline",
                account_id=account_id,
                workspace=Workspace(organisation_id=org_a, name=f"Workspace {uuid.uuid4().hex[:8]}"),
            ),
        )
        await session.flush()
        session.add(
            PipelineSnapshot(
                id=snapshot_id,
                organisation_id=org_a,
                pipeline_id=pipeline_id,
                snapshot_version=1,
                graph_json={"nodes": []},
                connector_bindings_json=[],
                schema_pins_json=[],
                prompt_pins_json=[],
                model_backend_pins_json=[],
                config_json={},
                run_context_defaults={},
            ),
        )
        await session.flush()
        session.add(
            Run(
                id=run_id,
                organisation_id=org_a,
                pipeline_id=pipeline_id,
                snapshot_id=snapshot_id,
                trigger_type="manual",
                status="complete",
                run_number=1,
                input_hash="d" * 64,
                langgraph_thread_id=str(uuid.uuid4()),
            ),
        )
    return org_a, org_b, run_id


async def _cleanup(db_engine: AsyncEngine, *org_ids: uuid.UUID) -> None:
    async with db_engine.connect() as conn, conn.begin():
        for org_id in org_ids:
            await conn.execute(text("DELETE FROM organisations WHERE id = :id"), {"id": str(org_id)})


async def test_table_forces_row_level_security(db_engine: AsyncEngine) -> None:
    async with db_engine.connect() as conn:
        row = (
            await conn.execute(
                text("SELECT relrowsecurity, relforcerowsecurity FROM pg_class WHERE relname = 'run_trace_refs'"),
            )
        ).one()
    assert row.relrowsecurity
    assert row.relforcerowsecurity


async def test_trace_ref_round_trip_and_cross_tenant_isolation(
    db_engine: AsyncEngine,
    app_engine: AsyncEngine,
) -> None:
    org_a, org_b, run_id = await _seed(db_engine)
    factory = async_sessionmaker(app_engine, expire_on_commit=False)
    try:
        async with factory() as session, session.begin():
            await set_rls_org(session, org_a)
            written = await record_trace_ref(
                session,
                organisation_id=org_a,
                run_id=run_id,
                node_id="node-a",
                attempt=1,
                host=_HOST,
                project_id=_PROJECT_ID,
                session_id=_SESSION_ID,
            )
            assert written is True

        async with factory() as session, session.begin():
            await set_rls_org(session, org_a)
            rows = await load_trace_refs(session, run_id=run_id, organisation_id=org_a)
        assert len(rows) == 1
        contract = trace_ref_contract(rows[0])
        assert contract["session_id"] == _SESSION_ID
        assert contract["run_tag"] == f"farna:run_id={run_id}"
        assert contract["node_tag"] == "farna:node_id=node-a"
        assert contract["attempt_tag"] == "farna:attempt=1"
        assert contract["link"] == f"{_HOST}/project/{_PROJECT_ID}/sessions/{_SESSION_ID}"
        assert contract["link_kind"] == "session"
        assert contract["status"] == "session_seen"
        assert contract["provenance"] == {"trace": "reported", "session_id": "observed", "tags": "derived"}
        assert contract["confirmed_at"] is None

        async with factory() as session, session.begin():
            await set_rls_org(session, org_b)
            assert not (await session.execute(select(RunTraceRef))).scalars().all()
            result = await session.execute(
                update(RunTraceRef).where(RunTraceRef.run_id == run_id).values(status="confirmed"),
            )
            assert result.rowcount == 0

        async with factory() as session, session.begin():
            await set_rls_org(session, org_b)
            with pytest.raises(ProgrammingError, match="row-level security"):
                await _insert_trace_ref(session, org_a=org_a, run_id=run_id)
    finally:
        await _cleanup(db_engine, org_a, org_b)


async def _insert_trace_ref(session: AsyncSession, *, org_a: uuid.UUID, run_id: uuid.UUID) -> None:
    session.add(
        RunTraceRef(
            organisation_id=org_a,
            run_id=run_id,
            node_id="node-b",
            attempt=1,
            provider="langfuse",
            host=_HOST,
            project_id=_PROJECT_ID,
            run_tag=f"farna:run_id={run_id}",
            node_tag="farna:node_id=node-b",
            attempt_tag="farna:attempt=1",
            session_id=_SESSION_ID,
            link=None,
            link_kind=None,
            status="session_seen",
            provenance={"trace": "reported", "session_id": "observed", "tags": "derived"},
        ),
    )
    await session.flush()


async def test_trace_ref_unique_key_upserts_and_run_delete_cascades(
    db_engine: AsyncEngine,
    app_engine: AsyncEngine,
) -> None:
    org_a, org_b, run_id = await _seed(db_engine)
    factory = async_sessionmaker(app_engine, expire_on_commit=False)
    try:
        async with factory() as session, session.begin():
            await set_rls_org(session, org_a)
            await record_trace_ref(
                session,
                organisation_id=org_a,
                run_id=run_id,
                node_id="node-a",
                attempt=1,
                host=_HOST,
                project_id=_PROJECT_ID,
                session_id=_SESSION_ID,
            )

        confirmed_at = datetime(2026, 1, 2, tzinfo=UTC)
        async with factory() as session, session.begin():
            await set_rls_org(session, org_a)
            updated = await record_trace_ref(
                session,
                organisation_id=org_a,
                run_id=run_id,
                node_id="node-a",
                attempt=1,
                host=_HOST,
                project_id=_PROJECT_ID,
                session_id="ses_newer",
                status="confirmed",
                confirmed_at=confirmed_at,
            )
            assert updated is True

        async with factory() as session, session.begin():
            await set_rls_org(session, org_a)
            rows = await load_trace_refs(session, run_id=run_id, organisation_id=org_a)
        assert len(rows) == 1
        assert rows[0].status == "confirmed"
        assert rows[0].confirmed_at == confirmed_at
        assert rows[0].session_id == _SESSION_ID

        with pytest.raises(IntegrityError):
            await _insert_duplicate_ref(factory, org_a=org_a, run_id=run_id)

        async with db_engine.begin() as conn:
            await conn.execute(text("DELETE FROM runs WHERE id = :id"), {"id": str(run_id)})
        async with factory() as session, session.begin():
            await set_rls_org(session, org_a)
            assert not (await load_trace_refs(session, run_id=run_id, organisation_id=org_a))
    finally:
        await _cleanup(db_engine, org_a, org_b)


async def _insert_duplicate_ref(
    factory: async_sessionmaker[AsyncSession],
    *,
    org_a: uuid.UUID,
    run_id: uuid.UUID,
) -> None:
    async with factory() as session, session.begin():
        await set_rls_org(session, org_a)
        session.add(
            RunTraceRef(
                organisation_id=org_a,
                run_id=run_id,
                node_id="node-a",
                attempt=1,
                provider="langfuse",
                host=_HOST,
                project_id=_PROJECT_ID,
                run_tag=f"farna:run_id={run_id}",
                node_tag="farna:node_id=node-a",
                attempt_tag="farna:attempt=1",
                session_id="ses_dup",
                link=None,
                link_kind=None,
                status="session_seen",
                provenance={"trace": "reported"},
            ),
        )
        await session.flush()


async def test_record_run_trace_refs_uses_org_agent_trace_destination(
    db_engine: AsyncEngine,
    app_engine: AsyncEngine,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The org agent_trace setting supplies host/project/link without process env."""
    org_a, org_b, run_id = await _seed(db_engine)
    monkeypatch.delenv("LANGFUSE_HOST", raising=False)
    monkeypatch.delenv("LANGFUSE_PROJECT_ID", raising=False)
    otel_config = {
        "agent_trace": {
            "enabled": True,
            "provider": "langfuse",
            "host": _HOST,
            "project_id": _PROJECT_ID,
            "public_key_ref": "secretref://langfuse-public",
            "secret_key_ref": "secretref://langfuse-secret",
        }
    }
    async with db_engine.begin() as conn:
        await conn.execute(
            text("UPDATE organisations SET otel_config_json = CAST(:cfg AS jsonb) WHERE id = :id"),
            {"cfg": json.dumps(otel_config), "id": str(org_a)},
        )
    factory = async_sessionmaker(app_engine, expire_on_commit=False)
    try:
        async with factory() as session, session.begin():
            await set_rls_org(session, org_a)
            written = await record_run_trace_refs(
                session,
                organisation_id=org_a,
                run_id=run_id,
                telemetry={
                    "node-a": {
                        "attempt_key": f"run:{run_id}:node:node-a:1",
                        "agent_stdout": '{"sessionID":"ses_org_destination"}',
                    }
                },
                markers=None,
            )
            assert written == 1
            rows = await load_trace_refs(session, run_id=run_id, organisation_id=org_a)
        assert len(rows) == 1
        assert rows[0].host == _HOST
        assert rows[0].project_id == _PROJECT_ID
        assert rows[0].link == f"{_HOST}/project/{_PROJECT_ID}/sessions/ses_org_destination"
        assert rows[0].status == "session_seen"
    finally:
        await _cleanup(db_engine, org_a, org_b)


async def test_record_run_trace_refs_respects_disabled_org_setting_over_env(
    db_engine: AsyncEngine,
    app_engine: AsyncEngine,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An explicit disabled org block suppresses the legacy env fallback."""
    org_a, org_b, run_id = await _seed(db_engine)
    monkeypatch.setenv("LANGFUSE_HOST", _HOST)
    monkeypatch.setenv("LANGFUSE_PROJECT_ID", _PROJECT_ID)
    otel_config = {"agent_trace": {"enabled": False, "provider": "langfuse", "host": _HOST, "project_id": _PROJECT_ID}}
    async with db_engine.begin() as conn:
        await conn.execute(
            text("UPDATE organisations SET otel_config_json = CAST(:cfg AS jsonb) WHERE id = :id"),
            {"cfg": json.dumps(otel_config), "id": str(org_a)},
        )
    factory = async_sessionmaker(app_engine, expire_on_commit=False)
    try:
        async with factory() as session, session.begin():
            await set_rls_org(session, org_a)
            written = await record_run_trace_refs(
                session,
                organisation_id=org_a,
                run_id=run_id,
                telemetry={"node-a": {"attempt_key": f"run:{run_id}:node:node-a:1", "agent_stdout": "no session id"}},
                markers=None,
            )
            assert written == 0
            rows = await load_trace_refs(session, run_id=run_id, organisation_id=org_a)
        assert not rows
    finally:
        await _cleanup(db_engine, org_a, org_b)
