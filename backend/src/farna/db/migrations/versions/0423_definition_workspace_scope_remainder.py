"""Workspace containment for the remaining Phase 1 definition items and folders (ADR 077 / FAR-3808).

Adds ``workspace_id`` (containment FK, ON DELETE RESTRICT) to the ten Phase 1
definition item tables — ``agents``, ``model_backends``,
``connector_instances``, ``environment_profiles``, ``schemas``,
``check_suites``, ``check_datasets``, ``snippets``, ``lifecycle_maps`` and
``system_maps`` — and to the three folder tables — ``pipeline_folders``,
``schema_folders`` and ``snippet_folders`` — and backfills every existing row to
its organisation's ``Default`` workspace. ``agents``, ``schemas`` and
``snippets`` — which carried no team-visibility pair — also acquire
``visibility`` (default ``'org'``) and ``owner_team_id`` (NULL, org-visible)
with the house CHECK constraints. Folder tables carry no visibility or
``owner_team_id``. ``snippet_folders`` live-name uniqueness moves to the
workspace: ``uq_snippet_folders_live_name`` is rebuilt over
``(organisation_id, workspace_id, coalesce(parent_id, '00000000-0000-0000-0000-000000000000'), lower(name))``
with the ``deleted_at IS NULL`` predicate, so two workspaces may hold the same
folder name while a workspace still refuses a duplicate live name. No ceiling
or team-private workspace behaviour is introduced in Phase 1.

Expand-only shape
-----------------
Each table's ``workspace_id`` is added NULLABLE, backfilled in bounded keyset
batches, then protected against NULL with a ``CHECK (workspace_id IS NOT NULL)``
constraint added NOT VALID and validated, and its FK added NOT VALID and
validated. The final ``NOT NULL`` column rewrite belongs to the contract
release, matching the repository's expand-only migration gate (the 0413
pipeline pattern).

RLS handling and role precondition
----------------------------------
``workspaces`` (0413), ``agents`` and ``system_maps`` (0351 baseline),
``check_suites`` and ``check_datasets`` (0386), and ``snippets`` and
``snippet_folders`` (0399) have FORCE ROW LEVEL SECURITY. The upgrade
temporarily switches FORCE off on all seven tables and restores it before
returning; an aborted transaction rolls the switch back with the rest of the
migration.

The migration connection should normally be a PostgreSQL superuser. Helm runs
``bootstrap_role`` first, and migrations transfer table ownership to
``farna_control_migrate``; a non-superuser role that does not own those tables
(or a split owner) cannot disable FORCE RLS or alter them and would see zero
rows under the tenant policy. ``_assert_migration_privileges`` fails fast with
a clear error naming the role, the missing or unowned tables and the superuser
requirement before any DDL runs. A non-superuser role that owns every affected
table, can SELECT ``public.organisations`` and holds REFERENCES on
``public.teams`` is still accepted and uses the FORCE-off path.

Verification
------------
The migration captures each table's row count before the change and fails
(rolling the whole migration back) if FORCE RLS is still enabled on any
workspace-scoped table when verification runs (which would make row counts
RLS-filtered), if any row is left without a workspace, if any live organisation
lacks a Default workspace, or if any table's row count changed.

Downgrade
---------
Drops the added constraints, indexes and columns and restores the original
``uq_snippet_folders_live_name`` index without ``workspace_id``. **DATA LOSS**:
workspace assignments written or backfilled here are discarded.

Revision ID: 0423_definition_workspace_scope_remainder
Revises: 0422_pipeline_edge_loop_fields
Create Date: 2026-12-31
"""

from __future__ import annotations

import re
from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0423_definition_workspace_scope_remainder"
down_revision: str | None = "0422_pipeline_edge_loop_fields"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_IDENTIFIER_RE = re.compile(r"^[a-z_][a-z0-9_]*$")
_BATCH_SIZE = 500
_MIN_UUID = "00000000-0000-0000-0000-000000000000"
_NEW_VISIBILITY_TABLES: tuple[str, ...] = ("agents", "schemas", "snippets")
_DEFINITION_TABLES: tuple[str, ...] = (
    "agents",
    "model_backends",
    "connector_instances",
    "environment_profiles",
    "schemas",
    "check_suites",
    "check_datasets",
    "snippets",
    "lifecycle_maps",
    "system_maps",
)
_FOLDER_TABLES: tuple[str, ...] = (
    "pipeline_folders",
    "schema_folders",
    "snippet_folders",
)
_WORKSPACE_TABLES: tuple[str, ...] = (*_DEFINITION_TABLES, *_FOLDER_TABLES)
_FORCE_RLS_TABLES: tuple[str, ...] = (
    "workspaces",
    "agents",
    "system_maps",
    "snippet_folders",
    "snippets",
    "check_suites",
    "check_datasets",
)

_SNIPPET_FOLDER_LIVE_NAME_INDEX = "uq_snippet_folders_live_name"
_DROP_SNIPPET_FOLDER_NAME_INDEX_SQL = "DROP INDEX IF EXISTS public.uq_snippet_folders_live_name"
_CREATE_SNIPPET_FOLDER_NAME_INDEX_SQL = "CREATE UNIQUE INDEX IF NOT EXISTS uq_snippet_folders_live_name ON public.snippet_folders (organisation_id, workspace_id, coalesce(parent_id, '00000000-0000-0000-0000-000000000000'), lower(name)) WHERE deleted_at IS NULL"
_RESTORE_SNIPPET_FOLDER_NAME_INDEX_SQL = "CREATE UNIQUE INDEX IF NOT EXISTS uq_snippet_folders_live_name ON public.snippet_folders (organisation_id, coalesce(parent_id, '00000000-0000-0000-0000-000000000000'), lower(name)) WHERE deleted_at IS NULL"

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
    SELECT t.id
    FROM public.{table} AS t
    WHERE t.id > CAST(:after_id AS uuid)
      AND t.workspace_id IS NULL
      AND EXISTS (
          SELECT 1 FROM public.workspaces AS w
          WHERE w.organisation_id = t.organisation_id
            AND lower(w.name) = 'default'
            AND w.deleted_at IS NULL
      )
    ORDER BY t.id
    LIMIT CAST(:batch AS integer)
)
UPDATE public.{table} AS t
SET workspace_id = (
    SELECT w.id
    FROM public.workspaces AS w
    WHERE w.organisation_id = t.organisation_id
      AND lower(w.name) = 'default'
      AND w.deleted_at IS NULL
    LIMIT 1
)
FROM batch
WHERE t.id = batch.id
  AND t.workspace_id IS NULL
RETURNING t.id
"""


def _validate_identifier(value: str) -> str:
    if not _IDENTIFIER_RE.match(value):
        raise ValueError(f"0423: unsafe SQL identifier {value!r}")
    return value


def _backfill_table(bind: sa.Connection, table: str) -> int:
    if table not in _WORKSPACE_TABLES:
        raise ValueError(f"0423: unknown backfill table {table!r}")
    table = _validate_identifier(table)
    statement = sa.text(_BACKFILL_BATCH_SQL.format(table=table))
    total = 0
    after_id = _MIN_UUID
    while True:
        rows = bind.execute(statement, {"after_id": after_id, "batch": _BATCH_SIZE}).all()  # migration-gate: data-only
        if not rows:
            return total
        total += len(rows)
        after_id = str(max(str(row[0]) for row in rows))


def _table_counts(bind: sa.Connection) -> dict[str, int]:
    counts: dict[str, int] = {}
    for table in _WORKSPACE_TABLES:
        sql = f"SELECT count(*) FROM public.{_validate_identifier(table)}"  # noqa: S608  # nosec B608 - identifiers validated by _validate_identifier
        counts[table] = int(bind.execute(sa.text(sql)).scalar_one())  # migration-gate: data-only
    return counts


def _add_visibility_columns() -> None:
    for raw_table in _NEW_VISIBILITY_TABLES:
        table = _validate_identifier(raw_table)
        op.add_column(table, sa.Column("visibility", sa.String(length=10), nullable=False, server_default=sa.text("'org'")))
        op.add_column(table, sa.Column("owner_team_id", sa.Uuid(), nullable=True))
        op.create_check_constraint(f"ck_{table}_visibility", table, "visibility IN ('org', 'team')", postgresql_not_valid=True)
        sql = f"ALTER TABLE public.{table} VALIDATE CONSTRAINT ck_{table}_visibility"
        # migration-gate: additive-sql
        op.execute(sql)
        op.create_check_constraint(f"ck_{table}_team_owner", table, "visibility = 'org' OR owner_team_id IS NOT NULL", postgresql_not_valid=True)
        sql = f"ALTER TABLE public.{table} VALIDATE CONSTRAINT ck_{table}_team_owner"
        # migration-gate: additive-sql
        op.execute(sql)
        sql = f"CREATE INDEX IF NOT EXISTS ix_{table}_owner_team_id ON public.{table} (owner_team_id)"
        # migration-gate: additive-sql
        op.execute(sql)
        sql = f"ALTER TABLE public.{table} ADD CONSTRAINT {table}_owner_team_id_fkey FOREIGN KEY (owner_team_id) REFERENCES public.teams (id) ON DELETE RESTRICT NOT VALID"
        # migration-gate: additive-sql
        op.execute(sql)
        sql = f"ALTER TABLE public.{table} VALIDATE CONSTRAINT {table}_owner_team_id_fkey"
        # migration-gate: additive-sql
        op.execute(sql)


def _add_workspace_columns(bind: sa.Connection) -> None:
    for raw_table in _WORKSPACE_TABLES:
        table = _validate_identifier(raw_table)
        op.add_column(table, sa.Column("workspace_id", sa.Uuid(), nullable=True))
        sql = f"CREATE INDEX IF NOT EXISTS ix_{table}_workspace_id ON public.{table} (workspace_id)"
        # migration-gate: additive-sql
        op.execute(sql)
        _backfill_table(bind, table)
        sql = f"ALTER TABLE public.{table} ADD CONSTRAINT {table}_workspace_id_fkey FOREIGN KEY (workspace_id) REFERENCES public.workspaces (id) ON DELETE RESTRICT NOT VALID"
        # migration-gate: additive-sql
        op.execute(sql)
        sql = f"ALTER TABLE public.{table} VALIDATE CONSTRAINT {table}_workspace_id_fkey"
        # migration-gate: additive-sql
        op.execute(sql)


def _rebuild_snippet_folder_name_index() -> None:
    # migration-gate: additive-sql
    op.execute(_DROP_SNIPPET_FOLDER_NAME_INDEX_SQL)
    # migration-gate: additive-sql
    op.execute(_CREATE_SNIPPET_FOLDER_NAME_INDEX_SQL)


def _add_workspace_checks() -> None:
    for raw_table in _WORKSPACE_TABLES:
        table = _validate_identifier(raw_table)
        op.create_check_constraint(
            f"ck_{table}_workspace_id_required",
            table,
            "workspace_id IS NOT NULL",
            postgresql_not_valid=True,
        )
        sql = f"ALTER TABLE public.{table} VALIDATE CONSTRAINT ck_{table}_workspace_id_required"
        # migration-gate: additive-sql
        op.execute(sql)


def _verify(bind: sa.Connection, before: dict[str, int]) -> None:
    # migration-gate: data-only
    still_forced = bind.execute(
        sa.text(
            """
            SELECT string_agg(relname, ', ' ORDER BY relname)
            FROM pg_class
            WHERE relnamespace = to_regnamespace('public')
              AND relname = ANY(:names)
              AND relforcerowsecurity
            """
        ),
        {"names": [*_WORKSPACE_TABLES, "workspaces"]},
    ).scalar_one()
    if still_forced:
        raise RuntimeError(f"0423_definition_workspace_scope_remainder: FORCE ROW LEVEL SECURITY is still enabled on {still_forced}; row counts would be RLS-filtered")
    orgs_without_default = sa.text(
        """
        SELECT count(*)
        FROM public.organisations AS o
        WHERE NOT EXISTS (
            SELECT 1 FROM public.workspaces AS w
            WHERE w.organisation_id = o.id
              AND lower(w.name) = 'default'
              AND w.deleted_at IS NULL
        )
        """
    )
    missing_orgs = int(bind.execute(orgs_without_default).scalar_one())  # migration-gate: data-only
    if missing_orgs:
        raise RuntimeError(f"0423_definition_workspace_scope_remainder: {missing_orgs} organisation(s) left without a Default workspace")
    for raw_table in _WORKSPACE_TABLES:
        table = _validate_identifier(raw_table)
        missing_sql = f"SELECT count(*) FROM public.{table} WHERE workspace_id IS NULL"  # noqa: S608  # nosec B608 - identifiers validated by _validate_identifier
        missing = int(bind.execute(sa.text(missing_sql)).scalar_one())  # migration-gate: data-only
        if missing:
            raise RuntimeError(f"0423_definition_workspace_scope_remainder: {missing} {table} row(s) left without a workspace")
        count_sql = f"SELECT count(*) FROM public.{table}"  # noqa: S608  # nosec B608 - identifiers validated by _validate_identifier
        after = int(bind.execute(sa.text(count_sql)).scalar_one())  # migration-gate: data-only
        if after != before[table]:
            raise RuntimeError(f"0423_definition_workspace_scope_remainder: {table} row count changed from {before[table]} to {after}")


def _assert_owned_tables(bind: sa.Connection, current_role: str) -> None:
    unowned: list[str] = []
    for raw_table in (*_WORKSPACE_TABLES, "workspaces"):
        table = _validate_identifier(raw_table)
        owner_rows = bind.execute(
            sa.text("SELECT pg_get_userbyid(relowner) FROM pg_class WHERE oid = to_regclass(:tbl)"),
            {"tbl": f"public.{table}"},
        ).all()  # migration-gate: data-only
        if not owner_rows:
            unowned.append(f"public.{table} (table missing)")
            continue
        owner_raw = owner_rows[0][0]
        owner = str(owner_raw) if owner_raw is not None else "<unknown>"
        if owner != current_role:
            unowned.append(f"public.{table} (owner {owner})")
    if unowned:
        raise RuntimeError(
            "0423_definition_workspace_scope_remainder requires the migration connection to be a superuser: "
            f"role {current_role!r} does not own {', '.join(unowned)}. "
            "Helm migrations transfer table ownership to farna_control_migrate, so DATABASE_ADMIN_URL must connect as a superuser "
            "(CREATEROLE + CREATEDB alone is insufficient; see deploy/helm/farna-control/README.md)."
        )


def _assert_required_privileges(bind: sa.Connection, current_role: str) -> None:
    privilege_rows = bind.execute(sa.text("SELECT has_table_privilege(current_user, 'public.organisations', 'SELECT'), has_table_privilege(current_user, 'public.teams', 'REFERENCES')")).all()  # migration-gate: data-only
    if not privilege_rows:
        raise RuntimeError("0423_definition_workspace_scope_remainder could not determine migration role privileges: has_table_privilege returned no row for current_user")
    missing_privileges = [privilege for granted, privilege in zip(privilege_rows[0], ("SELECT on public.organisations", "REFERENCES on public.teams"), strict=True) if not bool(granted)]
    if missing_privileges:
        raise RuntimeError(f"0423_definition_workspace_scope_remainder requires the migration connection to hold {' and '.join(missing_privileges)} (missing for role {current_role!r}). Grant those privileges to the migration role or connect as a PostgreSQL superuser.")


def _assert_migration_privileges(bind: sa.Connection) -> None:
    if bind.dialect.name != "postgresql":
        return
    if getattr(bind, "engine", None) is None:
        return
    role_rows = bind.execute(sa.text("SELECT current_user, rolsuper FROM pg_roles WHERE rolname = current_user")).all()  # migration-gate: data-only
    if not role_rows:
        raise RuntimeError("0423_definition_workspace_scope_remainder could not determine migration role privileges: no pg_roles row found for current_user")
    current_role = str(role_rows[0][0])
    if bool(role_rows[0][1]):
        return
    _assert_owned_tables(bind, current_role)
    _assert_required_privileges(bind, current_role)


def _set_force_rls(force: bool) -> None:
    clause = "FORCE" if force else "NO FORCE"
    for raw_table in _FORCE_RLS_TABLES:
        table = _validate_identifier(raw_table)
        sql = f"ALTER TABLE public.{table} {clause} ROW LEVEL SECURITY"
        # migration-gate: additive-sql
        op.execute(sql)


def upgrade() -> None:
    bind = op.get_bind()
    _assert_migration_privileges(bind)
    failed = False
    try:
        _set_force_rls(False)
        before = _table_counts(bind)
        # migration-gate: additive-sql
        op.execute(_SEED_DEFAULT_WORKSPACES_SQL)
        _add_visibility_columns()
        _add_workspace_columns(bind)
        _verify(bind, before)
        _add_workspace_checks()
        _rebuild_snippet_folder_name_index()
    except BaseException:
        failed = True
        raise
    finally:
        if not failed:
            _set_force_rls(True)


def downgrade() -> None:
    op.drop_index(_SNIPPET_FOLDER_LIVE_NAME_INDEX, table_name="snippet_folders", if_exists=True)
    for raw_table in _WORKSPACE_TABLES:
        table = _validate_identifier(raw_table)
        op.drop_constraint(f"ck_{table}_workspace_id_required", table, type_="check", if_exists=True)
        op.drop_constraint(f"{table}_workspace_id_fkey", table, type_="foreignkey", if_exists=True)
        op.drop_index(f"ix_{table}_workspace_id", table_name=table, if_exists=True)
        op.drop_column(table, "workspace_id", if_exists=True)
    for raw_table in _NEW_VISIBILITY_TABLES:
        table = _validate_identifier(raw_table)
        op.drop_constraint(f"{table}_owner_team_id_fkey", table, type_="foreignkey", if_exists=True)
        op.drop_index(f"ix_{table}_owner_team_id", table_name=table, if_exists=True)
        op.drop_constraint(f"ck_{table}_team_owner", table, type_="check", if_exists=True)
        op.drop_constraint(f"ck_{table}_visibility", table, type_="check", if_exists=True)
        op.drop_column(table, "owner_team_id", if_exists=True)
        op.drop_column(table, "visibility", if_exists=True)
    # migration-gate: additive-sql
    op.execute(_RESTORE_SNIPPET_FOLDER_NAME_INDEX_SQL)
