"""CRUD for Account records.

Accounts are global entities (not org-scoped).

FAR-620: ALL writers of ``Account.preferences`` MUST go through the row-locked
read-merge-write helpers below. The column is a single JSON document (NOT
JSONB — no type migration, see 0129's NUL-byte hazard), so the only
serialisation mechanism between concurrent writers is the ``FOR UPDATE`` row
lock: an unlocked read-merge-write can resurrect a stale blob and silently
drop a sibling preference key that was written in between (the exact race the
me.py residue docstring used to document). Never add a new preferences writer
that reads and writes the column without taking the lock through one of these
helpers.
"""

import logging
import uuid
from datetime import UTC, datetime

from sqlalchemy import and_, or_, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from farna.db.models.account import KIND_SERVICE, Account
from farna.db.models.sso_provider import REVOKED_PROVIDER_KEY, db_provider_key

_CODE_ACCOUNT_PREFERENCES = "db.crud.account.preferences"

_logger = logging.getLogger(__name__)

# Key under ``Account.preferences`` holding the HITL email-alert block
# (FAR-602). The constant lives HERE, in the db layer, so the CRUD helpers can
# use it without violating the db→core import boundary; the core module
# (``core/hitl_email_alerts.py``) and the API/MCP surfaces re-use this name —
# one literal, ONE writer of the block (:func:`set_hitl_email_preference`).
PREFERENCE_KEY = "hitl_email"

# Key under ``Account.preferences`` holding the per-account sidebar
# feature-visibility preferences (a map of feature-flag name to ``"hide"`` or
# ``"show"``; an absent entry means inherit). Stored on the ACCOUNT, not the
# org membership, so a preference follows the account across organisations.
# One literal, ONE writer of the block (:func:`set_feature_visibility_preference`).
FEATURE_VISIBILITY_PREFERENCE_KEY = "feature_visibility"


class AccountNotFoundError(LookupError):
    """Raised when a preferences write targets a missing account (404-loud).

    Replaces the silent success (returning the input unchanged) the unlocked
    ``update_account_preferences`` used to exhibit for a missing account —
    callers surface this as HTTP 404 / an MCP error dict.
    """


async def get_account_by_email(session: AsyncSession, email: str) -> Account | None:
    result = await session.execute(select(Account).where(Account.email == email))
    return result.scalar_one_or_none()


async def get_account_by_id(
    session: AsyncSession,
    account_id: uuid.UUID,
    *,
    for_update: bool = False,
) -> Account | None:
    statement = select(Account).where(Account.id == account_id)
    if for_update:
        statement = statement.execution_options(populate_existing=True).with_for_update()
    result = await session.execute(statement)
    return result.scalar_one_or_none()


async def is_demo_account(session: AsyncSession, account: Account) -> bool:
    """Positively identify the demo account (shared by the CLI and admin API).

    The demo seed (``farna.db.seed_demo``) identifies its account two ways, and
    both are reachable from the CLI and the admin API:

    * the configured demo email (``farna.core.demo.demo_login_config`` — the very
      ``FARNA_CONTROL_DEMO_USER`` value ``_seed_demo_account`` looks up), and
    * membership in the demo organisation (slug ``demo``), which is where the
      seed places that account and stays true even after the demo feature is
      switched off.

    Either marker means the boot seed will force ``is_system_admin`` back off on
    the next run (``_seed_demo_account``), so granting the flag would be silently
    reverted — refusing is the honest answer. A demo feature that is disabled
    seeds nothing, so there is no active demo account to protect in that case;
    the org-membership marker still catches an account left behind by an earlier
    enabled seed.

    The demo-org membership probe binds RLS to the demo org; a caller that
    continues on the same transaction after a ``False`` result must restore its
    own org scope.
    """
    from farna.core.demo import DEMO_ORG_SLUG, demo_login_config
    from farna.db.models.org_membership import OrgMembership
    from farna.db.models.organisation import Organisation
    from farna.db.rls import set_rls_org
    from farna.settings import get_settings

    email = account.email
    if email is not None:
        try:
            config = demo_login_config(get_settings())
        except Exception:
            _logger.warning("db.crud.account.demo_config_read_failed", exc_info=True)
            config = None
        if config is not None and email == config[0]:
            return True

    demo_org_id = (await session.execute(select(Organisation.id).where(Organisation.slug == DEMO_ORG_SLUG))).scalar_one_or_none()
    if demo_org_id is None:
        return False
    await set_rls_org(session, demo_org_id)
    membership = (
        await session.execute(
            select(OrgMembership.id).where(
                OrgMembership.account_id == account.id,
                OrgMembership.organisation_id == demo_org_id,
            )
        )
    ).first()
    return membership is not None


async def create_account(
    session: AsyncSession,
    *,
    email: str,
    display_name: str,
    password_hash: str | None = None,
    auth_provider: str = "local",
) -> Account:
    account = Account(
        email=email,
        display_name=display_name,
        password_hash=password_hash,
        auth_provider=auth_provider,
    )
    session.add(account)
    await session.flush()
    return account


async def create_service_account(
    session: AsyncSession,
    *,
    display_name: str,
) -> Account:
    """Create a SERVICE principal (FAR-1478 / ADR 056-058 provisioning).

    The row carries NO human-shaped identity: ``email`` / ``password_hash`` /
    ``sso_subject`` are NULL (``ck_accounts_service_identity`` makes that
    structural) and ``auth_provider`` is forced to NULL too — there is no auth
    provider for a principal that never logs in. The provider needs the
    explicit Core UPDATE because an ORM attribute set to ``None`` is the
    "unset" sentinel: on INSERT the column would be omitted and the
    ``'local'`` server default would win. ``kind='service'`` is what every
    human-path exclusion (login, invite, SSO/SCIM, ``/me``, the admin user
    surface) keys off, so it is set here rather than left to the server
    default. Begin-AGNOSTIC: flushes into the caller's transaction, never
    opens one.
    """
    account = Account(
        kind=KIND_SERVICE,
        email=None,
        display_name=display_name,
        password_hash=None,
        sso_subject=None,
    )
    session.add(account)
    await session.flush()
    # Core-level None IS an explicit NULL (unlike the ORM attribute sentinel):
    # the only way to beat the 'local' server default on this column.
    await session.execute(update(Account).where(Account.id == account.id).values(auth_provider=None))
    account.auth_provider = None
    return account


async def update_last_login(session: AsyncSession, account_id: uuid.UUID) -> None:
    await session.execute(update(Account).where(Account.id == account_id).values(last_login=datetime.now(UTC)))


async def _get_account_locked(session: AsyncSession, account_id: uuid.UUID) -> Account:
    """Fetch the account row ``FOR UPDATE`` — the preferences serialisation point.

    Raises ``AccountNotFoundError`` when the row is missing (404-loud). The
    lock is held until the CALLER's transaction commits or rolls back: this
    helper is begin-AGNOSTIC (it never opens or closes a transaction).

    FAR-1825: bounded here because this lock is the request transaction's
    FIRST row lock on three of its four surfaces — REST ``PUT /me/settings``
    (the write branch of ``update_user_settings``), REST
    ``PUT /me/hitl-email-preferences`` and the MCP ``set_hitl_email_alerts``
    tool. On the FOURTH, the in-app dashboard preferences PUT
    (``in_app_notifications.update_preferences``), it is NOT first: that route
    writes the notification-preference rows (DELETE/INSERT) before calling
    ``update_account_preferences``, so the route sets
    ``set_mutation_row_lock_timeout`` at the top of its own transaction and
    the bound is already in force here. Either way a contended Account row
    raises 55P03 (a visible 409), never park the pooled connection
    indefinitely.
    """
    from farna.db.crud.row_lock import set_mutation_row_lock_timeout

    await set_mutation_row_lock_timeout(session)
    account = await session.get(Account, account_id, with_for_update=True)
    if account is None:
        _logger.warning(
            _CODE_ACCOUNT_PREFERENCES,
            extra={"account_id": str(account_id), "detail": "account_not_found"},
        )
        raise AccountNotFoundError(f"Account {account_id} not found")
    return account


async def update_account_preferences(session: AsyncSession, account_id: uuid.UUID, preferences: dict[str, object]) -> dict[str, object]:
    """Merge *preferences* into the account's preferences blob (top-level keys).

    Row-locked read-merge-write (FAR-620): concurrent writers serialise on the
    account row, so a settings write can no longer drop a sibling key (e.g.
    ``hitl_email``) written between its read and write. Per-top-level-key
    merge — the caller builds its own key dict; an absent key means
    "untouched". Raises ``AccountNotFoundError`` for a missing account (the
    previous silent success returned the input unchanged, hiding the typo).
    Operates in the caller's transaction — never calls ``begin()``.
    """
    account = await _get_account_locked(session, account_id)
    current = account.preferences if isinstance(account.preferences, dict) else {}
    merged = {**current, **preferences}
    account.preferences = merged
    await session.flush()
    return merged


async def set_hitl_email_preference(
    session: AsyncSession,
    account_id: uuid.UUID,
    *,
    default: bool,
    pipeline_overrides: dict[str, bool] | None = None,
) -> dict[str, object]:
    """Write the account's ``hitl_email`` preference block (the SINGLE writer).

    FAR-620 shared helper used by BOTH the REST ``PUT /me/hitl-email-preferences``
    endpoint and the MCP ``set_hitl_email_alerts`` tool, so the block's write
    discipline lives in exactly one place:

    - row-locked (``FOR UPDATE``) — serialises against every other preferences
      writer, closing the cross-endpoint lost-update race;
    - ``hitl_email``-only merge — every other top-level preferences key is
      preserved untouched;
    - ``pipeline_overrides=None`` (omitted) leaves the existing overrides map
      UNCHANGED (only ``default`` is written); a dict REPLACES the whole map
      atomically (the override list is a unit — per-key patching would need
      delete semantics this helper deliberately does not have);
    - 404-loud via ``AccountNotFoundError``;
    - begin-AGNOSTIC — operates inside the caller's transaction and NEVER
      calls ``begin()`` (REST DI sessions are ``autobegin=False``; the MCP
      ``_session`` wrapper opens its own ``s.begin()`` — the helper must work
      identically in both).

    Returns the merged preferences blob.
    """
    account = await _get_account_locked(session, account_id)
    current = account.preferences if isinstance(account.preferences, dict) else {}
    block: dict[str, object] = {"default": default}
    if pipeline_overrides is not None:
        block["pipeline_overrides"] = dict(pipeline_overrides)
    else:
        existing = current.get(PREFERENCE_KEY)
        block["pipeline_overrides"] = dict(existing.get("pipeline_overrides", {})) if isinstance(existing, dict) and isinstance(existing.get("pipeline_overrides"), dict) else {}
    merged = {**current, PREFERENCE_KEY: block}
    account.preferences = merged
    await session.flush()
    return merged


async def set_feature_visibility_preference(
    session: AsyncSession,
    account_id: uuid.UUID,
    *,
    flag_name: str,
    value: str | None,
) -> dict[str, object]:
    """Write ONE entry of the account's ``feature_visibility`` preference block.

    The single writer of the per-account ``feature_visibility`` key — a map of
    feature-flag name to ``"hide"`` or ``"show"``, where absence means inherit.
    Same write discipline as :func:`set_hitl_email_preference`:

    - row-locked (``FOR UPDATE``) — serialises against every other
      ``Account.preferences`` writer, so a preference write can never drop a
      sibling top-level key (``hitl_email``, ``theme``) or another flag's entry;
    - ``feature_visibility``-only merge — every other top-level preferences key
      is preserved untouched;
    - ``value=None`` CLEARS the entry (the caller's ``inherit``), so absence is
      the stored representation of "no explicit preference";
    - 404-loud via ``AccountNotFoundError``;
    - begin-AGNOSTIC — operates inside the caller's transaction and NEVER
      calls ``begin()``.

    Returns the merged preferences blob.
    """
    account = await _get_account_locked(session, account_id)
    current = account.preferences if isinstance(account.preferences, dict) else {}
    existing = current.get(FEATURE_VISIBILITY_PREFERENCE_KEY)
    block: dict[str, object] = dict(existing) if isinstance(existing, dict) else {}
    if value is None:
        block.pop(flag_name, None)
    else:
        block[flag_name] = value
    merged = {**current, FEATURE_VISIBILITY_PREFERENCE_KEY: block}
    account.preferences = merged
    await session.flush()
    return merged


async def revoke_privileged_sso_links(session: AsyncSession, *, provider_type: str, provider_row_id: uuid.UUID) -> list[uuid.UUID]:
    """Withdraw the SSO links of system-admin and break-glass accounts from a changed provider.

    Covers links recorded against the provider row, and links of the same
    protocol with no recorded provider (they could otherwise be adopted by the
    new configuration). Returns the affected account ids.
    """
    unrecorded = and_(Account.sso_provider_key.is_(None), Account.sso_subject.is_not(None), Account.auth_provider == provider_type)
    result = await session.execute(
        update(Account)
        .where(
            or_(Account.is_system_admin, Account.is_break_glass),
            or_(Account.sso_provider_key == db_provider_key(provider_row_id), unrecorded),
        )
        .values(sso_provider_key=REVOKED_PROVIDER_KEY)
        .returning(Account.id)
    )
    return list(result.scalars().all())
