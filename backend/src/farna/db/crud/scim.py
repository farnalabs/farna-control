"""SCIM 2.0 provisioning CRUD — maps SCIM resources to internal Account/OrgMembership models.

Users  → Account + OrgMembership
Groups → internal Team, with members → TeamMembership

FAR-3229 (account-global vs membership-scoped state)
----------------------------------------------------
SCIM deactivation/activation is MEMBERSHIP-scoped: ``accounts.active`` is an
operator-only global ban (ADR / FAR-533 deliberate tombstone model), so no SCIM
path here writes it. An IdP-driven suspend or re-enable tombstones or revives
the org membership (``org_memberships.deactivated_at``) and never touches the
global account flag — otherwise SCIM could lift an operator ban, or globally
suspend an account that is live in another organisation.

For the single-organisation Beta, ``accounts.email`` and
``accounts.display_name`` remain account-global and are still updated by SCIM
(email is the SCIM ``userName`` identity); that is a deliberate, tracked scope
boundary, not an oversight.
"""

import logging
import uuid
from datetime import UTC, datetime

from sqlalchemy import func, or_, select, text
from sqlalchemy import update as sa_update
from sqlalchemy.exc import ProgrammingError
from sqlalchemy.ext.asyncio import AsyncSession

from farna.db.crud.account import get_account_by_email, get_account_by_id
from farna.db.crud.base import apply_updates
from farna.db.crud.org_membership import create_membership, get_membership_by_account_and_org
from farna.db.crud.team import create_team, delete_team, get_team, update_team
from farna.db.crud.team_membership import (
    add_team_member,
    get_membership_by_team_and_account,
    remove_team_member,
)
from farna.db.models.account import Account
from farna.db.models.org_membership import OrgMembership
from farna.db.models.team import Team
from farna.db.models.team_membership import TeamMembership

_log = logging.getLogger(__name__)


class ScimBreakGlassRefusedError(Exception):
    """The data-layer refusal of a SCIM operation targeting a break-glass account.

    FAR-3231 second line of defence: the route already answers a break-glass id
    as 404 before any CRUD call. This exception fires if a path is missed or a
    caller reaches the CRUD layer directly, so the destructive
    ``deactivate_break_glass`` break-glass branch can never be reached through
    SCIM. No route catches it: a missed guard therefore surfaces as an
    unhandled 500 (fail-loud, and it never discloses the account), which is the
    intended outcome for a guard that should be unreachable - not a mapped
    404.
    """

    def __init__(self, account_id: uuid.UUID, operation: str) -> None:
        super().__init__(f"SCIM {operation} refused for break-glass account {account_id}")
        self.account_id = account_id
        self.operation = operation


def _is_break_glass(account: Account) -> bool:
    return getattr(account, "is_break_glass", False) is True


def _refuse_if_break_glass(account: Account, operation: str) -> None:
    """Refuse (and log) a SCIM mutation that targets a break-glass account.

    The refusal is a structured log, not a chained audit event: it happens
    before the mutation transaction commits, so a chained event written here
    would roll back with it. The route's ``audited()`` dependency records the
    failed attempt (with the resource id and ``reason=break_glass_protected``)
    on a fresh transaction after the rollback.
    """
    if _is_break_glass(account):
        _log.warning(
            "SCIM %s refused: break-glass account is not SCIM-addressable",
            operation,
            extra={"account_id": str(account.id), "operation": operation},
        )
        raise ScimBreakGlassRefusedError(account.id, operation)


# ── User provisioning ─────────────────────────────────────────────────


async def scim_create_user(
    session: AsyncSession,
    *,
    org_id: uuid.UUID,
    email: str,
    display_name: str,
    active: bool = True,
    org_role: str = "runner",
) -> Account:
    existing = await get_account_by_email(session, email)
    if existing is not None:
        # FAR-3231: a break-glass target is not SCIM-addressable. Refusing here
        # means the re-create branch below can never clear its tombstone or
        # reset its password.
        _refuse_if_break_glass(existing, "create")
        membership = await get_membership_by_account_and_org(session, existing.id, org_id)
        if membership is None:
            membership = await create_membership(
                session,
                account_id=existing.id,
                org_id=org_id,
                role=org_role,
            )
        elif membership.deactivated_at is not None:
            # Re-create reversibility: an IdP delete-then-recreate must not 409
            # forever. The membership is tombstoned (deactivated_at set), so
            # clear the tombstone and reset the hash (SCIM-managed accounts
            # authenticate via the IdP/SSO flow — a password login on a
            # NULL-hash SCIM account is 401 by design).
            membership.deactivated_at = None
            existing.password_hash = None
        # Never write ``accounts.active``. Per-org deactivation is the
        # membership tombstone; a global ban is operator-only.
        if not active:
            membership.deactivated_at = datetime.now(UTC)
        await session.flush()
        return existing

    # A fresh SCIM-managed account is globally active; ``req.active=False`` is
    # expressed as a tombstoned membership, never ``accounts.active=False``.
    account = Account(
        email=email,
        display_name=display_name,
        active=True,
        auth_provider="scim",
        password_hash=None,
    )
    session.add(account)
    await session.flush()

    membership = await create_membership(
        session,
        account_id=account.id,
        org_id=org_id,
        role=org_role,
    )
    if not active:
        membership.deactivated_at = datetime.now(UTC)
        await session.flush()
    return account


async def scim_get_user(session: AsyncSession, org_id: uuid.UUID, user_id: uuid.UUID) -> Account | None:
    account = await get_account_by_id(session, user_id)
    if account is None:
        return None
    membership = await get_membership_by_account_and_org(session, user_id, org_id)
    if membership is None:
        return None
    return account


async def scim_user_active(session: AsyncSession, org_id: uuid.UUID, account_id: uuid.UUID) -> bool:
    """The EFFECTIVE SCIM ``active`` value for a user in this organisation.

    FAR-3229: SCIM deactivation is MEMBERSHIP-scoped (``deactivated_at``), not
    the global ``accounts.active`` operator ban, so a SCIM resource's ``active``
    must report whether the account is provisioned-and-live IN THIS ORG. A
    mutation response (create / replace / patch) echoes this rather than the
    account-global flag, which the SCIM channel never writes. A missing
    membership is treated as inactive (the account is not provisioned here).

    The membership is REFRESHED from the database before its state is read.
    A deactivation runs the ``deactivate_break_glass`` SECURITY DEFINER as raw
    ``text()`` SQL, which does not notify the ORM identity map, so the
    membership object loaded at the start of the request still carries the
    pre-deactivation ``deactivated_at = None``. Without this refresh a
    PUT/PATCH ``active=false`` echo would report the stale ``active=true``.
    """
    membership = await get_membership_by_account_and_org(session, account_id, org_id)
    if membership is not None:
        await session.refresh(membership)
    return membership is not None and membership.deactivated_at is None


async def scim_user_active_map(
    session: AsyncSession,
    org_id: uuid.UUID,
    account_ids: list[uuid.UUID],
) -> dict[uuid.UUID, bool]:
    """Bulk form of :func:`scim_user_active` for a page of users.

    FAR-3228: the SCIM list response must project the same membership-scoped
    ``active`` state as a single GET or a mutation, but a per-row membership
    lookup would run one query per account. This resolves the whole page in a
    single query and returns ``account_id -> active``.

    Only accounts with a membership in this org appear in the map; a missing
    membership (the account is not provisioned here) is absent, and the caller
    treats an absent id as inactive, matching :func:`scim_user_active`.
    """
    if not account_ids:
        return {}
    stmt = select(OrgMembership.account_id, OrgMembership.deactivated_at).where(
        OrgMembership.organisation_id == org_id,
        OrgMembership.account_id.in_(account_ids),
    )
    rows = (await session.execute(stmt)).all()
    return {account_id: deactivated_at is None for account_id, deactivated_at in rows}


async def scim_update_user(
    session: AsyncSession,
    account: Account,
    *,
    org_id: uuid.UUID,
    email: str | None = None,
    display_name: str | None = None,
    active: bool | None = None,
    org_role: str | None = None,
) -> Account:
    """Apply a SCIM user PUT to account identity fields and membership state.

    ``active`` is honoured as a MEMBERSHIP-scoped change, never as a write to
    ``accounts.active`` (the operator-only global ban; see the module
    docstring): ``active=True`` revives the org membership by clearing its
    ``deactivated_at`` tombstone, and ``active=False`` tombstones it. This makes
    a PUT/PATCH ``active=true`` against a suspended membership a real
    re-enable instead of a no-op that still echoes ``active=false``.

    A SECURITY-CRITICAL deactivation (last-admin guard, credential-family
    revocation via ``deactivate_break_glass``) must still run through
    :func:`scim_deactivate_user`; the routes use that path for
    ``active=False`` and reserve this function for activation and identity
    updates. ``email`` and ``display_name`` remain account-global for the
    single-organisation Beta.
    """
    _refuse_if_break_glass(account, "update")
    updates: dict[str, object] = {}
    if email is not None:
        updates["email"] = email
    if display_name is not None:
        updates["display_name"] = display_name
    apply_updates(account, updates)
    if org_role is not None:
        await session.execute(
            sa_update(OrgMembership)
            .where(
                OrgMembership.account_id == account.id,
                OrgMembership.organisation_id == org_id,
            )
            .values(role=org_role)
        )
    if active is not None:
        # Membership-scoped (de)activation via a direct UPDATE: never the global
        # ``accounts.active`` ban. ``active=True`` clears the tombstone (revive);
        # ``active=False`` sets it.
        await session.execute(
            sa_update(OrgMembership)
            .where(
                OrgMembership.account_id == account.id,
                OrgMembership.organisation_id == org_id,
            )
            .values(deactivated_at=None if active else datetime.now(UTC))
        )
    await session.flush()
    return account


async def scim_deactivate_user(
    session: AsyncSession,
    org_id: uuid.UUID,
    user_id: uuid.UUID,
    *,
    caller_account_id: uuid.UUID,
) -> Account | None:
    """Tombstone a SCIM-managed user via the caller-bound deactivate_break_glass.

    The SECURITY DEFINER revokes families/keys scoped to the caller's shared
    orgs, tombstones the membership(s) (``deactivated_at`` — the per-org
    deactivation signal, gh-1794/FAR-533; the global ``accounts.active`` flip
    is operator/break-glass only), and applies the destructive tombstone for
    break-glass targets. Atomic single statement; raises M2010/M2020/M2040 via
    custom ERRCODE that the route maps to SCIM status codes.
    """
    account = await scim_get_user(session, org_id, user_id)
    if account is None:
        return None
    _refuse_if_break_glass(account, "deactivate")
    await session.execute(
        text("SELECT public.deactivate_break_glass(:caller, :target, false)"),
        {"caller": caller_account_id, "target": user_id},
    )
    await session.refresh(account)
    return account


async def scim_delete_user_by_id(
    session: AsyncSession,
    org_id: uuid.UUID,
    user_id: uuid.UUID,
    *,
    caller_account_id: uuid.UUID,
) -> bool:
    """SCIM DELETE parity — tombstone via deactivate_break_glass, not hard-delete.

    The membership row is soft-deactivated (deactivated_at set) so an IdP
    delete-then-recreate is reversible (see scim_create_user). Returns False
    when the user does not exist in the org.
    """
    account = await scim_get_user(session, org_id, user_id)
    if account is None:
        return False
    _refuse_if_break_glass(account, "delete")
    await session.execute(
        text("SELECT public.deactivate_break_glass(:caller, :target, false)"),
        {"caller": caller_account_id, "target": user_id},
    )
    return True


async def scim_list_users(
    session: AsyncSession,
    org_id: uuid.UUID,
    *,
    filter_str: str | None = None,
    start_index: int = 1,
    count: int = 20,
) -> tuple[list[Account], int]:
    conditions = [OrgMembership.organisation_id == org_id]
    if filter_str:
        like = f"%{filter_str}%"
        conditions.append(or_(Account.email.ilike(like), Account.display_name.ilike(like)))

    try:
        count_q = select(func.count()).select_from(OrgMembership).join(Account, Account.id == OrgMembership.account_id).where(*conditions)
        total = (await session.execute(count_q)).scalar() or 0

        query = select(Account).join(OrgMembership, Account.id == OrgMembership.account_id).where(*conditions).order_by(Account.created_at).offset(max(0, start_index - 1)).limit(count)
        result = await session.execute(query)
        items = list(result.scalars().all())
    except ProgrammingError:
        # FAR-3244: never answer a broken/unmigrated database with an empty
        # collection. Log at the boundary and let the route taxonomy apply
        # (501 for a missing migration, 503 for other database failures).
        _log.warning("SCIM list_users: schema not migrated", exc_info=True)
        raise
    return items, total


# ── Group (Team) provisioning ────────────────────────────────────────


_NIL_UUID = uuid.UUID(int=0)


async def scim_create_group(
    session: AsyncSession,
    *,
    org_id: uuid.UUID,
    display_name: str,
    account_id: uuid.UUID | None = None,
    description: str | None = None,
) -> Team:
    if account_id is None:
        account_id = _NIL_UUID
    return await create_team(
        session,
        org_id=org_id,
        name=display_name,
        account_id=account_id,
        description=description,
    )


async def scim_get_group(session: AsyncSession, team_id: uuid.UUID) -> Team | None:
    return await get_team(session, team_id)


async def scim_update_group(
    session: AsyncSession,
    team: Team,
    *,
    name: str | None = None,
) -> Team | None:
    updates: dict[str, object] = {}
    if name is not None:
        updates["name"] = name
    if not updates:
        return team
    return await update_team(session, team.id, updates)


async def scim_delete_group_by_id(session: AsyncSession, team_id: uuid.UUID) -> bool:
    return await delete_team(session, team_id)


async def scim_list_groups(
    session: AsyncSession,
    org_id: uuid.UUID,
    *,
    filter_str: str | None = None,
    start_index: int = 1,
    count: int = 20,
) -> tuple[list[Team], int]:
    conditions = [Team.organisation_id == org_id, Team.deleted_at.is_(None)]
    if filter_str:
        like = f"%{filter_str}%"
        conditions.append(Team.name.ilike(like))

    try:
        count_q = select(func.count()).select_from(Team).where(*conditions)
        total = (await session.execute(count_q)).scalar() or 0

        query = select(Team).where(*conditions).order_by(Team.created_at).offset(max(0, start_index - 1)).limit(count)
        result = await session.execute(query)
        items = list(result.scalars().all())
    except ProgrammingError:
        # FAR-3244: fail loud, not empty — see scim_list_users.
        _log.warning("SCIM list_groups: schema not migrated", exc_info=True)
        raise
    return items, total


# ── Group membership mapping ─────────────────────────────────────────


async def scim_add_group_member(
    session: AsyncSession,
    *,
    org_id: uuid.UUID,
    team_id: uuid.UUID,
    user_id: uuid.UUID,
    role: str = "member",
) -> TeamMembership:
    existing = await get_membership_by_team_and_account(session, team_id, user_id)
    if existing is not None:
        return existing
    return await add_team_member(session, org_id=org_id, team_id=team_id, account_id=user_id, role=role)


async def scim_remove_group_member(session: AsyncSession, team_id: uuid.UUID, user_id: uuid.UUID) -> bool:
    membership = await get_membership_by_team_and_account(session, team_id, user_id)
    if membership is None:
        return False
    await remove_team_member(session, membership.id)
    return True


async def scim_list_group_members(session: AsyncSession, team_id: uuid.UUID) -> list[TeamMembership]:
    result = await session.execute(select(TeamMembership).where(TeamMembership.team_id == team_id))
    return list(result.scalars().all())
