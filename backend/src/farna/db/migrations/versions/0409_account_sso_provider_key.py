"""Record which SSO provider issued each account's linked subject.

Adds ``accounts.sso_provider_key`` and grants ``farna_control_app`` UPDATE on it
(``accounts`` writes are column-scoped for that role).

No backfill: nothing stored says which provider made an existing link, and
env-var providers are not visible from SQL. Existing links are bound at the next
sign-in under the rules in ``farna.auth.sso``.

Revision ID: 0409_account_sso_provider_key
Revises: 0408_runs_reconcile_candidate_page_index
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0409_account_sso_provider_key"
down_revision: str | None = "0408_runs_reconcile_candidate_page_index"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_GRANT_SQL = """
DO $$
BEGIN
    IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'farna_control_app') THEN
        EXECUTE 'GRANT UPDATE (sso_provider_key) ON public.accounts TO farna_control_app';
    END IF;
END $$;
"""


def upgrade() -> None:
    op.add_column("accounts", sa.Column("sso_provider_key", sa.String(length=512), nullable=True))
    if op.get_bind().dialect.name == "postgresql":
        op.execute(_GRANT_SQL)  # migration-gate: additive-sql


def downgrade() -> None:
    op.drop_column("accounts", "sso_provider_key")
