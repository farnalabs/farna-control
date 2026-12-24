"""``farna-control users``: local-account management for a single install (FAR-680).

Four DB-direct commands on the native-launcher surface:

* ``farna-control users add <email> [--admin] [--password <pw> | prompt]``
* ``farna-control users list``
* ``farna-control users reset-password <email> [--password <pw> | prompt]``
* ``farna-control users grant-system-admin <email>``

Creation and password RESEEDING reuse the promoted FARNA_CONTROL_USERS seeder
(``farna.db.seed.seed_modulo_user`` — the same creation path the boot
seeder runs) and the auth password machinery (``hash_password``); session
invalidation on reset reuses the token-family helpers the admin reset
route uses (``list_families_for_account`` / ``blacklist_family``).

DATABASE URL resolution (never prompts for stored credentials):

1. launcher-managed: ``--data-dir`` (or the default per-OS launcher root)
   with a present ``state.json`` — state.json + secrets.json compose the
   bundled-postgres URL (the same resolution the launcher boot uses).
2. otherwise the standard operator path: ``DATABASE_URL`` via Settings
   (env / pinned config.env).

FARNA_CONTROL_USERS guard: when ``FARNA_CONTROL_USERS`` is set, its entries are
re-applied on every boot — but ONLY for accounts whose stored hash is
missing or already non-bcrypt (plaintext); a bcrypt hash written by this
CLI is NOT reverted, and accounts not listed in FARNA_CONTROL_USERS are never
touched. The guard still refuses loudly by default (an operator should
know before any local-account write) with ``--force`` to proceed.

Bcrypt-hash rejection: ``users add`` refuses passwords starting ``$2``
BEFORE seeding — the seeder stores a ``$2``-prefixed password part
verbatim as a pre-computed bcrypt hash, which would create an account
that can never log in.

Break-glass refusal: ``reset-password`` refuses break-glass accounts
(``accounts.is_break_glass``) exactly like the admin reset route —
overwriting the hash breaks the break-glass CAS and orphans the
last-resort recovery credential.

First human account (FAR-348): the shared seeder makes the FIRST human account
on an instance the org ``admin`` AND ``is_system_admin``, whatever the email —
so ``users add`` on an empty install grants full admin even without
``--admin``. A subsequent human account keeps the legacy rule (``admin`` for
``admin`` / the legacy admin address, otherwise ``runner``) and is never
auto-promoted.

Audit (FAR-1574): ``users add --admin`` escalates the seeded membership to
``admin`` AFTER ``seed_modulo_user`` returns. That escalation — a privilege
grant made with no HTTP principal in scope — is appended to the org's audit
chain itself (``user_admin_escalated``, SYSTEM actor, ``actor_source=
cli_admin_escalation``) through the seeder's shared
``append_user_grant_audit`` helper, in the same transaction as the grant.
The credential + initial membership the seeder creates are already recorded
as ``user_seeded``, so the escalation is recorded only when the role
actually changes — never twice. For the first human it never fires: the
seeder already granted ``admin`` and the system-admin flag.

System-admin recovery (FAR-3079): ``grant-system-admin`` is the supported path
for an EXISTING install that has no system admin. FAR-348 makes the first human
account a system admin going forward, but it does not backfill installs created
before that change, so their only recovery was manual SQL. This command sets
``accounts.is_system_admin`` directly and records the grant (``user_system_admin_granted``,
SYSTEM actor, ``actor_source=cli_system_admin_grant``) on the org audit chain in
the same transaction. This CLI command is grant-only — there is no CLI revoke
command; revoking runs through the in-product REST route
``PUT /api/v1/admin/users/{user_id}/system-admin``, which refuses a
revoke that would leave zero active, non-break-glass human system admins. It
refuses service principals
(``kind != human``; ADR 058 makes them structurally unable to hold the flag) and
the demo user (positively identified by the configured demo email or membership
in the demo organisation — the boot seed forces the demo account back to a
non-admin viewer every run), is idempotent (an account already carrying the flag
is reported and NOT re-audited), and refuses an unknown email with exit code 1.

Residual token window (stated in the reset-password help): the reset and
token-family blacklist kill refresh/rotation immediately, but a stolen
access JWT stays valid until it expires — same as the admin reset route.

Read-only guarantee: ``users list`` never creates side-effect files —
it needs state.json + secrets.json to READ the bundled credentials and
fails loudly (``LauncherConfigError``) when secrets.json is absent,
instead of ``load_or_create`` which would GENERATE fresh credentials.

IMPORT HYGIENE: module scope is click + stdlib only (the console-script
import graph loads this module before any command runs — settings/engine
imports happen lazily inside the commands). Passwords are never echoed
back in full anywhere in the output; exit codes are 0 success, 1 failure.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Coroutine
from datetime import datetime
from pathlib import Path
from typing import Any

import click
from sqlalchemy import select
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker, create_async_engine

from farna.launcher.state import STATE_FILENAME

_log = logging.getLogger(__name__)

ListRow = tuple[str, str, str, str, str, str]


class UserCliError(Exception):
    """A user-facing CLI failure (exit code 1 via ``ClickException``)."""


# ---------------------------------------------------------------------------
# DB-URL resolution
# ---------------------------------------------------------------------------


def _launcher_inputs_readonly(data_dir: Path) -> tuple[Any, Any]:
    """Read (state.json, secrets.json) WITHOUT creating anything.

    ``load_or_create`` generates a whole fresh credential set when
    secrets.json is absent — a write side effect ``users list`` can never
    make (and, with a freshly-generated password that cannot match the
    running bundled Postgres, a composed URL that could never connect).
    """
    from farna.launcher.config_source import LauncherConfigError
    from farna.launcher.secrets_file import SECRETS_FILENAME, SecretsFileError, _parse
    from farna.launcher.state import load_state

    state_path = data_dir / STATE_FILENAME
    secrets_path = data_dir / SECRETS_FILENAME
    if not state_path.exists():
        raise LauncherConfigError(f"no state.json at {state_path} — the data dir is not bootstrapped")
    if not secrets_path.exists():
        raise LauncherConfigError(f"no secrets.json at {secrets_path} — the data dir is not bootstrapped")
    try:
        secrets = _parse(secrets_path.read_bytes())
    except (OSError, SecretsFileError) as exc:
        raise LauncherConfigError(f"secrets file unreadable: {exc}") from exc
    try:
        return load_state(state_path, secrets.state_hmac_key), secrets
    except Exception as exc:  # StateIntegrityError / StateVersionError
        raise LauncherConfigError(f"launcher state unreadable: {exc}") from exc


def _launcher_url_for(data_dir: Path, *, readonly: bool = False) -> str:
    from farna.launcher.config_source import compose_config, load_launcher_config_inputs

    try:
        if readonly:
            state, secrets = _launcher_inputs_readonly(data_dir)
        else:
            state, secrets = load_launcher_config_inputs(data_dir)
        url = compose_config(state, secrets)["DATABASE_URL"]
    except Exception as exc:  # LauncherConfigError / StateIntegrityError / HMAC failures
        raise click.ClickException(f"launcher data dir unreadable: {exc}") from exc
    if not url:
        raise click.ClickException(f"no DATABASE_URL composed from state.json in {data_dir}")
    return url


def _settings_url() -> str:
    from farna.settings import get_settings

    try:
        url = get_settings().database_url
    except Exception as exc:
        raise click.ClickException(f"settings unavailable: {exc}") from exc
    if not url:
        raise click.ClickException("no DATABASE_URL configured (env / config.env)")
    return url


def _resolve_database_url(data_dir: Path | None, *, readonly: bool = False) -> str:
    """Resolve the DB URL: launcher state.json first, then DATABASE_URL/Settings.

    ``readonly=True`` (``users list``) reads the launcher secrets file
    load-only — a missing secrets.json is a loud refusal, never a
    credential-generation side effect.
    """
    if data_dir is not None:
        state_path = data_dir / STATE_FILENAME
        if not state_path.exists():
            raise click.ClickException(f"no state.json at {state_path} — pass a bootstrapped data dir, or omit --data-dir and rely on DATABASE_URL")
        return _launcher_url_for(data_dir, readonly=readonly)
    try:
        from farna.launcher.entry import default_data_dir

        bundled = default_data_dir()
    except Exception:
        return _settings_url()
    if (bundled / STATE_FILENAME).exists():
        return _launcher_url_for(bundled, readonly=readonly)
    return _settings_url()


# ---------------------------------------------------------------------------
# FARNA_CONTROL_USERS guard
# ---------------------------------------------------------------------------


def _guard_modulo_users(force: bool) -> None:
    """Refuse writes when FARNA_CONTROL_USERS is set, unless --force is given."""
    from farna.settings import get_settings

    try:
        users = get_settings().users
    except Exception:
        users = ""
    if not users:
        return
    message = (
        "WARNING: FARNA_CONTROL_USERS is set — the boot seeder re-applies its entries on every boot, "
        "but ONLY for accounts whose stored hash is missing or already non-bcrypt (plaintext). "
        "A bcrypt hash written by this CLI is NOT reverted, and accounts not listed in FARNA_CONTROL_USERS are never touched."
    )
    if force:
        click.echo(f"{message} Proceeding (--force).", err=True)
        return
    raise click.ClickException(f"{message} Pass --force to proceed anyway.")


# ---------------------------------------------------------------------------
# Password handling
# ---------------------------------------------------------------------------


def _resolved_password(password_option: str | None) -> str:
    """``--password`` value, or a hidden double prompt."""
    if password_option is not None:
        return password_option
    return click.prompt("Password", hide_input=True, confirmation_prompt=True)


def _validate_password_strength(password: str) -> None:
    """Same entropy gate the change-password API route enforces."""
    from farna.auth.passwords import validate_password_strength

    try:
        validate_password_strength(password)
    except ValueError as exc:
        raise click.ClickException(str(exc)) from None


# ---------------------------------------------------------------------------
# Async core (one command = one lazy engine, disposed before exit)
# ---------------------------------------------------------------------------


def _engine_and_factory(url: str) -> tuple[AsyncEngine, async_sessionmaker[AsyncSession]]:
    from farna.db.url_utils import split_engine_sslmode

    # FAR-1440: the resolved URL preserves the operator's ``sslmode``; translate
    # it to asyncpg's ``ssl`` connect arg so a TLS deployment does not raise
    # TypeError at first connect.
    engine_url, ssl_arg = split_engine_sslmode(url)
    connect_args: dict[str, Any] = {"ssl": ssl_arg} if ssl_arg is not None else {}
    engine = create_async_engine(engine_url, connect_args=connect_args)
    return engine, async_sessionmaker(engine, expire_on_commit=False)


async def _first_org(session: AsyncSession) -> Any:
    """The oldest live TENANT organisation, or a loud refusal when none exists.

    Sentinel orgs (the orphan / registry rows the baseline migration seeds)
    are never returned (FAR-2581). Read-only callers use this; ``users add``
    uses :func:`_tenant_org_for_new_user`, which creates the default org.
    """
    from farna.db.seed import first_tenant_organisation

    org = await first_tenant_organisation(session)
    if org is None:
        raise UserCliError("no organisation exists in this database — run 'farna-control start' once to bootstrap")
    return org


async def _tenant_org_for_new_user(session: AsyncSession) -> Any:
    """The org a new user joins: the oldest tenant org, created if none exists.

    The same helper the API boot uses (``ensure_default_organisation``), so a
    first admin created before (or racing) the API's own default-org seed
    lands in "Default Organisation", never the orphan org (FAR-2581).
    """
    from farna.db.seed import ensure_default_organisation

    org, _created = await ensure_default_organisation(session)
    return org


async def _add_user(url: str, email: str, password: str, as_admin: bool) -> str:
    """Create the user via the promoted boot-seeder path; --admin fixes the role.

    The role REPORTED is the membership role actually stored after seeding —
    the seeder special-cases admin/admin@farna.dev to admin even without
    ``--admin`` (and makes the FIRST human on an empty install admin +
    system admin regardless of email, FAR-348), so the flag alone must never
    decide the printed role.

    FAR-1574: ``--admin`` is a SECOND privilege grant — it escalates the
    membership ``seed_modulo_user`` just created, after the seeder returns.
    That escalation records itself on the org's audit chain
    (``user_admin_escalated``, SYSTEM actor, ``actor_source=
    cli_admin_escalation``); the credential + initial membership stay covered
    by the seeder's own ``user_seeded`` event. When the seeder ALREADY
    granted admin (the literal-admin-address special case, or the first human
    account on an empty install) nothing is escalated, so nothing extra is
    recorded — a privilege grant is never double-recorded.
    """
    from farna.db.models.account import Account
    from farna.db.models.org_membership import OrgMembership
    from farna.db.rls import set_rls_org
    from farna.db.seed import append_user_grant_audit, seed_modulo_user

    engine, maker = _engine_and_factory(url)
    try:
        async with maker() as session, session.begin():
            existing = (await session.execute(select(Account).where(Account.email == email))).scalar_one_or_none()
            if existing is not None:
                raise UserCliError(f"user {email} already exists — nothing changed")
            org = await _tenant_org_for_new_user(session)
            # Bind the seeding org before the membership insert/read: the CLI
            # runs as the non-BYPASSRLS app role with no request context, and
            # ``org_memberships`` no longer carries a fail-open NULL arm (ADR 070
            # §2, migration 0367). Mirrors the boot seeder; without it the
            # membership INSERT fails RLS WITH CHECK and the follow-up SELECT
            # sees no row.
            await set_rls_org(session, org.id)
            await seed_modulo_user(session, org, f"{email}:{password}")
            account = (await session.execute(select(Account).where(Account.email == email))).scalar_one()
            membership = (
                await session.execute(
                    select(OrgMembership).where(
                        OrgMembership.account_id == account.id,
                        OrgMembership.organisation_id == org.id,
                    )
                )
            ).scalar_one_or_none()
            if membership is None:
                raise UserCliError(f"membership for {email} missing after creation")
            if as_admin and membership.role != "admin":
                previous_role = membership.role
                membership.role = "admin"
                await append_user_grant_audit(
                    session,
                    org_id=org.id,
                    event_type="user_admin_escalated",
                    account_id=account.id,
                    actor_source="cli_admin_escalation",
                    log_key="cli.users.admin_escalation_audit_failed",
                    payload={
                        "summary": (f"User {email} escalated from {previous_role} to admin in organisation '{org.name}' by 'farna-control users add --admin'"),
                        "email": email,
                        "role": "admin",
                        "previous_role": previous_role,
                    },
                )
            return f"Created user {email} ({membership.role} in organisation '{org.name}')"
    finally:
        await engine.dispose()


async def _reset_password(url: str, email: str, password: str) -> str:
    """Reset the hash with the auth machinery and sign out active sessions.

    Break-glass accounts are refused (the admin reset route refuses too):
    overwriting their password_hash breaks the break-glass CAS and silently
    orphans the last-resort recovery credential.
    """
    from farna.auth.passwords import hash_password
    from farna.db.crud.token_family import blacklist_family, list_families_for_account
    from farna.db.models.account import Account
    from farna.db.rls import bootstrap_read

    engine, maker = _engine_and_factory(url)
    try:
        async with maker() as session, session.begin():
            account = (await session.execute(select(Account).where(Account.email == email))).scalar_one_or_none()
            if account is None:
                raise UserCliError(f"no user with email {email} in this database — try 'farna-control users list'")
            # Strict boolean compare (the admin route compares the same way):
            # a break-glass account must never have its hash overwritten.
            if account.is_break_glass is True:
                raise UserCliError(f"{email} is a break-glass account — password reset refused (the admin route refuses too): overwriting its hash breaks the break-glass CAS and orphans the last-resort recovery credential.")
            account.password_hash = hash_password(password)
            # Revoke EVERY family of the account, across every org (the CLI has
            # no org context at all). Pinned to ``account_id`` under the explicit
            # pre-auth bootstrap grant (ADR 070 §2, migration 0367).
            async with bootstrap_read(session):
                families = await list_families_for_account(session, account.id)
                for family in families:
                    await blacklist_family(session, family.family_id, account.id)
            signed_out = len(families)
    finally:
        await engine.dispose()
    return f"Password reset for {email}; {signed_out} active session(s) were signed out."


async def _is_demo_user(session: AsyncSession, account: Any) -> bool:
    """Positively identify the demo account so ``grant-system-admin`` can refuse it.

    The demo seed (``farna.db.seed_demo``) identifies its account two ways, and
    both are reachable from the CLI, so this is a positive identification rather
    than a guess:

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
            # A settings/config read failure must not disable the demo guard:
            # log it so it is observable, then fall through to the demo-org
            # membership marker (which needs no settings).
            _log.warning("cli.users.demo_config_read_failed", exc_info=True)
            config = None
        if config is not None and email == config[0]:
            return True

    demo_org_id = (await session.execute(select(Organisation.id).where(Organisation.slug == DEMO_ORG_SLUG))).scalar_one_or_none()
    if demo_org_id is None:
        return False
    # ``org_memberships`` is RLS-scoped; bind the demo org before the read.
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


async def _grant_system_admin(url: str, email: str) -> str:
    """Grant the instance-wide system-admin flag to an existing human account.

    The supported recovery path for an install with no system admin (FAR-3079):
    FAR-348 grants the flag to the first human account going forward but never
    backfills pre-existing installs. Grant-only — this CLI command has no
    revoke counterpart; revoking runs through the in-product REST route
    ``PUT /api/v1/admin/users/{user_id}/system-admin``, which
    refuses a revoke that would leave zero active, non-break-glass human
    system admins.

    Refuses (exit code 1) an unknown email, a service principal and the demo
    user. Idempotent: an account that already carries the flag is reported and
    NOT re-audited. A real grant appends exactly one ``user_system_admin_granted``
    event (SYSTEM actor, ``actor_source=cli_system_admin_grant``) through the
    shared ``append_user_grant_audit`` helper in the SAME transaction. A failed
    APPEND is fail-open with a loud log, exactly like ``users add --admin``, so
    an audit-store problem never blocks an otherwise valid grant. A MISSING
    tenant organisation is a separate precondition — there is no chain to attach
    the grant to — and is refused loudly rather than granting unaudited.
    """
    from farna.db.models.account import KIND_HUMAN, Account
    from farna.db.seed import append_user_grant_audit, first_tenant_organisation

    engine, maker = _engine_and_factory(url)
    try:
        async with maker() as session, session.begin():
            account = (await session.execute(select(Account).where(Account.email == email))).scalar_one_or_none()
            if account is None:
                raise UserCliError(f"no user with email {email} in this database — try 'farna-control users list'")
            if account.kind != KIND_HUMAN:
                raise UserCliError(f"{email} is a {account.kind} account — a service principal can never hold system admin (ADR 058); refusing")
            if await _is_demo_user(session, account):
                raise UserCliError(f"{email} is the demo user — the demo account is forced back to a non-admin viewer on every boot, so granting it system admin is refused")
            if account.is_system_admin is True:
                return f"{email} is already a system admin — nothing changed"
            account.is_system_admin = True
            org = await first_tenant_organisation(session)
            if org is None:
                raise UserCliError("no organisation exists in this database — cannot record the system-admin grant on an audit chain; run 'farna-control start' once to bootstrap")
            await append_user_grant_audit(
                session,
                org_id=org.id,
                event_type="user_system_admin_granted",
                account_id=account.id,
                actor_source="cli_system_admin_grant",
                log_key="cli.users.system_admin_grant_audit_failed",
                payload={
                    "summary": f"User {email} granted system admin by 'farna-control users grant-system-admin'",
                    "email": email,
                    "is_system_admin": True,
                },
            )
            return f"Granted system admin to {email}"
    finally:
        await engine.dispose()


async def _list_rows(url: str) -> tuple[list[ListRow], str]:
    """Email / display-name / admin / system-admin / last-login / org rows for the primary org.

    The role column is relative to the primary org ONLY, so every row names
    its org (or explicitly annotates that the account has no active
    membership in it) — on multi-org installs an unannotated "no" would be
    misleading. The ``system_admin`` column is the instance-wide flag
    (independent of org membership), shown so an operator can see the state
    ``grant-system-admin`` (FAR-3079) sets. A service account has a NULL
    ``email`` (ADR 058); it is rendered as an empty cell rather than crashing
    the table.
    """
    from farna.db.models.account import Account
    from farna.db.models.org_membership import OrgMembership
    from farna.db.rls import set_rls_org

    engine, maker = _engine_and_factory(url)
    try:
        async with maker() as session:
            org = await _first_org(session)
            # Bind the org before the membership read: the CLI runs as the
            # non-BYPASSRLS app role with no request context, and
            # ``org_memberships`` no longer carries a fail-open NULL arm (ADR 070
            # §2, migration 0367). Without it every account reads as having no
            # membership in the org.
            await set_rls_org(session, org.id)
            pairs = (
                await session.execute(
                    select(Account, OrgMembership.role)
                    .outerjoin(
                        OrgMembership,
                        (OrgMembership.account_id == Account.id) & (OrgMembership.organisation_id == org.id) & (OrgMembership.deactivated_at.is_(None)),
                    )
                    .order_by(Account.email)
                )
            ).all()
            rows = [
                (
                    account.email or "",
                    account.display_name,
                    "yes" if role == "admin" else "no",
                    "yes" if account.is_system_admin else "no",
                    _format_last_login(account.last_login),
                    org.name if role is not None else f"no membership in {org.name}",
                )
                for account, role in pairs
            ]
            return rows, org.name
    finally:
        await engine.dispose()


def _format_last_login(value: Any) -> str:
    if not isinstance(value, datetime):
        return "never"
    return value.strftime("%Y-%m-%d %H:%M")


def _print_rows(rows: list[ListRow], org_name: str) -> None:
    if not rows:
        click.echo(f"no members found in organisation '{org_name}'")
        return
    headers: tuple[str, ...] = ("email", "display_name", "admin", "system_admin", "last_login", "org")
    widths = [len(header) for header in headers]
    for row in rows:
        for index, value in enumerate(row):
            widths[index] = max(widths[index], len(value))
    click.echo("  ".join(header.ljust(widths[i]) for i, header in enumerate(headers)))
    click.echo("  ".join("-" * width for width in widths))
    for row in rows:
        click.echo("  ".join(value.ljust(widths[i]) for i, value in enumerate(row)))


# ---------------------------------------------------------------------------
# Command plumbing
# ---------------------------------------------------------------------------


def _run_db_command(coroutine: Coroutine[Any, Any, str]) -> str:
    """Run one DB coroutine; render failure classes as exit code 1."""
    try:
        return asyncio.run(coroutine)
    except UserCliError as exc:
        raise click.ClickException(str(exc)) from None
    except SQLAlchemyError as exc:
        raise click.ClickException(f"database error: {exc}") from exc


@click.group("users")
def users() -> None:
    """Manage local users against the single-install app database."""


@users.command("add")
@click.argument("email")
@click.option("--admin", is_flag=True, default=False, help="Grant the admin role in the primary org.")
@click.option("--password", "password_option", default=None, help="Password (prompted, hidden, when omitted).")
@click.option("--force", is_flag=True, default=False, help="Proceed despite FARNA_CONTROL_USERS being set.")
@click.option("--data-dir", type=click.Path(file_okay=False, path_type=Path), default=None)
def add(email: str, admin: bool, force: bool, password_option: str | None, data_dir: Path | None) -> None:
    """Create a local user with the same creation path the boot seeder uses."""
    _guard_modulo_users(force)
    password = _resolved_password(password_option)
    _validate_password_strength(password)
    # The seeder stores a "$2"-prefixed password part VERBATIM as a
    # pre-computed bcrypt hash — an account that could never log in. Refuse
    # before seeding instead.
    if password.startswith("$2"):
        raise click.ClickException("password must not start with '$2' — the seeder stores that prefix verbatim as a pre-computed bcrypt hash, which would create an account that can never log in")
    url = _resolve_database_url(data_dir)
    click.echo(_run_db_command(_add_user(url, email, password, admin)))


@users.command("reset-password")
@click.argument("email")
@click.option("--password", "password_option", default=None, help="Password (prompted, hidden, when omitted).")
@click.option("--force", is_flag=True, default=False, help="Proceed despite FARNA_CONTROL_USERS being set.")
@click.option("--data-dir", type=click.Path(file_okay=False, path_type=Path), default=None)
def reset_password(email: str, force: bool, password_option: str | None, data_dir: Path | None) -> None:
    """Reset a user's password hash and sign out their active sessions.

    Residual access-token window: the reset and the token-family blacklist
    kill refresh/rotation immediately, but a stolen access JWT stays valid
    until it expires — same as the admin reset route.
    """
    _guard_modulo_users(force)
    password = _resolved_password(password_option)
    _validate_password_strength(password)
    url = _resolve_database_url(data_dir)
    click.echo(_run_db_command(_reset_password(url, email, password)))


@users.command("grant-system-admin")
@click.argument("email")
@click.option("--force", is_flag=True, default=False, help="Proceed despite FARNA_CONTROL_USERS being set.")
@click.option("--data-dir", type=click.Path(file_okay=False, path_type=Path), default=None)
def grant_system_admin(email: str, force: bool, data_dir: Path | None) -> None:
    """Grant the instance-wide system-admin flag to an existing human account.

    The supported recovery path for an install that has no system admin
    (FAR-348 only backfills installs created after it). This CLI command is
    grant-only: there is no CLI revoke command. Revoking is the in-product REST
    route ``PUT /api/v1/admin/users/{user_id}/system-admin``, which refuses a
    revoke that would leave zero active, non-break-glass human system
    admins. Refuses service accounts, the demo user and an unknown email;
    idempotent (re-running on an existing system admin reports it and records
    nothing new).
    """
    _guard_modulo_users(force)
    url = _resolve_database_url(data_dir)
    click.echo(_run_db_command(_grant_system_admin(url, email)))


@users.command("list")
@click.option("--data-dir", type=click.Path(file_okay=False, path_type=Path), default=None)
def list_cmd(data_dir: Path | None) -> None:
    """List local users (email, admin flag, system-admin flag, last login) — read-only."""
    url = _resolve_database_url(data_dir, readonly=True)
    try:
        rows, org_name = asyncio.run(_list_rows(url))
    except UserCliError as exc:
        raise click.ClickException(str(exc)) from None
    except SQLAlchemyError as exc:
        raise click.ClickException(f"database error: {exc}") from exc
    _print_rows(rows, org_name)
