"""FAR-3284 - per-account first-run onboarding dismissal.

``onboarding_progress`` carried a single organisation-unique ``dismissed`` flag
(``uq_onboarding_progress_org``), so any member dismissing the first-run wizard
suppressed it for the whole organisation, including the owner. This adds a
narrow per-account record so a dismissal is the caller's own:

``onboarding_dismissal``
    One row per ``(organisation_id, account_id)`` with the ``dismissed_at``
    instant. The row is private to that account within the organisation and is
    the only source of the wizard's ``dismissed`` answer.

Legacy cutover (explicit, one-time)
-----------------------------------
``onboarding_progress.dismissed`` is retired as a read source, not copied into
per-account rows. The old flag cannot be attributed to a person, so silently
treating a legacy ``dismissed = true`` row as "everyone in the organisation
dismissed" is precisely the bug this change removes. Pre-alpha permits a
one-time reset: the upgrade clears the legacy flag
(``UPDATE onboarding_progress SET dismissed = false WHERE dismissed = true``)
and every user is shown the wizard once, until they dismiss it themselves. The
column itself is left in place (dropping it is a separate, hot-table change);
it is simply no longer read.

Tenancy
-------
The table declares the ADR 070 ``account`` scope (``account_id``). RLS is
enabled and forced, with a single ``rls_org_isolation`` policy for ALL commands
whose USING and WITH CHECK both require the row's organisation **and** account
to match the session's ``app.organisation_id`` / ``app.user_id``. A session
reads and writes only its own dismissal; a session with no context reads zero
rows. Both GUC reads use the fail-closed ``NULLIF(current_setting(..., true), '')``
spelling (ADR 070 §2).

Cost / safety
-------------
One new table, its account index, the FK pair and the RLS policy. No existing
table is rewritten; the legacy reset is a single bounded UPDATE on the tiny
one-row-per-organisation ``onboarding_progress`` table.

Downgrade
---------
Drops the table (and its policy/index). **DATA LOSS** for every dismissal
recorded after this migration, and the legacy reset is not reversible.

Revision ID: 0379_onboarding_dismissal
Revises: 0378_hitl_claims_pending_expiry_redrive
Create Date: 2026-12-14
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision: str = "0379_onboarding_dismissal"
down_revision: str | None = "0378_hitl_claims_pending_expiry_redrive"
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

_TABLE = "onboarding_dismissal"

_ORG_ACCOUNT_PREDICATE = "(organisation_id = (NULLIF(current_setting('app.organisation_id'::text, true), ''::text))::uuid) AND (account_id = (NULLIF(current_setting('app.user_id'::text, true), ''::text))::uuid)"

_CREATE_POLICY_SQL = "CREATE POLICY rls_org_isolation ON public.onboarding_dismissal FOR ALL USING (" + _ORG_ACCOUNT_PREDICATE + ") WITH CHECK (" + _ORG_ACCOUNT_PREDICATE + ")"

_LEGACY_RESET_SQL = "UPDATE onboarding_progress SET dismissed = false WHERE dismissed = true"


def _grant(table: str) -> None:
    for role in _APP_ROLES:
        # migration-gate: additive-sql
        op.execute(_GRANT_IF_ROLE_EXISTS.replace("__ROLE__", role).replace("__TABLE__", table))


def _is_postgres() -> bool:
    return op.get_bind().dialect.name == "postgresql"


def upgrade() -> None:
    op.create_table(
        _TABLE,
        sa.Column("id", sa.Uuid(), server_default=sa.text(_UUID_DEFAULT_SQL), nullable=False),
        sa.Column("organisation_id", sa.Uuid(), nullable=False),
        sa.Column("account_id", sa.Uuid(), nullable=False),
        sa.Column("dismissed_at", sa.DateTime(timezone=True), server_default=sa.text("CURRENT_TIMESTAMP"), nullable=False),
        sa.PrimaryKeyConstraint("id", name="pk_onboarding_dismissal"),
        sa.ForeignKeyConstraint(
            ["organisation_id"],
            ["organisations.id"],
            ondelete="CASCADE",
            name="fk_onboarding_dismissal_organisation_id",
        ),
        sa.ForeignKeyConstraint(
            ["account_id"],
            ["accounts.id"],
            ondelete="CASCADE",
            name="fk_onboarding_dismissal_account_id",
        ),
        sa.UniqueConstraint("organisation_id", "account_id", name="uq_onboarding_dismissal_org_account"),
    )
    op.create_index("ix_onboarding_dismissal_account_id", _TABLE, ["account_id"])
    _grant(_TABLE)
    if _is_postgres():
        # migration-gate: additive-sql
        op.execute("ALTER TABLE public.onboarding_dismissal ENABLE ROW LEVEL SECURITY")
        # migration-gate: additive-sql
        op.execute("ALTER TABLE public.onboarding_dismissal FORCE ROW LEVEL SECURITY")
        # migration-gate: additive-sql
        op.execute(_CREATE_POLICY_SQL)
    # migration-gate: data-only
    op.execute(_LEGACY_RESET_SQL)


def downgrade() -> None:
    if _is_postgres():
        # migration-gate: additive-sql
        op.execute("DROP POLICY IF EXISTS rls_org_isolation ON public.onboarding_dismissal")
    op.drop_index("ix_onboarding_dismissal_account_id", table_name=_TABLE)
    op.drop_table(_TABLE)
