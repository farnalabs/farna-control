"""Converge break-glass function and table ownership on ``farna_control_migrate``.

Upgraded and non-superuser-migrated databases can leave the SECURITY DEFINER
functions ``deactivate_break_glass`` and ``lookup_api_key_org`` and their tables
owned by another role, so the migration role cannot replace them. This migration
re-owns them to ``farna_control_migrate`` and grants the required schema and
EXECUTE privileges.

Downgrade: intentionally a no-op. Restoring an unknown previous owner is not
safe, and keeping the converged ownership is harmless for legacy callers.

Revision ID: 0406_break_glass_function_ownership
Revises: 0405_observability_alert_trigger
"""

from __future__ import annotations

from collections.abc import Sequence

from alembic import op

revision: str = "0406_break_glass_function_ownership"
down_revision: str | None = "0405_observability_alert_trigger"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_OWN_OBJECTS_SQL = """
DO $$
BEGIN
    IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'farna_control_migrate') THEN
        EXECUTE 'GRANT USAGE, CREATE ON SCHEMA public TO farna_control_migrate';
        EXECUTE 'ALTER TABLE public.accounts OWNER TO farna_control_migrate';
        EXECUTE 'ALTER TABLE public.org_memberships OWNER TO farna_control_migrate';
        EXECUTE 'ALTER TABLE public.token_families OWNER TO farna_control_migrate';
        EXECUTE 'ALTER TABLE public.org_api_keys OWNER TO farna_control_migrate';
        IF to_regprocedure('public.deactivate_break_glass(uuid, uuid, boolean)') IS NOT NULL THEN
            EXECUTE 'ALTER FUNCTION public.deactivate_break_glass(uuid, uuid, boolean) OWNER TO farna_control_migrate';
        END IF;
        IF to_regprocedure('public.lookup_api_key_org(text)') IS NOT NULL THEN
            EXECUTE 'ALTER FUNCTION public.lookup_api_key_org(text) OWNER TO farna_control_migrate';
        END IF;
    END IF;
END $$;
"""

_GRANT_EXECUTE_SQL = """
DO $$
BEGIN
    IF to_regprocedure('public.deactivate_break_glass(uuid, uuid, boolean)') IS NULL THEN
        RETURN;
    END IF;
    IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'farna_control_app') THEN
        EXECUTE 'GRANT EXECUTE ON FUNCTION public.deactivate_break_glass(uuid, uuid, boolean) TO farna_control_app';
    END IF;
    IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'farna_control_breakglass') THEN
        EXECUTE 'GRANT EXECUTE ON FUNCTION public.deactivate_break_glass(uuid, uuid, boolean) TO farna_control_breakglass';
    END IF;
END $$;
"""


def upgrade() -> None:
    op.execute(_OWN_OBJECTS_SQL)  # migration-gate: additive-sql
    op.execute(_GRANT_EXECUTE_SQL)  # migration-gate: additive-sql


def downgrade() -> None:
    """Convergent ownership repair; see the module docstring for why no reversal is applied."""
