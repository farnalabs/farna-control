"""Workspaces entity, Default workspace seed, pipelines.workspace_id (ADR 077 / FAR-3678).

Phase 1 of the Workspace grouping model: create the team-scoped ``workspaces``
container, seed one org-visible ``Default`` workspace per existing organisation,
and add ``pipelines.workspace_id`` backfilled to that Default workspace.

Tenancy
-------
``workspaces`` carries ``organisation_id``, ``owner_team_id`` and
``visibility`` and is registered in ``db/tenant_scope.py`` as a ``team`` table
with the ``rls_team_isolation`` policy (same predicate as pipelines). Phase 1
exposes only org-visible workspaces; the team-private arms remain in the policy
for Phase 2.

Expand-only shape
-----------------
``pipelines.workspace_id`` is added NULLABLE, backfilled in bounded keyset
batches to the organisation's Default workspace, then protected against NULL
with a ``CHECK (workspace_id IS NOT NULL)`` constraint added NOT VALID and
validated. The column's final ``NOT NULL`` (and dropping the check) belongs to
the contract release, matching the repository's expand-only migration gate; the
Check constraint gives the database the same guarantee today.

Downgrade
---------
Drops ``pipelines.workspace_id`` (and its index, FK and check constraint) and
the ``workspaces`` table. **DATA LOSS**: every workspace and pipeline assignment
written or backfilled by this migration is discarded.

Revision ID: 0412_workspaces
Revises: 0411_account_sso_provider_key
Create Date: 2026-12-29
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0412_workspaces"
down_revision: str | None = "0411_account_sso_provider_key"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_TABLE = "workspaces"
_APP_ROLES: tuple[str, ...] = ("farna_control_app", "farna_control_system")
_BATCH_SIZE = 500
_MIN_UUID = "00000000-0000-0000-0000-000000000000"

_GRANT_IF_ROLE_EXISTS = """
DO $$
BEGIN
    IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = '__ROLE__') THEN
        EXECUTE 'GRANT SELECT,INSERT,DELETE,UPDATE ON TABLE public.workspaces TO __ROLE__';
    END IF;
END $$;
"""

_OWNER_IF_ROLE_EXISTS = """
DO $$
BEGIN
    IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'farna_control_migrate') THEN
        EXECUTE 'ALTER TABLE public.workspaces OWNER TO farna_control_migrate';
    END IF;
END $$;
"""

_ENABLE_RLS_SQL = "ALTER TABLE public.workspaces ENABLE ROW LEVEL SECURITY"
_FORCE_RLS_SQL = "ALTER TABLE public.workspaces FORCE ROW LEVEL SECURITY"

_TEAM_POLICY_PREDICATE = (
    "((organisation_id = (NULLIF(current_setting('app.organisation_id'::text, true), ''::text))::uuid) AND ("
    "((visibility)::text = 'org'::text) OR (visibility IS NULL) OR (owner_team_id IS NULL) OR "
    "(owner_team_id IN ( SELECT team_memberships.team_id FROM public.team_memberships "
    "WHERE (team_memberships.account_id = (NULLIF(current_setting('app.user_id'::text, true), ''::text))::uuid))) "
    "OR (NULLIF(current_setting('app.org_role'::text, true), ''::text) = 'admin'::text) "
    "OR (NULLIF(current_setting('app.execution_context'::text, true), ''::text) = 'true'::text)))"
)
_TEAM_POLICY_SQL = "CREATE POLICY rls_team_isolation ON public.workspaces FOR ALL USING (" + _TEAM_POLICY_PREDICATE + ") WITH CHECK (" + _TEAM_POLICY_PREDICATE + ")"

_WORKSPACE_NAME_INDEX_SQL = "CREATE UNIQUE INDEX IF NOT EXISTS uq_workspaces_org_name ON public.workspaces (organisation_id, lower(name)) WHERE deleted_at IS NULL"

_SEED_DEFAULT_WORKSPACES_SQL = """
INSERT INTO public.workspaces (organisation_id, name, description, visibility)
SELECT o.id, 'Default', 'Default workspace', 'org'
FROM public.organisations AS o
WHERE NOT EXISTS (
    SELECT 1 FROM public.workspaces AS w
    WHERE w.organisation_id = o.id
      AND lower(w.name) = 'default'
      AND w.deleted_at IS NULL
)
"""

_BACKFILL_BATCH_SQL = """
WITH batch AS (
    SELECT p.id
    FROM public.pipelines AS p
    WHERE p.id > CAST(:after_id AS uuid)
      AND p.workspace_id IS NULL
      AND EXISTS (
          SELECT 1 FROM public.workspaces AS w
          WHERE w.organisation_id = p.organisation_id
            AND lower(w.name) = 'default'
            AND w.deleted_at IS NULL
      )
    ORDER BY p.id
    LIMIT CAST(:batch AS integer)
)
UPDATE public.pipelines AS p
SET workspace_id = (
    SELECT w.id
    FROM public.workspaces AS w
    WHERE w.organisation_id = p.organisation_id
      AND lower(w.name) = 'default'
      AND w.deleted_at IS NULL
    LIMIT 1
)
FROM batch
WHERE p.id = batch.id
  AND p.workspace_id IS NULL
RETURNING p.id
"""

_BACKFILL_STATEMENT = sa.text(_BACKFILL_BATCH_SQL)

# Verification: fail (rolling the whole migration back) if any pipeline is left
# without a workspace, or if any live organisation has no Default workspace.
_VERIFY_SQL = """
DO $$
DECLARE
    missing_pipelines bigint;
    missing_orgs bigint;
BEGIN
    SELECT count(*) INTO missing_pipelines FROM public.pipelines WHERE workspace_id IS NULL;
    SELECT count(*) INTO missing_orgs
    FROM public.organisations AS o
    WHERE NOT EXISTS (
        SELECT 1 FROM public.workspaces AS w
        WHERE w.organisation_id = o.id
          AND lower(w.name) = 'default'
          AND w.deleted_at IS NULL
    );
    IF missing_pipelines > 0 THEN
        RAISE EXCEPTION '0412_workspaces: % pipeline(s) left without a workspace', missing_pipelines;
    END IF;
    IF missing_orgs > 0 THEN
        RAISE EXCEPTION '0412_workspaces: % organisation(s) left without a Default workspace', missing_orgs;
    END IF;
END
$$
"""


def _backfill_pipelines(bind: sa.Connection) -> int:
    total = 0
    after_id = _MIN_UUID
    while True:
        rows = bind.execute(  # migration-gate: data-only
            _BACKFILL_STATEMENT,
            {"after_id": after_id, "batch": _BATCH_SIZE},
        ).all()
        if not rows:
            return total
        total += len(rows)
        after_id = str(max(str(row[0]) for row in rows))


def _create_workspaces_table() -> None:
    op.create_table(
        _TABLE,
        sa.Column("id", sa.Uuid(), server_default=sa.text("gen_random_uuid()"), nullable=False),
        sa.Column("organisation_id", sa.Uuid(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.text("CURRENT_TIMESTAMP"), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.text("CURRENT_TIMESTAMP"), nullable=False),
        sa.Column("deleted_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("name", sa.String(length=255), nullable=False),
        sa.Column("description", sa.String(length=2000), nullable=True),
        sa.Column("owner_team_id", sa.Uuid(), nullable=True),
        sa.Column("visibility", sa.String(length=10), server_default="org", nullable=False),
        sa.Column("created_by", sa.Uuid(), nullable=True),
        sa.PrimaryKeyConstraint("id", name="pk_workspaces"),
        sa.ForeignKeyConstraint(
            ["organisation_id"],
            ["organisations.id"],
            ondelete="CASCADE",
            name="workspaces_organisation_id_fkey",
        ),
        sa.ForeignKeyConstraint(
            ["owner_team_id"],
            ["teams.id"],
            ondelete="RESTRICT",
            name="workspaces_owner_team_id_fkey",
        ),
        sa.ForeignKeyConstraint(
            ["created_by"],
            ["accounts.id"],
            ondelete="SET NULL",
            name="workspaces_created_by_fkey",
        ),
        sa.CheckConstraint("visibility IN ('org', 'team')", name="ck_workspaces_visibility"),
        sa.CheckConstraint(
            "visibility = 'org' OR owner_team_id IS NOT NULL",
            name="ck_workspaces_team_owner",
        ),
    )
    op.create_index("ix_workspaces_organisation_id", _TABLE, ["organisation_id"])
    op.create_index("ix_workspaces_owner_team_id", _TABLE, ["owner_team_id"])
    op.create_index("ix_workspaces_created_by", _TABLE, ["created_by"])
    # migration-gate: additive-sql
    op.execute(_WORKSPACE_NAME_INDEX_SQL)


def _install_rls_and_grants() -> None:
    # migration-gate: additive-sql
    op.execute(_OWNER_IF_ROLE_EXISTS)
    for role in _APP_ROLES:
        # migration-gate: additive-sql
        op.execute(_GRANT_IF_ROLE_EXISTS.replace("__ROLE__", role))
    # migration-gate: additive-sql
    op.execute(_ENABLE_RLS_SQL)
    # migration-gate: additive-sql
    op.execute(_FORCE_RLS_SQL)
    # migration-gate: additive-sql
    op.execute(_TEAM_POLICY_SQL)


def _add_pipeline_workspace() -> None:
    op.add_column("pipelines", sa.Column("workspace_id", sa.Uuid(), nullable=True))
    # migration-gate: additive-sql
    op.execute("CREATE INDEX IF NOT EXISTS ix_pipelines_workspace_id ON public.pipelines (workspace_id)")
    # migration-gate: additive-sql
    op.execute(_SEED_DEFAULT_WORKSPACES_SQL)
    bind = op.get_bind()
    _backfill_pipelines(bind)
    # migration-gate: additive-sql
    op.execute("ALTER TABLE public.pipelines ADD CONSTRAINT pipelines_workspace_id_fkey FOREIGN KEY (workspace_id) REFERENCES public.workspaces (id) ON DELETE RESTRICT NOT VALID")
    # migration-gate: additive-sql
    op.execute("ALTER TABLE public.pipelines VALIDATE CONSTRAINT pipelines_workspace_id_fkey")
    op.create_check_constraint(
        "ck_pipelines_workspace_id_required",
        "pipelines",
        "workspace_id IS NOT NULL",
        postgresql_not_valid=True,
    )
    # migration-gate: additive-sql
    op.execute("ALTER TABLE public.pipelines VALIDATE CONSTRAINT ck_pipelines_workspace_id_required")
    # migration-gate: additive-sql
    op.execute(_VERIFY_SQL)


def upgrade() -> None:
    _create_workspaces_table()
    # Seed + backfill before RLS is enabled: FORCE RLS would subject the
    # migration role to the tenant policy with no request context bound.
    _add_pipeline_workspace()
    _install_rls_and_grants()


def downgrade() -> None:
    op.drop_constraint("ck_pipelines_workspace_id_required", "pipelines", type_="check")
    op.drop_constraint("pipelines_workspace_id_fkey", "pipelines", type_="foreignkey")
    op.drop_index("ix_pipelines_workspace_id", table_name="pipelines")
    op.drop_column("pipelines", "workspace_id")
    op.drop_table(_TABLE)
