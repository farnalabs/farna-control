"""FAR-3519 - snapshot agent version pinning and pinned materialisation schema.

Adds the additive storage for snapshot agent version pins on top of the
``0399_farna_agent_schema``..``0402_agent_version_purge_triggers`` chain:

* ``pipeline_snapshots.agent_pins_json`` (nullable JSONB) carrying the
  API/evidence summary of the pinned agent versions.
* the normalised ``snapshot_agent_pins`` table (snapshot FK CASCADE,
  agent_version FK RESTRICT, org-scoped) that is the integrity truth behind the
  RESTRICT replay contract.
* same-organisation composite FK targets and a unique
  ``(id, organisation_id)`` index on ``pipeline_snapshots`` for the snapshot FK.
* database RLS org-isolation policy, role grants and tenant-scope coverage.

Legacy snapshots keep NULL ``agent_pins_json`` and no pin rows.

Revision ID: 0393_snapshot_agent_pins
Revises: 0402_agent_version_purge_triggers
Create Date: 2026-12-22
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "0393_snapshot_agent_pins"
down_revision: str | None = "0402_agent_version_purge_triggers"
branch_labels: tuple[str, ...] | None = None
depends_on: tuple[str, ...] | None = None

_UUID_DEFAULT_SQL = "gen_random_uuid()"
_EMPTY_JSONB_SQL = "'[]'::jsonb"
_TABLE = "snapshot_agent_pins"
_APP_ROLES: tuple[str, ...] = ("farna_control_app", "farna_control_system")

_GRANT_IF_ROLE_EXISTS = """
DO $$
BEGIN
    IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = '__ROLE__') THEN
        EXECUTE 'GRANT SELECT,INSERT,DELETE,UPDATE ON TABLE public.__TABLE__ TO __ROLE__';
    END IF;
END $$;
"""

_OWNER_IF_ROLE_EXISTS = """
DO $$
BEGIN
    IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'farna_control_migrate') THEN
        EXECUTE 'ALTER TABLE public.__TABLE__ OWNER TO farna_control_migrate';
    END IF;
END $$;
"""

_ORG_PREDICATE = "(organisation_id = (NULLIF(current_setting('app.organisation_id'::text, true), ''::text))::uuid)"
_ENABLE_RLS_SQL = "ALTER TABLE public.__TABLE__ ENABLE ROW LEVEL SECURITY"
_FORCE_RLS_SQL = "ALTER TABLE public.__TABLE__ FORCE ROW LEVEL SECURITY"
_ORG_POLICY_SQL = "CREATE POLICY rls_org_isolation ON public.__TABLE__ FOR ALL USING (" + _ORG_PREDICATE + ") WITH CHECK (" + _ORG_PREDICATE + ")"

_PIPELINE_SNAPSHOTS_ID_ORG_INDEX_SQL = "CREATE UNIQUE INDEX IF NOT EXISTS uq_pipeline_snapshots_id_organisation_id ON public.pipeline_snapshots (id, organisation_id)"


def _grant(table: str) -> None:
    for role in _APP_ROLES:
        # migration-gate: additive-sql
        op.execute(_GRANT_IF_ROLE_EXISTS.replace("__ROLE__", role).replace("__TABLE__", table))


def _create_snapshot_agent_pins() -> None:
    op.create_table(
        _TABLE,
        sa.Column("id", sa.Uuid(), server_default=sa.text(_UUID_DEFAULT_SQL), nullable=False),
        sa.Column("organisation_id", sa.Uuid(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.text("CURRENT_TIMESTAMP"), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.text("CURRENT_TIMESTAMP"), nullable=False),
        sa.Column("snapshot_id", sa.Uuid(), nullable=False),
        sa.Column("node_id", sa.Uuid(), nullable=False),
        sa.Column("agent_id", sa.Uuid(), nullable=False),
        sa.Column("agent_version_id", sa.Uuid(), nullable=False),
        sa.Column("agent_version_no", sa.Integer(), nullable=False),
        sa.Column("parent_version_id", sa.Uuid(), nullable=True),
        sa.Column("kind", sa.String(length=20), nullable=False),
        sa.Column("harness", sa.String(length=50), nullable=True),
        sa.Column("model_class", sa.String(length=100), nullable=True),
        sa.Column("model_id", sa.String(length=255), nullable=True),
        sa.Column("resolved_digest", sa.String(length=64), nullable=False),
        sa.Column("bundle_digest", sa.String(length=64), nullable=False),
        sa.Column("bootstrap_version_requirement", sa.String(length=100), nullable=True),
        sa.Column("capabilities_json", postgresql.JSONB(astext_type=sa.Text()), server_default=sa.text(_EMPTY_JSONB_SQL), nullable=False),
        sa.Column("snippet_pins_json", postgresql.JSONB(astext_type=sa.Text()), server_default=sa.text(_EMPTY_JSONB_SQL), nullable=False),
        sa.Column("file_pins_json", postgresql.JSONB(astext_type=sa.Text()), server_default=sa.text(_EMPTY_JSONB_SQL), nullable=False),
        sa.Column("mcp_pins_json", postgresql.JSONB(astext_type=sa.Text()), server_default=sa.text(_EMPTY_JSONB_SQL), nullable=False),
        sa.Column("node_addendum_hash", sa.String(length=64), nullable=True),
        sa.PrimaryKeyConstraint("id", name="pk_snapshot_agent_pins"),
        sa.ForeignKeyConstraint(
            ["organisation_id"],
            ["organisations.id"],
            ondelete="CASCADE",
            name="snapshot_agent_pins_organisation_id_fkey",
        ),
        sa.ForeignKeyConstraint(
            ["snapshot_id", "organisation_id"],
            ["pipeline_snapshots.id", "pipeline_snapshots.organisation_id"],
            ondelete="CASCADE",
            name="fk_snapshot_agent_pins_snapshot",
        ),
        sa.ForeignKeyConstraint(
            ["agent_version_id", "organisation_id"],
            ["agent_versions.id", "agent_versions.organisation_id"],
            ondelete="RESTRICT",
            name="fk_snapshot_agent_pins_agent_version",
        ),
        sa.UniqueConstraint("snapshot_id", "node_id", name="uq_snapshot_agent_pins_snapshot_node"),
        sa.CheckConstraint("agent_version_no > 0", name="ck_snapshot_agent_pins_version_no"),
        sa.CheckConstraint("kind IN ('inline_llm', 'harness')", name="ck_snapshot_agent_pins_kind"),
        sa.CheckConstraint("harness IS NULL OR kind = 'harness'", name="ck_snapshot_agent_pins_harness_kind"),
        sa.CheckConstraint("length(resolved_digest) = 64", name="ck_snapshot_agent_pins_resolved_digest_len"),
        sa.CheckConstraint("length(bundle_digest) = 64", name="ck_snapshot_agent_pins_bundle_digest_len"),
        sa.CheckConstraint(
            "node_addendum_hash IS NULL OR length(node_addendum_hash) = 64",
            name="ck_snapshot_agent_pins_addendum_hash_len",
        ),
    )
    op.create_index("ix_snapshot_agent_pins_organisation_id", _TABLE, ["organisation_id"])
    op.create_index("ix_snapshot_agent_pins_snapshot_id", _TABLE, ["snapshot_id"])
    op.create_index("ix_snapshot_agent_pins_agent_version_id", _TABLE, ["agent_version_id"])


def _install_rls_and_grants() -> None:
    # migration-gate: additive-sql
    op.execute(_OWNER_IF_ROLE_EXISTS.replace("__TABLE__", _TABLE))
    _grant(_TABLE)
    # migration-gate: additive-sql
    op.execute(_ENABLE_RLS_SQL.replace("__TABLE__", _TABLE))
    # migration-gate: additive-sql
    op.execute(_FORCE_RLS_SQL.replace("__TABLE__", _TABLE))
    # migration-gate: additive-sql
    op.execute(_ORG_POLICY_SQL.replace("__TABLE__", _TABLE))


def upgrade() -> None:
    op.add_column(
        "pipeline_snapshots",
        sa.Column(
            "agent_pins_json",
            postgresql.JSONB(astext_type=sa.Text()),
            nullable=True,
        ),
    )
    # migration-gate: additive-sql
    op.execute(_PIPELINE_SNAPSHOTS_ID_ORG_INDEX_SQL)
    _create_snapshot_agent_pins()
    _install_rls_and_grants()


def downgrade() -> None:
    op.drop_table(_TABLE)
    op.execute("DROP INDEX IF EXISTS public.uq_pipeline_snapshots_id_organisation_id")
    op.drop_column("pipeline_snapshots", "agent_pins_json")
