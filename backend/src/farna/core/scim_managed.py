"""Which records SCIM owns, and whether that ownership is enforced.

A user (an organisation membership) or team carries ``scim_managed`` once SCIM
has written it. Hand edits of the fields the identity provider owns are refused
only while SCIM is actually operating for that organisation: enabled, a
credential configured (the static token or a live OAuth client), the
organisation is the SCIM target and its plan includes SCIM. Turning SCIM off
(or removing every credential) therefore lifts every lock, so a record can
never be stranded with no one able to change it. The marker is kept, so the
locks return when SCIM does.

A membership of a SCIM-managed team is also protected from hand removal
(deactivation / organisation removal) while SCIM is enforced in any
organisation the caller administers, except that exempt accounts keep their
SCIM-managed team memberships while their other memberships are removed. A
SCIM-managed account cannot have a local password set by reset, adoption or
invitation acceptance in any organisation where SCIM is enforced.

System-admin and break-glass accounts are never locked: SCIM cannot write them.
There is no override.
"""

from __future__ import annotations

import uuid
from collections.abc import Iterable
from typing import Any, Final

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from farna.core.feature_flags import resolve_plan_context
from farna.core.runtime_config.key_bridge import override_or
from farna.db.crud.org_membership import lock_memberships_for_account
from farna.db.crud.organisation import get_organisation
from farna.db.crud.team import get_team_for_update
from farna.db.models.org_membership import OrgMembership
from farna.db.models.scim_oauth_client import ScimOAuthClient
from farna.db.models.team_membership import TeamMembership
from farna.db.rls import bootstrap_read, clear_rls_org, read_rls_org, set_rls_org
from farna.settings import Settings

SCIM_MANAGED_USER_DETAIL: Final = "scim_managed: This user is managed by SCIM. Change their status, name, email and membership in your identity provider."
SCIM_MANAGED_TEAM_DETAIL: Final = "scim_managed: This team is managed by SCIM. Rename it, delete it and change its members in your identity provider."
SCIM_MANAGED_TEAM_MEMBERSHIP_DETAIL: Final = "scim_managed: This user belongs to a SCIM-managed team. Remove them from that team in your identity provider first."


def _configured_target_org_id(settings: Settings) -> uuid.UUID | None:
    configured = override_or("FARNA_CONTROL_SCIM_DEFAULT_ORG_ID", settings.scim_default_org_id)
    try:
        return uuid.UUID(str(configured))
    except ValueError:
        return None


def _targets_org(settings: Settings, org_id: uuid.UUID) -> bool:
    return _configured_target_org_id(settings) == org_id


async def _has_live_scim_oauth_client(session: AsyncSession, org_id: uuid.UUID) -> bool:
    """Whether *org_id* has a non-revoked SCIM OAuth client.

    The SCIM OAuth client table is org-scoped under RLS, so a cross-org
    enforcement check switches to the target organisation for the lookup and
    restores the caller's previous context afterwards.
    """
    previous = await read_rls_org(session)
    switched = previous != org_id
    if switched:
        await set_rls_org(session, org_id)
    try:
        result = await session.execute(
            select(ScimOAuthClient.id)
            .where(
                ScimOAuthClient.organisation_id == org_id,
                ScimOAuthClient.revoked_at.is_(None),
            )
            .limit(1)
        )
        return result.first() is not None
    finally:
        if switched:
            if previous is None:
                await clear_rls_org(session)
            else:
                await set_rls_org(session, previous)


async def _scim_credential_configured(session: AsyncSession, settings: Settings, org_id: uuid.UUID) -> bool:
    """Whether SCIM can authenticate for *org_id* (static token or OAuth client)."""
    return bool(settings.scim_token) or await _has_live_scim_oauth_client(session, org_id)


async def scim_enforced_for_org(session: AsyncSession, settings: Settings, org_id: uuid.UUID) -> bool:
    """Whether SCIM is operating for *org_id*, so its records are locked."""
    if not settings.scim_enabled or not _targets_org(settings, org_id):
        return False
    if not await _scim_credential_configured(session, settings, org_id):
        return False
    org = await get_organisation(session, org_id)
    plan = await resolve_plan_context(settings, session, org=org)
    return plan.feature_enabled("scim")


def account_is_scim_exempt(account: Any) -> bool:
    """Whether *account* is exempt from SCIM-managed locks.

    SCIM never writes a system-admin or break-glass account, so locks and
    ownership markers never apply to one.
    """
    return getattr(account, "is_system_admin", False) is True or getattr(account, "is_break_glass", False) is True


def is_scim_marked_user(account: Any, membership: Any) -> bool:
    """Whether the membership is SCIM-written and its account is one SCIM can write."""
    return getattr(membership, "scim_managed", False) is True and not account_is_scim_exempt(account)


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


async def scim_locked_team_ids_for_account(
    session: AsyncSession,
    settings: Settings,
    *,
    org_id: uuid.UUID,
    account: Any,
) -> set[uuid.UUID]:
    """Lock every team *account* belongs to, returning the SCIM-locked team ids.

    System-admin and break-glass accounts are exempt and report no locked team
    memberships, but their team rows are still locked here so every route takes
    membership, team and last-admin advisory locks in one canonical order.
    Locks are taken through :func:`get_team_for_update` in ascending team-id
    order so concurrent removals and SCIM writes serialise without deadlocking.
    """
    rows = await session.execute(
        select(TeamMembership.team_id).where(
            TeamMembership.account_id == account.id,
            TeamMembership.organisation_id == org_id,
        )
    )
    locked: set[uuid.UUID] = set()
    for team_id in sorted(set(rows.scalars())):
        team = await get_team_for_update(session, team_id)
        if await team_is_scim_locked(session, settings, org_id=org_id, team=team):
            locked.add(team_id)
    return set() if account_is_scim_exempt(account) else locked


async def account_has_scim_locked_team_membership(
    session: AsyncSession,
    settings: Settings,
    *,
    org_id: uuid.UUID,
    account: Any,
) -> bool:
    """Whether *account* is a member of any SCIM-locked team in *org_id*.

    System-admin and break-glass accounts are exempt, matching
    :func:`is_scim_marked_user`.
    """
    return bool(await scim_locked_team_ids_for_account(session, settings, org_id=org_id, account=account))


async def account_is_scim_managed_anywhere(session: AsyncSession, settings: Settings, account: Any) -> bool:
    """Whether *account* is a SCIM-marked user in any organisation where SCIM is enforced.

    Locks every membership row for the account in ascending organisation-id
    order inside the scoped bootstrap read so the SCIM marker cannot change
    between this check and the caller's hand mutation.
    """
    async with bootstrap_read(session):
        rows = await lock_memberships_for_account(session, account.id)
    for membership in rows:
        if is_scim_marked_user(account, membership) and await scim_enforced_for_org(session, settings, membership.organisation_id):
            return True
    return False


async def account_ids_scim_managed_anywhere(
    session: AsyncSession,
    settings: Settings,
    accounts: Iterable[Any],
) -> set[uuid.UUID]:
    """Bulk, read-only form of :func:`account_is_scim_managed_anywhere`.

    Returns the ids of the *accounts* that are SCIM-marked in any organisation
    where SCIM is enforced. Reads take NO membership row lock, so a read path
    (such as the admin user list) never serialises against the SCIM/hand-write
    lock order. Exempt accounts (system-admin, break-glass) never report as
    managed. SCIM enforcement is resolved at most once per organisation, and
    the helper short-circuits when SCIM is not enabled or has no valid target.
    """
    if not settings.scim_enabled or _configured_target_org_id(settings) is None:
        return set()
    candidates = {account.id: account for account in accounts if getattr(account, "id", None) is not None}
    if not candidates:
        return set()
    async with bootstrap_read(session):
        result = await session.execute(
            select(OrgMembership).where(
                OrgMembership.account_id.in_(candidates),
                OrgMembership.scim_managed.is_(True),
            )
        )
        memberships = list(result.scalars().all())
    enforced_by_org: dict[uuid.UUID, bool] = {}
    managed: set[uuid.UUID] = set()
    for membership in memberships:
        account = candidates[membership.account_id]
        if not is_scim_marked_user(account, membership):
            continue
        org_id = membership.organisation_id
        if org_id not in enforced_by_org:
            enforced_by_org[org_id] = await scim_enforced_for_org(session, settings, org_id)
        if enforced_by_org[org_id]:
            managed.add(membership.account_id)
    return managed
