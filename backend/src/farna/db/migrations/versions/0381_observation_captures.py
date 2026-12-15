"""OBS-01 - durable allowlisted observation capture records.

Adds ``observation_captures``: one row per captured observation record, keyed
to its run. The payload is validated against the closed capture allowlist in
``farna.capture.contract`` before insert, so only metadata and configuration
ever persist.

Shape
-----
* ``run_id`` FK -> ``runs.id`` ``ON DELETE CASCADE``: the run is the aggregate
  parent and the run-retention purge removes captures with the run.
* ``capture_class`` is CHECK-constrained to the closed capture-class
  vocabulary (configuration snapshot, governance event, tool-call and
  model-call metadata, approval, policy decision).
* ``schema_version`` records the capture contract version used for validation.
* ``payload`` is ``jsonb`` (matches ``JSONB_COL`` in the ORM model).
* ``captured_at`` is the insert instant.

Tenancy
-------
Deliberately no ``organisation_id`` and no RLS policy, the same aggregate-child
shape as ``run_events`` (0376). Every application read resolves the parent run
under the caller's organisation context first, then filters by ``run_id``.

Cost / safety
-------------
One new table and two indexes. No existing table is touched, no row rewrite,
no backfill.

Downgrade
---------
Drops ``observation_captures``. **DATA LOSS** for every capture written after
this migration.

Revision ID: 0381_observation_captures
Revises: 0380_pipeline_create_idempotency
Create Date: 2026-12-15
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "0381_observation_captures"
down_revision: str | None = "0380_pipeline_create_idempotency"
branch_labels = None
depends_on = None

_GRANT_IF_ROLE_EXISTS = """
DO $$
BEGIN
    IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = '__ROLE__') THEN
        EXECUTE 'GRANT SELECT,INSERT,DELETE,UPDATE ON TABLE public.__TABLE__ TO __ROLE__';
    END IF;
END $$;
"""

_APP_ROLES: tuple[str, ...] = ("farna_control_app", "farna_control_system")

_UUID_DEFAULT_SQL = "gen_random_uuid()"

_CAPTURE_CLASSES = (
    "configuration_snapshot",
    "governance_event",
    "tool_call_metadata",
    "model_call_metadata",
    "approval",
    "policy_decision",
)
_CAPTURE_CLASS_CHECK = "capture_class IN (" + ", ".join(f"'{value}'" for value in _CAPTURE_CLASSES) + ")"


def _grant(table: str) -> None:
    for role in _APP_ROLES:
        # migration-gate: additive-sql
        op.execute(_GRANT_IF_ROLE_EXISTS.replace("__ROLE__", role).replace("__TABLE__", table))


def upgrade() -> None:
    op.create_table(
        "observation_captures",
        sa.Column("id", sa.Uuid(), server_default=sa.text(_UUID_DEFAULT_SQL), nullable=False),
        sa.Column("run_id", sa.Uuid(), nullable=False),
        sa.Column("capture_class", sa.String(length=64), nullable=False),
        sa.Column("schema_version", sa.String(length=16), server_default=sa.text("'1'"), nullable=False),
        sa.Column("payload", postgresql.JSONB(astext_type=sa.Text()), nullable=False),
        sa.Column("captured_at", sa.DateTime(timezone=True), server_default=sa.text("CURRENT_TIMESTAMP"), nullable=False),
        sa.PrimaryKeyConstraint("id", name="pk_observation_captures"),
        sa.ForeignKeyConstraint(
            ["run_id"],
            ["runs.id"],
            ondelete="CASCADE",
            name="fk_observation_captures_run_id",
        ),
        sa.CheckConstraint(_CAPTURE_CLASS_CHECK, name="ck_observation_captures_class"),
    )
    op.create_index("ix_observation_captures_run_id", "observation_captures", ["run_id"])
    op.create_index("ix_observation_captures_run_class", "observation_captures", ["run_id", "capture_class"])
    _grant("observation_captures")


def downgrade() -> None:
    op.drop_index("ix_observation_captures_run_class", table_name="observation_captures")
    op.drop_index("ix_observation_captures_run_id", table_name="observation_captures")
    op.drop_table("observation_captures")
