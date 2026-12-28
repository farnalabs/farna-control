"""Real-Postgres integration tests for the checkpointer DDL setup (FAR-3136).

Covers the two database-level guarantees the unit lock-level tests cannot model
on SQLite:

* two ``ModuloPostgresSaver.setup()`` calls against one real Postgres database
  both succeed (the advisory lock serialises them and every statement stays
  idempotent), and every schema-DDL version index is recorded in
  ``checkpoint_migrations``;
* a held checkpointer DDL advisory lock is respected — a setup that cannot take
  its dedicated lock within its budget raises the lock-timeout error instead of
  running DDL concurrently, and succeeds once the lock is released.

The waiting/serialisation ordering itself is proven deterministically by the
lock-level unit test
``tests/unit/pipeline_engine/test_modulo_saver.py::TestCheckpointerDDLLock``;
these tests prove the same lock against a real PostgreSQL server.
"""

from __future__ import annotations

import asyncio
import selectors
import threading
import uuid
from typing import Any

import psycopg
import pytest
from cryptography.fernet import Fernet
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine

from farna.core.pipeline_engine import modulo_saver as ms
from farna.core.pipeline_engine.modulo_saver import (
    _CHECKPOINTER_DDL_LOCK_KEY,
    CHECKPOINTER_MIGRATION_VERSION,
    ModuloPostgresSaver,
    _CheckpointerDDLLockTimeoutError,
)

pytestmark = [pytest.mark.integration]

_FERNET_KEY = Fernet.generate_key().decode()

_saver_loop: asyncio.AbstractEventLoop | None = None


def _run_saver(coro: Any) -> Any:
    """Run a psycopg-backed saver coroutine on a dedicated SelectorEventLoop."""
    global _saver_loop
    if _saver_loop is None or _saver_loop.is_closed():
        _saver_loop = asyncio.SelectorEventLoop(selectors.SelectSelector())
        threading.Thread(target=_saver_loop.run_forever, name="far3136-saver-loop", daemon=True).start()
    future = asyncio.run_coroutine_threadsafe(coro, _saver_loop)
    return future.result(timeout=180)


def _psycopg_url(migrated_db_url: str) -> str:
    """``from_conn_string`` connects via psycopg (v3), not the asyncpg driver."""
    return migrated_db_url.replace("postgresql+asyncpg://", "postgresql://", 1)


async def test_two_concurrent_setups_against_one_database_both_succeed_and_record_versions(
    migrated_db_url: str,
    db_engine: AsyncEngine,
) -> None:
    conn_string = _psycopg_url(migrated_db_url)

    async def _concurrent() -> None:
        async with (
            ModuloPostgresSaver.from_conn_string(conn_string, organisation_id=uuid.uuid4(), fernet_key=_FERNET_KEY) as first,
            ModuloPostgresSaver.from_conn_string(conn_string, organisation_id=uuid.uuid4(), fernet_key=_FERNET_KEY) as second,
        ):
            await asyncio.gather(first.setup(), second.setup())

    _run_saver(_concurrent())

    async with db_engine.connect() as conn:
        rows = (await conn.execute(text("SELECT v FROM checkpoint_migrations ORDER BY v"))).scalars().all()
    assert list(rows) == list(range(CHECKPOINTER_MIGRATION_VERSION + 1))


async def test_setup_times_out_while_another_session_holds_the_ddl_lock(
    migrated_db_url: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(ms, "_CHECKPOINTER_DDL_LOCK_POLL_ATTEMPTS", 1)
    conn_string = _psycopg_url(migrated_db_url)

    async def _blocked_then_unblocked() -> None:
        lock_conn = await psycopg.AsyncConnection.connect(conn_string, autocommit=True)
        try:
            acquired = await lock_conn.execute(
                "SELECT pg_try_advisory_lock(%s, %s)",
                _CHECKPOINTER_DDL_LOCK_KEY,
            )
            acquired_row = await acquired.fetchone()
            assert acquired_row is not None
            assert acquired_row[0] is True
            async with ModuloPostgresSaver.from_conn_string(conn_string, organisation_id=uuid.uuid4(), fernet_key=_FERNET_KEY) as blocked_saver:
                with pytest.raises(_CheckpointerDDLLockTimeoutError):
                    await blocked_saver.setup()
        finally:
            try:
                await lock_conn.execute(
                    "SELECT pg_advisory_unlock(%s, %s)",
                    _CHECKPOINTER_DDL_LOCK_KEY,
                )
            finally:
                await lock_conn.close()
        async with ModuloPostgresSaver.from_conn_string(conn_string, organisation_id=uuid.uuid4(), fernet_key=_FERNET_KEY) as saver:
            await saver.setup()

    _run_saver(_blocked_then_unblocked())
