"""FAR-3496 - durable per-account failed-login lockout state.

Adds ``login_lockouts``: one row per normalised-email hash holding the
per-account failure counter, window start, escalating strike count and lockout
expiry. The per-account dimension of brute-force protection lives in
PostgreSQL rather than Redis so a lockout survives a process or Redis restart
in the self-hosted deployment and keeps working when Redis is not configured.

Shape
-----
* ``email_hash`` (String(64), primary key): SHA-256 hex of the trimmed,
  lower-cased email address. The address itself is never stored.
* ``failure_count`` / ``strike_count``: current-window failures and lockout
  count (the latter drives the escalating cool-down).
* ``window_started_at`` / ``locked_until`` / ``last_failed_at``: window start,
  cool-down expiry and most-recent failure instant.
* ``created_at`` / ``updated_at``: standard timestamp columns.
* ``ix_login_lockouts_last_failed_at``: supports the retention/pruning sweep.

Tenancy
-------
Deliberately no ``organisation_id`` and no RLS policy: the table is a global
pre-auth control keyed by the email hash, and an unknown address must be
tracked identically to an existing account so the lockout response is not an
account-enumeration oracle.

Cost / safety
-------------
One new table (bounded rows, pruned opportunistically by the application) and
one index. No existing table is touched and no row is rewritten or backfilled.

Downgrade
---------
Drops ``login_lockouts``. **DATA LOSS** for every failure record and active
lockout at downgrade time.

Revision ID: 0393_login_lockouts
Revises: 0392_agent_catalogue_source
Create Date: 2026-12-22

Rechain note
------------
This migration appends to the existing head instead of being inserted between
already-applied revisions. A database that recorded ``0391_scim_deleted_at``
before this migration existed would skip an inserted ancestor on upgrade and
miss ``login_lockouts`` while reporting the chain at head (staging login 501).
The table-exists guard also keeps fresh databases built from the earlier
inserted chain safe when this revision runs.
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision: str = "0393_login_lockouts"
down_revision: str | None = "0392_agent_catalogue_source"
branch_labels = None
depends_on = None

_TABLE = "login_lockouts"

_GRANT_IF_ROLE_EXISTS = """
DO $$
BEGIN
    IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = '__ROLE__') THEN
        EXECUTE 'GRANT SELECT,INSERT,DELETE,UPDATE ON TABLE public.__TABLE__ TO __ROLE__';
    END IF;
END $$;
"""

_APP_ROLES: tuple[str, ...] = ("farna_control_app", "farna_control_system")


def _grant(table: str) -> None:
    for role in _APP_ROLES:
        # migration-gate: additive-sql
        op.execute(_GRANT_IF_ROLE_EXISTS.replace("__ROLE__", role).replace("__TABLE__", table))


def _table_exists() -> bool:
    # migration-gate: data-only
    return op.get_bind().execute(sa.text("SELECT to_regclass('public.login_lockouts')::text")).scalar() is not None


def upgrade() -> None:
    if not _table_exists():
        op.create_table(
            _TABLE,
            sa.Column("email_hash", sa.String(length=64), nullable=False),
            sa.Column("failure_count", sa.Integer(), server_default=sa.text("0"), nullable=False),
            sa.Column("strike_count", sa.Integer(), server_default=sa.text("0"), nullable=False),
            sa.Column("window_started_at", sa.DateTime(timezone=True), nullable=True),
            sa.Column("locked_until", sa.DateTime(timezone=True), nullable=True),
            sa.Column("last_failed_at", sa.DateTime(timezone=True), nullable=True),
            sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.text("CURRENT_TIMESTAMP"), nullable=False),
            sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.text("CURRENT_TIMESTAMP"), nullable=False),
            sa.PrimaryKeyConstraint("email_hash", name="pk_login_lockouts"),
        )
        op.create_index("ix_login_lockouts_last_failed_at", _TABLE, ["last_failed_at"])
    _grant(_TABLE)


def downgrade() -> None:
    if _table_exists():
        op.drop_index("ix_login_lockouts_last_failed_at", table_name=_TABLE)
        op.drop_table(_TABLE)
