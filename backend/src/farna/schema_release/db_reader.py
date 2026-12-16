"""Read-only database access for the upgrade preflight.

The preflight never migrates and never writes. It reads the database's recorded
schema revision from ``alembic_version`` and the database's release identity: the
dedicated single-row ``schema_release`` record the migration owner stamps
falling back to an update-check ``running_version`` echo where the
carrier is not present yet. Every statement this module issues is a ``SELECT``;
the engine additionally opens a PostgreSQL session read-only where the driver
supports it, so a write would be refused by the server even if a future edit
tried one.

The command never requires the application to be running: it opens its own
connection from a database URL (``--db-url``, else ``DATABASE_ADMIN_URL``, else
``DATABASE_URL``).
"""

from __future__ import annotations

import json
from typing import TYPE_CHECKING, Any

from sqlalchemy.exc import SQLAlchemyError

#: Reuse the ONE env-URL reader the startup paths use, so the preflight resolves
#: ``DATABASE_ADMIN_URL``/``DATABASE_URL`` with identical precedence (no copy).
from farna.db.alignment import database_url_from_env

__all__ = [
    "SOURCE_ECHO",
    "SOURCE_HEAD",
    "SOURCE_IDENTITY",
    "SOURCE_REVISION",
    "SOURCE_UNRECORDED",
    "SchemaReadError",
    "database_url_from_env",
    "open_read_only_engine",
    "read_alembic_revisions",
    "read_alembic_revisions_async",
    "read_release_identity",
    "read_release_identity_async",
    "read_release_identity_from_url",
    "read_stored_release",
    "resolve_release_identity",
    "resolve_release_identity_async",
]

if TYPE_CHECKING:
    from sqlalchemy.engine import Connection, Engine
    from sqlalchemy.ext.asyncio import AsyncConnection

#: The dedicated single-row release-identity record, stamped by the
#: migration owner. Absent on a database that has not yet applied migration 0379.
_IDENTITY_ROW_ID = 1

#: Keys under which the optional update-check surface may record a running
#: version. Absent on a release without that surface; read defensively.
_STORED_VERSION_KEYS = ("update_check.last_result", "update_check.config")

#: Where a read release came from. The identity record is authoritative; the
#: update-check echo is a best-effort fallback; a database that predates both
#: falls back to the generated revision->release map.
SOURCE_IDENTITY = "schema_release"
SOURCE_ECHO = "system_config"
SOURCE_REVISION = "alembic_version"
SOURCE_HEAD = "this release's head"
SOURCE_UNRECORDED = "unrecorded"

#: Best-effort read-only session setting for PostgreSQL (psycopg connect arg).
_PG_READ_ONLY_OPTIONS = "-c default_transaction_read_only=on"


class SchemaReadError(RuntimeError):
    """The database could not be read (connection/URL fault), as opposed to an
    uninitialised database which reads as no recorded revision."""


def _sync_url(url: str) -> str:
    """Translate a driver URL to a sync SQLAlchemy URL (single translator)."""
    # Reuse the ONE translator the boot guard uses, so the preflight opens the
    # same URL the migration path would.
    from farna.db.alignment import _sync_url as alignment_sync_url

    return alignment_sync_url(url)


def open_read_only_engine(url: str) -> Engine:
    """Build a sync engine whose PostgreSQL session is read-only.

    ``NullPool`` avoids holding a connection open past the command's own scope.
    """
    from sqlalchemy import create_engine
    from sqlalchemy.pool import NullPool

    sync_url = _sync_url(url)
    connect_args: dict[str, object] = {}
    if sync_url.startswith("postgresql"):
        connect_args["options"] = _PG_READ_ONLY_OPTIONS
    return create_engine(sync_url, poolclass=NullPool, connect_args=connect_args)


def _connectivity_probe(connection: Connection) -> None:
    from sqlalchemy import text

    connection.execute(text("SELECT 1"))


def read_alembic_revisions(connection: Connection) -> frozenset[str] | None:
    """The revisions recorded in ``alembic_version``, or ``None`` when the table is absent.

    Issues one connectivity ``SELECT`` and (only then) one ``SELECT`` over
    ``alembic_version``. A missing table (an uninitialised database) is
    ``None``; a connectivity fault propagates as :class:`SchemaReadError`.
    """
    from sqlalchemy import text

    try:
        _connectivity_probe(connection)
    except SQLAlchemyError as exc:
        raise SchemaReadError(f"could not connect to the database: {exc}") from exc
    try:
        rows = connection.execute(text("SELECT version_num FROM alembic_version")).fetchall()
    except SQLAlchemyError:
        # A missing alembic_version table is an uninitialised database, not a fault.
        return None
    return frozenset(str(row[0]) for row in rows)


def _sync_has_table(connection: Connection, name: str) -> bool:
    from sqlalchemy import inspect

    return bool(inspect(connection).has_table(name))


def _has_table(connection: Connection, name: str) -> bool:
    """Whether *name* exists on *connection* (without aborting a PostgreSQL transaction)."""
    try:
        return _sync_has_table(connection, name)
    except SQLAlchemyError:
        return False


async def _has_table_async(connection: AsyncConnection, name: str) -> bool:
    """Async twin of :func:`_has_table`, using the async engine's pooled connection."""
    try:
        return bool(await connection.run_sync(_sync_has_table, name))
    except SQLAlchemyError:
        return False


def _identity_release_value(row: Any) -> str | None:
    """Extract the release string from a ``schema_release`` row, if present."""
    if row is None:
        return None
    value = row[0]
    if isinstance(value, str) and value.strip():
        return value.strip()
    return None


def _read_identity_release(connection: Connection) -> str | None:
    """The stamped release from ``schema_release``, or ``None`` when absent/unreadable."""
    from sqlalchemy import text

    # The carrier table is introduced by migration 0379; check existence first so
    # a pre-0379 PostgreSQL connection is not left in an aborted transaction by a
    # failed SELECT, and so a missing table reads as "not recorded yet".
    if not _has_table(connection, "schema_release"):
        return None
    try:
        row = connection.execute(
            text("SELECT release FROM schema_release WHERE id = :id"),
            {"id": _IDENTITY_ROW_ID},
        ).fetchone()
    except SQLAlchemyError:
        return None
    return _identity_release_value(row)


async def _read_identity_release_async(connection: AsyncConnection) -> str | None:
    """Async twin of :func:`_read_identity_release`."""
    from sqlalchemy import text

    if not await _has_table_async(connection, "schema_release"):
        return None
    try:
        result = await connection.execute(
            text("SELECT release FROM schema_release WHERE id = :id"),
            {"id": _IDENTITY_ROW_ID},
        )
        row = result.fetchone()
    except SQLAlchemyError:
        return None
    return _identity_release_value(row)


def _read_update_check_echo(connection: Connection) -> str | None:
    """A stored *running* release from the update-check surface, if it recorded one.

    Best-effort and read-only: any fault (no table, no row, unreadable JSON)
    returns ``None``. Only a ``running_version`` is accepted - a
    ``latest_version`` is the newest release available, not the release that
    produced the schema, so using it here would misreport the database's release.
    """
    from sqlalchemy import text

    if not _has_table(connection, "system_config"):
        return None
    for key in _STORED_VERSION_KEYS:
        try:
            row = connection.execute(
                text("SELECT value FROM system_config WHERE key = :key"),
                {"key": key},
            ).fetchone()
        except SQLAlchemyError:
            return None
        if row is None:
            continue
        release = _running_release_from_value(row[0])
        if release is not None:
            return release
    return None


async def _read_update_check_echo_async(connection: AsyncConnection) -> str | None:
    """Async twin of :func:`_read_update_check_echo`."""
    from sqlalchemy import text

    if not await _has_table_async(connection, "system_config"):
        return None
    for key in _STORED_VERSION_KEYS:
        try:
            result = await connection.execute(
                text("SELECT value FROM system_config WHERE key = :key"),
                {"key": key},
            )
            row = result.fetchone()
        except SQLAlchemyError:
            return None
        if row is None:
            continue
        release = _running_release_from_value(row[0])
        if release is not None:
            return release
    return None


async def read_alembic_revisions_async(connection: AsyncConnection) -> frozenset[str] | None:
    """Async twin of :func:`read_alembic_revisions` (pooled async connection)."""
    from sqlalchemy import text

    try:
        await connection.execute(text("SELECT 1"))
    except SQLAlchemyError as exc:
        raise SchemaReadError(f"could not connect to the database: {exc}") from exc
    try:
        result = await connection.execute(text("SELECT version_num FROM alembic_version"))
        rows = result.fetchall()
    except SQLAlchemyError:
        return None
    return frozenset(str(row[0]) for row in rows)


def read_release_identity(connection: Connection) -> tuple[str | None, str]:
    """The database's release identity and where it came from.

    Reads the dedicated stamped record first (authoritative), then the
    update-check echo as a best-effort fallback for a database that predates the
    carrier. Returns ``(release, source)`` with source one of
    :data:`SOURCE_IDENTITY`, :data:`SOURCE_ECHO` or :data:`SOURCE_UNRECORDED`.
    """
    identity = _read_identity_release(connection)
    if identity is not None:
        return identity, SOURCE_IDENTITY
    echo = _read_update_check_echo(connection)
    if echo is not None:
        return echo, SOURCE_ECHO
    return None, SOURCE_UNRECORDED


async def read_release_identity_async(connection: AsyncConnection) -> tuple[str | None, str]:
    """Async twin of :func:`read_release_identity` (pooled async connection)."""
    identity = await _read_identity_release_async(connection)
    if identity is not None:
        return identity, SOURCE_IDENTITY
    echo = await _read_update_check_echo_async(connection)
    if echo is not None:
        return echo, SOURCE_ECHO
    return None, SOURCE_UNRECORDED


def read_stored_release(connection: Connection) -> str | None:
    """The database's recorded release, or ``None``.

    Convenience wrapper over :func:`read_release_identity` for callers that only
    need the release string. Identity first, update-check echo as a fallback.
    """
    release, _source = read_release_identity(connection)
    return release


def _resolve_from_revisions(
    resolved: frozenset[str] | None,
    *,
    image_release: str | None,
    image_head: str | None,
) -> tuple[str | None, str]:
    """Resolve a database release from its recorded revision(s), or unrecorded."""
    from .query import release_for_revision

    if resolved and len(resolved) == 1:
        revision = next(iter(resolved))
        mapped = release_for_revision(revision)
        if mapped is not None:
            return mapped, SOURCE_REVISION
        if image_release is not None and image_head is not None and revision == image_head:
            return image_release, SOURCE_HEAD
    return None, SOURCE_UNRECORDED


def resolve_release_identity(
    connection: Connection,
    *,
    revisions: frozenset[str] | None = None,
    image_release: str | None = None,
    image_head: str | None = None,
) -> tuple[str | None, str]:
    """The database's release identity: stamped record, echo, then revision map.

    The dedicated stamped record is authoritative (the migration owner writes
    the release that produced the schema). A database that predates the carrier
    falls back to the update-check echo, and then to the generated
    revision->release map (ADR 072 Open 2). A revision that is not
    mapped but equals this image's own head identifies *image_release*; nothing
    else is invented.

    Returns ``(release, source)`` with source one of :data:`SOURCE_IDENTITY`,
    :data:`SOURCE_ECHO`, :data:`SOURCE_REVISION`, :data:`SOURCE_HEAD` or
    :data:`SOURCE_UNRECORDED`.
    """
    release, source = read_release_identity(connection)
    if release is not None:
        return release, source
    resolved = read_alembic_revisions(connection) if revisions is None else revisions
    return _resolve_from_revisions(resolved, image_release=image_release, image_head=image_head)


async def resolve_release_identity_async(
    connection: AsyncConnection,
    *,
    revisions: frozenset[str] | None = None,
    image_release: str | None = None,
    image_head: str | None = None,
) -> tuple[str | None, str]:
    """Async twin of :func:`resolve_release_identity` on the pooled async engine."""
    release, source = await read_release_identity_async(connection)
    if release is not None:
        return release, source
    resolved = await read_alembic_revisions_async(connection) if revisions is None else revisions
    return _resolve_from_revisions(resolved, image_release=image_release, image_head=image_head)


def read_release_identity_from_url(
    url: str | None = None,
    *,
    image_release: str | None = None,
    image_head: str | None = None,
) -> tuple[str | None, str]:
    """Read the database release identity over a read-only connection from *url*.

    Opens the same read-only sync engine the preflight uses and resolves the
    identity through :func:`resolve_release_identity`. A connectivity/URL fault
    propagates as :class:`SchemaReadError` (or the engine's own error); callers
    decide whether to fail open (boot) or fail closed (preflight).
    """
    url = url or database_url_from_env()
    if not url:
        return None, SOURCE_UNRECORDED
    engine = open_read_only_engine(url)
    try:
        with engine.connect() as connection:
            return resolve_release_identity(connection, image_release=image_release, image_head=image_head)
    finally:
        engine.dispose()


def _running_release_from_value(value: object) -> str | None:
    """Extract a ``running_version`` string from a stored JSON value.

    A JSONB column returns a dict through asyncpg/psycopg, while a plain TEXT
    column (as in the SQLite tests) returns the JSON text; parse both.
    """
    if isinstance(value, str):
        try:
            value = json.loads(value)
        except ValueError:
            return None
    if not isinstance(value, dict):
        return None
    candidate = value.get("running_version")
    if isinstance(candidate, str) and candidate.strip():
        return candidate.strip()
    return None
