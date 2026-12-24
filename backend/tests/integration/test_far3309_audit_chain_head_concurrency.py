"""FAR-3309: concurrent first appends must not race the per-org chain-head insert.

With two runner workers starting runs in the same org, both read no chain
head and race to INSERT the single ``audit_chain_heads`` row; one raises
``UniqueViolationError`` on ``ix_audit_chain_heads_organisation_id`` and the
append only survives because the retry re-reads the winner's committed head.
The race is reproduced deterministically here by holding the first append's
transaction open after it has created (but not committed) the head row, then
starting a second independent session and waiting until it is blocked on the
head-row insert. Under the old plain INSERT the second session wakes with an
IntegrityError and logs a retry; under the ON CONFLICT DO NOTHING upsert it
absorbs the conflict with no warning and chains onto the first event.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import uuid
from typing import Any

import pytest
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine, async_sessionmaker

from farna.core.audit_logger import append_audit_event, verify_chain

pytestmark = pytest.mark.integration

_WAIT_TIMEOUT_SECONDS = 15.0


async def _seed_org(engine: AsyncEngine) -> uuid.UUID:
    org_id = uuid.uuid4()
    async with engine.begin() as conn:
        await conn.execute(
            text("INSERT INTO organisations (id, name, slug, settings_json, otel_config_json) VALUES (:id, :name, :slug, '{}'::json, '{}'::json)"),
            {
                "id": str(org_id),
                "name": "FAR-3309 audit head org",
                "slug": f"far3309-{org_id.hex[:8]}",
            },
        )
    return org_id


async def _cleanup_org(engine: AsyncEngine, org_id: uuid.UUID) -> None:
    async with engine.begin() as conn:
        await conn.execute(text("DELETE FROM organisations WHERE id = :oid"), {"oid": str(org_id)})


async def _wait_for_blocked_head_insert(engine: AsyncEngine, blocker_pid: int) -> None:
    """Wait until another backend in this database is blocked by ``blocker_pid``
    on an ``audit_chain_heads`` write.

    Scoped to the specific blocker backend (and this database) so a parallel
    integration run blocked on its own ``audit_chain_heads`` insert can never
    satisfy the wait condition.
    """
    loop = asyncio.get_running_loop()
    deadline = loop.time() + _WAIT_TIMEOUT_SECONDS
    while loop.time() < deadline:
        async with engine.connect() as conn:
            blocked: Any = await conn.scalar(
                text(
                    """
                    SELECT count(*)
                    FROM pg_stat_activity
                    WHERE datname = current_database()
                      AND pid <> :blocker_pid
                      AND state = 'active'
                      AND wait_event IS NOT NULL
                      AND query ILIKE '%audit_chain_heads%'
                      AND query NOT ILIKE '%pg_stat_activity%'
                      AND :blocker_pid = ANY(pg_blocking_pids(pid))
                    """
                ),
                {"blocker_pid": blocker_pid},
            )
        if blocked:
            return
        await asyncio.sleep(0.02)
    raise AssertionError("second append never blocked on the audit chain head insert")


async def _append_second(factory: async_sessionmaker[Any], org_id: uuid.UUID) -> None:
    async with factory() as session, session.begin():
        await append_audit_event(session, org_id=org_id, event_type="far3309.second")


async def test_concurrent_first_appends_do_not_race_chain_head(
    db_engine: AsyncEngine,
    caplog: pytest.LogCaptureFixture,
) -> None:
    org_id = await _seed_org(db_engine)
    factory = async_sessionmaker(db_engine, expire_on_commit=False)
    task_b: asyncio.Task[None] | None = None
    try:
        with caplog.at_level(logging.WARNING, logger="farna.core.audit_logger"):
            async with factory() as session_a, session_a.begin():
                blocker_pid = int(await session_a.scalar(text("SELECT pg_backend_pid()")))
                await append_audit_event(session_a, org_id=org_id, event_type="far3309.first")
                task_b = asyncio.create_task(_append_second(factory, org_id))
                await _wait_for_blocked_head_insert(db_engine, blocker_pid)
                # Leaving session_a.begin() commits the uncommitted head row,
                # unblocking session B.
            if task_b is not None:
                await asyncio.wait_for(task_b, timeout=_WAIT_TIMEOUT_SECONDS)

        integrity_warnings = [record for record in caplog.records if "IntegrityError" in record.getMessage() and record.levelno >= logging.WARNING]
        assert not integrity_warnings, "head creation must not rely on an IntegrityError retry"

        async with factory() as session:
            result = await verify_chain(session, org_id)
            event_count = await session.scalar(
                text("SELECT count(*) FROM audit_events WHERE organisation_id = :oid"),
                {"oid": str(org_id)},
            )
        assert event_count == 2
        assert result["valid"] is True
        assert result["checked_events"] == 2
    finally:
        if task_b is not None and not task_b.done():
            task_b.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await task_b
        await _cleanup_org(db_engine, org_id)
