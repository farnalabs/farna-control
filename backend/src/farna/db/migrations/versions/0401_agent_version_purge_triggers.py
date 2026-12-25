"""FAR-3516 - purge-aware agent-version immutability triggers.

``0399_farna_agent_schema`` made published ``agent_versions`` immutable and
write-once at the database level, and made ``snippet_versions`` immutable. That is the right default for authored
history, but it also makes an organisation hard-delete (and a collection
uninstall) impossible once any published version exists: the self-referencing
RESTRICT FKs plus the immutable DELETE refusal block the FK cascade.

This migration leaves the original triggers installed but disabled and adds
purge-aware successors (same names with a ``_purge_aware`` suffix) that enforce
the identical immutability rules EXCEPT inside an explicit purge transaction,
identified by the transaction-local setting
``app.agent_versions_purge = 'on'``. The application sets that setting only in
``farna.db.crud.agent_version.purge_agent_versions`` while it clears
``agents.current_version_id`` and deletes the target version rows (and their
child rows); the setting is reset to ``off`` in the same transaction. Outside
that setting the new triggers reject every UPDATE/DELETE exactly as before.

The original triggers are disabled rather than dropped so a downgrade can
re-enable them without recreating their functions; the upgrade is additive and
rehearsal-safe (no side connections, no table rewrite).

Revision ID: 0401_agent_version_purge_triggers
Revises: 0400_farna_agent_backfill
Create Date: 2026-12-21
"""

from __future__ import annotations

from alembic import op

revision: str = "0401_agent_version_purge_triggers"
down_revision: str | None = "0400_farna_agent_backfill"
branch_labels: tuple[str, ...] | None = None
depends_on: tuple[str, ...] | None = None

_CHILD_TABLES: tuple[str, ...] = (
    "agent_version_snippets",
    "agent_version_files",
    "agent_version_mcp_servers",
    "agent_version_secret_refs",
)

_IMMUTABLE_V2_FUNCTION_SQL = """
CREATE FUNCTION public.agent_versions_immutable_v2() RETURNS trigger
LANGUAGE plpgsql AS $$
BEGIN
    IF current_setting('app.agent_versions_purge', true) = 'on' THEN
        IF TG_OP = 'DELETE' THEN
            RETURN OLD;
        END IF;
        RETURN NEW;
    END IF;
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

_CHILD_WRITE_ONCE_V2_FUNCTION_SQL = """
CREATE FUNCTION public.agent_version_child_write_once_v2() RETURNS trigger
LANGUAGE plpgsql AS $$
DECLARE
    parent_status text;
    parent_id uuid;
BEGIN
    IF current_setting('app.agent_versions_purge', true) = 'on' THEN
        IF TG_OP = 'DELETE' THEN
            RETURN OLD;
        END IF;
        RETURN NEW;
    END IF;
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

_SNIPPET_VERSIONS_IMMUTABLE_V2_FUNCTION_SQL = """
CREATE FUNCTION public.snippet_versions_immutable_v2() RETURNS trigger
LANGUAGE plpgsql AS $$
BEGIN
    IF current_setting('app.agent_versions_purge', true) = 'on' THEN
        IF TG_OP = 'DELETE' THEN
            RETURN OLD;
        END IF;
        RETURN NEW;
    END IF;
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

_DISABLE_OLD_TRIGGER_SQL = "ALTER TABLE public.__TABLE__ DISABLE TRIGGER __TRIGGER__"
_ENABLE_OLD_TRIGGER_SQL = "ALTER TABLE public.__TABLE__ ENABLE TRIGGER __TRIGGER__"
_CREATE_IMMUTABLE_V2_TRIGGER_SQL = "CREATE TRIGGER agent_versions_immutable_purge_aware BEFORE UPDATE OR DELETE ON public.agent_versions FOR EACH ROW EXECUTE FUNCTION public.agent_versions_immutable_v2()"
_CREATE_SNIPPET_V2_TRIGGER_SQL = "CREATE TRIGGER snippet_versions_immutable_purge_aware BEFORE UPDATE OR DELETE ON public.snippet_versions FOR EACH ROW EXECUTE FUNCTION public.snippet_versions_immutable_v2()"
_DROP_SNIPPET_V2_TRIGGER_SQL = "DROP TRIGGER IF EXISTS snippet_versions_immutable_purge_aware ON public.snippet_versions"
_CREATE_CHILD_V2_TRIGGER_SQL = "CREATE TRIGGER __TRIGGER__ BEFORE INSERT OR UPDATE OR DELETE ON public.__TABLE__ FOR EACH ROW EXECUTE FUNCTION public.agent_version_child_write_once_v2()"
_DROP_IMMUTABLE_V2_TRIGGER_SQL = "DROP TRIGGER IF EXISTS agent_versions_immutable_purge_aware ON public.agent_versions"
_DROP_CHILD_V2_TRIGGER_SQL = "DROP TRIGGER IF EXISTS __TRIGGER__ ON public.__TABLE__"


def _child_old_trigger(table: str) -> str:
    return f"trg_{table}_write_once"


def _child_new_trigger(table: str) -> str:
    return f"trg_{table}_write_once_purge_aware"


def upgrade() -> None:
    # migration-gate: additive-sql
    op.execute(_IMMUTABLE_V2_FUNCTION_SQL)
    # migration-gate: additive-sql
    op.execute(_CHILD_WRITE_ONCE_V2_FUNCTION_SQL)
    # migration-gate: additive-sql
    op.execute(_DISABLE_OLD_TRIGGER_SQL.replace("__TABLE__", "agent_versions").replace("__TRIGGER__", "agent_versions_immutable"))
    # migration-gate: additive-sql
    op.execute(_CREATE_IMMUTABLE_V2_TRIGGER_SQL)
    for table in _CHILD_TABLES:
        # migration-gate: additive-sql
        op.execute(_DISABLE_OLD_TRIGGER_SQL.replace("__TABLE__", table).replace("__TRIGGER__", _child_old_trigger(table)))
        # migration-gate: additive-sql
        op.execute(_CREATE_CHILD_V2_TRIGGER_SQL.replace("__TABLE__", table).replace("__TRIGGER__", _child_new_trigger(table)))
    # migration-gate: additive-sql
    op.execute(_SNIPPET_VERSIONS_IMMUTABLE_V2_FUNCTION_SQL)
    # migration-gate: additive-sql
    op.execute(_DISABLE_OLD_TRIGGER_SQL.replace("__TABLE__", "snippet_versions").replace("__TRIGGER__", "snippet_versions_immutable"))
    # migration-gate: additive-sql
    op.execute(_CREATE_SNIPPET_V2_TRIGGER_SQL)


def downgrade() -> None:
    op.execute(_DROP_IMMUTABLE_V2_TRIGGER_SQL)
    op.execute("DROP FUNCTION IF EXISTS public.agent_versions_immutable_v2()")
    op.execute(_ENABLE_OLD_TRIGGER_SQL.replace("__TABLE__", "agent_versions").replace("__TRIGGER__", "agent_versions_immutable"))
    for table in _CHILD_TABLES:
        op.execute(_DROP_CHILD_V2_TRIGGER_SQL.replace("__TABLE__", table).replace("__TRIGGER__", _child_new_trigger(table)))
        op.execute(_ENABLE_OLD_TRIGGER_SQL.replace("__TABLE__", table).replace("__TRIGGER__", _child_old_trigger(table)))
    op.execute("DROP FUNCTION IF EXISTS public.agent_version_child_write_once_v2()")
    op.execute(_DROP_SNIPPET_V2_TRIGGER_SQL)
    op.execute(_ENABLE_OLD_TRIGGER_SQL.replace("__TABLE__", "snippet_versions").replace("__TRIGGER__", "snippet_versions_immutable"))
    op.execute("DROP FUNCTION IF EXISTS public.snippet_versions_immutable_v2()")
