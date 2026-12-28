"""FAR-3643 - own the break-glass SECURITY DEFINER with the canonical migrate role.

Problem
-------
``public.deactivate_break_glass(uuid, uuid, boolean)`` is a SECURITY DEFINER
function, so its body runs with the privileges of the function OWNER. The
function reads/updates ``accounts``, ``org_memberships``, ``token_families``
and ``org_api_keys`` and relies on the owner bypassing FORCE RLS.

``0352_baseline_privileges`` makes ``farna_control_migrate`` the owner of those
four tables, but never makes it the owner of the two SECURITY DEFINER functions
that use them. On a fresh superuser-migrated database the functions are created
by the (superuser) migration role and happen to work; on an upgraded database
(or any database whose migration role is not a superuser) the function stays
owned by a role that no longer owns those tables and has no table grants, so
every call fails with ``permission denied for table accounts`` before the
authorization check even runs. The same ownership break applies to
``public.lookup_api_key_org(text)``, the other SECURITY DEFINER from the
legacy ``0108_schema_org_identity`` re-own block.

Fix
---
Converge the ownership on ``farna_control_migrate`` (NOLOGIN BYPASSRLS, the
role the bootstrap creates for exactly this purpose): own the four tables the
definers touch and own both SECURITY DEFINER functions. Re-assert schema USAGE
and the EXECUTE grants the application and break-glass roles depend on.

The migration is idempotent and guarded on the role/function existing, so a
fresh install, an upgraded install and a rehearsal database converge on the
same ownership without changing role attributes.

Revision ID: 0406_break_glass_function_ownership
Revises: 0405_observability_alert_trigger
Create Date: 2026-12-28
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
    """Ownership convergence is not reversible: the prior owner is unknown."""
