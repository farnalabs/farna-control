"""Which records SCIM owns, and whether that ownership is enforced.

A user (an organisation membership) or team carries ``scim_managed`` once SCIM
has written it. Hand edits of the fields the identity provider owns are refused
only while SCIM is actually operating for that organisation: enabled, a token
configured, the organisation is the SCIM target and its plan includes SCIM.
Turning SCIM off (or removing the token) therefore lifts every lock, so a record
can never be stranded with no one able to change it. The marker is kept, so the
locks return when SCIM does.

System-admin and break-glass accounts are never locked: SCIM cannot write them.
There is no override.
"""

from __future__ import annotations

import uuid
from typing import Any, Final

from sqlalchemy.ext.asyncio import AsyncSession

from farna.core.feature_flags import resolve_plan_context
from farna.core.runtime_config.key_bridge import override_or
from farna.db.crud.organisation import get_organisation
from farna.settings import Settings

SCIM_MANAGED_USER_DETAIL: Final = "scim_managed: This user is managed by SCIM. Change their status, name, email and membership in your identity provider."
SCIM_MANAGED_TEAM_DETAIL: Final = "scim_managed: This team is managed by SCIM. Rename it, delete it and change its members in your identity provider."


def _targets_org(settings: Settings, org_id: uuid.UUID) -> bool:
    configured = override_or("FARNA_CONTROL_SCIM_DEFAULT_ORG_ID", settings.scim_default_org_id)
    try:
        return uuid.UUID(str(configured)) == org_id
    except ValueError:
        return False


async def scim_enforced_for_org(session: AsyncSession, settings: Settings, org_id: uuid.UUID) -> bool:
    """Whether SCIM is operating for *org_id*, so its records are locked."""
    if not settings.scim_enabled or not settings.scim_token or not _targets_org(settings, org_id):
        return False
    org = await get_organisation(session, org_id)
    plan = await resolve_plan_context(settings, session, org=org)
    return plan.feature_enabled("scim")


def is_scim_marked_user(account: Any, membership: Any) -> bool:
    """Whether the membership is SCIM-written and its account is one SCIM can write."""
    return getattr(membership, "scim_managed", False) is True and getattr(account, "is_system_admin", False) is not True and getattr(account, "is_break_glass", False) is not True


def is_scim_marked_team(team: Any) -> bool:
    return getattr(team, "scim_managed", False) is True


async def scim_marks_shown(session: AsyncSession, settings: Settings, org_id: uuid.UUID, *, any_marked: bool) -> bool:
    """Whether a read should flag its marked rows (no query when none is marked)."""
    return any_marked and await scim_enforced_for_org(session, settings, org_id)


async def user_is_scim_locked(
    session: AsyncSession,
    settings: Settings,
    *,
    org_id: uuid.UUID,
    account: Any,
    membership: Any,
) -> bool:
    return is_scim_marked_user(account, membership) and await scim_enforced_for_org(session, settings, org_id)


async def team_is_scim_locked(session: AsyncSession, settings: Settings, *, org_id: uuid.UUID, team: Any) -> bool:
    return is_scim_marked_team(team) and await scim_enforced_for_org(session, settings, org_id)
