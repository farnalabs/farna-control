"""Read-only database access for the upgrade preflight (FAR-3138).

The preflight never migrates and never writes. It reads the database's recorded
schema revision from ``alembic_version`` and, where present, a stored running
release from ``system_config``. Every statement this module issues is a
``SELECT``; the engine additionally opens a PostgreSQL session read-only where
the driver supports it, so a write would be refused by the server even if a
future edit tried one.

The command never requires the application to be running: it opens its own
connection from a database URL (``--db-url``, else ``DATABASE_ADMIN_URL``, else
``DATABASE_URL``).
"""

from __future__ import annotations

import json
import os
from typing import TYPE_CHECKING

from sqlalchemy.exc import SQLAlchemyError

if TYPE_CHECKING:
    from sqlalchemy.engine import Connection, Engine

#: Keys under which the optional update-check surface may record a running
#: version. Absent on a release without that surface; read defensively.
_STORED_VERSION_KEYS = ("update_check.last_result", "update_check.config")

#: Best-effort read-only session setting for PostgreSQL (psycopg connect arg).
_PG_READ_ONLY_OPTIONS = "-c default_transaction_read_only=on"


class SchemaReadError(RuntimeError):
    """The database could not be read (connection/URL fault), as opposed to an
    uninitialised database which reads as no recorded revision."""


def database_url_from_env() -> str | None:
    """The admin database URL from the environment, or ``None``.

    ``DATABASE_ADMIN_URL`` (the owner role migrations run as) wins over
    ``DATABASE_URL``, matching :func:`farna.db.alignment.database_url_from_env`.
    """
    for name in ("DATABASE_ADMIN_URL", "DATABASE_URL"):
        value = os.environ.get(name, "").strip()
        if value:
            return value
    return None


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


def read_stored_release(connection: Connection) -> str | None:
    """A stored *running* release from ``system_config``, if this release records one.

    Best-effort and read-only: any fault (no table, no row, unreadable JSON)
    returns ``None`` rather than failing the preflight. Only a
    ``running_version`` is accepted - a ``latest_version`` is the newest release
    available, not the release that produced the schema, so using it here would
    misreport the database's release.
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
