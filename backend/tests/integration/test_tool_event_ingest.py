"""FAR-2086: authenticated tool-event ingest against real Postgres (RLS)."""

from __future__ import annotations

import asyncio
import json
import uuid
from collections.abc import AsyncIterator
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
import pytest_asyncio
from httpx import AsyncClient
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine, async_sessionmaker

from farna.auth.api_key import create_api_key, mint_run_api_key
from farna.auth.jwt import create_access_token
from farna.core import logging_config
from farna.core.guardrails.coverage import SeamCoverageState, parse_seam_coverage
from farna.core.guardrails.tool_event_ingest import (
    TOOL_EVENT_REJECTED_AUDIT_EVENT,
    TOOL_EVENT_REJECTION_THRESHOLD,
    TOOL_EVENT_STREAM_RECOVERED_AUDIT_EVENT,
    TOOL_EVENT_STREAM_UNAVAILABLE_AUDIT_EVENT,
    UNAVAILABLE_REASON_ABSENCE_WINDOW,
    UNAVAILABLE_REASON_REJECTION_THRESHOLD,
    record_auth_rejection,
    sweep_tool_event_stream_absence,
)
from farna.core.rate_limiter import TokenBucketRegistry
from farna.db.crud.run import create_run
from farna.db.rls import set_rls_org
from tests.helpers.run_binding import insert_local_profile
from tests.integration._workspace import default_workspace_id

pytestmark = pytest.mark.integration

_GRAPH = {"nodes": [{"id": "node_a"}], "edges": []}
_TOOL_EVENT_PATH = "/api/v1/runs/{run_id}/tool-events"


def _absence_window_seconds() -> int:
    from farna.settings import get_settings

    return int(get_settings().tool_event_stream_absence_window_seconds)


async def _create_run(db_engine: AsyncEngine, org_id: uuid.UUID, user_id: uuid.UUID) -> uuid.UUID:
    pipeline_id = uuid.uuid4()
    snapshot_id = uuid.uuid4()
    workspace_id = await default_workspace_id(db_engine, org_id)
    async with db_engine.connect() as conn, conn.begin():
        profile_id = await insert_local_profile(conn, org_id=org_id, account_id=user_id)
        await conn.execute(
            text(
                "INSERT INTO pipelines (id, organisation_id, name, account_id, max_concurrent_runs, "
                "lock_wait_timeout_seconds, node_timeout_seconds, run_context_defaults, graph_nodes_json, "
                "environment_profile_id, workspace_id) "
                "VALUES (:id, :oid, :name, :uid, 10, 30, 300, '{}'::json, (:graph)::json, :profile, :workspace)",
            ),
            {
                "id": str(pipeline_id),
                "oid": str(org_id),
                "name": f"FAR-2086 Pipeline {pipeline_id.hex[:8]}",
                "uid": str(user_id),
                "graph": json.dumps(_GRAPH),
                "profile": str(profile_id),
                "workspace": str(workspace_id),
            },
        )
        await conn.execute(
            text(
                "INSERT INTO pipeline_snapshots (id, pipeline_id, organisation_id, "
                "snapshot_version, graph_json, connector_bindings_json, "
                "schema_pins_json, prompt_pins_json, model_backend_pins_json, "
                "run_context_defaults, config_json, environment_profile_id) "
                "VALUES (:id, :pid, :oid, 1, (:graph)::json, '[]'::json, "
                "'[]'::json, '[]'::json, '[]'::json, '{}'::json, '{}'::json, :profile)",
            ),
            {"id": str(snapshot_id), "pid": str(pipeline_id), "oid": str(org_id), "graph": json.dumps(_GRAPH), "profile": str(profile_id)},
        )
    factory = async_sessionmaker(db_engine, expire_on_commit=False)
    async with factory() as session, session.begin():
        await set_rls_org(session, org_id)
        run = await create_run(
            session,
            org_id=org_id,
            pipeline_id=pipeline_id,
            snapshot_id=snapshot_id,
            trigger_type="manual",
            input_payload={"body": "hello"},
            account_id=user_id,
        )
        return run.id


async def _mint_run_key(db_engine: AsyncEngine, org_id: uuid.UUID, run_id: uuid.UUID, account_id: uuid.UUID) -> str:
    factory = async_sessionmaker(db_engine, expire_on_commit=False)
    async with factory() as session, session.begin():
        await set_rls_org(session, org_id)
        minted = await mint_run_api_key(
            session,
            org_id=org_id,
            run_id=run_id,
            node_id="node_a",
            account_id=account_id,
            ttl_seconds=900,
        )
    assert minted is not None
    return minted[1]


async def _mint_plain_key(
    db_engine: AsyncEngine,
    org_id: uuid.UUID,
    account_id: uuid.UUID,
    *,
    role: str = "runner",
    scope: str = "org",
) -> str:
    factory = async_sessionmaker(db_engine, expire_on_commit=False)
    async with factory() as session, session.begin():
        await set_rls_org(session, org_id)
        _key, full_key = await create_api_key(
            session,
            org_id=org_id,
            name=f"plain-{role}-{scope}-{uuid.uuid4().hex[:6]}",
            role=role,
            account_id=account_id,
            scope=scope,
        )
    return full_key


def _event(
    *,
    call_id: str = "call-1",
    seq: int = 1,
    direction: str = "before",
    runtime: str = "opencode@1.2.3",
    plugin_hash: str = "sha256abc",
    command: str = "git status",
) -> dict[str, Any]:
    return {
        "call_id": call_id,
        "seq": seq,
        "seam": "loop",
        "runtime": runtime,
        "tool": "bash",
        "kind": "command",
        "subject": command,
        "args": {"command": command},
        "direction": direction,
        "plugin_hash": plugin_hash,
    }


def _headers(token: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"}


async def _fetchone(engine: AsyncEngine, sql: str, params: dict[str, Any]) -> Any:
    async with engine.connect() as conn:
        return (await conn.execute(text(sql), params)).first()


async def _fetchall(engine: AsyncEngine, sql: str, params: dict[str, Any]) -> list[Any]:
    async with engine.connect() as conn:
        return list((await conn.execute(text(sql), params)).all())


async def _event_rows(engine: AsyncEngine, run_id: uuid.UUID) -> list[Any]:
    return await _fetchall(
        engine,
        "SELECT call_id, direction, seq, kind, subject, args_json, provenance, witnessed_via FROM run_tool_events WHERE run_id = :rid ORDER BY seq, direction",
        {"rid": str(run_id)},
    )


async def _stream_row(engine: AsyncEngine, run_id: uuid.UUID) -> Any:
    return await _fetchone(
        engine,
        "SELECT last_seq, accepted_count, rejected_count, unavailable, unavailable_reason FROM run_tool_event_streams WHERE run_id = :rid",
        {"rid": str(run_id)},
    )


async def _audit_rows(engine: AsyncEngine, org_id: uuid.UUID, event_type: str) -> list[Any]:
    return await _fetchall(
        engine,
        "SELECT payload_json FROM audit_events WHERE organisation_id = :oid AND event_type = :et ORDER BY created_at",
        {"oid": str(org_id), "et": event_type},
    )


async def _set_run_status(engine: AsyncEngine, run_id: uuid.UUID, status: str) -> None:
    async with engine.connect() as conn, conn.begin():
        await conn.execute(text("UPDATE runs SET status = :status WHERE id = :rid"), {"status": status, "rid": str(run_id)})


async def _coverage_states(engine: AsyncEngine, run_id: uuid.UUID) -> list[Any]:
    row = await _fetchone(engine, "SELECT seam_coverage_json FROM runs WHERE id = :rid", {"rid": str(run_id)})
    assert row is not None
    return parse_seam_coverage(row[0]) or []


@pytest_asyncio.fixture
async def tool_event_client(integration_client: AsyncClient) -> AsyncIterator[AsyncClient]:
    yield integration_client


async def test_accepted_event_is_reported_and_never_raises_coverage_to_enforced(
    tool_event_client: AsyncClient,
    db_engine: AsyncEngine,
    test_org: uuid.UUID,
    test_user: uuid.UUID,
) -> None:
    run_id = await _create_run(db_engine, test_org, test_user)
    token = await _mint_run_key(db_engine, test_org, run_id, test_user)
    before = [statement.model_dump(mode="json") for statement in await _coverage_states(db_engine, run_id)]

    response = await tool_event_client.post(
        _TOOL_EVENT_PATH.format(run_id=run_id),
        json=_event(seq=1, plugin_hash="abc123"),
        headers=_headers(token),
    )

    assert response.status_code == 200, response.text
    body = response.json()
    assert body["status"] == "accepted"
    assert body["call_id"] == "call-1"
    assert body["seq"] == 1
    assert body["provenance"] == "reported"
    assert body["witnessed_via"] == "opencode@1.2.3/plugin@abc123"
    assert body["stream_unavailable"] is False

    rows = await _event_rows(db_engine, run_id)
    assert len(rows) == 1
    assert rows[0].call_id == "call-1"
    assert rows[0].direction == "before"
    assert rows[0].seq == 1
    assert rows[0].kind == "command"
    assert rows[0].subject == "git status"
    assert rows[0].args_json == {"command": "git status"}
    assert rows[0].provenance == "reported"
    assert rows[0].witnessed_via == "opencode@1.2.3/plugin@abc123"

    stream = await _stream_row(db_engine, run_id)
    assert stream.last_seq == 1
    assert stream.accepted_count == 1
    assert stream.rejected_count == 0
    assert stream.unavailable is False

    after = await _coverage_states(db_engine, run_id)
    assert [statement.model_dump(mode="json") for statement in after] == before
    assert all(statement.state is not SeamCoverageState.ENFORCED for statement in after)


async def test_forged_post_without_credential_is_rejected_401_and_writes_nothing_to_the_target_run(
    tool_event_client: AsyncClient,
    db_engine: AsyncEngine,
    test_org: uuid.UUID,
    test_user: uuid.UUID,
) -> None:
    run_id = await _create_run(db_engine, test_org, test_user)
    before = [statement.model_dump(mode="json") for statement in await _coverage_states(db_engine, run_id)]

    response = await tool_event_client.post(_TOOL_EVENT_PATH.format(run_id=run_id), json=_event())

    assert response.status_code == 401
    assert not await _event_rows(db_engine, run_id)
    assert await _stream_row(db_engine, run_id) is None
    audit = [row for row in await _audit_rows(db_engine, test_org, TOOL_EVENT_REJECTED_AUDIT_EVENT) if row.payload_json["run_id"] == str(run_id)]
    assert not audit
    notifications = [
        row
        for row in await _fetchall(
            db_engine,
            "SELECT category, title FROM notifications WHERE organisation_id = :oid AND category = 'guardrails.tool_event_stream_unavailable'",
            {"oid": str(test_org)},
        )
        if str(run_id) in row.title
    ]
    assert not notifications
    after = await _coverage_states(db_engine, run_id)
    assert [statement.model_dump(mode="json") for statement in after] == before


async def test_post_with_another_runs_credential_is_rejected(
    tool_event_client: AsyncClient,
    db_engine: AsyncEngine,
    test_org: uuid.UUID,
    test_user: uuid.UUID,
) -> None:
    run_a = await _create_run(db_engine, test_org, test_user)
    run_b = await _create_run(db_engine, test_org, test_user)
    token_a = await _mint_run_key(db_engine, test_org, run_a, test_user)

    response = await tool_event_client.post(
        _TOOL_EVENT_PATH.format(run_id=run_b),
        json=_event(),
        headers=_headers(token_a),
    )

    assert response.status_code == 409
    assert not await _event_rows(db_engine, run_b)
    stream_b = await _stream_row(db_engine, run_b)
    assert stream_b.rejected_count == 1
    audit = [row for row in await _audit_rows(db_engine, test_org, TOOL_EVENT_REJECTED_AUDIT_EVENT) if row.payload_json["run_id"] == str(run_b)]
    assert any(row.payload_json["reason"] == "credential_run_mismatch" for row in audit)


@pytest.mark.parametrize(("role", "scope"), [("runner", "org"), ("operator", "org"), ("runner", "user")])
async def test_non_run_scoped_credentials_are_rejected(
    tool_event_client: AsyncClient,
    db_engine: AsyncEngine,
    test_org: uuid.UUID,
    test_user: uuid.UUID,
    role: str,
    scope: str,
) -> None:
    run_id = await _create_run(db_engine, test_org, test_user)
    token = await _mint_plain_key(db_engine, test_org, test_user, role=role, scope=scope)

    response = await tool_event_client.post(
        _TOOL_EVENT_PATH.format(run_id=run_id),
        json=_event(),
        headers=_headers(token),
    )

    assert response.status_code == 403
    assert not await _event_rows(db_engine, run_id)
    stream = await _stream_row(db_engine, run_id)
    assert stream.rejected_count == 1
    audit = [row for row in await _audit_rows(db_engine, test_org, TOOL_EVENT_REJECTED_AUDIT_EVENT) if row.payload_json["run_id"] == str(run_id)]
    assert any(row.payload_json["reason"] == "not_run_scoped_runner_credential" for row in audit)


async def test_cross_org_credential_cannot_touch_this_runs_stream(
    tool_event_client: AsyncClient,
    db_engine: AsyncEngine,
    test_org: uuid.UUID,
    test_user: uuid.UUID,
) -> None:
    other_org = uuid.uuid4()
    other_user = uuid.uuid4()
    async with db_engine.connect() as conn, conn.begin():
        await conn.execute(
            text("INSERT INTO organisations (id, name, slug, settings_json) VALUES (:id, :name, :slug, '{}'::json)"),
            {"id": str(other_org), "name": "Other Org", "slug": f"other-{other_org.hex[:8]}"},
        )
        await conn.execute(
            text("INSERT INTO accounts (id, email, display_name, auth_provider, active, password_hash) VALUES (:id, :email, :name, 'local', true, 'hash')"),
            {"id": str(other_user), "email": f"other-{other_org.hex[:8]}@test.local", "name": "Other User"},
        )
        await conn.execute(
            text("INSERT INTO org_memberships (id, account_id, organisation_id, role) VALUES (:mid, :aid, :oid, 'runner')"),
            {"mid": str(uuid.uuid4()), "aid": str(other_user), "oid": str(other_org)},
        )
    run_here = await _create_run(db_engine, test_org, test_user)
    run_other = await _create_run(db_engine, other_org, other_user)
    other_token = await _mint_run_key(db_engine, other_org, run_other, other_user)

    response = await tool_event_client.post(
        _TOOL_EVENT_PATH.format(run_id=run_here),
        json=_event(),
        headers=_headers(other_token),
    )

    assert response.status_code == 409
    assert not await _event_rows(db_engine, run_here)
    assert await _stream_row(db_engine, run_here) is None
    audit = [row for row in await _audit_rows(db_engine, test_org, TOOL_EVENT_REJECTED_AUDIT_EVENT) if row.payload_json["run_id"] == str(run_here)]
    assert not audit
    notifications = [
        row
        for row in await _fetchall(
            db_engine,
            "SELECT category, title FROM notifications WHERE organisation_id = :oid AND category = 'guardrails.tool_event_stream_unavailable'",
            {"oid": str(test_org)},
        )
        if str(run_here) in row.title
    ]
    assert not notifications


async def test_post_after_run_is_terminal_is_rejected(
    tool_event_client: AsyncClient,
    db_engine: AsyncEngine,
    test_org: uuid.UUID,
    test_user: uuid.UUID,
) -> None:
    run_id = await _create_run(db_engine, test_org, test_user)
    token = await _mint_run_key(db_engine, test_org, run_id, test_user)
    await _set_run_status(db_engine, run_id, "complete")

    response = await tool_event_client.post(
        _TOOL_EVENT_PATH.format(run_id=run_id),
        json=_event(),
        headers=_headers(token),
    )

    assert response.status_code == 409
    assert not await _event_rows(db_engine, run_id)
    stream = await _stream_row(db_engine, run_id)
    assert stream.rejected_count == 1
    audit = [row for row in await _audit_rows(db_engine, test_org, TOOL_EVENT_REJECTED_AUDIT_EVENT) if row.payload_json["run_id"] == str(run_id)]
    assert any(row.payload_json["reason"] == "run_terminal" for row in audit)


async def test_replayed_call_direction_collapses_and_out_of_order_seq_is_rejected(
    tool_event_client: AsyncClient,
    db_engine: AsyncEngine,
    test_org: uuid.UUID,
    test_user: uuid.UUID,
) -> None:
    run_id = await _create_run(db_engine, test_org, test_user)
    token = await _mint_run_key(db_engine, test_org, run_id, test_user)
    path = _TOOL_EVENT_PATH.format(run_id=run_id)

    first = await tool_event_client.post(path, json=_event(call_id="call-1", seq=1, direction="before"), headers=_headers(token))
    assert first.status_code == 200
    assert first.json()["status"] == "accepted"

    replay = await tool_event_client.post(path, json=_event(call_id="call-1", seq=1, direction="before"), headers=_headers(token))
    assert replay.status_code == 200
    assert replay.json()["status"] == "duplicate"
    assert len(await _event_rows(db_engine, run_id)) == 1

    after = await tool_event_client.post(path, json=_event(call_id="call-1", seq=2, direction="after"), headers=_headers(token))
    assert after.status_code == 200
    assert after.json()["status"] == "accepted"
    assert len(await _event_rows(db_engine, run_id)) == 2

    stale = await tool_event_client.post(path, json=_event(call_id="call-2", seq=2, direction="before"), headers=_headers(token))
    assert stale.status_code == 409
    assert len(await _event_rows(db_engine, run_id)) == 2
    stream = await _stream_row(db_engine, run_id)
    assert stream.last_seq == 2
    assert stream.accepted_count == 2
    assert stream.rejected_count == 1
    audit = [row for row in await _audit_rows(db_engine, test_org, TOOL_EVENT_REJECTED_AUDIT_EVENT) if row.payload_json["run_id"] == str(run_id)]
    assert any(row.payload_json["reason"] == "out_of_order" for row in audit)


async def test_sustained_rejection_marks_stream_unavailable_and_notifies_without_failing_run(
    tool_event_client: AsyncClient,
    db_engine: AsyncEngine,
    test_org: uuid.UUID,
    test_user: uuid.UUID,
) -> None:
    run_id = await _create_run(db_engine, test_org, test_user)
    other_run = await _create_run(db_engine, test_org, test_user)
    wrong_token = await _mint_run_key(db_engine, test_org, other_run, test_user)
    path = _TOOL_EVENT_PATH.format(run_id=run_id)

    for attempt in range(TOOL_EVENT_REJECTION_THRESHOLD):
        response = await tool_event_client.post(path, json=_event(call_id=f"call-{attempt}", seq=attempt + 1), headers=_headers(wrong_token))
        assert response.status_code == 409

    stream = await _stream_row(db_engine, run_id)
    assert stream.rejected_count == TOOL_EVENT_REJECTION_THRESHOLD
    assert stream.unavailable is True
    assert stream.unavailable_reason == UNAVAILABLE_REASON_REJECTION_THRESHOLD

    unavailable_audit = [row for row in await _audit_rows(db_engine, test_org, TOOL_EVENT_STREAM_UNAVAILABLE_AUDIT_EVENT) if row.payload_json["run_id"] == str(run_id)]
    assert len(unavailable_audit) == 1
    assert unavailable_audit[0].payload_json["provenance"] == "reported"
    assert unavailable_audit[0].payload_json["stream_state"] == "unavailable"

    notifications = [
        row
        for row in await _fetchall(
            db_engine,
            "SELECT category, title, body FROM notifications WHERE organisation_id = :oid AND category = 'guardrails.tool_event_stream_unavailable'",
            {"oid": str(test_org)},
        )
        if str(run_id) in row.title
    ]
    assert len(notifications) == 1
    assert "reported fact" in notifications[0].body

    run_row = await _fetchone(db_engine, "SELECT status FROM runs WHERE id = :rid", {"rid": str(run_id)})
    assert run_row.status == "pending"


async def test_absence_sweep_marks_silent_stream_unavailable_and_notifies(
    tool_event_client: AsyncClient,
    db_engine: AsyncEngine,
    app_engine: AsyncEngine,
    test_org: uuid.UUID,
    test_user: uuid.UUID,
) -> None:
    run_id = await _create_run(db_engine, test_org, test_user)
    token = await _mint_run_key(db_engine, test_org, run_id, test_user)
    path = _TOOL_EVENT_PATH.format(run_id=run_id)

    first = await tool_event_client.post(path, json=_event(call_id="call-1", seq=1), headers=_headers(token))
    assert first.status_code == 200
    stale_at = datetime.now(UTC) - timedelta(seconds=_absence_window_seconds() + 60)
    async with db_engine.connect() as conn, conn.begin():
        await conn.execute(
            text("UPDATE run_tool_event_streams SET last_accepted_at = :ts WHERE run_id = :rid"),
            {"ts": stale_at, "rid": str(run_id)},
        )

    factory = async_sessionmaker(db_engine, expire_on_commit=False)
    result = await sweep_tool_event_stream_absence(factory, engine=app_engine)

    assert result["scanned"] >= 1
    assert result["marked"] >= 1
    stream = await _stream_row(db_engine, run_id)
    assert stream.unavailable is True
    assert stream.unavailable_reason == UNAVAILABLE_REASON_ABSENCE_WINDOW
    audit = [row for row in await _audit_rows(db_engine, test_org, TOOL_EVENT_STREAM_UNAVAILABLE_AUDIT_EVENT) if row.payload_json["run_id"] == str(run_id)]
    assert len(audit) == 1
    assert audit[0].payload_json["reason"] == UNAVAILABLE_REASON_ABSENCE_WINDOW
    notifications = [
        row
        for row in await _fetchall(
            db_engine,
            "SELECT category, title FROM notifications WHERE organisation_id = :oid AND category = 'guardrails.tool_event_stream_unavailable'",
            {"oid": str(test_org)},
        )
        if str(run_id) in row.title
    ]
    assert len(notifications) == 1


async def test_absence_sweep_marks_stale_non_terminal_and_skips_terminal(
    tool_event_client: AsyncClient,
    db_engine: AsyncEngine,
    app_engine: AsyncEngine,
    test_org: uuid.UUID,
    test_user: uuid.UUID,
) -> None:
    active_run = await _create_run(db_engine, test_org, test_user)
    terminal_run = await _create_run(db_engine, test_org, test_user)
    active_token = await _mint_run_key(db_engine, test_org, active_run, test_user)
    terminal_token = await _mint_run_key(db_engine, test_org, terminal_run, test_user)
    for run_id, token in ((active_run, active_token), (terminal_run, terminal_token)):
        response = await tool_event_client.post(
            _TOOL_EVENT_PATH.format(run_id=run_id),
            json=_event(call_id="call-1", seq=1),
            headers=_headers(token),
        )
        assert response.status_code == 200
    stale_at = datetime.now(UTC) - timedelta(seconds=_absence_window_seconds() + 60)
    async with db_engine.connect() as conn, conn.begin():
        await conn.execute(
            text("UPDATE run_tool_event_streams SET last_accepted_at = :ts WHERE run_id IN (:r1, :r2)"),
            {"ts": stale_at, "r1": str(active_run), "r2": str(terminal_run)},
        )
    await _set_run_status(db_engine, terminal_run, "complete")

    factory = async_sessionmaker(db_engine, expire_on_commit=False)
    await sweep_tool_event_stream_absence(factory, engine=app_engine)

    active_stream = await _stream_row(db_engine, active_run)
    assert active_stream.unavailable is True
    terminal_stream = await _stream_row(db_engine, terminal_run)
    assert terminal_stream.unavailable is False


async def test_healthy_stream_after_quiet_spell_stays_available_on_resume(
    tool_event_client: AsyncClient,
    db_engine: AsyncEngine,
    app_engine: AsyncEngine,
    test_org: uuid.UUID,
    test_user: uuid.UUID,
) -> None:
    run_id = await _create_run(db_engine, test_org, test_user)
    token = await _mint_run_key(db_engine, test_org, run_id, test_user)
    path = _TOOL_EVENT_PATH.format(run_id=run_id)
    first = await tool_event_client.post(path, json=_event(call_id="call-1", seq=1), headers=_headers(token))
    assert first.status_code == 200
    stale_at = datetime.now(UTC) - timedelta(seconds=_absence_window_seconds() + 60)
    async with db_engine.connect() as conn, conn.begin():
        await conn.execute(
            text("UPDATE run_tool_event_streams SET last_accepted_at = :ts WHERE run_id = :rid"),
            {"ts": stale_at, "rid": str(run_id)},
        )

    resumed = await tool_event_client.post(path, json=_event(call_id="call-2", seq=2), headers=_headers(token))
    assert resumed.status_code == 200
    assert resumed.json()["status"] == "accepted"
    assert resumed.json()["stream_unavailable"] is False
    factory = async_sessionmaker(db_engine, expire_on_commit=False)
    await sweep_tool_event_stream_absence(factory, engine=app_engine)
    stream = await _stream_row(db_engine, run_id)
    assert stream.unavailable is False


async def test_absence_sweep_marks_zero_event_old_stream_unavailable(
    db_engine: AsyncEngine,
    app_engine: AsyncEngine,
    test_org: uuid.UUID,
    test_user: uuid.UUID,
) -> None:
    run_id = await _create_run(db_engine, test_org, test_user)
    factory = async_sessionmaker(db_engine, expire_on_commit=False)
    async with factory() as session, session.begin():
        await set_rls_org(session, test_org)
        outcome = await record_auth_rejection(session, org_id=test_org, run_id=run_id, reason="missing_credential")
    assert outcome is not None
    stale_at = datetime.now(UTC) - timedelta(seconds=_absence_window_seconds() + 60)
    async with db_engine.connect() as conn, conn.begin():
        await conn.execute(
            text("UPDATE run_tool_event_streams SET created_at = :ts WHERE run_id = :rid"),
            {"ts": stale_at, "rid": str(run_id)},
        )

    await sweep_tool_event_stream_absence(factory, engine=app_engine)

    stream = await _stream_row(db_engine, run_id)
    assert stream.unavailable is True
    assert stream.unavailable_reason == UNAVAILABLE_REASON_ABSENCE_WINDOW


async def test_concurrent_first_stream_rejections_do_not_race(
    db_engine: AsyncEngine,
    test_org: uuid.UUID,
    test_user: uuid.UUID,
) -> None:
    run_id = await _create_run(db_engine, test_org, test_user)
    factory = async_sessionmaker(db_engine, expire_on_commit=False)

    async def _reject() -> Any:
        async with factory() as session, session.begin():
            await set_rls_org(session, test_org)
            return await record_auth_rejection(session, org_id=test_org, run_id=run_id, reason="missing_credential")

    results = await asyncio.gather(_reject(), _reject())

    assert sorted(result.rejected_count for result in results) == [1, 2]
    stream = await _stream_row(db_engine, run_id)
    assert stream.rejected_count == 2


async def test_viewer_jwt_leaves_stream_untouched_and_admin_jwt_is_counted(
    tool_event_client: AsyncClient,
    db_engine: AsyncEngine,
    test_org: uuid.UUID,
    test_user: uuid.UUID,
) -> None:
    run_id = await _create_run(db_engine, test_org, test_user)
    admin_token = create_access_token(
        subject=f"user-{test_user.hex[:8]}",
        secret_key="a" * 32,
        organisation_id=str(test_org),
        account_id=str(test_user),
        org_role="admin",
        client_kind="browser",
    )
    viewer_id = uuid.uuid4()
    viewer_token = create_access_token(
        subject=f"viewer-{viewer_id.hex[:8]}",
        secret_key="a" * 32,
        organisation_id=str(test_org),
        account_id=str(viewer_id),
        org_role="viewer",
        client_kind="browser",
    )
    async with db_engine.connect() as conn, conn.begin():
        await conn.execute(
            text("INSERT INTO accounts (id, email, display_name, auth_provider, active, password_hash) VALUES (:id, :email, :name, 'local', true, 'hash')"),
            {"id": str(viewer_id), "email": f"viewer-{viewer_id.hex[:8]}@test.local", "name": "Viewer"},
        )
        await conn.execute(
            text("INSERT INTO org_memberships (id, account_id, organisation_id, role) VALUES (:mid, :aid, :oid, 'viewer')"),
            {"mid": str(uuid.uuid4()), "aid": str(viewer_id), "oid": str(test_org)},
        )
    path = _TOOL_EVENT_PATH.format(run_id=run_id)

    first_viewer = await tool_event_client.post(path, json=_event(), headers=_headers(viewer_token))
    assert first_viewer.status_code == 403
    assert await _stream_row(db_engine, run_id) is None
    audit = [row for row in await _audit_rows(db_engine, test_org, TOOL_EVENT_REJECTED_AUDIT_EVENT) if row.payload_json["run_id"] == str(run_id)]
    assert not audit
    notifications = [
        row
        for row in await _fetchall(
            db_engine,
            "SELECT category, title FROM notifications WHERE organisation_id = :oid AND category = 'guardrails.tool_event_stream_unavailable'",
            {"oid": str(test_org)},
        )
        if str(run_id) in row.title
    ]
    assert not notifications

    admin_response = await tool_event_client.post(path, json=_event(), headers=_headers(admin_token))
    assert admin_response.status_code == 403
    stream = await _stream_row(db_engine, run_id)
    assert stream.rejected_count == 1
    audit = [row for row in await _audit_rows(db_engine, test_org, TOOL_EVENT_REJECTED_AUDIT_EVENT) if row.payload_json["run_id"] == str(run_id)]
    assert len(audit) == 1
    assert audit[0].payload_json["reason"] == "not_run_scoped_runner_credential"

    second_viewer = await tool_event_client.post(path, json=_event(), headers=_headers(viewer_token))
    assert second_viewer.status_code == 403
    stream = await _stream_row(db_engine, run_id)
    assert stream.rejected_count == 1
    audit = [row for row in await _audit_rows(db_engine, test_org, TOOL_EVENT_REJECTED_AUDIT_EVENT) if row.payload_json["run_id"] == str(run_id)]
    assert len(audit) == 1


async def test_absence_sweep_does_not_mark_or_create_a_run_with_no_stream(
    db_engine: AsyncEngine,
    app_engine: AsyncEngine,
    test_org: uuid.UUID,
    test_user: uuid.UUID,
) -> None:
    run_id = await _create_run(db_engine, test_org, test_user)
    factory = async_sessionmaker(db_engine, expire_on_commit=False)
    result = await sweep_tool_event_stream_absence(factory, engine=app_engine)
    assert result["errors"] == 0
    assert await _stream_row(db_engine, run_id) is None
    assert not [row for row in await _audit_rows(db_engine, test_org, TOOL_EVENT_STREAM_UNAVAILABLE_AUDIT_EVENT) if row.payload_json["run_id"] == str(run_id)]
    notifications = [
        row
        for row in await _fetchall(
            db_engine,
            "SELECT category, title FROM notifications WHERE organisation_id = :oid AND category = 'guardrails.tool_event_stream_unavailable'",
            {"oid": str(test_org)},
        )
        if str(run_id) in row.title
    ]
    assert not notifications


async def test_tool_event_rows_and_streams_are_org_scoped_under_rls(
    db_engine: AsyncEngine,
    app_engine: AsyncEngine,
    tool_event_client: AsyncClient,
    test_org: uuid.UUID,
    test_user: uuid.UUID,
) -> None:
    run_id = await _create_run(db_engine, test_org, test_user)
    token = await _mint_run_key(db_engine, test_org, run_id, test_user)
    response = await tool_event_client.post(
        _TOOL_EVENT_PATH.format(run_id=run_id),
        json=_event(),
        headers=_headers(token),
    )
    assert response.status_code == 200

    factory = async_sessionmaker(app_engine, expire_on_commit=False)
    async with factory() as session, session.begin():
        await set_rls_org(session, test_org)
        own_events = (await session.execute(text("SELECT count(*) FROM run_tool_events WHERE run_id = :rid"), {"rid": str(run_id)})).scalar_one()
        own_streams = (await session.execute(text("SELECT count(*) FROM run_tool_event_streams WHERE run_id = :rid"), {"rid": str(run_id)})).scalar_one()
    assert own_events == 1
    assert own_streams == 1

    foreign_org = uuid.uuid4()
    async with factory() as session, session.begin():
        await set_rls_org(session, foreign_org)
        foreign_events = (await session.execute(text("SELECT count(*) FROM run_tool_events WHERE run_id = :rid"), {"rid": str(run_id)})).scalar_one()
        foreign_streams = (await session.execute(text("SELECT count(*) FROM run_tool_event_streams WHERE run_id = :rid"), {"rid": str(run_id)})).scalar_one()
    assert foreign_events == 0
    assert foreign_streams == 0


async def test_invalid_run_id_path_is_rejected_before_auth(tool_event_client: AsyncClient) -> None:
    response = await tool_event_client.post("/api/v1/runs/not-a-uuid/tool-events", json=_event())
    assert response.status_code == 422


async def test_unknown_run_without_credential_returns_401_without_recording(tool_event_client: AsyncClient) -> None:
    response = await tool_event_client.post(_TOOL_EVENT_PATH.format(run_id=uuid.uuid4()), json=_event())
    assert response.status_code == 401


async def test_unauthenticated_401_records_throttled_system_audit_without_target_org_writes(
    tool_event_client: AsyncClient,
    db_engine: AsyncEngine,
    test_org: uuid.UUID,
    test_user: uuid.UUID,
) -> None:
    run_id = await _create_run(db_engine, test_org, test_user)
    path = _TOOL_EVENT_PATH.format(run_id=run_id)
    logging_config._unattributed_last_persisted.clear()
    logging_config._unattributed_admission_times.clear()
    logging_config._unattributed_system_role_warned = False
    try:
        before = await _fetchone(
            db_engine,
            "SELECT occurrence_count FROM unattributed_error_aggregates WHERE status_code = 401 AND error_class = 'ToolEventAuthRejection.missing_credential'",
            {},
        )
        baseline = before.occurrence_count if before is not None else 0

        for _ in range(3):
            response = await tool_event_client.post(path, json=_event())
            assert response.status_code == 401

        rows = await _fetchall(
            db_engine,
            "SELECT route, occurrence_count, context_json, message FROM unattributed_error_aggregates WHERE status_code = 401 AND error_class = 'ToolEventAuthRejection.missing_credential' ORDER BY last_seen",
            {},
        )
        assert len(rows) == 1
        assert rows[0].occurrence_count == baseline + 1
        assert rows[0].context_json is not None
        assert rows[0].context_json["run_id"] == str(run_id)
        assert rows[0].context_json["reason"] == "missing_credential"
        assert "missing_credential" in rows[0].message

        assert await _stream_row(db_engine, run_id) is None
        assert not await _event_rows(db_engine, run_id)
        rejected_audit = [row for row in await _audit_rows(db_engine, test_org, TOOL_EVENT_REJECTED_AUDIT_EVENT) if row.payload_json["run_id"] == str(run_id)]
        assert not rejected_audit

        logging_config._unattributed_last_persisted.clear()
        again = await tool_event_client.post(path, json=_event())
        assert again.status_code == 401
        updated = await _fetchone(
            db_engine,
            "SELECT occurrence_count FROM unattributed_error_aggregates WHERE status_code = 401 AND error_class = 'ToolEventAuthRejection.missing_credential'",
            {},
        )
        assert updated is not None
        assert updated.occurrence_count == baseline + 2
    finally:
        logging_config._unattributed_last_persisted.clear()
        logging_config._unattributed_admission_times.clear()
        logging_config._unattributed_system_role_warned = False


async def test_unavailable_stream_recovers_on_next_accepted_event_and_can_transition_again(
    tool_event_client: AsyncClient,
    db_engine: AsyncEngine,
    app_engine: AsyncEngine,
    test_org: uuid.UUID,
    test_user: uuid.UUID,
) -> None:
    run_id = await _create_run(db_engine, test_org, test_user)
    token = await _mint_run_key(db_engine, test_org, run_id, test_user)
    path = _TOOL_EVENT_PATH.format(run_id=run_id)
    first = await tool_event_client.post(path, json=_event(call_id="call-1", seq=1), headers=_headers(token))
    assert first.status_code == 200
    stale_at = datetime.now(UTC) - timedelta(seconds=_absence_window_seconds() + 60)
    async with db_engine.connect() as conn, conn.begin():
        await conn.execute(
            text("UPDATE run_tool_event_streams SET last_accepted_at = :ts WHERE run_id = :rid"),
            {"ts": stale_at, "rid": str(run_id)},
        )
    factory = async_sessionmaker(db_engine, expire_on_commit=False)
    await sweep_tool_event_stream_absence(factory, engine=app_engine)
    stream = await _stream_row(db_engine, run_id)
    assert stream.unavailable is True
    assert stream.unavailable_reason == UNAVAILABLE_REASON_ABSENCE_WINDOW

    replay = await tool_event_client.post(path, json=_event(call_id="call-1", seq=1), headers=_headers(token))
    assert replay.status_code == 200
    assert replay.json()["status"] == "duplicate"
    assert replay.json()["stream_unavailable"] is True
    assert (await _stream_row(db_engine, run_id)).unavailable is True

    resumed = await tool_event_client.post(path, json=_event(call_id="call-2", seq=2), headers=_headers(token))
    assert resumed.status_code == 200
    assert resumed.json()["status"] == "accepted"
    assert resumed.json()["stream_unavailable"] is False
    stream = await _stream_row(db_engine, run_id)
    assert stream.unavailable is False
    assert stream.unavailable_reason is None
    assert stream.rejected_count == 0
    assert stream.accepted_count == 2
    recovered_audit = [row for row in await _audit_rows(db_engine, test_org, TOOL_EVENT_STREAM_RECOVERED_AUDIT_EVENT) if row.payload_json["run_id"] == str(run_id)]
    assert len(recovered_audit) == 1
    assert recovered_audit[0].payload_json["previous_reason"] == UNAVAILABLE_REASON_ABSENCE_WINDOW
    assert recovered_audit[0].payload_json["stream_state"] == "available"

    async with db_engine.connect() as conn, conn.begin():
        await conn.execute(
            text("UPDATE run_tool_event_streams SET last_accepted_at = :ts WHERE run_id = :rid"),
            {"ts": stale_at, "rid": str(run_id)},
        )
    second_sweep = await sweep_tool_event_stream_absence(factory, engine=app_engine)
    assert second_sweep["marked"] >= 1
    stream = await _stream_row(db_engine, run_id)
    assert stream.unavailable is True
    unavailable_audit = [row for row in await _audit_rows(db_engine, test_org, TOOL_EVENT_STREAM_UNAVAILABLE_AUDIT_EVENT) if row.payload_json["run_id"] == str(run_id)]
    assert len(unavailable_audit) == 2
    notifications = [
        row
        for row in await _fetchall(
            db_engine,
            "SELECT category, title FROM notifications WHERE organisation_id = :oid AND category = 'guardrails.tool_event_stream_unavailable'",
            {"oid": str(test_org)},
        )
        if str(run_id) in row.title
    ]
    assert len(notifications) == 2


async def test_ingest_route_rate_limits_a_run_budget(
    tool_event_client: AsyncClient,
    db_engine: AsyncEngine,
    test_org: uuid.UUID,
    test_user: uuid.UUID,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from farna.api.routes import tool_events

    monkeypatch.setattr(tool_events, "_tool_event_ingest_limiter", TokenBucketRegistry(rate=1 / 60.0, burst=1))
    run_id = await _create_run(db_engine, test_org, test_user)
    token = await _mint_run_key(db_engine, test_org, run_id, test_user)
    path = _TOOL_EVENT_PATH.format(run_id=run_id)

    first = await tool_event_client.post(path, json=_event(call_id="call-1", seq=1), headers=_headers(token))
    assert first.status_code == 200
    limited = await tool_event_client.post(path, json=_event(call_id="call-2", seq=2), headers=_headers(token))
    assert limited.status_code == 429
    assert len(await _event_rows(db_engine, run_id)) == 1
    stream = await _stream_row(db_engine, run_id)
    assert stream.accepted_count == 1
