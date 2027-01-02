"""``run_trace_refs`` on real Postgres: round-trip and RLS isolation (FAR-3763)."""

from __future__ import annotations

import json
import uuid
from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock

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


async def test_verify_trace_refs_sweep_confirms_org_a_and_leaves_org_b_untouched(
    db_engine: AsyncEngine,
    app_engine: AsyncEngine,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """FAR-3803: sweep confirms an org's ref via read-back and skips orgs with no read key."""
    from farna.core import langfuse_readback
    from farna.core.langfuse_readback import LangfuseReadCredentials, ReadbackOutcome, verify_trace_refs_sweep

    org_a, org_b, run_id_a = await _seed(db_engine)
    org_c, org_d, run_id_c = await _seed(db_engine)
    factory = async_sessionmaker(app_engine, expire_on_commit=False)
    now = datetime.now(UTC)
    old_updated = now - timedelta(hours=2)
    try:
        async with factory() as session, session.begin():
            await set_rls_org(session, org_a)
            await record_trace_ref(
                session,
                organisation_id=org_a,
                run_id=run_id_a,
                node_id="node-a",
                attempt=1,
                host=_HOST,
                project_id=_PROJECT_ID,
                session_id=_SESSION_ID,
            )
        async with factory() as session, session.begin():
            await set_rls_org(session, org_c)
            await record_trace_ref(
                session,
                organisation_id=org_c,
                run_id=run_id_c,
                node_id="node-c",
                attempt=1,
                host=_HOST,
                project_id=_PROJECT_ID,
                session_id="ses_other_org",
            )
        async with db_engine.begin() as conn:
            await conn.execute(text("UPDATE run_trace_refs SET updated_at = :old"), {"old": old_updated})

        async def _resolve(_session: object, organisation_id: uuid.UUID) -> LangfuseReadCredentials | None:
            if organisation_id == org_a:
                return LangfuseReadCredentials(host=_HOST, project_id=_PROJECT_ID, public_key="pk-lf-a", secret_key="sk-lf-a")
            return None

        monkeypatch.setattr(langfuse_readback, "resolve_org_read_credentials", _resolve)
        readback = AsyncMock(return_value=ReadbackOutcome.MATCH)

        counts = await verify_trace_refs_sweep(
            factory,
            org_ids=[org_a, org_c],
            readback=readback,
            now=now,
            recheck_interval_seconds=300,
        )

        assert counts["orgs_checked"] == 1
        assert counts["orgs_skipped_no_read_key"] == 1
        assert counts["refs_checked"] == 1
        assert counts["confirmed"] == 1
        assert readback.await_count == 1
        assert readback.await_args.kwargs["session_id"] == _SESSION_ID

        async with factory() as session, session.begin():
            await set_rls_org(session, org_a)
            rows_a = await load_trace_refs(session, run_id=run_id_a, organisation_id=org_a)
        assert rows_a[0].status == "confirmed"
        assert rows_a[0].confirmed_at == now
        assert rows_a[0].updated_at == now

        async with factory() as session, session.begin():
            await set_rls_org(session, org_c)
            rows_c = await load_trace_refs(session, run_id=run_id_c, organisation_id=org_c)
        assert rows_c[0].status == "session_seen"
        assert rows_c[0].confirmed_at is None
        assert rows_c[0].updated_at == old_updated
    finally:
        await _cleanup(db_engine, org_a, org_b, org_c, org_d)


async def test_verify_trace_refs_sweep_paces_by_status_and_stays_org_scoped(
    db_engine: AsyncEngine,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """FAR-3803: real-SQL pacing per status, target scope and org scope without RLS.

    The sweep runs as the BYPASSRLS system role in production, so this test
    builds its session factory on the unrestricted engine: every read and write
    must still be pinned by the explicit ``organisation_id`` filter, and only
    refs snapshotted against the currently configured host and project id are
    read back.
    """
    from farna.core import langfuse_readback
    from farna.core.langfuse_readback import (
        CONFIRMED_RECHECK_INTERVAL_SECONDS,
        RECHECK_INTERVAL_SECONDS,
        LangfuseReadCredentials,
        ReadbackOutcome,
        verify_trace_refs_sweep,
    )

    org_a, org_b, run_id_a = await _seed(db_engine)
    org_c, org_d, run_id_c = await _seed(db_engine)
    factory = async_sessionmaker(db_engine, expire_on_commit=False)
    now = datetime.now(UTC)
    seeded_confirm_at = now - timedelta(hours=3)
    unverified_updated = now - timedelta(seconds=RECHECK_INTERVAL_SECONDS + 60)
    settled_recent_updated = now - timedelta(seconds=RECHECK_INTERVAL_SECONDS + 60)
    settled_overdue_updated = now - timedelta(seconds=CONFIRMED_RECHECK_INTERVAL_SECONDS + 60)
    other_org_updated = now - timedelta(hours=1)
    try:
        for node_id, session_id in (
            ("node-unverified", "ses_node_unverified"),
            ("node-confirmed-recent", "ses_node_confirmed_recent"),
            ("node-confirmed-overdue", "ses_node_confirmed_overdue"),
        ):
            async with factory() as session, session.begin():
                await set_rls_org(session, org_a)
                await record_trace_ref(
                    session,
                    organisation_id=org_a,
                    run_id=run_id_a,
                    node_id=node_id,
                    attempt=1,
                    host=_HOST,
                    project_id=_PROJECT_ID,
                    session_id=session_id,
                )
        async with factory() as session, session.begin():
            await set_rls_org(session, org_a)
            await record_trace_ref(
                session,
                organisation_id=org_a,
                run_id=run_id_a,
                node_id="node-other-project",
                attempt=1,
                host=_HOST,
                project_id="proj-other-target",
                session_id="ses_other_project",
            )
        async with factory() as session, session.begin():
            await set_rls_org(session, org_c)
            await record_trace_ref(
                session,
                organisation_id=org_c,
                run_id=run_id_c,
                node_id="node-other-org",
                attempt=1,
                host=_HOST,
                project_id=_PROJECT_ID,
                session_id="ses_other_org",
            )
        async with db_engine.begin() as conn:
            await conn.execute(
                text("UPDATE run_trace_refs SET updated_at = :updated_at WHERE run_id = :run_id AND node_id = 'node-unverified'"),
                {"updated_at": unverified_updated, "run_id": run_id_a},
            )
            await conn.execute(
                text("UPDATE run_trace_refs SET status = 'confirmed', confirmed_at = :confirmed_at, updated_at = :updated_at WHERE run_id = :run_id AND node_id = :node_id"),
                {
                    "confirmed_at": seeded_confirm_at,
                    "updated_at": settled_recent_updated,
                    "run_id": run_id_a,
                    "node_id": "node-confirmed-recent",
                },
            )
            await conn.execute(
                text("UPDATE run_trace_refs SET status = 'confirmed', confirmed_at = :confirmed_at, updated_at = :updated_at WHERE run_id = :run_id AND node_id = :node_id"),
                {
                    "confirmed_at": seeded_confirm_at,
                    "updated_at": settled_overdue_updated,
                    "run_id": run_id_a,
                    "node_id": "node-confirmed-overdue",
                },
            )
            await conn.execute(
                text("UPDATE run_trace_refs SET updated_at = :updated_at WHERE run_id = :run_id AND node_id = 'node-other-project'"),
                {"updated_at": other_org_updated, "run_id": run_id_a},
            )
            await conn.execute(
                text("UPDATE run_trace_refs SET updated_at = :updated_at WHERE run_id = :run_id"),
                {"updated_at": other_org_updated, "run_id": run_id_c},
            )

        async def _resolve(_session: object, organisation_id: uuid.UUID) -> LangfuseReadCredentials | None:
            if organisation_id == org_a:
                return LangfuseReadCredentials(host=_HOST, project_id=_PROJECT_ID, public_key="pk-lf-a", secret_key="sk-lf-a")
            return LangfuseReadCredentials(host=_HOST, project_id=_PROJECT_ID, public_key="pk-lf-c", secret_key="sk-lf-c")

        monkeypatch.setattr(langfuse_readback, "resolve_org_read_credentials", _resolve)
        readback = AsyncMock(return_value=ReadbackOutcome.MATCH)

        counts = await verify_trace_refs_sweep(factory, org_ids=[org_a], readback=readback, now=now)

        assert counts["orgs_checked"] == 1
        assert counts["refs_checked"] == 2
        assert counts["confirmed"] == 1
        assert counts["unchanged"] == 1
        assert readback.await_count == 2
        requested_sessions = {call.kwargs["session_id"] for call in readback.await_args_list}
        assert requested_sessions == {"ses_node_unverified", "ses_node_confirmed_overdue"}
        assert {call.kwargs["public_key"] for call in readback.await_args_list} == {"pk-lf-a"}

        async with factory() as session, session.begin():
            await set_rls_org(session, org_a)
            rows_a = await load_trace_refs(session, run_id=run_id_a, organisation_id=org_a)
        by_node_a = {row.node_id: row for row in rows_a}
        assert by_node_a["node-unverified"].status == "confirmed"
        assert by_node_a["node-unverified"].confirmed_at == now
        assert by_node_a["node-unverified"].updated_at == now
        assert by_node_a["node-confirmed-recent"].status == "confirmed"
        assert by_node_a["node-confirmed-recent"].confirmed_at == seeded_confirm_at
        assert by_node_a["node-confirmed-recent"].updated_at == settled_recent_updated
        assert by_node_a["node-confirmed-overdue"].status == "confirmed"
        assert by_node_a["node-confirmed-overdue"].confirmed_at == seeded_confirm_at
        assert by_node_a["node-confirmed-overdue"].updated_at == now
        assert by_node_a["node-other-project"].status == "session_seen"
        assert by_node_a["node-other-project"].confirmed_at is None
        assert by_node_a["node-other-project"].updated_at == other_org_updated

        async with factory() as session, session.begin():
            await set_rls_org(session, org_c)
            rows_c = await load_trace_refs(session, run_id=run_id_c, organisation_id=org_c)
        assert rows_c[0].status == "session_seen"
        assert rows_c[0].confirmed_at is None
        assert rows_c[0].updated_at == other_org_updated
    finally:
        await _cleanup(db_engine, org_a, org_b, org_c, org_d)


async def test_verify_trace_refs_sweep_downgrades_confirmed_to_stale_and_marks_absent(
    db_engine: AsyncEngine,
    app_engine: AsyncEngine,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """FAR-3803: a missing confirmed trace downgrades to stale keeping its tags, and a
    never-seen ref past the grace window becomes absent."""
    from farna.core import langfuse_readback
    from farna.core.langfuse_readback import (
        CONFIRMED_RECHECK_INTERVAL_SECONDS,
        GRACE_WINDOW_SECONDS,
        LangfuseReadCredentials,
        ReadbackOutcome,
        verify_trace_refs_sweep,
    )

    org_a, org_b, run_id_a = await _seed(db_engine)
    factory = async_sessionmaker(app_engine, expire_on_commit=False)
    now = datetime.now(UTC)
    seeded_confirmed_at = now - timedelta(days=3)
    seeded_created_at = now - timedelta(hours=2)
    seeded_updated_at = now - timedelta(seconds=CONFIRMED_RECHECK_INTERVAL_SECONDS + 60)
    never_seen_created_at = now - timedelta(seconds=GRACE_WINDOW_SECONDS + 60)
    never_seen_updated_at = now - timedelta(seconds=600)
    try:
        async with factory() as session, session.begin():
            await set_rls_org(session, org_a)
            await record_trace_ref(
                session,
                organisation_id=org_a,
                run_id=run_id_a,
                node_id="node-confirmed",
                attempt=1,
                host=_HOST,
                project_id=_PROJECT_ID,
                session_id="ses_confirmed",
            )
            await record_trace_ref(
                session,
                organisation_id=org_a,
                run_id=run_id_a,
                node_id="node-never-seen",
                attempt=2,
                host=_HOST,
                project_id=_PROJECT_ID,
                session_id=None,
            )
        async with db_engine.begin() as conn:
            await conn.execute(
                text("UPDATE run_trace_refs SET status = 'confirmed', confirmed_at = :confirmed_at, created_at = :created_at, updated_at = :updated_at WHERE run_id = :run_id AND node_id = 'node-confirmed'"),
                {
                    "confirmed_at": seeded_confirmed_at,
                    "created_at": seeded_created_at,
                    "updated_at": seeded_updated_at,
                    "run_id": run_id_a,
                },
            )
            await conn.execute(
                text("UPDATE run_trace_refs SET created_at = :created_at, updated_at = :updated_at WHERE run_id = :run_id AND node_id = 'node-never-seen'"),
                {
                    "created_at": never_seen_created_at,
                    "updated_at": never_seen_updated_at,
                    "run_id": run_id_a,
                },
            )

        async def _resolve(_session: object, _organisation_id: uuid.UUID) -> LangfuseReadCredentials:
            return LangfuseReadCredentials(host=_HOST, project_id=_PROJECT_ID, public_key="pk-lf-a", secret_key="sk-lf-a")

        monkeypatch.setattr(langfuse_readback, "resolve_org_read_credentials", _resolve)
        readback = AsyncMock(return_value=ReadbackOutcome.NO_MATCH)

        counts = await verify_trace_refs_sweep(factory, org_ids=[org_a], readback=readback, now=now)

        assert counts["refs_checked"] == 2
        assert counts["stale"] == 1
        assert counts["absent"] == 1
        assert readback.await_count == 2

        async with factory() as session, session.begin():
            await set_rls_org(session, org_a)
            rows = await load_trace_refs(session, run_id=run_id_a, organisation_id=org_a)
        by_node = {row.node_id: row for row in rows}
        stale_row = by_node["node-confirmed"]
        assert stale_row.status == "stale"
        assert stale_row.confirmed_at == seeded_confirmed_at
        assert stale_row.run_tag == f"farna:run_id={run_id_a}"
        assert stale_row.node_tag == "farna:node_id=node-confirmed"
        assert stale_row.attempt_tag == "farna:attempt=1"
        absent_row = by_node["node-never-seen"]
        assert absent_row.status == "absent"
        assert absent_row.confirmed_at is None
        assert absent_row.run_tag == f"farna:run_id={run_id_a}"
        assert absent_row.node_tag == "farna:node_id=node-never-seen"
        assert absent_row.attempt_tag == "farna:attempt=2"
    finally:
        await _cleanup(db_engine, org_a, org_b)
