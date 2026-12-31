"""Which records SCIM owns, and whether that ownership is enforced.

A user (an organisation membership) or team carries ``scim_managed`` once SCIM
has written it. Hand edits of the fields the identity provider owns are refused
only while SCIM is actually operating for that organisation: enabled, a token
configured, the organisation is the SCIM target and its plan includes SCIM.
Turning SCIM off (or removing the token) therefore lifts every lock, so a record
can never be stranded with no one able to change it. The marker is kept, so the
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
from collections.abc import AsyncIterator, Awaitable
from contextlib import asynccontextmanager
from typing import Any, Final

from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncSession

from farna.core.feature_flags import resolve_plan_context
from farna.core.runtime_config.key_bridge import override_or
from farna.db.crud.org_membership import lock_memberships_for_account
from farna.db.crud.organisation import get_organisation
from farna.db.crud.scim_oauth import has_live_scim_oauth_client
from farna.db.crud.team import get_team_for_update
from farna.db.models.account import Account
from farna.db.models.org_membership import OrgMembership
from farna.db.models.team_membership import TeamMembership
from farna.db.rls import bootstrap_read, read_rls_org, set_rls_org
from farna.settings import Settings

SCIM_MANAGED_USER_DETAIL: Final = "scim_managed: This user is managed by SCIM. Change their status, name, email and membership in your identity provider."
SCIM_MANAGED_TEAM_DETAIL: Final = "scim_managed: This team is managed by SCIM. Rename it, delete it and change its members in your identity provider."
SCIM_MANAGED_TEAM_MEMBERSHIP_DETAIL: Final = "scim_managed: This user belongs to a SCIM-managed team. Remove them from that team in your identity provider first."


def _configured_target_org(settings: Settings) -> uuid.UUID | None:
    configured = override_or("FARNA_CONTROL_SCIM_DEFAULT_ORG_ID", settings.scim_default_org_id)
    try:
        return uuid.UUID(str(configured))
    except ValueError:
        return None


def _targets_org(settings: Settings, org_id: uuid.UUID) -> bool:
    return _configured_target_org(settings) == org_id


async def _bind_dialect_name(session: AsyncSession) -> str:
    """Return the session bind's dialect name, awaiting an AsyncSession bind.

    ``AsyncSession.get_bind()`` can return an awaitable that must be awaited
    (matching ``db.rls._ensure_active_transaction`` and
    ``last_admin_guard._dialect_name``); reading ``.dialect`` synchronously on
    the un-awaited object resolves to an empty name and would skip the
    Postgres clear path.
    """
    bind = session.get_bind()
    if isinstance(bind, Awaitable):
        bind = await bind
    return str(getattr(getattr(bind, "dialect", None), "name", "") or "")


async def _clear_rls_org(session: AsyncSession) -> None:
    if await _bind_dialect_name(session) == "postgresql":
        await session.execute(text("SELECT set_config('app.organisation_id', '', true)"))
        return
    info = getattr(session, "info", None)
    if isinstance(info, dict):
        info.pop("org_id", None)


@asynccontextmanager
async def _rls_org_scope(session: AsyncSession, org_id: uuid.UUID) -> AsyncIterator[None]:
    prior = await read_rls_org(session)
    if prior == org_id:
        yield
        return
    await set_rls_org(session, org_id)
    try:
        yield
    finally:
        if prior is not None:
            await set_rls_org(session, prior)
        else:
            await _clear_rls_org(session)


async def scim_enforced_for_org(session: AsyncSession, settings: Settings, org_id: uuid.UUID) -> bool:
    """Whether SCIM is operating for *org_id*, so its records are locked.

    SCIM operates while it is enabled for the configured target organisation
    and the plan includes it, and either the static token is configured or a
    live, currently-authorised OAuth client exists for that organisation.
    """
    if not settings.scim_enabled or not _targets_org(settings, org_id):
        return False
    org = await get_organisation(session, org_id)
    plan = await resolve_plan_context(settings, session, org=org)
    if not plan.feature_enabled("scim"):
        return False
    if settings.scim_token:
        return True
    async with _rls_org_scope(session, org_id):
        return await has_live_scim_oauth_client(session, org_id)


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


async def scim_team_locks_for_account(
    session: AsyncSession,
    settings: Settings,
    *,
    org_id: uuid.UUID,
    account: Any,
) -> tuple[set[uuid.UUID], set[uuid.UUID]]:
    """Lock every team *account* belongs to and classify the locked ids.

    Returns ``(prelocked_team_ids, scim_locked_team_ids)``. System-admin and
    break-glass accounts are exempt and report no SCIM-locked teams, but their
    team rows are still locked so every route keeps membership, team and
    last-admin advisory locks in canonical order. Locks are taken through
    :func:`get_team_for_update` in ascending team-id order.
    """
    rows = await session.execute(
        select(TeamMembership.team_id).where(
            TeamMembership.account_id == account.id,
            TeamMembership.organisation_id == org_id,
        )
    )
    prelocked = set(rows.scalars())
    locked: set[uuid.UUID] = set()
    for team_id in sorted(prelocked):
        team = await get_team_for_update(session, team_id)
        if await team_is_scim_locked(session, settings, org_id=org_id, team=team):
            locked.add(team_id)
    return prelocked, set() if account_is_scim_exempt(account) else locked


async def scim_locked_team_ids_for_account(
    session: AsyncSession,
    settings: Settings,
    *,
    org_id: uuid.UUID,
    account: Any,
) -> set[uuid.UUID]:
    """Lock every team *account* belongs to, returning the SCIM-locked team ids."""
    _, locked = await scim_team_locks_for_account(session, settings, org_id=org_id, account=account)
    return locked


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


async def accounts_scim_managed_anywhere(
    session: AsyncSession,
    settings: Settings,
    account_ids: set[uuid.UUID],
) -> set[uuid.UUID]:
    """Which of *account_ids* are SCIM-marked in the enforced target org.

    Uses one target-org RLS-scoped query for all accounts instead of checking
    each account separately, and excludes the same system-admin and break-glass
    accounts as :func:`is_scim_marked_user`.
    """
    if not account_ids:
        return set()
    target_org = _configured_target_org(settings)
    if target_org is None or not await scim_enforced_for_org(session, settings, target_org):
        return set()
    async with _rls_org_scope(session, target_org):
        result = await session.execute(
            select(OrgMembership.account_id)
            .join(Account, Account.id == OrgMembership.account_id)
            .where(
                OrgMembership.organisation_id == target_org,
                OrgMembership.account_id.in_(account_ids),
                OrgMembership.scim_managed.is_(True),
                Account.is_system_admin.is_(False),
                Account.is_break_glass.is_(False),
            )
        )
        return set(result.scalars())
