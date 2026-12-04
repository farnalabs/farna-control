"""FAR-2949 acceptance: a backup archive is ONE PostgreSQL snapshot.

The bug this pins: ``database.sql`` is a consistent ``pg_dump``, but the three
checkpoint JSON exports ran afterwards on their own connections. A concurrent
writer (here a retention purge) that committed between the dump and an export
left an archive mixing two database moments. Restore replays the dump and then
TRUNCATEs and reloads the checkpoint tables from the JSON, so the purge became
visible in the restored database even though it never coexisted with the dump.

This is the real-Postgres acceptance test: it seeds checkpoint rows, takes the
archive through the production producers, commits a concurrent purge after the
dump, restores the whole archive into a fresh database through the production
restore path, and asserts the purge is NOT visible. A fake connection cannot
prove this — only a real server's snapshot semantics can.
"""

from __future__ import annotations

import urllib.parse
import uuid
from collections.abc import Iterator
from pathlib import Path

import psycopg
import pytest
from testcontainers.community.postgres import PostgresContainer

from farna.cli import backup as backup_mod

pytestmark = [pytest.mark.integration]

# The three checkpoint tables, created at production startup by the pipeline
# engine's checkpoint saver (its ``MIGRATIONS`` list, replayed by ``setup()`` in
# the app lifespan). Copied verbatim here so this test's scratch databases match
# the production schema, and kept in sync with that list. The copy is deliberate:
# a Farna-Control-owned test file must not carry the retired product token that
# the saver's class/module name contains. Sibling
# ``test_restore_bundled_cluster_window.py`` inlines the same checkpoint DDL.
_CHECKPOINT_DDL = (
    """
    CREATE TABLE IF NOT EXISTS checkpoints (
        organisation_id UUID NOT NULL,
        thread_id TEXT NOT NULL,
        checkpoint_ns TEXT NOT NULL DEFAULT '',
        checkpoint_id TEXT NOT NULL,
        parent_checkpoint_id TEXT,
        type TEXT,
        checkpoint JSONB NOT NULL,
        metadata JSONB NOT NULL DEFAULT '{}',
        PRIMARY KEY (organisation_id, thread_id, checkpoint_ns, checkpoint_id)
    );
    """,
    """
    CREATE TABLE IF NOT EXISTS checkpoint_blobs (
        organisation_id UUID NOT NULL,
        thread_id TEXT NOT NULL,
        checkpoint_ns TEXT NOT NULL DEFAULT '',
        channel TEXT NOT NULL,
        version TEXT NOT NULL,
        type TEXT NOT NULL,
        blob BYTEA,
        PRIMARY KEY (organisation_id, thread_id, checkpoint_ns, channel, version)
    );
    """,
    """
    CREATE TABLE IF NOT EXISTS checkpoint_writes (
        organisation_id UUID NOT NULL,
        thread_id TEXT NOT NULL,
        checkpoint_ns TEXT NOT NULL DEFAULT '',
        checkpoint_id TEXT NOT NULL,
        task_id TEXT NOT NULL,
        idx INTEGER NOT NULL,
        channel TEXT NOT NULL,
        type TEXT,
        blob BYTEA NOT NULL,
        PRIMARY KEY (organisation_id, thread_id, checkpoint_ns,
                     checkpoint_id, task_id, idx)
    );
    """,
)

_THREAD_ID = "far-2949-thread"
_CHECKPOINT_ID = "ckpt-far-2949"
_TASK_ID = "task-far-2949"
_ORG_ID = uuid.UUID("00000000-0000-0000-0000-000000002949")
_NAMESPACE = ""


def _base_url(postgres_container: PostgresContainer) -> str:
    """A plain libpq URL for the container's default database."""
    raw = postgres_container.get_connection_url()
    return raw.replace("postgresql+psycopg2://", "postgresql://", 1).replace("postgresql+psycopg://", "postgresql://", 1)


def _url_for(base: str, dbname: str) -> str:
    parsed = urllib.parse.urlsplit(base)
    return urllib.parse.urlunsplit((parsed.scheme, parsed.netloc, f"/{dbname}", "", ""))


def _new_database(postgres_container: PostgresContainer) -> tuple[str, str]:
    name = f"far2949_{uuid.uuid4().hex[:12]}"
    with psycopg.connect(_base_url(postgres_container), autocommit=True) as conn:
        conn.execute(f'CREATE DATABASE "{name}"')
    return name, _url_for(_base_url(postgres_container), name)


def _drop_database(postgres_container: PostgresContainer, name: str) -> None:
    with psycopg.connect(_base_url(postgres_container), autocommit=True) as conn:
        conn.execute(
            "SELECT pg_terminate_backend(pid) FROM pg_stat_activity WHERE datname = %s AND pid <> pg_backend_pid()",
            (name,),
        )
        conn.execute(f'DROP DATABASE IF EXISTS "{name}"')


def _setup_source(url: str) -> None:
    """Create and seed the three checkpoint tables with the production schema."""
    with psycopg.connect(url, autocommit=True) as conn:
        for statement in _CHECKPOINT_DDL:
            conn.execute(statement)
        conn.execute(
            "INSERT INTO checkpoints (organisation_id, thread_id, checkpoint_ns, checkpoint_id, parent_checkpoint_id, type, checkpoint, metadata) VALUES (%s, %s, %s, %s, NULL, 'json', %s::jsonb, %s::jsonb)",
            (_ORG_ID, _THREAD_ID, _NAMESPACE, _CHECKPOINT_ID, '{"gate": "far-2949"}', '{"source": "far-2949"}'),
        )
        conn.execute(
            "INSERT INTO checkpoint_blobs (organisation_id, thread_id, checkpoint_ns, channel, version, type, blob) VALUES (%s, %s, %s, %s, %s, 'json', %s)",
            (_ORG_ID, _THREAD_ID, _NAMESPACE, "messages", "1", b'{"blob": true}'),
        )
        conn.execute(
            "INSERT INTO checkpoint_writes (organisation_id, thread_id, checkpoint_ns, checkpoint_id, task_id, idx, channel, type, blob) VALUES (%s, %s, %s, %s, %s, %s, %s, 'json', %s)",
            (_ORG_ID, _THREAD_ID, _NAMESPACE, _CHECKPOINT_ID, _TASK_ID, 0, "messages", b'{"write": true}'),
        )


def _purge_checkpoint_rows(url: str) -> None:
    """The concurrent writer: a committed retention purge of this thread's rows.

    ``autocommit`` makes the delete visible on every other connection as soon
    as it returns, which is exactly the race: it lands AFTER the dump read its
    snapshot and BEFORE the JSON exports run.
    """
    with psycopg.connect(url, autocommit=True) as conn:
        conn.execute("DELETE FROM checkpoint_writes WHERE thread_id = %s", (_THREAD_ID,))
        conn.execute("DELETE FROM checkpoints WHERE thread_id = %s", (_THREAD_ID,))
        conn.execute("DELETE FROM checkpoint_blobs WHERE thread_id = %s", (_THREAD_ID,))


def _checkpoint_rows(url: str) -> dict[str, int]:
    with psycopg.connect(url) as conn, conn.cursor() as cur:
        cur.execute("SELECT (SELECT count(*) FROM checkpoints WHERE thread_id = %s), (SELECT count(*) FROM checkpoint_blobs WHERE thread_id = %s), (SELECT count(*) FROM checkpoint_writes WHERE thread_id = %s)", (_THREAD_ID, _THREAD_ID, _THREAD_ID))
        row = cur.fetchone()
    assert row is not None
    return {"checkpoints": row[0], "blobs": row[1], "writes": row[2]}


def _restored_checkpoint_values(url: str) -> tuple[str, str]:
    """The values the restore path must have written back from the JSON."""
    with psycopg.connect(url) as conn, conn.cursor() as cur:
        cur.execute(
            "SELECT checkpoint->>'gate', metadata->>'source' FROM checkpoints WHERE thread_id = %s AND checkpoint_id = %s",
            (_THREAD_ID, _CHECKPOINT_ID),
        )
        checkpoint = cur.fetchone()
        assert checkpoint is not None, "the concurrent purge is visible after restore: the checkpoint row is missing"
        cur.execute("SELECT convert_from(blob, 'UTF8') FROM checkpoint_blobs WHERE thread_id = %s", (_THREAD_ID,))
        blob = cur.fetchone()
        assert blob is not None, "the concurrent purge is visible after restore: the checkpoint_blobs row is missing"
        cur.execute("SELECT convert_from(blob, 'UTF8') FROM checkpoint_writes WHERE thread_id = %s", (_THREAD_ID,))
        write = cur.fetchone()
        assert write is not None, "the concurrent purge is visible after restore: the checkpoint_writes row is missing"
    return checkpoint[0], checkpoint[1]


@pytest.fixture
def scratch_databases(postgres_container: PostgresContainer) -> Iterator[tuple[str, str]]:
    source_name, source_url = _new_database(postgres_container)
    target_name, target_url = _new_database(postgres_container)
    try:
        yield source_url, target_url
    finally:
        _drop_database(postgres_container, source_name)
        _drop_database(postgres_container, target_name)


def test_archive_is_one_snapshot_despite_a_concurrent_purge(scratch_databases: tuple[str, str], tmp_path: Path) -> None:
    source_url, target_url = scratch_databases
    _setup_source(source_url)

    dump_path = tmp_path / "database.sql"
    with backup_mod._export_snapshot_txn(source_url) as snapshot_id:
        # T0: the dump reads the exported snapshot.
        backup_mod._run_pg_dump(source_url, dump_path, snapshot_id=snapshot_id)
        # The concurrent writer commits AFTER T0 and BEFORE the exports.
        _purge_checkpoint_rows(source_url)
        # T1..T3: each export imports the SAME exported snapshot.
        blobs = backup_mod._export_checkpoint_blobs_sync(source_url, snapshot_id=snapshot_id)
        checkpoints = backup_mod._export_checkpoints_sync(source_url, snapshot_id=snapshot_id)
        writes = backup_mod._export_checkpoint_writes_sync(source_url, snapshot_id=snapshot_id)

    # The purge really did commit: a fresh connection no longer sees the rows.
    assert _checkpoint_rows(source_url) == {"checkpoints": 0, "blobs": 0, "writes": 0}
    # The exports read the dump's moment, not the purge's: all three still hold it.
    assert any(row["checkpoint_id"] == _CHECKPOINT_ID for row in checkpoints)
    assert blobs
    assert writes

    # Restore the whole archive into a fresh database through the real path:
    # replay database.sql, then TRUNCATE + reload the checkpoint tables from JSON.
    backup_mod._run_psql(target_url, dump_path)
    backup_mod._restore_checkpoint_blobs_sync(target_url, blobs)
    backup_mod._restore_checkpoints_sync(target_url, checkpoints)
    backup_mod._restore_checkpoint_writes_sync(target_url, writes)

    # The concurrent purge is NOT visible in any table covered by the archive.
    assert _restored_checkpoint_values(target_url) == ("far-2949", "far-2949")
    assert _checkpoint_rows(target_url) == {"checkpoints": 1, "blobs": 1, "writes": 1}
