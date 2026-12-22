"""FLOOR-03 - recorded detection-only hook and projected-rule outputs.

Adds ``detection_only_outputs``: one row per recorded in-harness hook or
projected rule-file output, keyed to its run. Every row carries reported
provenance naming its author and the canonical detection-only label; the CHECK
constraints reject any other provenance class, a false detection_only flag or
a non-canonical label.

Shape
-----
* ``run_id`` FK -> ``runs.id`` ``ON DELETE CASCADE``: the run is the aggregate
  parent and the run-retention purge removes outputs with the run.
* ``source_kind`` is CHECK-constrained to the closed source vocabulary
  (``in_harness_hook``, ``projected_rule_file``).
* ``output`` is ``jsonb`` (matches ``JSONB_COL`` in the ORM model).
* ``provenance_class`` is CHECK-constrained to ``reported``.
* ``detection_only`` is CHECK-constrained to true.
* ``label`` is CHECK-constrained to ``detection-only``.
* ``recorded_at`` is the insert instant.

Tenancy
-------
Deliberately no ``organisation_id`` and no RLS policy, the same aggregate-child
shape as ``run_events`` (0376) and ``observation_captures`` (0383). Every
application read resolves the parent run under the caller's organisation
context first, then filters by ``run_id``.

Cost / safety
-------------
One new table and two indexes. No existing table is touched, no row rewrite,
no backfill.

Downgrade
---------
Drops ``detection_only_outputs``. **DATA LOSS** for every output written after
this migration.

Revision ID: 0388_detection_only_outputs
Revises: 0387_scim_user_attributes
Create Date: 2026-12-19
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "0388_detection_only_outputs"
down_revision: str | None = "0387_scim_user_attributes"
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

_SOURCE_KINDS = (
    "in_harness_hook",
    "projected_rule_file",
)
_SOURCE_KIND_CHECK = "source_kind IN (" + ", ".join(f"'{value}'" for value in _SOURCE_KINDS) + ")"
_REPORTED_CLASS = "reported"
_DETECTION_ONLY_LABEL = "detection-only"


def _grant(table: str) -> None:
    for role in _APP_ROLES:
        # migration-gate: additive-sql
        op.execute(_GRANT_IF_ROLE_EXISTS.replace("__ROLE__", role).replace("__TABLE__", table))


def upgrade() -> None:
    op.create_table(
        "detection_only_outputs",
        sa.Column("id", sa.Uuid(), server_default=sa.text(_UUID_DEFAULT_SQL), nullable=False),
        sa.Column("run_id", sa.Uuid(), nullable=False),
        sa.Column("source_kind", sa.String(length=32), nullable=False),
        sa.Column("source_name", sa.Text(), nullable=False),
        sa.Column("output", postgresql.JSONB(astext_type=sa.Text()), nullable=False),
        sa.Column("summary", sa.Text(), nullable=True),
        sa.Column("author", sa.Text(), nullable=False),
        sa.Column("provenance_class", sa.String(length=16), server_default=sa.text(f"'{_REPORTED_CLASS}'"), nullable=False),
        sa.Column("detection_only", sa.Boolean(), server_default=sa.text("true"), nullable=False),
        sa.Column("label", sa.String(length=32), server_default=sa.text(f"'{_DETECTION_ONLY_LABEL}'"), nullable=False),
        sa.Column("recorded_at", sa.DateTime(timezone=True), server_default=sa.text("CURRENT_TIMESTAMP"), nullable=False),
        sa.PrimaryKeyConstraint("id", name="pk_detection_only_outputs"),
        sa.ForeignKeyConstraint(
            ["run_id"],
            ["runs.id"],
            ondelete="CASCADE",
            name="fk_detection_only_outputs_run_id",
        ),
        sa.CheckConstraint(_SOURCE_KIND_CHECK, name="ck_detection_only_outputs_source_kind"),
        sa.CheckConstraint(f"provenance_class = '{_REPORTED_CLASS}'", name="ck_detection_only_outputs_provenance_class"),
        sa.CheckConstraint("detection_only = true", name="ck_detection_only_outputs_detection_only"),
        sa.CheckConstraint(f"label = '{_DETECTION_ONLY_LABEL}'", name="ck_detection_only_outputs_label"),
    )
    op.create_index("ix_detection_only_outputs_run_id", "detection_only_outputs", ["run_id"])
    op.create_index("ix_detection_only_outputs_run_kind", "detection_only_outputs", ["run_id", "source_kind"])
    _grant("detection_only_outputs")


def downgrade() -> None:
    op.drop_index("ix_detection_only_outputs_run_kind", table_name="detection_only_outputs")
    op.drop_index("ix_detection_only_outputs_run_id", table_name="detection_only_outputs")
    op.drop_table("detection_only_outputs")
