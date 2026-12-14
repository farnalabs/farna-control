"""FAR-3204 - record the release that produced the database schema.

Adds ``schema_release``: a single-row record of the release whose image produced
this database's schema, with the time it was stamped. ADR 072 Open 2 makes this
the identity a reader uses to compute the release distance between the database
and an image, instead of guessing a release from the schema revision.

Shape
-----
* ``id`` is a ``smallint`` primary key fixed at ``1`` and held there by
  ``CHECK (id = 1)``: exactly one row, ever.
* ``release`` is the plain ``X.Y.Z`` the migration owner records.
* ``stamped_at`` is when that identity was written.

The row is written by the migration owner (the Alembic environment every upgrade
path runs through) immediately after a successful online upgrade, not by this
migration: the release is this image's version, which a frozen migration file
must not hard-code. The env stamps it in the same transaction as the upgrade, so
the identity and the schema commit together.

Tenancy
-------
Deliberately no ``organisation_id`` and no RLS: this is instance-wide schema
provenance, never tenant data. The app and system roles are granted read/write
so a later writer needs no new migration; ``DELETE`` is withheld because the
identity is not something to remove.

Cost / safety
-------------
One new empty table. No existing table is touched, no row rewrite, no backfill:
an upgrade that applies this migration is immediately followed by the stamp, and
a database that predates it reads as "identity not recorded" until this runs.

Downgrade
---------
Drops ``schema_release``. The identity is re-stamped on the next upgrade, so a
re-upgrade recreates and repopulates it.

Revision ID: 0379_schema_release_identity
Revises: 0378_hitl_claims_pending_expiry_redrive
Create Date: 2026-12-13
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision: str = "0379_schema_release_identity"
down_revision: str | None = "0378_hitl_claims_pending_expiry_redrive"
branch_labels = None
depends_on = None

# Role-guarded grant, the same shape as 0352/0373/0374/0376. __ROLE__ is a
# fixed, code-owned role name, never external input.
_GRANT_IF_ROLE_EXISTS = """
DO $$
BEGIN
    IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = '__ROLE__') THEN
        EXECUTE 'GRANT SELECT,INSERT,UPDATE ON TABLE public.__TABLE__ TO __ROLE__';
    END IF;
END $$;
"""

_APP_ROLES: tuple[str, ...] = ("farna_control_app", "farna_control_system")


def _grant(table: str) -> None:
    for role in _APP_ROLES:
        # Adding privileges to a role that already exists is additive; the gate
        # cannot infer that from the DO block's SQL text.
        # migration-gate: additive-sql
        op.execute(_GRANT_IF_ROLE_EXISTS.replace("__ROLE__", role).replace("__TABLE__", table))


def upgrade() -> None:
    op.create_table(
        "schema_release",
        sa.Column("id", sa.SmallInteger(), server_default=sa.text("1"), nullable=False),
        sa.Column("release", sa.String(length=32), nullable=False),
        sa.Column("stamped_at", sa.DateTime(timezone=True), server_default=sa.text("CURRENT_TIMESTAMP"), nullable=False),
        sa.PrimaryKeyConstraint("id", name="pk_schema_release"),
        sa.CheckConstraint("id = 1", name="ck_schema_release_singleton"),
    )
    _grant("schema_release")


def downgrade() -> None:
    op.drop_table("schema_release")
