"""Write the database's release identity during the migration step.

The database records the release that produced its schema in a dedicated
single-row ``schema_release`` record (ADR 072 Open 2). The single migration
owner - the Alembic environment that every upgrade path runs through - writes it
after a successful online upgrade, so any process can compute the release
distance between the database and its own image.

This module issues one idempotent upsert. It deliberately knows nothing about
the caller: the env passes a live connection and this image's release. Importing
it never touches a database.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from sqlalchemy import inspect, text

if TYPE_CHECKING:
    from sqlalchemy.engine import Connection

__all__ = ["IDENTITY_ID", "TABLE_NAME", "stamp_release_identity"]

#: The single-row carrier, created by migration 0379 (expand-only).
TABLE_NAME = "schema_release"

#: The fixed primary key; the table's CHECK constraint keeps it a singleton.
IDENTITY_ID = 1

# ``stamped_at`` is taken from the database clock, not a Python value: it is the
# same on every backend (no SQLite datetime adapter needed) and reflects when the
# database recorded the identity, not when a caller's process read its clock.
_UPSERT = text("INSERT INTO schema_release (id, release, stamped_at) VALUES (:id, :release, CURRENT_TIMESTAMP) ON CONFLICT (id) DO UPDATE SET release = EXCLUDED.release, stamped_at = CURRENT_TIMESTAMP")


def stamp_release_identity(connection: Connection, release: str) -> bool:
    """Record *release* as the database's schema identity; return whether it wrote.

    The carrier table is introduced by migration 0379. A partial upgrade that
    stops before it - or an Alembic run against a database that predates the
    carrier - legitimately has no identity yet, so ``False`` is returned and the
    caller logs "identity not stamped" rather than crashing the migration. Every
    other fault (a broken connection, a malformed table) propagates: this runs
    inside the migration transaction, and a real write failure must not be
    swallowed.

    Idempotent: the upsert always leaves exactly one row, at the fixed id.
    """
    if not inspect(connection).has_table(TABLE_NAME):
        return False
    connection.execute(_UPSERT, {"id": IDENTITY_ID, "release": release})
    return True
