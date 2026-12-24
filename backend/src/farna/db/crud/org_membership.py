"""CRUD for OrgMembership records.

OrgMemberships are org-scoped: they link an Account to an Organisation.
"""

import uuid

from sqlalchemy import and_, func, select
from sqlalchemy.ext.asyncio import AsyncSession

from farna.db.crud.break_glass_deny import denied_predicate
from farna.db.models.account import Account
from farna.db.models.org_membership import OrgMembership


async def get_membership_by_account_and_org(session: AsyncSession, account_id: uuid.UUID, org_id: uuid.UUID) -> OrgMembership | None:
    result = await session.execute(
        select(OrgMembership).where(
            OrgMembership.account_id == account_id,
            OrgMembership.organisation_id == org_id,
        )
    )
    return result.scalar_one_or_none()


async def list_memberships_for_account(session: AsyncSession, account_id: uuid.UUID, *, active_only: bool = False) -> list[OrgMembership]:
    """List the account's org memberships ordered by join date.

    With ``active_only=True`` the tombstoned memberships (``deactivated_at``
    set — the per-org deactivation signal, gh-1794/FAR-533) are excluded, so
    callers that resolve an org CONTEXT (login) never pick a deactivated org.
    """
    stmt = select(OrgMembership).where(OrgMembership.account_id == account_id)
    if active_only:
        stmt = stmt.where(OrgMembership.deactivated_at.is_(None))
    result = await session.execute(stmt.order_by(OrgMembership.joined_at))
    return list(result.scalars().all())


async def list_memberships_for_org(session: AsyncSession, org_id: uuid.UUID) -> list[OrgMembership]:
    result = await session.execute(select(OrgMembership).where(OrgMembership.organisation_id == org_id).order_by(OrgMembership.joined_at))
    return list(result.scalars().all())


async def count_active_members_by_org(
    session: AsyncSession,
    org_ids: list[uuid.UUID],
) -> dict[uuid.UUID, int]:
    """Count live (non-deactivated) memberships per organisation in ONE query.

    A single grouped query serves the whole admin listing, so the org table's
    ``member_count`` column never issues a per-org N+1 query. Orgs with no
    live membership are absent from the mapping; callers default them to 0.
    """
    if not org_ids:
        return {}
    result = await session.execute(
        select(OrgMembership.organisation_id, func.count())
        .where(
            OrgMembership.organisation_id.in_(org_ids),
            OrgMembership.deactivated_at.is_(None),
        )
        .group_by(OrgMembership.organisation_id)
    )
    return {row[0]: int(row[1]) for row in result.all()}


async def list_members_for_org_page(
    session: AsyncSession,
    org_id: uuid.UUID,
    *,
    limit: int,
    offset: int,
) -> tuple[list[tuple[OrgMembership, Account]], int]:
    """Return one deterministic page of an org's memberships + the total count.

    Every membership in the org is returned (deactivated ones included, so the
    caller can surface ``is_active`` for them); ordering is by account
    ``created_at`` then ``id`` so pages are stable across calls.
    """
    conditions = (OrgMembership.organisation_id == org_id,)
    count_result = await session.execute(select(func.count()).select_from(OrgMembership).where(*conditions))
    total = int(count_result.scalar_one() or 0)
    page_result = await session.execute(select(OrgMembership, Account).join(Account, Account.id == OrgMembership.account_id).where(*conditions).order_by(Account.created_at, Account.id).offset(offset).limit(limit))
    return [(row[0], row[1]) for row in page_result.all()], total


async def get_org_member(
    session: AsyncSession,
    *,
    account_id: uuid.UUID,
    org_id: uuid.UUID,
) -> tuple[OrgMembership, Account] | None:
    """Return one (membership, account) pair for an account in one org, or None."""
    result = await session.execute(
        select(OrgMembership, Account)
        .join(Account, Account.id == OrgMembership.account_id)
        .where(
            OrgMembership.account_id == account_id,
            OrgMembership.organisation_id == org_id,
        )
    )
    row = result.first()
    if row is None:
        return None
    return row[0], row[1]


async def create_membership(
    session: AsyncSession,
    *,
    account_id: uuid.UUID,
    org_id: uuid.UUID,
    role: str = "runner",
) -> OrgMembership:
    membership = OrgMembership(
        account_id=account_id,
        organisation_id=org_id,
        role=role,
    )
    session.add(membership)
    await session.flush()
    return membership


async def update_membership_role(
    session: AsyncSession,
    membership_id: uuid.UUID,
    role: str,
    *,
    org_id: uuid.UUID,
) -> OrgMembership | None:
    result = await session.execute(
        select(OrgMembership).where(
            OrgMembership.id == membership_id,
            OrgMembership.organisation_id == org_id,
        )
    )
    membership = result.scalar_one_or_none()
    if membership is None:
        return None
    membership.role = role
    await session.flush()
    return membership


async def reactivate_membership(session: AsyncSession, membership: OrgMembership, role: str) -> OrgMembership:
    """Re-activate a tombstoned (``deactivated_at`` set, gh-1794/FAR-533)
    membership in place and set its role, preserving the row (history).

    Used by the FAR-461 invite-acceptance flow: re-inviting a deactivated
    member must revive their membership — not skip it — with the invitation's
    org role.
    """
    membership.deactivated_at = None
    membership.role = role
    await session.flush()
    return membership


async def resolve_role_from_membership(session: AsyncSession, account_id: str, organisation_id: str) -> str | None:
    """Return the LIVE org role for the account in the org, or None if no active membership.

    Filters ``deactivated_at IS NULL`` — a soft-deactivated membership must not
    resolve a role (ADR 047). The INNER JOIN on ``accounts`` requires
    ``accounts.active IS TRUE`` (deliverable A of the break-glass plan): an
    account deactivated globally resolves to None in every org, closing the
    account-global-deactivation latent bug. It ALSO excludes deny-eligible
    break-glass accounts via ``NOT is_break_glass_denied`` (deliverable B,
    chunk 1): an expired / NULL-expiry / deactivated / inactive break-glass
    account resolves to None, and every existing caller's None-check denies.
    INNER-JOIN semantics: a membership whose account row is missing resolves
    to None. Lives in the db layer (pure ORM query) so the service-layer
    backstop (db.crud.hitl_review_guard) can reuse it without importing
    ``auth.dependencies`` (which would transitively reach the api layer,
    violating the import-linter contracts).
    """
    result = await session.execute(
        select(OrgMembership.role)
        .join(
            Account,
            and_(
                Account.id == OrgMembership.account_id,
                Account.active.is_(True),
                ~denied_predicate(),
            ),
        )
        .where(
            OrgMembership.account_id == account_id,
            OrgMembership.organisation_id == organisation_id,
            OrgMembership.deactivated_at.is_(None),
        )
    )
    return result.scalar_one_or_none()


async def resolve_live_role_and_kind(session: AsyncSession, account_id: str, organisation_id: str) -> tuple[str, str] | None:
    """Return ``(live_role, account.kind)`` for an active account with a live membership.

    The human-linkage resolver (ADR 063 step 1) needs BOTH the live role
    (proof of a non-deactivated membership) and the account's ``kind`` (human
    vs service) in one round-trip; ``resolve_role_from_membership`` projects
    only the role, so it cannot be reused as-is.

    DELIBERATELY mirrors ``resolve_role_from_membership``'s predicates verbatim
    (``accounts.active IS TRUE`` + ``deactivated_at IS NULL`` + the break-glass
    deny) rather than sharing a query builder: that function is heavily
    mock-coupled in the suite (its result is stubbed via
    ``scalar_one_or_none``), so changing its select shape would silently alter
    many unrelated tests. The predicate equivalence is pinned by
    ``tests/unit/db/test_org_membership_live_role_kind.py``. Returns ``None``
    when the account is globally inactive, the membership is deactivated or
    absent, or the account is a deny-eligible break-glass account.
    """
    result = await session.execute(
        select(OrgMembership.role, Account.kind)
        .join(
            Account,
            and_(
                Account.id == OrgMembership.account_id,
                Account.active.is_(True),
                ~denied_predicate(),
            ),
        )
        .where(
            OrgMembership.account_id == account_id,
            OrgMembership.organisation_id == organisation_id,
            OrgMembership.deactivated_at.is_(None),
        )
    )
    row = result.one_or_none()
    if row is None:
        return None
    return (row[0], row[1])
