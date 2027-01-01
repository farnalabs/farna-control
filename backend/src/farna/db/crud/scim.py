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

The rendered SCIM ``active`` value is the conjunction of the operator's global
``accounts.active`` flag and a live membership (``deactivated_at`` null); the
global flag is never emitted on its own.

For the single-organisation Beta, ``accounts.email`` and
``accounts.display_name`` remain account-global and are still updated by SCIM
(email is the SCIM ``userName`` identity); that is a deliberate, tracked scope
boundary, not an oversight.

FAR-3226 (externalId)
---------------------
The client-supplied SCIM ``externalId`` is persisted per organisation on the
resource the SCIM resource actually is: the org membership for Users and the
team for Groups. It is nullable (absent means NULL) and unique within an
organisation where present (partial unique indexes in migration 0384). Create
idempotency is keyed on it: the route resolves a POST carrying an existing
externalId to the existing visible resource (HTTP 200, unchanged) instead of
creating a duplicate, uniformly for Users and Groups. A SCIM-deleted User
membership is revived in place through :func:`scim_revive_user` (the partial
unique index includes deactivated rows, so a second insert would collide). The
helpers here expose lookup by externalId, bulk read for response projection,
update, revival and create persistence.

FAR-3228 / FAR-3549 (lifecycle truth and pagination)
----------------------------------------------------
A SCIM User resource is the org membership and is VISIBLE unless it is
SCIM-deleted — DELETE and the 0391 backfill stamp BOTH ``deactivated_at`` and
``scim_deleted_at`` together, and a membership is SCIM-deleted iff both markers
are set. Deactivation (``deactivated_at`` alone) is a separate, readable state:

* a deactivated membership (``active=false``) is returned by GET with
  ``active=false`` and included by LIST; filters ``active eq false`` /
  ``active eq true`` evaluate against the same live-or-deactivated set;
* a SCIM-deleted membership (both markers set by DELETE) is absent from
  external reads: the default :func:`scim_get_user` returns ``None`` (GET 404
  ``noTarget``) and :func:`scim_list_users` excludes it, service principals and
  break-glass accounts in the SAME SQL predicate used by the count and the page
  query - before ORDER/OFFSET/LIMIT - so ``totalResults`` is exact and a page
  is never underfilled by post-paging filtering;
* a non-SCIM reactivation (admin UI, SSO, invitation) clears ``deactivated_at``
  without clearing ``scim_deleted_at``; the membership is live again, so SCIM
  treats the resource as visible/live again and a later SCIM DELETE re-runs
  the guarded deactivation instead of short-circuiting;
* internal mutation lookups (PUT/PATCH) use the default visible lookup so a
  deactivated membership can be reactivated by ``active=true``; DELETE passes
  ``include_deleted=True`` so a repeat DELETE can answer idempotently and is
  never addressed at a break-glass row or the operator-only global ban.
"""

import logging
import uuid
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any, Final

from sqlalchemy import ColumnElement, func, or_, select, text
from sqlalchemy import update as sa_update
from sqlalchemy.exc import ProgrammingError
from sqlalchemy.ext.asyncio import AsyncSession

from farna.db.crud.account import get_account_by_email, get_account_by_id
from farna.db.crud.api_key import revoke_keys_for_deprovisioned_identity
from farna.db.crud.base import apply_updates
from farna.db.crud.org_membership import (
    create_membership,
    get_membership_by_account_and_org,
    get_membership_for_update,
    lock_memberships_for_account,
    reactivate_membership,
)
from farna.db.crud.team import create_team, delete_team, get_team, get_team_for_update, update_team
from farna.db.crud.team_membership import (
    add_team_member,
    get_membership_by_team_and_account,
    remove_team_member,
)
from farna.db.models.account import KIND_HUMAN, Account
from farna.db.models.org_membership import OrgMembership
from farna.db.models.team import Team
from farna.db.models.team_membership import TeamMembership
from farna.db.rls import bootstrap_read
from farna.scim.schema import UNASSIGNED_DISPLAY_NAME, attribute_is_unassigned, normalize_unassigned_markers

_log = logging.getLogger(__name__)


@dataclass(frozen=True, slots=True)
class ScimUserAttributes:
    """The membership-scoped SCIM User attributes persisted on OrgMembership.

    ``None`` means "not stored": displayName falls back to the account display
    name, the name sub-attributes fall back to splitting the account display
    name, and an absent ``emails`` list derives a primary work address from the
    account email. ``unassigned`` records the canonical attributes explicitly
    unassigned by PATCH remove, so they stay omitted instead of re-deriving that
    legacy fallback. ``manager_value`` is the supplied manager value (a UUID
    string).
    """

    display_name: str | None = None
    name_given: str | None = None
    name_middle: str | None = None
    name_family: str | None = None
    name_formatted: str | None = None
    emails: list[dict[str, object]] | None = None
    department: str | None = None
    division: str | None = None
    organization: str | None = None
    employee_number: str | None = None
    manager_value: str | None = None
    unassigned: list[str] | None = None


@dataclass(frozen=True, slots=True)
class ScimGroupRef:
    """One read-only ``groups`` entry computed from TeamMembership."""

    team_id: uuid.UUID
    display_name: str


#: OrgMembership column <- ScimUserAttributes field pairs.
_ATTRIBUTE_COLUMNS: tuple[tuple[str, str], ...] = (
    ("scim_display_name", "display_name"),
    ("scim_name_given", "name_given"),
    ("scim_name_middle", "name_middle"),
    ("scim_name_family", "name_family"),
    ("scim_name_formatted", "name_formatted"),
    ("scim_emails", "emails"),
    ("scim_department", "department"),
    ("scim_division", "division"),
    ("scim_organization", "organization"),
    ("scim_employee_number", "employee_number"),
    ("scim_manager_value", "manager_value"),
    ("scim_unassigned", "unassigned"),
)


def _attribute_str(account: Any, column: str) -> str | None:
    value = getattr(account, column, None)
    return value if isinstance(value, str) else None


def scim_user_attributes_from_account(account: Any) -> ScimUserAttributes:
    """Project the transient membership SCIM attributes stamped on *account*.

    Non-string / non-list values (for example a test double whose unset
    attributes are auto-created mocks) are treated as unset.
    """
    raw_emails = getattr(account, "scim_emails", None)
    emails = [entry for entry in raw_emails if isinstance(entry, Mapping)] if isinstance(raw_emails, list) else None
    unassigned = normalize_unassigned_markers(getattr(account, "scim_unassigned", None))
    return ScimUserAttributes(
        display_name=_attribute_str(account, "scim_display_name"),
        name_given=_attribute_str(account, "scim_name_given"),
        name_middle=_attribute_str(account, "scim_name_middle"),
        name_family=_attribute_str(account, "scim_name_family"),
        name_formatted=_attribute_str(account, "scim_name_formatted"),
        emails=[dict(entry) for entry in emails] if emails is not None else None,
        department=_attribute_str(account, "scim_department"),
        division=_attribute_str(account, "scim_division"),
        organization=_attribute_str(account, "scim_organization"),
        employee_number=_attribute_str(account, "scim_employee_number"),
        manager_value=_attribute_str(account, "scim_manager_value"),
        unassigned=unassigned or None,
    )


async def scim_load_user_profile(session: AsyncSession, org_id: uuid.UUID, account: Any) -> None:
    """Stamp *account* with its membership's SCIM profile attributes (in place)."""
    account_id = getattr(account, "id", None)
    if not isinstance(account_id, uuid.UUID):
        return
    membership = await get_membership_by_account_and_org(session, account_id, org_id)
    if membership is not None:
        _stamp_membership_profile(account, membership)


def _set_transient(account: Any, attribute: str, value: Any) -> None:
    setattr(account, attribute, value)


def _membership_last_modified(membership: Any) -> datetime | None:
    """The latest real modification timestamp on a membership row.

    A SCIM deactivation runs the SECURITY DEFINER tombstone and a SCIM delete
    stamps ``scim_deleted_at``, both outside ``updated_at``. Counting
    ``deactivated_at`` / ``scim_deleted_at`` keeps the timestamp truthful.
    """
    latest: datetime | None = None
    for candidate in (
        getattr(membership, "updated_at", None),
        getattr(membership, "deactivated_at", None),
        getattr(membership, "scim_deleted_at", None),
    ):
        if isinstance(candidate, datetime) and (latest is None or candidate > latest):
            latest = candidate
    return latest


def _stamp_membership_profile(account: Any, membership: OrgMembership) -> None:
    """Copy the membership's SCIM columns onto *account* as transient attributes.

    ``scim_membership_deactivated`` and ``scim_membership_scim_deleted`` record
    the membership's lifecycle markers at load time so DELETE can tell an
    already-deleted-and-still-deactivated membership (idempotent no-op) from a
    deleted membership that an external reactivation made live again (re-run
    the guarded deactivation).
    """
    for column, _field in _ATTRIBUTE_COLUMNS:
        _set_transient(account, column, getattr(membership, column, None))
    _set_transient(account, "scim_external_id", membership.scim_external_id)
    _set_transient(account, "scim_created_at", membership.created_at)
    _set_transient(account, "scim_updated_at", _membership_last_modified(membership))
    _set_transient(account, "scim_membership_deactivated", membership.deactivated_at is not None)
    _set_transient(account, "scim_membership_scim_deleted", membership.scim_deleted_at is not None)


def scim_stamp_user_timestamps(account: Any, membership: Any) -> None:
    """Copy membership created/lastModified timestamps onto *account* when real."""
    created = getattr(membership, "created_at", None)
    updated = _membership_last_modified(membership)
    if isinstance(created, datetime):
        _set_transient(account, "scim_created_at", created)
    if updated is not None:
        _set_transient(account, "scim_updated_at", updated)


async def scim_refresh_user_timestamps(session: AsyncSession, *, org_id: uuid.UUID, account: Any) -> None:
    """Re-read the membership timestamps and stamp them on *account*.

    A SCIM PATCH that changes only externalId, active or userName may update
    the membership outside ``scim_set_user_attributes``, so the transient
    timestamps stamped on the account at load are stale. The read uses
    ``populate_existing`` so the identity-mapped membership is repopulated from
    the database (a Core ``UPDATE`` or raw SQL does not refresh it), keeping
    the response ``meta.lastModified`` equal to what a following GET reports.
    A test double without a real UUID id is a no-op.
    """
    account_id = getattr(account, "id", None)
    if not isinstance(account_id, uuid.UUID):
        return
    stmt = (
        select(OrgMembership)
        .where(
            OrgMembership.account_id == account_id,
            OrgMembership.organisation_id == org_id,
        )
        .execution_options(populate_existing=True)
    )
    membership = (await session.execute(stmt)).scalar_one_or_none()
    if membership is not None:
        scim_stamp_user_timestamps(account, membership)


async def scim_set_user_attributes(
    session: AsyncSession,
    *,
    org_id: uuid.UUID,
    account_id: uuid.UUID,
    attributes: ScimUserAttributes,
) -> OrgMembership:
    """Persist the complete SCIM User attribute state on the org membership.

    Every field is written, so a PUT that omits an attribute clears it rather
    than leaving the previous stored value behind.
    """
    membership = await get_membership_by_account_and_org(session, account_id, org_id)
    if membership is None:
        raise ValueError(f"SCIM attribute update for account {account_id} has no membership in organisation {org_id}")
    for column, field in _ATTRIBUTE_COLUMNS:
        value = getattr(attributes, field)
        if field == "unassigned":
            value = normalize_unassigned_markers(value) or None
        setattr(membership, column, value)
    membership.scim_managed = True
    await session.flush()
    # Populate the server-generated updated_at (onupdate) while the request
    # transaction is open so the response meta build never lazy-loads on an
    # autobegin-disabled AsyncSession.
    await session.refresh(membership)
    return membership


async def scim_user_groups_map(
    session: AsyncSession,
    org_id: uuid.UUID,
    account_ids: Sequence[uuid.UUID],
) -> dict[uuid.UUID, list[ScimGroupRef]]:
    """Bulk resolve read-only SCIM User ``groups`` from TeamMembership in *org_id*.

    One query for the whole page (never one per user). Soft-deleted teams are
    excluded and only memberships in the caller's organisation are returned.
    """
    if not account_ids:
        return {}
    stmt = (
        select(TeamMembership.account_id, Team.id, Team.name)
        .join(Team, Team.id == TeamMembership.team_id)
        .where(
            TeamMembership.organisation_id == org_id,
            TeamMembership.account_id.in_(list(account_ids)),
            Team.organisation_id == org_id,
            Team.deleted_at.is_(None),
        )
        .order_by(Team.name, Team.id)
    )
    rows = (await session.execute(stmt)).all()
    groups: dict[uuid.UUID, list[ScimGroupRef]] = {}
    for account_id, team_id, name in rows:
        groups.setdefault(account_id, []).append(ScimGroupRef(team_id=team_id, display_name=name))
    return groups


async def scim_user_manager_display_map(
    session: AsyncSession,
    org_id: uuid.UUID,
    manager_values: Iterable[str | None],
) -> dict[str, str]:
    """Bulk resolve manager displayNames for manager values that are org members.

    Returns ``canonical uuid string -> display name`` (the manager's SCIM
    displayName when stored, else the account display name unless the manager
    explicitly removed displayName). A manager value that is not a UUID or not a
    member of *org_id* is simply absent, so the serialiser omits displayName.
    """
    ids: set[uuid.UUID] = set()
    for value in manager_values:
        if not isinstance(value, str) or not value.strip():
            continue
        try:
            ids.add(uuid.UUID(value))
        except ValueError:
            continue
    if not ids:
        return {}
    stmt = (
        select(Account.id, Account.display_name, OrgMembership.scim_display_name, OrgMembership.scim_unassigned)
        .join(OrgMembership, OrgMembership.account_id == Account.id)
        .where(
            OrgMembership.organisation_id == org_id,
            Account.id.in_(ids),
        )
    )
    rows = (await session.execute(stmt)).all()
    resolved: dict[str, str] = {}
    for account_id, display_name, scim_display_name, scim_unassigned in rows:
        if attribute_is_unassigned(scim_unassigned, UNASSIGNED_DISPLAY_NAME):
            continue
        name = scim_display_name if isinstance(scim_display_name, str) and scim_display_name else display_name
        if isinstance(name, str):
            resolved[str(account_id)] = name
    return resolved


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


class ScimProtectedAccountError(Exception):
    """The data-layer refusal to adopt or modify a protected account through SCIM.

    System admin accounts are never written through SCIM, and a local-password
    account that is not a member of the organisation is never adopted. The
    routes refuse both first with a SCIM error envelope; like
    :class:`ScimBreakGlassRefusedError`, this is the fail-loud second line of
    defence and no route catches it.
    """

    def __init__(self, account_id: uuid.UUID, operation: str) -> None:
        super().__init__(f"SCIM {operation} refused for protected account {account_id}")
        self.account_id = account_id
        self.operation = operation


def scim_is_system_admin(account: Any) -> bool:
    return getattr(account, "is_system_admin", False) is True


def scim_has_local_password(account: Any) -> bool:
    return getattr(account, "password_hash", None) is not None


def _refuse_protected(account: Account, operation: str) -> None:
    _log.warning(
        "SCIM %s refused: protected account",
        operation,
        extra={"account_id": str(account.id), "operation": operation},
    )
    raise ScimProtectedAccountError(account.id, operation)


def _refuse_if_system_admin(account: Account, operation: str) -> None:
    if scim_is_system_admin(account):
        _refuse_protected(account, operation)


def scim_membership_is_deleted(membership: Any) -> bool:
    """Whether *membership* is in the SCIM-deleted state.

    DELETE and the 0391 backfill stamp BOTH ``deactivated_at`` and
    ``scim_deleted_at``; a non-SCIM reactivation clears ``deactivated_at``
    alone. A membership is therefore SCIM-deleted iff both markers are set: a
    reactivated membership is live again and SCIM-visible again, and a later
    DELETE re-runs the guarded deactivation.
    """
    return getattr(membership, "deactivated_at", None) is not None and getattr(membership, "scim_deleted_at", None) is not None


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
    external_id: str | None = None,
) -> Account:
    existing = await get_account_by_email(session, email)
    if existing is not None:
        # FAR-3231: a break-glass target is not SCIM-addressable. Refusing here
        # means the re-create branch below can never clear its tombstone or
        # reset its password.
        _refuse_if_break_glass(existing, "create")
        _refuse_if_system_admin(existing, "create")
        membership = await get_membership_for_update(session, existing.id, org_id)
        if membership is None:
            if scim_has_local_password(existing):
                _refuse_protected(existing, "create")
            membership = await create_membership(
                session,
                account_id=existing.id,
                org_id=org_id,
                role=org_role,
            )
        elif membership.deactivated_at is not None or membership.scim_deleted_at is not None:
            # Re-create reversibility: an IdP delete-then-recreate must not 409
            membership.deactivated_at = None
            membership.scim_deleted_at = None
            existing.password_hash = None
        # Never write ``accounts.active``. Per-org deactivation is the
        # membership tombstone; a global ban is operator-only.
        if not active:
            membership.deactivated_at = datetime.now(UTC)
        membership.scim_external_id = external_id
        membership.scim_managed = True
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
    membership.scim_external_id = external_id
    membership.scim_managed = True
    if not active:
        membership.deactivated_at = datetime.now(UTC)
    await session.flush()
    return account


async def scim_revive_user(
    session: AsyncSession,
    account: Account,
    *,
    org_id: uuid.UUID,
    email: str,
    display_name: str,
    active: bool = True,
    external_id: str | None = None,
) -> Account:
    """Revive a SCIM-deleted or deactivated membership addressed by its externalId.

    The partial unique index on ``(organisation_id, scim_external_id)`` also
    covers tombstoned memberships, so a re-POST carrying an externalId that
    matches a SCIM-deleted membership must revive THAT membership instead of
    inserting a second one. Both the deactivation marker and the
    SCIM-delete marker are cleared; ``active=false`` re-stamps only the
    deactivation marker so the resource stays visible. Identity fields are
    updated in place (the IdP may re-push the person under a new userName), the
    membership's role is preserved, and ``accounts.active`` is never written —
    that global flag is the operator-only ban.
    """
    _refuse_if_break_glass(account, "create")
    _refuse_if_system_admin(account, "create")
    membership = await get_membership_for_update(session, account.id, org_id)
    if membership is None:
        raise ValueError(f"SCIM revive for account {account.id} has no membership in organisation {org_id}")
    apply_updates(account, {"email": email, "display_name": display_name})
    account.password_hash = None
    membership.deactivated_at = None if active else datetime.now(UTC)
    membership.scim_deleted_at = None
    membership.scim_external_id = external_id
    membership.scim_managed = True
    await session.flush()
    await session.refresh(account)
    return account


async def scim_get_user_by_external_id(session: AsyncSession, org_id: uuid.UUID, external_id: str) -> Account | None:
    """Resolve the SCIM User in *org_id* whose membership carries *external_id*.

    Matches SCIM-deleted memberships too so a re-POST can revive them in place;
    the membership profile is stamped on the returned account (including
    ``scim_membership_scim_deleted``) so the route knows whether to revive or
    return the existing visible resource idempotently.
    """
    stmt = (
        select(Account, OrgMembership)
        .join(OrgMembership, Account.id == OrgMembership.account_id)
        .where(
            OrgMembership.organisation_id == org_id,
            OrgMembership.scim_external_id == external_id,
        )
    )
    row = (await session.execute(stmt)).first()
    if row is None:
        return None
    account, membership = row
    _stamp_membership_profile(account, membership)
    return account


async def scim_set_user_external_id(
    session: AsyncSession,
    *,
    org_id: uuid.UUID,
    account_id: uuid.UUID,
    external_id: str | None,
) -> None:
    """Persist the membership-scoped SCIM externalId for a User resource."""
    membership = await get_membership_for_update(session, account_id, org_id)
    if membership is None:
        return
    membership.scim_external_id = external_id
    membership.scim_managed = True
    await session.flush()


async def scim_mark_user_managed(session: AsyncSession, *, org_id: uuid.UUID, account_id: uuid.UUID) -> None:
    """Record that SCIM manages this membership.

    For writes that touch only the account row (a userName or displayName PATCH).
    """
    membership = await get_membership_for_update(session, account_id, org_id)
    if membership is None:
        return
    membership.scim_managed = True
    await session.flush()


async def scim_get_user(
    session: AsyncSession,
    org_id: uuid.UUID,
    user_id: uuid.UUID,
    *,
    include_deleted: bool = False,
    live_only: bool = False,
) -> Account | None:
    """Resolve a SCIM User in *org_id*; default is the VISIBLE-resource lookup.

    FAR-3549: a membership is a visible SCIM resource unless it is SCIM-deleted
    (both ``deactivated_at`` and ``scim_deleted_at`` set), whether live or
    deactivated (``active=false`` is reported on the resource, not hidden). The
    default lookup therefore returns a deactivated membership and returns
    ``None`` only for a SCIM-deleted membership (so external GET answers 404
    ``noTarget``). DELETE passes ``include_deleted=True`` to find an already
    SCIM-deleted membership for an idempotent repeat; group member resolution
    passes ``live_only=True`` so a deactivated membership is not a candidate
    for adding to a group.
    """
    account = await get_account_by_id(session, user_id)
    if account is None:
        return None
    membership = await get_membership_by_account_and_org(session, user_id, org_id)
    if membership is None:
        return None
    if not include_deleted and scim_membership_is_deleted(membership):
        return None
    if live_only and membership.deactivated_at is not None:
        return None
    # Carry the membership-scoped SCIM attributes (externalId, displayName,
    # name parts, emails, enterprise extension, timestamps) on the returned
    # resource so the route serialises them without an extra lookup. Transient,
    # per load.
    _stamp_membership_profile(account, membership)
    return account


async def scim_user_active(session: AsyncSession, org_id: uuid.UUID, account_id: uuid.UUID) -> bool:
    """The EFFECTIVE SCIM ``active`` value for a user in this organisation.

    FAR-3549: ``active`` is the conjunction of the operator-only global
    ``accounts.active`` flag and a live membership — the membership must exist
    in this org and not be deactivated (a SCIM-deleted membership always
    carries ``deactivated_at`` too). The global flag is never rendered on its
    own, and SCIM never writes it. A missing membership is inactive.

    The effective columns are read straight from the database in one query
    (not from the identity-mapped membership), so a deactivation that ran the
    ``deactivate_break_glass`` SECURITY DEFINER as raw ``text()`` SQL and did
    not notify the ORM identity map can never leave this result stale.
    """
    stmt = (
        select(Account.active, OrgMembership.deactivated_at)
        .join(OrgMembership, OrgMembership.account_id == Account.id)
        .where(
            OrgMembership.account_id == account_id,
            OrgMembership.organisation_id == org_id,
        )
        .execution_options(populate_existing=True)
    )
    row = (await session.execute(stmt)).first()
    if row is None:
        return False
    account_active, deactivated_at = row
    return bool(account_active) and deactivated_at is None


async def scim_user_active_map(
    session: AsyncSession,
    org_id: uuid.UUID,
    account_ids: list[uuid.UUID],
) -> dict[uuid.UUID, bool]:
    """Bulk form of :func:`scim_user_active` for a page of users.

    FAR-3228/FAR-3549: the SCIM list response must project the same effective
    ``active`` state (global account flag AND live membership) as a single GET
    or a mutation, in one query for the whole page. Only accounts with a
    membership in this org appear in the map; a missing membership (the account
    is not provisioned here) is absent, and the caller treats an absent id as
    inactive, matching :func:`scim_user_active`.
    """
    if not account_ids:
        return {}
    stmt = (
        select(
            OrgMembership.account_id,
            Account.active,
            OrgMembership.deactivated_at,
        )
        .join(Account, Account.id == OrgMembership.account_id)
        .where(
            OrgMembership.organisation_id == org_id,
            OrgMembership.account_id.in_(account_ids),
        )
        .execution_options(populate_existing=True)
    )
    rows = (await session.execute(stmt)).all()
    return {account_id: bool(account_active) and deactivated_at is None for account_id, account_active, deactivated_at in rows}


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
    """Apply a SCIM user PUT to account identity fields and revive the membership.

    ``active=True`` is honoured as a MEMBERSHIP-scoped re-enable, never as a
    write to ``accounts.active`` (the operator-only global ban; see the module
    docstring): a tombstoned org membership is revived in place through
    :func:`reactivate_membership`, preserving its current role, so a PUT/PATCH
    ``active=true`` against a suspended membership is a real re-enable instead
    of a no-op that still echoed ``active=false``.

    ``active=False`` is REFUSED here rather than silently ignored. Deactivation
    is SECURITY-CRITICAL (last-admin lockout guard + credential-family
    revocation) and must run through :func:`scim_deactivate_user` /
    ``deactivate_break_glass``; a direct tombstone write from this function
    would bypass both. The routes already send every ``active=false`` down that
    guarded path.

    ``email`` and ``display_name`` remain account-global for the
    single-organisation Beta.
    """
    _refuse_if_break_glass(account, "update")
    _refuse_if_system_admin(account, "update")
    if active is False:
        raise ValueError("scim_update_user cannot deactivate a membership: deactivation must run through scim_deactivate_user (last-admin guard and credential revocation live there)")
    membership = None
    if org_role is not None or active is True:
        membership = await get_membership_for_update(session, account.id, org_id)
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
    if active is True:
        if membership is None:
            # Unreachable through the routes (scim_get_user guarantees a
            # membership) — fail loud rather than echo a false re-enable.
            raise ValueError(f"SCIM update for account {account.id} has no membership in organisation {org_id}")
        if membership.deactivated_at is not None:
            await reactivate_membership(session, membership, membership.role)
        membership.scim_deleted_at = None
        membership.scim_managed = True
    await session.flush()
    # Populate the server-generated columns (``updated_at`` is ``onupdate``)
    # while the transaction is open. Without this a backend that does not
    # return the onupdate column from the UPDATE leaves it expired, so the
    # route's post-commit response build would trigger a lazy load — which an
    # AsyncSession (autobegin disabled) cannot service.
    await session.refresh(account)
    return account


async def lock_scim_target_memberships(
    session: AsyncSession,
    *,
    user_id: uuid.UUID,
) -> list[OrgMembership]:
    """Lock every target membership in ascending organisation-id order.

    Routes call this before the last-admin advisory lock so the canonical lock
    order is membership rows, then team rows, then advisory locks.
    """
    async with bootstrap_read(session):
        return await lock_memberships_for_account(session, user_id)


async def _lock_scim_target_memberships(
    session: AsyncSession,
    *,
    user_id: uuid.UUID,
    org_id: uuid.UUID,
) -> bool:
    """Lock every target membership in organisation-id order and check *org_id*."""
    memberships = await lock_scim_target_memberships(session, user_id=user_id)
    return any(membership.organisation_id == org_id for membership in memberships)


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

    Deactivation is not deletion: any stale ``scim_deleted_at`` marker (left by
    an earlier DELETE whose ``deactivated_at`` an external reactivation later
    cleared) is cleared here so ``active=false`` always leaves the membership
    readable rather than hidden as a SCIM-deleted resource.

    KEYS-05: identity-provider deprovisioning revokes the account's live keys
    in the same transaction with the ``account_decommissioned`` reason before
    the SECURITY DEFINER tombstones access, so the revocation is tied to the
    IdP event and cannot depend on the generic definer's reason-less update.
    """
    account = await scim_get_user(session, org_id, user_id)
    if account is None:
        return None
    _refuse_if_break_glass(account, "deactivate")
    _refuse_if_system_admin(account, "deactivate")
    if not await _lock_scim_target_memberships(session, user_id=user_id, org_id=org_id):
        return None
    await revoke_keys_for_deprovisioned_identity(session, org_id=org_id, account_id=user_id)
    await session.execute(
        text("SELECT public.deactivate_break_glass(:caller, :target, false)"),
        {"caller": caller_account_id, "target": user_id},
    )
    await session.execute(
        sa_update(OrgMembership)
        .where(
            OrgMembership.account_id == user_id,
            OrgMembership.organisation_id == org_id,
        )
        .values(scim_deleted_at=None, scim_managed=True)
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
    """SCIM DELETE parity — deactivate AND mark SCIM-deleted, not hard-delete.

    The membership row is retained: ``deactivate_break_glass`` revokes access
    and stamps ``deactivated_at``, and ``scim_deleted_at`` marks the resource as
    absent from SCIM reads (GET 404, LIST excluded). Both markers are cleared on
    a re-create (see :func:`scim_revive_user`). Returns False when the user does
    not exist in the org.
    """
    account = await scim_get_user(session, org_id, user_id, include_deleted=True)
    if account is None:
        return False
    _refuse_if_break_glass(account, "delete")
    _refuse_if_system_admin(account, "delete")
    if not await _lock_scim_target_memberships(session, user_id=user_id, org_id=org_id):
        return False
    # KEYS-05: IdP DELETE is a deprovisioning event too; revoke keys explicitly
    # with the deprovisioning reason before the definer tombstones the account.
    await revoke_keys_for_deprovisioned_identity(session, org_id=org_id, account_id=user_id)
    await session.execute(
        text("SELECT public.deactivate_break_glass(:caller, :target, false)"),
        {"caller": caller_account_id, "target": user_id},
    )
    await session.execute(
        sa_update(OrgMembership)
        .where(
            OrgMembership.account_id == user_id,
            OrgMembership.organisation_id == org_id,
        )
        .values(scim_deleted_at=func.current_timestamp(), scim_managed=True)
    )
    return True


async def scim_list_users(
    session: AsyncSession,
    org_id: uuid.UUID,
    *,
    filter_expression: ColumnElement[bool] | None = None,
    start_index: int = 1,
    count: int = 20,
) -> tuple[list[Account], int]:
    """List the org's visible SCIM users, optionally narrowed by a parsed filter.

    ``filter_expression`` is a SQLAlchemy predicate produced by the RFC 7644
    filter parser (``farna.api.scim.filter``) against the fixed attribute
    allowlist — never a raw string or interpolated SQL. FAR-3549: SCIM-deleted
    memberships (both lifecycle markers set), service principals and
    break-glass accounts are excluded in the SAME predicate for the count and
    the page, BEFORE OFFSET/LIMIT, so ``totalResults`` is exact, the page is
    never underfilled by post-paging filtering, and the filter applies only to
    the visible resource set. A deactivated (``active=false``) membership is
    VISIBLE and stays in this set, and a non-SCIM reactivation clearing
    ``deactivated_at`` makes the membership visible again. ``None`` means no
    filter.
    """
    conditions = [
        OrgMembership.organisation_id == org_id,
        or_(OrgMembership.scim_deleted_at.is_(None), OrgMembership.deactivated_at.is_(None)),
        Account.kind == KIND_HUMAN,
        Account.is_break_glass.is_(False),
    ]
    if filter_expression is not None:
        conditions.append(filter_expression)

    try:
        count_q = select(func.count()).select_from(OrgMembership).join(Account, Account.id == OrgMembership.account_id).where(*conditions)
        total = (await session.execute(count_q)).scalar() or 0

        query = select(Account, OrgMembership).join(OrgMembership, Account.id == OrgMembership.account_id).where(*conditions).order_by(Account.created_at, Account.id).offset(max(0, start_index - 1)).limit(count)
        rows = (await session.execute(query)).all()
        items = []
        for account, membership in rows:
            _stamp_membership_profile(account, membership)
            items.append(account)
    except ProgrammingError:
        # FAR-3244: never answer a broken/unmigrated database with an empty
        # collection. Log at the boundary and let the route taxonomy apply
        # (501 for a missing migration, 503 for other database failures).
        _log.warning("SCIM list_users: schema not migrated", exc_info=True)
        raise
    return items, total


# ── Group (Team) provisioning ────────────────────────────────────────


_NIL_UUID = uuid.UUID(int=0)
_SCIM_EXTERNAL_ID_UNSET: Final = object()


async def scim_create_group(
    session: AsyncSession,
    *,
    org_id: uuid.UUID,
    display_name: str,
    account_id: uuid.UUID | None = None,
    description: str | None = None,
    external_id: str | None = None,
) -> Team:
    if account_id is None:
        account_id = _NIL_UUID
    team = await create_team(
        session,
        org_id=org_id,
        name=display_name,
        account_id=account_id,
        description=description,
    )
    if external_id is not None:
        team.scim_external_id = external_id
    team.scim_managed = True
    await session.flush()
    # Populate the onupdate ``updated_at`` while the request transaction is
    # open (the response build runs on an autobegin-disabled session).
    await session.refresh(team)
    return team


async def scim_get_group_by_external_id(session: AsyncSession, org_id: uuid.UUID, external_id: str) -> Team | None:
    """Resolve the live SCIM Group in *org_id* carrying *external_id*."""
    stmt = select(Team).where(
        Team.organisation_id == org_id,
        Team.scim_external_id == external_id,
        Team.deleted_at.is_(None),
    )
    return (await session.execute(stmt)).scalar_one_or_none()


async def scim_get_group(session: AsyncSession, team_id: uuid.UUID) -> Team | None:
    return await get_team(session, team_id)


async def scim_update_group(
    session: AsyncSession,
    team: Team,
    *,
    name: str | None = None,
    external_id: object = _SCIM_EXTERNAL_ID_UNSET,
) -> Team | None:
    updates: dict[str, object] = {}
    if name is not None:
        updates["name"] = name
    if external_id is not _SCIM_EXTERNAL_ID_UNSET:
        updates["scim_external_id"] = external_id
    if not updates:
        return team
    locked = await get_team_for_update(session, team.id)
    if locked is None:
        return None
    updates["scim_managed"] = True
    updated = await update_team(session, team.id, updates)
    if updated is not None:
        # Populate server-generated onupdate columns (e.g. updated_at) while the
        # request transaction is open, so the response build does not lazy-load
        # on an autobegin-disabled AsyncSession.
        await session.refresh(updated)
    return updated


async def scim_mark_group_managed(session: AsyncSession, team: Team) -> None:
    """Record that SCIM manages this team, e.g. after a members-only PATCH."""
    locked = await get_team_for_update(session, team.id)
    if locked is None:
        return
    locked.scim_managed = True
    await session.flush()
    await session.refresh(locked)


async def scim_delete_group_by_id(session: AsyncSession, team_id: uuid.UUID) -> bool:
    locked = await get_team_for_update(session, team_id)
    if locked is None:
        return False
    return await delete_team(session, team_id)


async def scim_list_groups(
    session: AsyncSession,
    org_id: uuid.UUID,
    *,
    filter_expression: ColumnElement[bool] | None = None,
    start_index: int = 1,
    count: int = 20,
) -> tuple[list[Team], int]:
    """List the org's SCIM groups, optionally narrowed by a parsed filter.

    ``filter_expression`` is the RFC 7644 predicate from
    ``farna.api.scim.filter`` (``displayName`` / ``externalId`` / ``id``),
    applied to both the count and the page; ``None`` means no filter.
    """
    conditions = [Team.organisation_id == org_id, Team.deleted_at.is_(None)]
    if filter_expression is not None:
        conditions.append(filter_expression)

    try:
        count_q = select(func.count()).select_from(Team).where(*conditions)
        total = (await session.execute(count_q)).scalar() or 0

        query = select(Team).where(*conditions).order_by(Team.created_at, Team.id).offset(max(0, start_index - 1)).limit(count)
        result = await session.execute(query)
        items = list(result.scalars().all())
    except ProgrammingError:
        # FAR-3244: fail loud, not empty — see scim_list_users.
        _log.warning("SCIM list_groups: schema not migrated", exc_info=True)
        raise
    return items, total


# ── Group membership mapping ─────────────────────────────────────────


async def scim_touch_group(session: AsyncSession, team_id: uuid.UUID) -> None:
    """Advance the group's ``updated_at`` after a membership change.

    Members live in ``team_memberships``, so adding or removing one never
    dirties the parent ``teams`` row and SQLAlchemy's ``onupdate`` does not
    fire; the SCIM Group ``meta.lastModified`` would stay at its created/renamed
    value. Write the timestamp explicitly when the membership set actually
    changes.
    """
    await session.execute(sa_update(Team).where(Team.id == team_id).values(updated_at=datetime.now(UTC)))


async def scim_add_group_member(
    session: AsyncSession,
    *,
    org_id: uuid.UUID,
    team_id: uuid.UUID,
    user_id: uuid.UUID,
    role: str = "viewer",
) -> TeamMembership:
    """Add a SCIM group member as a team membership.

    FAR-3230: the default role must be a value ``ck_team_memberships_role``
    accepts (viewer | runner | operator). It was ``"member"``, which the CHECK
    constraint rejects on Postgres — every group-member add then failed with an
    IntegrityError mapped to 409. ``viewer`` is the least-privileged valid role
    and matches ``add_team_member``'s own default; no SCIM caller supplies a
    role (it is never taken from the IdP payload).
    """
    await get_team_for_update(session, team_id)
    existing = await get_membership_by_team_and_account(session, team_id, user_id)
    if existing is not None:
        return existing
    membership = await add_team_member(session, org_id=org_id, team_id=team_id, account_id=user_id, role=role)
    await scim_touch_group(session, team_id)
    return membership


async def scim_remove_group_member(session: AsyncSession, team_id: uuid.UUID, user_id: uuid.UUID) -> bool:
    await get_team_for_update(session, team_id)
    membership = await get_membership_by_team_and_account(session, team_id, user_id)
    if membership is None:
        return False
    await remove_team_member(session, membership.id)
    await scim_touch_group(session, team_id)
    return True


async def scim_list_group_members(session: AsyncSession, team_id: uuid.UUID) -> list[TeamMembership]:
    result = await session.execute(select(TeamMembership).where(TeamMembership.team_id == team_id))
    return list(result.scalars().all())
