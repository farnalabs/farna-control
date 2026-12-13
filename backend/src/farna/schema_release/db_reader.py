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
from typing import TYPE_CHECKING

from sqlalchemy.exc import SQLAlchemyError

#: Reuse the ONE env-URL reader the startup paths use, so the preflight resolves
#: ``DATABASE_ADMIN_URL``/``DATABASE_URL`` with identical precedence (no copy).
from farna.db.alignment import database_url_from_env

__all__ = [
    "SOURCE_ECHO",
    "SOURCE_IDENTITY",
    "SOURCE_UNRECORDED",
    "SchemaReadError",
    "database_url_from_env",
    "open_read_only_engine",
    "read_alembic_revisions",
    "read_release_identity",
    "read_stored_release",
]

if TYPE_CHECKING:
    from sqlalchemy.engine import Connection, Engine

#: The dedicated single-row release-identity record, stamped by the
#: migration owner. Absent on a database that has not yet applied migration 0379.
_IDENTITY_TABLE = "schema_release"
_IDENTITY_ROW_ID = 1

#: Keys under which the optional update-check surface may record a running
#: version. Absent on a release without that surface; read defensively.
_STORED_VERSION_KEYS = ("update_check.last_result", "update_check.config")

#: Where a read release came from. The identity record is authoritative; the
#: update-check echo is a best-effort fallback.
SOURCE_IDENTITY = "schema_release"
SOURCE_ECHO = "system_config"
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


def _read_identity_release(connection: Connection) -> str | None:
    """The stamped release from ``schema_release``, or ``None`` when absent/unreadable."""
    from sqlalchemy import text

    try:
        row = connection.execute(
            text("SELECT release FROM schema_release WHERE id = :id"),
            {"id": _IDENTITY_ROW_ID},
        ).fetchone()
    except SQLAlchemyError:
        # The carrier table is introduced by migration 0379; absent on an older
        # database is a legitimate "identity not recorded yet", not a fault.
        return None
    if row is None:
        return None
    value = row[0]
    if isinstance(value, str) and value.strip():
        return value.strip()
    return None


def _read_update_check_echo(connection: Connection) -> str | None:
    """A stored *running* release from the update-check surface, if it recorded one.

    Best-effort and read-only: any fault (no table, no row, unreadable JSON)
    returns ``None``. Only a ``running_version`` is accepted - a
    ``latest_version`` is the newest release available, not the release that
    produced the schema, so using it here would misreport the database's release.
    """
    from sqlalchemy import text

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


def read_stored_release(connection: Connection) -> str | None:
    """The database's recorded release, or ``None``.

    Convenience wrapper over :func:`read_release_identity` for callers that only
    need the release string. Identity first, update-check echo as a fallback.
    """
    release, _source = read_release_identity(connection)
    return release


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
