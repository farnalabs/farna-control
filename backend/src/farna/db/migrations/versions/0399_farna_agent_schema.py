"""FAR-3513 - Farna Agents schema: snippets, versions, composition and guards.

Adds the Farna Agents data model additively on top of ``0398_pipeline_config_json``:

* Snippet library tables: ``snippet_folders``, ``snippets``,
  ``snippet_versions``, ``tags`` and ``snippet_tags``.
* Agent version tables: ``agent_versions`` plus the write-once child tables
  ``agent_version_snippets``, ``agent_version_files``,
  ``agent_version_mcp_servers`` and ``agent_version_secret_refs``.
* Agent identity columns ``slug``, ``kind`` and ``current_version_id`` on the
  existing ``agents`` table; legacy columns stay live.
* Same-organisation composite FK targets: unique ``(id, organisation_id)``
  indexes on ``agents`` and ``mcp_servers`` (new tables carry the unique
  constraint directly).
* Database RLS org-isolation policies, role grants and tenant-scope coverage
  for every new table.
* Partial/expression unique indexes for live slugs and folder names,
  case-insensitive file paths, version numbering and snippet ordering.
* Immutability triggers: ``agent_versions`` allows only the published ->
  archived status transition after publish (drafts stay editable/deletable);
  ``snippet_versions`` are immutable once created; child rows of an agent
  version are write-once once the parent leaves draft; those DELETE guards
  still clear rows when their organisation row is being cascade-deleted;
  ``snippet_folders`` rejects parent cycles.

This migration adds schema only - no backfill and no application read/write
cutover.

Revision ID: 0399_farna_agent_schema
Revises: 0398_pipeline_config_json
Create Date: 2026-12-21
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "0399_farna_agent_schema"
down_revision: str | None = "0398_pipeline_config_json"
branch_labels: tuple[str, ...] | None = None
depends_on: tuple[str, ...] | None = None

_UUID_DEFAULT_SQL = "gen_random_uuid()"
_SECRET_REF_PREFIX = "secretref://"
# Repeated DDL literals: one definition each (Sonar S1192). Values are
# unchanged, so the emitted DDL is byte-for-byte equivalent.
_NAME_NOT_EMPTY = "name <> ''"
_ON_DELETE_SET_NULL = "SET NULL"
_ACCOUNTS_ID = "accounts.id"
_AGENT_VERSIONS_ID = "agent_versions.id"
_AGENT_VERSIONS_ORGANISATION_ID = "agent_versions.organisation_id"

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

_NEW_TABLES: tuple[str, ...] = (
    "snippet_folders",
    "snippets",
    "snippet_versions",
    "tags",
    "snippet_tags",
    "agent_versions",
    "agent_version_snippets",
    "agent_version_files",
    "agent_version_mcp_servers",
    "agent_version_secret_refs",
)

_CHILD_TABLES: tuple[str, ...] = (
    "agent_version_snippets",
    "agent_version_files",
    "agent_version_mcp_servers",
    "agent_version_secret_refs",
)

_ORG_PREDICATE = "(organisation_id = (NULLIF(current_setting('app.organisation_id'::text, true), ''::text))::uuid)"
_ENABLE_RLS_SQL = "ALTER TABLE public.__TABLE__ ENABLE ROW LEVEL SECURITY"
_FORCE_RLS_SQL = "ALTER TABLE public.__TABLE__ FORCE ROW LEVEL SECURITY"
_ORG_POLICY_SQL = "CREATE POLICY rls_org_isolation ON public.__TABLE__ FOR ALL USING (" + _ORG_PREDICATE + ") WITH CHECK (" + _ORG_PREDICATE + ")"
_CHILD_WRITE_ONCE_TRIGGER_SQL = "CREATE TRIGGER trg___TABLE___write_once BEFORE INSERT OR UPDATE OR DELETE ON public.__TABLE__ FOR EACH ROW EXECUTE FUNCTION public.agent_version_child_write_once()"
_DROP_CHILD_WRITE_ONCE_TRIGGER_SQL = "DROP TRIGGER IF EXISTS trg___TABLE___write_once ON public.__TABLE__"
_TENANT_GUARD_TRIGGER_SQL = "CREATE TRIGGER __TRIGGER__ BEFORE INSERT OR UPDATE OF __COLUMN__, organisation_id ON public.__TABLE__ FOR EACH ROW EXECUTE FUNCTION public.enforce_same_organisation('__TARGET__', '__COLUMN__')"
_DROP_TENANT_GUARD_TRIGGER_SQL = "DROP TRIGGER IF EXISTS __TRIGGER__ ON public.__TABLE__"
_TENANT_GUARDS: tuple[tuple[str, str, str, str], ...] = (
    ("trg_snippets_folder_id_tenant", "snippets", "folder_id", "snippet_folders"),
    ("trg_agent_versions_model_backend_id_tenant", "agent_versions", "model_backend_id", "model_backends"),
    ("trg_agent_versions_parameter_schema_id_tenant", "agent_versions", "parameter_schema_id", "parameter_schemas"),
)

_AGENTS_UNIQUE_ID_ORG_INDEX_SQL = "CREATE UNIQUE INDEX IF NOT EXISTS uq_agents_id_organisation_id ON public.agents (id, organisation_id)"
_AGENTS_SLUG_INDEX_SQL = "CREATE UNIQUE INDEX IF NOT EXISTS uq_agents_org_slug_live ON public.agents (organisation_id, slug) WHERE slug IS NOT NULL AND deleted_at IS NULL"
_AGENTS_CURRENT_VERSION_INDEX_SQL = "CREATE INDEX IF NOT EXISTS ix_agents_current_version_id ON public.agents (current_version_id)"
_MCP_UNIQUE_ID_ORG_INDEX_SQL = "CREATE UNIQUE INDEX IF NOT EXISTS uq_mcp_servers_id_organisation_id ON public.mcp_servers (id, organisation_id)"

_AGENTS_CURRENT_VERSION_FK_SQL = "ALTER TABLE public.agents ADD CONSTRAINT fk_agents_current_version FOREIGN KEY (current_version_id, id, organisation_id) REFERENCES public.agent_versions (id, agent_id, organisation_id) ON DELETE RESTRICT NOT VALID"
_AGENTS_CURRENT_VERSION_FK_VALIDATE_SQL = "ALTER TABLE public.agents VALIDATE CONSTRAINT fk_agents_current_version"

_SNIPPET_FOLDER_NAME_INDEX_SQL = "CREATE UNIQUE INDEX IF NOT EXISTS uq_snippet_folders_live_name ON public.snippet_folders (organisation_id, coalesce(parent_id, '00000000-0000-0000-0000-000000000000'), lower(name)) WHERE deleted_at IS NULL"
_SNIPPET_SLUG_INDEX_SQL = "CREATE UNIQUE INDEX IF NOT EXISTS uq_snippets_org_slug_live ON public.snippets (organisation_id, slug) WHERE deleted_at IS NULL"
_AGENT_VERSION_SNIPPET_TARGET_INDEX_SQL = "CREATE UNIQUE INDEX IF NOT EXISTS uq_agent_version_snippets_target_override_remove ON public.agent_version_snippets (agent_version_id, target_key) WHERE mode IN ('override', 'remove')"
_AGENT_VERSION_FILE_PATH_INDEX_SQL = "CREATE UNIQUE INDEX IF NOT EXISTS uq_agent_version_files_version_path ON public.agent_version_files (agent_version_id, lower(path))"

_AGENT_VERSIONS_IMMUTABLE_FUNCTION_SQL = """
CREATE FUNCTION public.agent_versions_immutable() RETURNS trigger
LANGUAGE plpgsql AS $$
BEGIN
    IF TG_OP = 'DELETE' THEN
        IF NOT EXISTS (SELECT 1 FROM public.organisations WHERE id = OLD.organisation_id) THEN
            RETURN OLD;
        END IF;
        IF OLD.status = 'draft' THEN
            RETURN OLD;
        END IF;
        RAISE EXCEPTION 'agent_versions are immutable once published: DELETE is not permitted for status %', OLD.status;
    END IF;
    IF OLD.status = 'draft' THEN
        IF NEW.status = 'archived' THEN
            RAISE EXCEPTION 'draft agent version cannot be archived directly';
        END IF;
        RETURN NEW;
    END IF;
    IF (to_jsonb(NEW) - 'status' - 'updated_at' - 'created_by' - 'published_by')
       = (to_jsonb(OLD) - 'status' - 'updated_at' - 'created_by' - 'published_by')
       AND (NEW.created_by IS NOT DISTINCT FROM OLD.created_by
            OR (NEW.created_by IS NULL AND OLD.created_by IS NOT NULL
                AND NOT EXISTS (SELECT 1 FROM public.accounts WHERE id = OLD.created_by)))
       AND (NEW.published_by IS NOT DISTINCT FROM OLD.published_by
            OR (NEW.published_by IS NULL AND OLD.published_by IS NOT NULL
                AND NOT EXISTS (SELECT 1 FROM public.accounts WHERE id = OLD.published_by))) THEN
        IF NEW.status = OLD.status THEN
            RETURN NEW;
        END IF;
        IF OLD.status = 'published' AND NEW.status = 'archived' THEN
            IF EXISTS (SELECT 1 FROM public.agent_versions WHERE parent_version_id = OLD.id) THEN
                RAISE EXCEPTION 'agent version % is referenced by a child version and cannot be archived', OLD.id;
            END IF;
            RETURN NEW;
        END IF;
    END IF;
    RAISE EXCEPTION 'agent_versions are immutable once published: only the published -> archived status transition is permitted';
END;
$$;
"""

_AGENT_VERSIONS_IMMUTABLE_TRIGGER_SQL = "CREATE TRIGGER agent_versions_immutable BEFORE UPDATE OR DELETE ON public.agent_versions FOR EACH ROW EXECUTE FUNCTION public.agent_versions_immutable()"

_AGENT_VERSIONS_PARENT_PUBLISHED_FUNCTION_SQL = """
CREATE FUNCTION public.agent_versions_parent_published() RETURNS trigger
LANGUAGE plpgsql AS $$
DECLARE
    parent_status text;
BEGIN
    IF NEW.parent_version_id IS NULL THEN
        RETURN NEW;
    END IF;
    SELECT status INTO parent_status FROM public.agent_versions WHERE id = NEW.parent_version_id FOR SHARE;
    IF parent_status IS DISTINCT FROM 'published' THEN
        RAISE EXCEPTION 'agent_versions.parent_version_id must reference a published agent version';
    END IF;
    RETURN NEW;
END;
$$;
"""

_AGENT_VERSIONS_PARENT_PUBLISHED_TRIGGER_SQL = "CREATE TRIGGER agent_versions_parent_published BEFORE INSERT OR UPDATE OF parent_version_id ON public.agent_versions FOR EACH ROW EXECUTE FUNCTION public.agent_versions_parent_published()"

_SNIPPET_VERSIONS_IMMUTABLE_FUNCTION_SQL = """
CREATE FUNCTION public.snippet_versions_immutable() RETURNS trigger
LANGUAGE plpgsql AS $$
BEGIN
    IF TG_OP = 'DELETE' AND NOT EXISTS (SELECT 1 FROM public.organisations WHERE id = OLD.organisation_id) THEN
        RETURN OLD;
    END IF;
    IF TG_OP = 'UPDATE'
       AND (to_jsonb(NEW) - 'created_by' - 'updated_at') = (to_jsonb(OLD) - 'created_by' - 'updated_at')
       AND (NEW.created_by IS NOT DISTINCT FROM OLD.created_by
            OR (NEW.created_by IS NULL AND OLD.created_by IS NOT NULL
                AND NOT EXISTS (SELECT 1 FROM public.accounts WHERE id = OLD.created_by))) THEN
        RETURN NEW;
    END IF;
    RAISE EXCEPTION 'snippet_versions are immutable once created: % is not permitted', TG_OP;
END;
$$;
"""

_SNIPPET_VERSIONS_IMMUTABLE_TRIGGER_SQL = "CREATE TRIGGER snippet_versions_immutable BEFORE UPDATE OR DELETE ON public.snippet_versions FOR EACH ROW EXECUTE FUNCTION public.snippet_versions_immutable()"

_SNIPPET_FOLDERS_NO_CYCLE_FUNCTION_SQL = """
CREATE FUNCTION public.snippet_folders_no_cycle() RETURNS trigger
LANGUAGE plpgsql AS $$
DECLARE
    visited uuid[] := ARRAY[NEW.id];
    cursor_id uuid;
BEGIN
    IF NEW.parent_id IS NULL THEN
        RETURN NEW;
    END IF;
    PERFORM pg_advisory_xact_lock(hashtextextended(NEW.organisation_id::text, 0));
    cursor_id := NEW.parent_id;
    WHILE cursor_id IS NOT NULL LOOP
        IF cursor_id = ANY(visited) THEN
            RAISE EXCEPTION 'snippet_folders parent cycle detected';
        END IF;
        visited := visited || cursor_id;
        SELECT parent_id INTO cursor_id FROM public.snippet_folders WHERE id = cursor_id;
    END LOOP;
    RETURN NEW;
END;
$$;
"""

_SNIPPET_FOLDERS_NO_CYCLE_TRIGGER_SQL = "CREATE TRIGGER snippet_folders_no_cycle BEFORE INSERT OR UPDATE OF parent_id ON public.snippet_folders FOR EACH ROW EXECUTE FUNCTION public.snippet_folders_no_cycle()"

_AGENT_VERSION_CHILD_WRITE_ONCE_FUNCTION_SQL = """
CREATE FUNCTION public.agent_version_child_write_once() RETURNS trigger
LANGUAGE plpgsql AS $$
DECLARE
    parent_status text;
    parent_id uuid;
BEGIN
    IF TG_OP = 'DELETE' AND NOT EXISTS (SELECT 1 FROM public.organisations WHERE id = OLD.organisation_id) THEN
        RETURN OLD;
    END IF;
    IF TG_OP = 'DELETE' THEN
        parent_id := OLD.agent_version_id;
    ELSE
        parent_id := NEW.agent_version_id;
    END IF;
    SELECT status INTO parent_status FROM public.agent_versions WHERE id = parent_id FOR SHARE;
    IF parent_status IS NOT NULL AND parent_status <> 'draft' THEN
        RAISE EXCEPTION 'agent version child rows are write-once once the parent version is %: % is not permitted', parent_status, TG_OP;
    END IF;
    IF TG_OP = 'UPDATE' THEN
        SELECT status INTO parent_status FROM public.agent_versions WHERE id = OLD.agent_version_id FOR SHARE;
        IF parent_status IS NOT NULL AND parent_status <> 'draft' THEN
            RAISE EXCEPTION 'agent version child rows are write-once once the parent version is %: UPDATE is not permitted', parent_status;
        END IF;
    END IF;
    IF TG_OP = 'DELETE' THEN
        RETURN OLD;
    END IF;
    RETURN NEW;
END;
$$;
"""

_AGENT_VERSION_FILES_PATH_GUARD_FUNCTION_SQL = """
CREATE FUNCTION public.agent_version_files_path_guard() RETURNS trigger
LANGUAGE plpgsql AS $$
BEGIN
    IF NEW.path !~ '^[A-Za-z0-9._/-]+$'
       OR NEW.path ~ '(^|/)\\.+(/|$)'
       OR NEW.path ~ '\\.($|/)'
       OR NEW.path ~ '//'
       OR NEW.path ~ '^/'
       OR NEW.path ~ '/$' THEN
        RAISE EXCEPTION 'agent_version_files.path must be a relative normalized safe path' USING ERRCODE = '23514';
    END IF;
    RETURN NEW;
END;
$$;
"""

_AGENT_VERSION_FILES_PATH_GUARD_TRIGGER_SQL = "CREATE TRIGGER agent_version_files_path_guard BEFORE INSERT OR UPDATE OF path ON public.agent_version_files FOR EACH ROW EXECUTE FUNCTION public.agent_version_files_path_guard()"

_AGENT_VERSION_SECRET_REFS_GUARD_FUNCTION_SQL = """
CREATE FUNCTION public.agent_version_secret_refs_reference_syntax_guard() RETURNS trigger
LANGUAGE plpgsql AS $$
BEGIN
    IF NEW.secret_key !~ '^secretref://[A-Za-z0-9][A-Za-z0-9._-]{0,242}$' THEN
        RAISE EXCEPTION 'agent_version_secret_refs.secret_key must be a secretref://KEY reference' USING ERRCODE = '23514';
    END IF;
    RETURN NEW;
END;
$$;
"""

_AGENT_VERSION_SECRET_REFS_GUARD_TRIGGER_SQL = "CREATE TRIGGER agent_version_secret_refs_reference_syntax_guard BEFORE INSERT OR UPDATE OF secret_key ON public.agent_version_secret_refs FOR EACH ROW EXECUTE FUNCTION public.agent_version_secret_refs_reference_syntax_guard()"


def _org_fk(table: str) -> sa.ForeignKeyConstraint:
    return sa.ForeignKeyConstraint(
        ["organisation_id"],
        ["organisations.id"],
        ondelete="CASCADE",
        name=f"{table}_organisation_id_fkey",
    )


def _id_org_unique(table: str) -> sa.UniqueConstraint:
    return sa.UniqueConstraint("id", "organisation_id", name=f"uq_{table}_id_organisation_id")


def _grant(table: str) -> None:
    for role in _APP_ROLES:
        # migration-gate: additive-sql
        op.execute(_GRANT_IF_ROLE_EXISTS.replace("__ROLE__", role).replace("__TABLE__", table))


def _create_snippet_tables() -> None:
    op.create_table(
        "snippet_folders",
        sa.Column("id", sa.Uuid(), server_default=sa.text(_UUID_DEFAULT_SQL), nullable=False),
        sa.Column("organisation_id", sa.Uuid(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.text("CURRENT_TIMESTAMP"), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.text("CURRENT_TIMESTAMP"), nullable=False),
        sa.Column("deleted_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("name", sa.String(length=255), nullable=False),
        sa.Column("parent_id", sa.Uuid(), nullable=True),
        sa.PrimaryKeyConstraint("id", name="pk_snippet_folders"),
        _org_fk("snippet_folders"),
        _id_org_unique("snippet_folders"),
        sa.ForeignKeyConstraint(
            ["parent_id", "organisation_id"],
            ["snippet_folders.id", "snippet_folders.organisation_id"],
            ondelete="RESTRICT",
            name="fk_snippet_folders_parent",
        ),
        sa.CheckConstraint(_NAME_NOT_EMPTY, name="ck_snippet_folders_name_not_empty"),
    )
    op.create_index("ix_snippet_folders_organisation_id", "snippet_folders", ["organisation_id"])
    op.create_index("ix_snippet_folders_parent_id", "snippet_folders", ["parent_id"])
    op.execute(_SNIPPET_FOLDER_NAME_INDEX_SQL)  # migration-gate: additive-sql

    op.create_table(
        "snippets",
        sa.Column("id", sa.Uuid(), server_default=sa.text(_UUID_DEFAULT_SQL), nullable=False),
        sa.Column("organisation_id", sa.Uuid(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.text("CURRENT_TIMESTAMP"), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.text("CURRENT_TIMESTAMP"), nullable=False),
        sa.Column("deleted_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("folder_id", sa.Uuid(), nullable=True),
        sa.Column("name", sa.String(length=255), nullable=False),
        sa.Column("slug", sa.String(length=255), nullable=False),
        sa.Column("kind", sa.String(length=20), nullable=False),
        sa.PrimaryKeyConstraint("id", name="pk_snippets"),
        _org_fk("snippets"),
        _id_org_unique("snippets"),
        sa.ForeignKeyConstraint(["folder_id"], ["snippet_folders.id"], ondelete=_ON_DELETE_SET_NULL, name="snippets_folder_id_fkey"),
        sa.CheckConstraint("kind IN ('role', 'guidance')", name="ck_snippets_kind"),
        sa.CheckConstraint("slug <> ''", name="ck_snippets_slug_not_empty"),
        sa.CheckConstraint(_NAME_NOT_EMPTY, name="ck_snippets_name_not_empty"),
    )
    op.create_index("ix_snippets_organisation_id", "snippets", ["organisation_id"])
    op.create_index("ix_snippets_folder_id", "snippets", ["folder_id"])
    op.create_index("ix_snippets_org_folder_updated", "snippets", ["organisation_id", "folder_id", "updated_at"])
    op.execute(_SNIPPET_SLUG_INDEX_SQL)  # migration-gate: additive-sql

    op.create_table(
        "snippet_versions",
        sa.Column("id", sa.Uuid(), server_default=sa.text(_UUID_DEFAULT_SQL), nullable=False),
        sa.Column("organisation_id", sa.Uuid(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.text("CURRENT_TIMESTAMP"), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.text("CURRENT_TIMESTAMP"), nullable=False),
        sa.Column("snippet_id", sa.Uuid(), nullable=False),
        sa.Column("version_no", sa.Integer(), nullable=False),
        sa.Column("body", sa.Text(), nullable=False),
        sa.Column("body_sha256", sa.String(length=64), nullable=False),
        sa.Column("config_json", postgresql.JSONB(astext_type=sa.Text()), server_default=sa.text("'{}'::jsonb"), nullable=False),
        sa.Column("created_by", sa.Uuid(), nullable=True),
        sa.PrimaryKeyConstraint("id", name="pk_snippet_versions"),
        _org_fk("snippet_versions"),
        _id_org_unique("snippet_versions"),
        sa.ForeignKeyConstraint(
            ["snippet_id", "organisation_id"],
            ["snippets.id", "snippets.organisation_id"],
            ondelete="RESTRICT",
            name="fk_snippet_versions_snippet",
        ),
        sa.ForeignKeyConstraint(["created_by"], [_ACCOUNTS_ID], ondelete=_ON_DELETE_SET_NULL, name="snippet_versions_created_by_fkey"),
        sa.UniqueConstraint("snippet_id", "version_no", name="uq_snippet_versions_snippet_version_no"),
        sa.CheckConstraint("version_no > 0", name="ck_snippet_versions_version_no"),
        sa.CheckConstraint("length(body_sha256) = 64", name="ck_snippet_versions_body_sha256_len"),
    )
    op.create_index("ix_snippet_versions_organisation_id", "snippet_versions", ["organisation_id"])
    op.create_index("ix_snippet_versions_created_by", "snippet_versions", ["created_by"])

    op.create_table(
        "tags",
        sa.Column("id", sa.Uuid(), server_default=sa.text(_UUID_DEFAULT_SQL), nullable=False),
        sa.Column("organisation_id", sa.Uuid(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.text("CURRENT_TIMESTAMP"), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.text("CURRENT_TIMESTAMP"), nullable=False),
        sa.Column("name", sa.String(length=255), nullable=False),
        sa.PrimaryKeyConstraint("id", name="pk_tags"),
        _org_fk("tags"),
        _id_org_unique("tags"),
        sa.UniqueConstraint("organisation_id", "name", name="uq_tags_org_name"),
        sa.CheckConstraint(_NAME_NOT_EMPTY, name="ck_tags_name_not_empty"),
    )
    op.create_index("ix_tags_organisation_id", "tags", ["organisation_id"])

    op.create_table(
        "snippet_tags",
        sa.Column("id", sa.Uuid(), server_default=sa.text(_UUID_DEFAULT_SQL), nullable=False),
        sa.Column("organisation_id", sa.Uuid(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.text("CURRENT_TIMESTAMP"), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.text("CURRENT_TIMESTAMP"), nullable=False),
        sa.Column("snippet_id", sa.Uuid(), nullable=False),
        sa.Column("tag_id", sa.Uuid(), nullable=False),
        sa.PrimaryKeyConstraint("id", name="pk_snippet_tags"),
        _org_fk("snippet_tags"),
        sa.ForeignKeyConstraint(
            ["snippet_id", "organisation_id"],
            ["snippets.id", "snippets.organisation_id"],
            ondelete="CASCADE",
            name="fk_snippet_tags_snippet",
        ),
        sa.ForeignKeyConstraint(
            ["tag_id", "organisation_id"],
            ["tags.id", "tags.organisation_id"],
            ondelete="CASCADE",
            name="fk_snippet_tags_tag",
        ),
        sa.UniqueConstraint("snippet_id", "tag_id", name="uq_snippet_tags_snippet_tag"),
    )
    op.create_index("ix_snippet_tags_organisation_id", "snippet_tags", ["organisation_id"])
    op.create_index("ix_snippet_tags_tag_id", "snippet_tags", ["tag_id"])


def _create_agent_version_tables() -> None:
    op.create_table(
        "agent_versions",
        sa.Column("id", sa.Uuid(), server_default=sa.text(_UUID_DEFAULT_SQL), nullable=False),
        sa.Column("organisation_id", sa.Uuid(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.text("CURRENT_TIMESTAMP"), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.text("CURRENT_TIMESTAMP"), nullable=False),
        sa.Column("agent_id", sa.Uuid(), nullable=False),
        sa.Column("version_no", sa.Integer(), nullable=False),
        sa.Column("status", sa.String(length=20), server_default=sa.text("'draft'"), nullable=False),
        sa.Column("kind", sa.String(length=20), nullable=False),
        sa.Column("parent_version_id", sa.Uuid(), nullable=True),
        sa.Column("harness", sa.String(length=50), nullable=True),
        sa.Column("model_class", sa.String(length=100), nullable=True),
        sa.Column("model_backend_id", sa.Uuid(), nullable=True),
        sa.Column("prompt_template", sa.Text(), nullable=True),
        sa.Column("agent_commands", postgresql.JSONB(astext_type=sa.Text()), nullable=True),
        sa.Column("token_budget", sa.Integer(), nullable=True),
        sa.Column("parameter_schema_id", sa.Uuid(), nullable=True),
        sa.Column("input_schema_id", sa.Uuid(), nullable=True),
        sa.Column("input_schema_version", sa.String(length=50), nullable=True),
        sa.Column("output_schema_id", sa.Uuid(), nullable=True),
        sa.Column("output_schema_version", sa.String(length=50), nullable=True),
        sa.Column("schema_profile", sa.String(length=30), nullable=True),
        sa.Column("required_environment_capabilities", postgresql.JSONB(astext_type=sa.Text()), server_default=sa.text("'[]'::jsonb"), nullable=False),
        sa.Column("permissions_json", postgresql.JSONB(astext_type=sa.Text()), server_default=sa.text("'{}'::jsonb"), nullable=False),
        sa.Column("resolved_json", postgresql.JSONB(astext_type=sa.Text()), nullable=True),
        sa.Column("resolved_digest", sa.String(length=64), nullable=True),
        sa.Column("bundle_text", sa.Text(), nullable=True),
        sa.Column("bundle_digest", sa.String(length=64), nullable=True),
        sa.Column("source", sa.String(length=20), server_default=sa.text("'authored'"), nullable=False),
        sa.Column("created_by", sa.Uuid(), nullable=True),
        sa.Column("published_by", sa.Uuid(), nullable=True),
        sa.Column("published_at", sa.DateTime(timezone=True), nullable=True),
        sa.PrimaryKeyConstraint("id", name="pk_agent_versions"),
        _org_fk("agent_versions"),
        _id_org_unique("agent_versions"),
        sa.UniqueConstraint("organisation_id", "agent_id", "version_no", name="uq_agent_versions_org_agent_version_no"),
        sa.UniqueConstraint("id", "agent_id", "organisation_id", name="uq_agent_versions_id_agent_id_organisation_id"),
        sa.ForeignKeyConstraint(
            ["agent_id", "organisation_id"],
            ["agents.id", "agents.organisation_id"],
            ondelete="RESTRICT",
            name="fk_agent_versions_agent",
        ),
        sa.ForeignKeyConstraint(
            ["parent_version_id", "organisation_id"],
            [_AGENT_VERSIONS_ID, _AGENT_VERSIONS_ORGANISATION_ID],
            ondelete="RESTRICT",
            name="fk_agent_versions_parent",
        ),
        sa.ForeignKeyConstraint(
            ["input_schema_id", "input_schema_version", "organisation_id"],
            ["schema_versions.schema_id", "schema_versions.version", "schema_versions.organisation_id"],
            ondelete="RESTRICT",
            name="fk_agent_versions_input_schema_version",
        ),
        sa.ForeignKeyConstraint(
            ["output_schema_id", "output_schema_version", "organisation_id"],
            ["schema_versions.schema_id", "schema_versions.version", "schema_versions.organisation_id"],
            ondelete="RESTRICT",
            name="fk_agent_versions_output_schema_version",
        ),
        sa.ForeignKeyConstraint(["model_backend_id"], ["model_backends.id"], ondelete="RESTRICT", name="agent_versions_model_backend_id_fkey"),
        sa.ForeignKeyConstraint(["parameter_schema_id"], ["parameter_schemas.id"], ondelete="RESTRICT", name="agent_versions_parameter_schema_id_fkey"),
        sa.ForeignKeyConstraint(["created_by"], [_ACCOUNTS_ID], ondelete=_ON_DELETE_SET_NULL, name="agent_versions_created_by_fkey"),
        sa.ForeignKeyConstraint(["published_by"], [_ACCOUNTS_ID], ondelete=_ON_DELETE_SET_NULL, name="agent_versions_published_by_fkey"),
        sa.CheckConstraint("status IN ('draft', 'published', 'archived')", name="ck_agent_versions_status"),
        sa.CheckConstraint("kind IN ('inline_llm', 'harness')", name="ck_agent_versions_kind"),
        sa.CheckConstraint("source IN ('authored', 'migration', 'library', 'import')", name="ck_agent_versions_source"),
        sa.CheckConstraint("version_no > 0", name="ck_agent_versions_version_no"),
        sa.CheckConstraint("(input_schema_id IS NULL) = (input_schema_version IS NULL)", name="ck_agent_versions_input_schema_pair"),
        sa.CheckConstraint("(output_schema_id IS NULL) = (output_schema_version IS NULL)", name="ck_agent_versions_output_schema_pair"),
        sa.CheckConstraint("parent_version_id IS NULL OR parent_version_id <> id", name="ck_agent_versions_parent_not_self"),
        sa.CheckConstraint("harness IS NULL OR kind = 'harness'", name="ck_agent_versions_harness_kind"),
        sa.CheckConstraint(
            "schema_profile IS NULL OR schema_profile IN ('verbatim', 'provider-strict', 'runtime-sdk')",
            name="ck_agent_versions_schema_profile",
        ),
        sa.CheckConstraint("token_budget IS NULL OR token_budget > 0", name="ck_agent_versions_token_budget"),
        sa.CheckConstraint(
            "(resolved_digest IS NULL OR length(resolved_digest) = 64) AND (bundle_digest IS NULL OR length(bundle_digest) = 64)",
            name="ck_agent_versions_digest_lengths",
        ),
        sa.CheckConstraint(
            "status = 'draft' OR (resolved_json IS NOT NULL AND resolved_digest IS NOT NULL AND bundle_text IS NOT NULL AND bundle_digest IS NOT NULL AND published_at IS NOT NULL AND (kind <> 'harness' OR harness IS NOT NULL))",
            name="ck_agent_versions_published_artifacts",
        ),
    )
    op.create_index("ix_agent_versions_organisation_id", "agent_versions", ["organisation_id"])
    op.create_index("ix_agent_versions_org_agent_status", "agent_versions", ["organisation_id", "agent_id", "status"])
    op.create_index("ix_agent_versions_parent_version_id", "agent_versions", ["parent_version_id"])
    op.create_index("ix_agent_versions_model_backend_id", "agent_versions", ["model_backend_id"])
    op.create_index("ix_agent_versions_parameter_schema_id", "agent_versions", ["parameter_schema_id"])
    op.create_index("ix_agent_versions_input_schema_pin", "agent_versions", ["input_schema_id", "input_schema_version", "organisation_id"])
    op.create_index("ix_agent_versions_output_schema_pin", "agent_versions", ["output_schema_id", "output_schema_version", "organisation_id"])
    op.create_index("ix_agent_versions_created_by", "agent_versions", ["created_by"])
    op.create_index("ix_agent_versions_published_by", "agent_versions", ["published_by"])

    op.create_table(
        "agent_version_snippets",
        sa.Column("id", sa.Uuid(), server_default=sa.text(_UUID_DEFAULT_SQL), nullable=False),
        sa.Column("organisation_id", sa.Uuid(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.text("CURRENT_TIMESTAMP"), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.text("CURRENT_TIMESTAMP"), nullable=False),
        sa.Column("agent_version_id", sa.Uuid(), nullable=False),
        sa.Column("snippet_version_id", sa.Uuid(), nullable=False),
        sa.Column("mode", sa.String(length=20), nullable=False),
        sa.Column("target_key", sa.String(length=255), nullable=False),
        sa.Column("ordinal", sa.Integer(), nullable=False),
        sa.PrimaryKeyConstraint("id", name="pk_agent_version_snippets"),
        _org_fk("agent_version_snippets"),
        sa.ForeignKeyConstraint(
            ["agent_version_id", "organisation_id"],
            [_AGENT_VERSIONS_ID, _AGENT_VERSIONS_ORGANISATION_ID],
            ondelete="CASCADE",
            name="fk_agent_version_snippets_version",
        ),
        sa.ForeignKeyConstraint(
            ["snippet_version_id", "organisation_id"],
            ["snippet_versions.id", "snippet_versions.organisation_id"],
            ondelete="RESTRICT",
            name="fk_agent_version_snippets_snippet_version",
        ),
        sa.UniqueConstraint("agent_version_id", "ordinal", name="uq_agent_version_snippets_version_ordinal"),
        sa.CheckConstraint("mode IN ('include', 'override', 'append', 'remove')", name="ck_agent_version_snippets_mode"),
        sa.CheckConstraint("ordinal >= 0", name="ck_agent_version_snippets_ordinal"),
        sa.CheckConstraint("target_key <> ''", name="ck_agent_version_snippets_target_key_not_empty"),
    )
    op.create_index("ix_agent_version_snippets_organisation_id", "agent_version_snippets", ["organisation_id"])
    op.create_index("ix_agent_version_snippets_snippet_version_id", "agent_version_snippets", ["snippet_version_id"])
    op.execute(_AGENT_VERSION_SNIPPET_TARGET_INDEX_SQL)  # migration-gate: additive-sql

    op.create_table(
        "agent_version_files",
        sa.Column("id", sa.Uuid(), server_default=sa.text(_UUID_DEFAULT_SQL), nullable=False),
        sa.Column("organisation_id", sa.Uuid(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.text("CURRENT_TIMESTAMP"), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.text("CURRENT_TIMESTAMP"), nullable=False),
        sa.Column("agent_version_id", sa.Uuid(), nullable=False),
        sa.Column("path", sa.String(length=1024), nullable=False),
        sa.Column("content", sa.Text(), nullable=False),
        sa.Column("sha256", sa.String(length=64), nullable=False),
        sa.PrimaryKeyConstraint("id", name="pk_agent_version_files"),
        _org_fk("agent_version_files"),
        sa.ForeignKeyConstraint(
            ["agent_version_id", "organisation_id"],
            [_AGENT_VERSIONS_ID, _AGENT_VERSIONS_ORGANISATION_ID],
            ondelete="CASCADE",
            name="fk_agent_version_files_version",
        ),
        sa.CheckConstraint("length(sha256) = 64", name="ck_agent_version_files_sha256_len"),
        sa.CheckConstraint(
            "path <> '' AND path NOT LIKE '/%' AND path NOT LIKE '~%' AND path NOT LIKE '%:%' AND path NOT LIKE '% %' "
            "AND path <> '.' AND path <> '..' AND path NOT LIKE './%' AND path NOT LIKE '../%' AND path NOT LIKE '%/./%' "
            "AND path NOT LIKE '%/../%' AND path NOT LIKE '%/.' AND path NOT LIKE '%/..' AND path NOT LIKE '%./%' "
            "AND path NOT LIKE '%.' AND length(replace(path, '\\', '')) = length(path)",
            name="ck_agent_version_files_path_shape",
        ),
    )
    op.create_index("ix_agent_version_files_organisation_id", "agent_version_files", ["organisation_id"])
    op.execute(_AGENT_VERSION_FILE_PATH_INDEX_SQL)  # migration-gate: additive-sql

    op.create_table(
        "agent_version_mcp_servers",
        sa.Column("id", sa.Uuid(), server_default=sa.text(_UUID_DEFAULT_SQL), nullable=False),
        sa.Column("organisation_id", sa.Uuid(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.text("CURRENT_TIMESTAMP"), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.text("CURRENT_TIMESTAMP"), nullable=False),
        sa.Column("agent_version_id", sa.Uuid(), nullable=False),
        sa.Column("mcp_server_id", sa.Uuid(), nullable=False),
        sa.Column("tools_hash", sa.String(length=64), nullable=True),
        sa.Column("allowed_tools_json", postgresql.JSONB(astext_type=sa.Text()), nullable=True),
        sa.PrimaryKeyConstraint("id", name="pk_agent_version_mcp_servers"),
        _org_fk("agent_version_mcp_servers"),
        sa.ForeignKeyConstraint(
            ["agent_version_id", "organisation_id"],
            [_AGENT_VERSIONS_ID, _AGENT_VERSIONS_ORGANISATION_ID],
            ondelete="CASCADE",
            name="fk_agent_version_mcp_servers_version",
        ),
        sa.ForeignKeyConstraint(
            ["mcp_server_id", "organisation_id"],
            ["mcp_servers.id", "mcp_servers.organisation_id"],
            ondelete="RESTRICT",
            name="fk_agent_version_mcp_servers_server",
        ),
        sa.UniqueConstraint("agent_version_id", "mcp_server_id", name="uq_agent_version_mcp_servers_version_server"),
        sa.CheckConstraint("tools_hash IS NULL OR length(tools_hash) = 64", name="ck_agent_version_mcp_servers_tools_hash_len"),
    )
    op.create_index("ix_agent_version_mcp_servers_organisation_id", "agent_version_mcp_servers", ["organisation_id"])
    op.create_index("ix_agent_version_mcp_servers_mcp_server_id", "agent_version_mcp_servers", ["mcp_server_id"])

    op.create_table(
        "agent_version_secret_refs",
        sa.Column("id", sa.Uuid(), server_default=sa.text(_UUID_DEFAULT_SQL), nullable=False),
        sa.Column("organisation_id", sa.Uuid(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.text("CURRENT_TIMESTAMP"), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.text("CURRENT_TIMESTAMP"), nullable=False),
        sa.Column("agent_version_id", sa.Uuid(), nullable=False),
        sa.Column("env_var", sa.String(length=255), nullable=False),
        sa.Column("secret_key", sa.String(length=512), nullable=False),
        sa.Column("purpose", sa.String(length=255), nullable=True),
        sa.PrimaryKeyConstraint("id", name="pk_agent_version_secret_refs"),
        _org_fk("agent_version_secret_refs"),
        sa.ForeignKeyConstraint(
            ["agent_version_id", "organisation_id"],
            [_AGENT_VERSIONS_ID, _AGENT_VERSIONS_ORGANISATION_ID],
            ondelete="CASCADE",
            name="fk_agent_version_secret_refs_version",
        ),
        sa.UniqueConstraint("agent_version_id", "env_var", name="uq_agent_version_secret_refs_version_env_var"),
        sa.CheckConstraint("env_var <> ''", name="ck_agent_version_secret_refs_env_var_not_empty"),
        sa.CheckConstraint(
            f"substr(secret_key, 1, {len(_SECRET_REF_PREFIX)}) = '{_SECRET_REF_PREFIX}' AND length(secret_key) > {len(_SECRET_REF_PREFIX)} AND length(secret_key) <= 255 AND secret_key NOT LIKE '% %'",
            name="ck_agent_version_secret_refs_reference_only",
        ),
    )
    op.create_index("ix_agent_version_secret_refs_organisation_id", "agent_version_secret_refs", ["organisation_id"])


def _add_agent_identity_columns() -> None:
    op.add_column("agents", sa.Column("slug", sa.String(length=255), nullable=True))
    op.add_column("agents", sa.Column("kind", sa.String(length=20), server_default=sa.text("'inline_llm'"), nullable=True))
    op.add_column("agents", sa.Column("current_version_id", sa.Uuid(), nullable=True))
    op.execute("ALTER TABLE public.agents ADD CONSTRAINT ck_agents_kind CHECK (kind IS NOT NULL AND kind IN ('inline_llm', 'harness')) NOT VALID")  # migration-gate: additive-sql
    op.execute("ALTER TABLE public.agents VALIDATE CONSTRAINT ck_agents_kind")  # migration-gate: additive-sql


def _add_composite_fk_targets() -> None:
    op.execute(_AGENTS_UNIQUE_ID_ORG_INDEX_SQL)  # migration-gate: additive-sql
    op.execute(_MCP_UNIQUE_ID_ORG_INDEX_SQL)  # migration-gate: additive-sql
    op.execute(_AGENTS_SLUG_INDEX_SQL)  # migration-gate: additive-sql
    op.execute(_AGENTS_CURRENT_VERSION_INDEX_SQL)  # migration-gate: additive-sql


def _add_agent_current_version_fk() -> None:
    op.execute(_AGENTS_CURRENT_VERSION_FK_SQL)  # migration-gate: additive-sql
    op.execute(_AGENTS_CURRENT_VERSION_FK_VALIDATE_SQL)  # migration-gate: additive-sql


def _create_guard_functions_and_triggers() -> None:
    op.execute(_AGENT_VERSIONS_IMMUTABLE_FUNCTION_SQL)  # migration-gate: additive-sql
    op.execute(_AGENT_VERSIONS_IMMUTABLE_TRIGGER_SQL)  # migration-gate: additive-sql
    op.execute(_AGENT_VERSIONS_PARENT_PUBLISHED_FUNCTION_SQL)  # migration-gate: additive-sql
    op.execute(_AGENT_VERSIONS_PARENT_PUBLISHED_TRIGGER_SQL)  # migration-gate: additive-sql
    op.execute(_SNIPPET_VERSIONS_IMMUTABLE_FUNCTION_SQL)  # migration-gate: additive-sql
    op.execute(_SNIPPET_VERSIONS_IMMUTABLE_TRIGGER_SQL)  # migration-gate: additive-sql
    op.execute(_SNIPPET_FOLDERS_NO_CYCLE_FUNCTION_SQL)  # migration-gate: additive-sql
    op.execute(_SNIPPET_FOLDERS_NO_CYCLE_TRIGGER_SQL)  # migration-gate: additive-sql
    op.execute(_AGENT_VERSION_CHILD_WRITE_ONCE_FUNCTION_SQL)  # migration-gate: additive-sql
    for table in _CHILD_TABLES:
        op.execute(_CHILD_WRITE_ONCE_TRIGGER_SQL.replace("__TABLE__", table))  # migration-gate: additive-sql
    op.execute(_AGENT_VERSION_FILES_PATH_GUARD_FUNCTION_SQL)  # migration-gate: additive-sql
    op.execute(_AGENT_VERSION_FILES_PATH_GUARD_TRIGGER_SQL)  # migration-gate: additive-sql
    op.execute(_AGENT_VERSION_SECRET_REFS_GUARD_FUNCTION_SQL)  # migration-gate: additive-sql
    op.execute(_AGENT_VERSION_SECRET_REFS_GUARD_TRIGGER_SQL)  # migration-gate: additive-sql
    for trigger, table, column, target in _TENANT_GUARDS:
        sql = _TENANT_GUARD_TRIGGER_SQL.replace("__TRIGGER__", trigger).replace("__TABLE__", table).replace("__COLUMN__", column).replace("__TARGET__", target)
        op.execute(sql)  # migration-gate: additive-sql


def _install_rls_and_grants() -> None:
    for table in _NEW_TABLES:
        op.execute(_OWNER_IF_ROLE_EXISTS.replace("__TABLE__", table))  # migration-gate: additive-sql
        _grant(table)
        op.execute(_ENABLE_RLS_SQL.replace("__TABLE__", table))  # migration-gate: additive-sql
        op.execute(_FORCE_RLS_SQL.replace("__TABLE__", table))  # migration-gate: additive-sql
        op.execute(_ORG_POLICY_SQL.replace("__TABLE__", table))  # migration-gate: additive-sql


def upgrade() -> None:
    _add_agent_identity_columns()
    _add_composite_fk_targets()
    _create_snippet_tables()
    _create_agent_version_tables()
    _add_agent_current_version_fk()
    _create_guard_functions_and_triggers()
    _install_rls_and_grants()


def downgrade() -> None:
    op.execute("DROP TRIGGER IF EXISTS agent_versions_immutable ON public.agent_versions")
    op.execute("DROP TRIGGER IF EXISTS agent_versions_parent_published ON public.agent_versions")
    op.execute("DROP TRIGGER IF EXISTS snippet_versions_immutable ON public.snippet_versions")
    op.execute("DROP TRIGGER IF EXISTS snippet_folders_no_cycle ON public.snippet_folders")
    op.execute("DROP TRIGGER IF EXISTS agent_version_files_path_guard ON public.agent_version_files")
    op.execute("DROP TRIGGER IF EXISTS agent_version_secret_refs_reference_syntax_guard ON public.agent_version_secret_refs")
    for table in _CHILD_TABLES:
        op.execute(_DROP_CHILD_WRITE_ONCE_TRIGGER_SQL.replace("__TABLE__", table))
    for trigger, table, _column, _target in _TENANT_GUARDS:
        op.execute(_DROP_TENANT_GUARD_TRIGGER_SQL.replace("__TRIGGER__", trigger).replace("__TABLE__", table))
    op.execute("DROP FUNCTION IF EXISTS public.agent_version_files_path_guard()")
    op.execute("DROP FUNCTION IF EXISTS public.agent_version_secret_refs_reference_syntax_guard()")
    op.execute("DROP FUNCTION IF EXISTS public.agent_version_child_write_once()")
    op.execute("DROP FUNCTION IF EXISTS public.agent_versions_parent_published()")
    op.execute("DROP FUNCTION IF EXISTS public.agent_versions_immutable()")
    op.execute("DROP FUNCTION IF EXISTS public.snippet_versions_immutable()")
    op.execute("DROP FUNCTION IF EXISTS public.snippet_folders_no_cycle()")
    op.execute("ALTER TABLE public.agents DROP CONSTRAINT IF EXISTS fk_agents_current_version")
    for table in reversed(_CHILD_TABLES):
        op.drop_table(table)
    op.drop_table("agent_versions")
    op.drop_table("snippet_tags")
    op.drop_table("snippet_versions")
    op.drop_table("snippets")
    op.drop_table("snippet_folders")
    op.drop_table("tags")
    op.execute("DROP INDEX IF EXISTS public.uq_mcp_servers_id_organisation_id")
    op.execute("DROP INDEX IF EXISTS public.ix_agents_current_version_id")
    op.execute("DROP INDEX IF EXISTS public.uq_agents_org_slug_live")
    op.execute("DROP INDEX IF EXISTS public.uq_agents_id_organisation_id")
    op.drop_constraint("ck_agents_kind", "agents", type_="check")
    op.drop_column("agents", "current_version_id")
    op.drop_column("agents", "kind")
    op.drop_column("agents", "slug")
