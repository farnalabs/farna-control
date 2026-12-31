"""FAR-3646 - record which users and teams SCIM manages.

Adds ``org_memberships.scim_managed`` and ``teams.scim_managed``. The API
refuses hand edits of identity-provider-owned fields on marked records while
SCIM is operating for the organisation (``farna.core.scim_managed``).

No existing column answers the question on its own: ``accounts.auth_provider``
is overwritten by the first SSO sign-in, ``externalId`` is optional, and
``scim_deleted_at`` was stamped on every deactivated membership by 0391.

Backfill
--------
A membership is marked when any of these holds:

* it carries a SCIM ``externalId``, any stored SCIM User attribute or an
  explicit unassignment marker (only SCIM writes them);
* its account was created by SCIM and not since re-labelled by SSO
  (``accounts.auth_provider = 'scim'``);
* the audit log holds a successful SCIM user write for it in that organisation.

A team is marked when it carries a SCIM ``externalId`` or the audit log holds a
successful ``scim_group_created`` or ``scim_group_updated`` event for that team
in its organisation (a ``scim_group_deleted`` event does not mark a team).
Refused or failed writes never mark a row.
A record SCIM wrote that left none of this evidence stays unmarked until the
identity provider next writes it.

Shape
-----
Two nullable booleans with a constant ``false`` default (expand-only, so the
previous release can still insert; ``NULL`` reads as unmarked): metadata-only
on Postgres. Tenancy and grants are unchanged.

Revision ID: 0419_scim_managed_marker
Revises: 0418_guardrail_evasion_measurements
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0419_scim_managed_marker"
down_revision: str | None = "0418_guardrail_evasion_measurements"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_BACKFILL_MEMBERSHIPS = """
UPDATE org_memberships SET scim_managed = true
WHERE scim_external_id IS NOT NULL
   OR scim_display_name IS NOT NULL
   OR scim_name_given IS NOT NULL
   OR scim_name_middle IS NOT NULL
   OR scim_name_family IS NOT NULL
   OR scim_name_formatted IS NOT NULL
   OR scim_department IS NOT NULL
   OR scim_division IS NOT NULL
   OR scim_organization IS NOT NULL
   OR scim_employee_number IS NOT NULL
   OR scim_manager_value IS NOT NULL
   OR scim_emails IS NOT NULL
   OR scim_unassigned IS NOT NULL
   OR EXISTS (
        SELECT 1 FROM accounts
        WHERE accounts.id = org_memberships.account_id AND accounts.auth_provider = 'scim'
   )
   OR EXISTS (
        SELECT 1 FROM audit_events
        WHERE audit_events.organisation_id = org_memberships.organisation_id
          AND audit_events.resource_type = 'scim_user'
          AND audit_events.resource_id = org_memberships.account_id
          AND audit_events.event_type IN ('scim_user_created', 'scim_user_updated', 'scim_user_deleted')
          AND audit_events.payload_json ->> 'outcome' = 'success'
   )
"""

_BACKFILL_TEAMS = """
UPDATE teams SET scim_managed = true
WHERE scim_external_id IS NOT NULL
   OR EXISTS (
        SELECT 1 FROM audit_events
        WHERE audit_events.organisation_id = teams.organisation_id
          AND audit_events.resource_type = 'scim_group'
          AND audit_events.resource_id = teams.id
          AND audit_events.event_type IN ('scim_group_created', 'scim_group_updated')
          AND audit_events.payload_json ->> 'outcome' = 'success'
   )
"""


def upgrade() -> None:
    for table in ("org_memberships", "teams"):
        op.add_column(table, sa.Column("scim_managed", sa.Boolean(), nullable=True, server_default=sa.false()))
    op.execute(_BACKFILL_MEMBERSHIPS)  # migration-gate: data-only
    op.execute(_BACKFILL_TEAMS)  # migration-gate: data-only


def downgrade() -> None:
    op.drop_column("teams", "scim_managed")
    op.drop_column("org_memberships", "scim_managed")
