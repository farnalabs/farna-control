"""Unit tests for the ``farna-control users`` CLI command group (FAR-680).

Exercises add / list / reset-password end-to-end against a hermetic
file-backed SQLite database (aiosqlite) — the same DB-direct style as
tests/unit/db/test_seed.py — through the real command resolution path
(Settings DATABASE_URL). Locks:

* creation reuses the promoted boot-seeder path (bcrypt hashes, membership),
* ``--admin`` grants the admin role in the primary organisation,
* the ``--admin`` escalation is recorded on the org audit chain as its own
  event (``user_admin_escalated``, SYSTEM actor, ``actor_source=
  cli_admin_escalation``) without duplicating the seeder's ``user_seeded``
  record, and an audit failure never blocks the grant (FAR-1574),
* the REPORTED role is the membership role actually stored (the seeder
  special-cases admin/admin@modulo.run to admin even without ``--admin``),
* duplicate-user refusal and unknown-user reset failure (exit code 1),
* passwords starting ``$2`` are refused before seeding (the seeder stores
  that prefix verbatim as a pre-computed bcrypt hash — an account that
  could never log in),
* break-glass accounts are refused for reset-password (admin-route
  parity — overwriting the hash breaks the break-glass CAS),
* FARNA_CONTROL_USERS guard: loud refusal without ``--force``, warning + proceed
  with it,
* reset-password signs out active sessions via the token-family helpers,
* launcher precedence: a state.json in the launcher data dir beats
  DATABASE_URL, and the tests NEVER touch a real launcher DB (the
  launcher default data dir is redirected to a bare tmp dir for every
  test — no state.json → the Settings path is used),
* ``users list`` is read-only: a launcher data dir missing secrets.json is
  a loud refusal with NO credential generation (no secrets.json written),
* passwords never appear in the command output.
"""

import asyncio
import json
import uuid
from collections.abc import Awaitable, Callable, Iterator
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, TypeVar
from unittest.mock import AsyncMock, MagicMock

import pytest
from click.testing import CliRunner
from sqlalchemy import select

import farna.cli.main as cli_main
import farna.cli.users as users_module
import farna.launcher.entry as launcher_entry_module
import farna.settings as settings_module
from farna.launcher.config_source import LauncherConfigError
from farna.launcher.state import STATE_FILENAME
from farna.settings import get_settings

PASSWORD = "Sup3r-Secret!Pass"
NEW_PASSWORD = "N3w-Secret!Pass"

T = TypeVar("T")


@pytest.fixture
def db_url(tmp_path: Path) -> str:
    return f"sqlite+aiosqlite:///{tmp_path / 'users.db'}"


@pytest.fixture(autouse=True)
def isolated_launcher_root(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[Path]:
    """Redirect the launcher default data dir to a bare tmp dir for every test.

    Without this the CLI resolves launcher-first: on any machine with
    ``~/.local/share/modulo/data/state.json`` the add/reset tests would
    create rows in the REAL bundled database. A bare dir has no state.json,
    so ``_resolve_database_url`` deterministically falls through to the
    Settings path.
    """
    root = tmp_path / "launcher-root"
    root.mkdir()
    monkeypatch.setattr(launcher_entry_module, "default_data_dir", lambda: root)
    return root


@pytest.fixture(autouse=True)
def db_env(db_url: str, monkeypatch: pytest.MonkeyPatch) -> Iterator[str]:
    """Point Settings' DATABASE_URL at the hermetic SQLite file for every test.

    SQLite is test-only (ADR 068) and the Settings guard inspects the DSN, so
    both halves of the escape hatch are set here — the URL alone is refused.
    """
    monkeypatch.setenv("DATABASE_URL", db_url)
    monkeypatch.setenv("FARNA_CONTROL_DB", "sqlite")
    monkeypatch.setenv("FARNA_CONTROL_ALLOW_SQLITE", "1")
    get_settings.cache_clear()
    yield db_url
    settings_module._pinned_env_file = None
    settings_module._first_boot_guard = None
    get_settings.cache_clear()


def _hermetic_tables() -> list[Any]:
    """The four needed tables as HERMETIC COPIES with integer boolean defaults.

    sqlite renders the Account model's string server_defaults literally
    (``DEFAULT 'false'`` → stored TEXT), and SQLAlchemy's str-to-boolean
    result processing reads TEXT 'false' back as Python True — which would
    make every CLI-created account look break-glass. Integer defaults
    (0/1) round-trip through sqlite correctly, keeping the harness faithful
    to Postgres-native booleans. The real metadata is never mutated.
    """
    import sqlalchemy as sa

    from farna.db.models.base import Base

    wanted = {"accounts", "organisations", "org_memberships", "token_families"}
    hermetic = sa.MetaData()
    tables = []
    for table in Base.metadata.sorted_tables:
        if table.name not in wanted:
            continue
        copy = table.to_metadata(hermetic)
        if table.name == "accounts":
            for column_name, integer_default in (
                ("active", "1"),
                ("must_change_password", "0"),
                ("is_system_admin", "0"),
                ("is_break_glass", "0"),
            ):
                copy.c[column_name].server_default = sa.DefaultClause(sa.text(integer_default))
        tables.append(copy)
    return tables


async def _setup_tables_and_org(db_url: str) -> None:
    import sqlalchemy as sa

    from farna.db.models.organisation import Organisation

    tables = _hermetic_tables()
    engine = create_engine_for(db_url)
    try:
        async with engine.begin() as conn:
            await conn.run_sync(lambda sync_conn: sa.MetaData().create_all(sync_conn, tables=tables))
            await conn.exec_driver_sql("PRAGMA foreign_keys = OFF")
        maker = async_session_maker(engine)
        async with maker() as session, session.begin():
            session.add(Organisation(name="Primary", slug="primary"))
    finally:
        await engine.dispose()


async def _setup_tables_and_account_no_org(db_url: str, email: str) -> None:
    """Tables + a human account, with NO tenant organisation.

    Exercises the ``grant-system-admin`` no-organisation precondition: there is
    no chain to append the grant to, so the command must refuse and roll the
    flag back.
    """
    import sqlalchemy as sa

    from farna.db.models.account import KIND_HUMAN, Account

    tables = _hermetic_tables()
    engine = create_engine_for(db_url)
    try:
        async with engine.begin() as conn:
            await conn.run_sync(lambda sync_conn: sa.MetaData().create_all(sync_conn, tables=tables))
            await conn.exec_driver_sql("PRAGMA foreign_keys = OFF")
        maker = async_session_maker(engine)
        async with maker() as session, session.begin():
            session.add(
                Account(
                    email=email,
                    display_name=email.split("@", maxsplit=1)[0],
                    password_hash="x",
                    auth_provider="local",
                    kind=KIND_HUMAN,
                )
            )
    finally:
        await engine.dispose()


async def _seed_sentinel_human(db_url: str) -> None:
    """Insert one pre-existing HUMAN account so the next add is "subsequent".

    FAR-348 makes the FIRST human on an install the system admin, so a test
    that exercises normal (subsequent) user creation needs at least one human
    already present. This sentinel needs no membership: the first-human count
    is over the ``accounts`` table (humans only), not org memberships.
    """
    from farna.db.models.account import KIND_HUMAN, Account

    engine = create_engine_for(db_url)
    try:
        maker = async_session_maker(engine)
        async with maker() as session, session.begin():
            session.add(
                Account(
                    email="seed@example.com",
                    display_name="Seed",
                    password_hash="x",
                    auth_provider="local",
                    kind=KIND_HUMAN,
                )
            )
    finally:
        await engine.dispose()


def create_engine_for(db_url: str):
    from sqlalchemy.ext.asyncio import create_async_engine

    return create_async_engine(db_url)


def async_session_maker(engine: Any):
    from sqlalchemy.ext.asyncio import async_sessionmaker

    return async_sessionmaker(engine, expire_on_commit=False)


def run_db[T](coroutine_factory: Callable[[], Awaitable[T]]) -> T:
    """Run a DB coroutine to completion with a private event loop."""
    test_loop = asyncio.new_event_loop()
    try:
        outcome = test_loop.run_until_complete(coroutine_factory())
    finally:
        test_loop.close()
    return outcome


@pytest.fixture
def org_only_db(db_url: str) -> str:
    """Tables + the primary organisation, with NO human accounts.

    This is a genuinely empty install: the next ``users add`` is the FIRST
    human and (FAR-348) becomes the system admin.
    """
    run_db(lambda: _setup_tables_and_org(db_url))
    return db_url


@pytest.fixture
def seeded_db(org_only_db: str) -> str:
    """Tables + the primary org + one pre-existing human account (FAR-348).

    A sentinel human is seeded so every existing test here keeps exercising
    "a SUBSEQUENT user" — the legacy role rule and the ``--admin`` escalation
    stay meaningful. Use ``org_only_db`` for first-human behaviour.
    """
    run_db(lambda: _seed_sentinel_human(org_only_db))
    return org_only_db


def test_first_org_without_an_organisation_refuses() -> None:
    """An empty database names the fix instead of returning no org."""
    session = MagicMock()
    result = MagicMock()
    result.scalar_one_or_none.return_value = None
    session.execute = AsyncMock(return_value=result)
    with pytest.raises(users_module.UserCliError, match="no organisation exists"):
        run_db(lambda: users_module._first_org(session))


async def _fetch_account(db_url: str, email: str) -> Any:
    from farna.db.models.account import Account

    engine = create_engine_for(db_url)
    try:
        maker = async_session_maker(engine)
        async with maker() as session:
            return (await session.execute(select(Account).where(Account.email == email))).scalar_one()
    finally:
        await engine.dispose()


def _invoke(*args: str, input: str | None = None):
    return CliRunner().invoke(cli_main.cli, ["users", *args], input=input)


class TestUsersAdd:
    def test_add_creates_user_through_boot_seeder_path(self, seeded_db: str) -> None:
        from farna.auth.passwords import verify_password

        result = _invoke("add", "ops@example.com", "--password", PASSWORD)
        assert result.exit_code == 0, result.output
        assert "Created user ops@example.com (runner in organisation 'Primary')" in result.output
        assert PASSWORD not in result.output

        def read() -> Any:
            async def go() -> Any:
                from farna.db.models.account import Account
                from farna.db.models.org_membership import OrgMembership

                engine = create_engine_for(seeded_db)
                try:
                    maker = async_session_maker(engine)
                    async with maker() as session:
                        account = (await session.execute(select(Account).where(Account.email == "ops@example.com"))).scalar_one()
                        membership = (await session.execute(select(OrgMembership).where(OrgMembership.account_id == account.id))).scalar_one()
                        return membership.role, verify_password(PASSWORD, account.password_hash)
                finally:
                    await engine.dispose()

            return go()

        role, verified = run_db(read)
        assert role == "runner"
        assert verified is True

    def test_add_admin_grants_admin_role(self, seeded_db: str) -> None:
        from farna.db.models.org_membership import OrgMembership

        result = _invoke("add", "chief@example.com", "--admin", "--password", PASSWORD)
        assert result.exit_code == 0, result.output
        assert "Created user chief@example.com (admin in organisation 'Primary')" in result.output

        account = run_db(lambda: _fetch_account(seeded_db, "chief@example.com"))
        membership = run_db(lambda: _org_membership(seeded_db, account.id, OrgMembership))
        assert membership.role == "admin"

    def test_add_prompts_for_password_when_omitted(self, seeded_db: str) -> None:
        prompt_input = f"{PASSWORD}\n{PASSWORD}\n"
        result = _invoke("add", "prompted@example.com", input=prompt_input)
        assert result.exit_code == 0, result.output
        assert "Created user prompted@example.com (runner in organisation 'Primary')" in result.output
        assert PASSWORD not in result.output

    def test_add_refuses_existing_user(self, seeded_db: str) -> None:
        first = _invoke("add", "dup@example.com", "--password", PASSWORD)
        assert first.exit_code == 0, first.output
        second = _invoke("add", "dup@example.com", "--password", PASSWORD)
        assert second.exit_code == 1
        assert "already exists" in second.output

    def test_add_rejects_weak_password(self, seeded_db: str) -> None:
        result = _invoke("add", "weak@example.com", "--password", "12345678")
        assert result.exit_code == 1
        assert "too weak" in result.output.lower()

    def test_add_refuses_bcrypt_hash_password(self, seeded_db: str) -> None:
        bcrypt_shaped = "$2b$12$" + "a" * 51
        result = _invoke("add", "hashy@example.com", "--password", bcrypt_shaped)
        assert result.exit_code == 1
        assert "$2" in result.output
        assert "never log in" in result.output
        # nothing was seeded
        assert _account_exists(seeded_db, "hashy@example.com") is False

    def test_add_reports_the_actually_stored_role_for_seeder_admin_special_case(self, seeded_db: str) -> None:
        # The seeder special-cases admin/admin@modulo.run to admin WITHOUT
        # --admin — the printed role must come from the stored membership.
        result = _invoke("add", "admin@modulo.run", "--password", PASSWORD)
        assert result.exit_code == 0, result.output
        assert "Created user admin@modulo.run (admin in organisation 'Primary')" in result.output
        assert _account_role(seeded_db, "admin@modulo.run") == "admin"


class TestUsersAddFirstHuman:
    """FAR-348: the FIRST human account on an empty install is the system admin."""

    def test_first_human_with_admin_flag_is_admin_and_system_admin(self, org_only_db: str) -> None:
        result = _invoke("add", "owner@example.com", "--admin", "--password", PASSWORD)
        assert result.exit_code == 0, result.output
        assert "Created user owner@example.com (admin in organisation 'Primary')" in result.output

        account = run_db(lambda: _fetch_account(org_only_db, "owner@example.com"))
        assert account.is_system_admin is True
        assert _account_role(org_only_db, "owner@example.com") == "admin"

    def test_first_human_needs_no_admin_flag(self, org_only_db: str) -> None:
        """The grant comes from "first human", not the ``--admin`` flag/email."""
        result = _invoke("add", "operator@example.com", "--password", PASSWORD)
        assert result.exit_code == 0, result.output
        assert "Created user operator@example.com (admin in organisation 'Primary')" in result.output

        account = run_db(lambda: _fetch_account(org_only_db, "operator@example.com"))
        assert account.is_system_admin is True
        assert _account_role(org_only_db, "operator@example.com") == "admin"

    def test_second_human_is_never_auto_promoted_to_system_admin(self, org_only_db: str) -> None:
        assert _invoke("add", "owner@example.com", "--password", PASSWORD).exit_code == 0
        assert _invoke("add", "second@example.com", "--admin", "--password", PASSWORD).exit_code == 0

        first = run_db(lambda: _fetch_account(org_only_db, "owner@example.com"))
        second = run_db(lambda: _fetch_account(org_only_db, "second@example.com"))
        assert first.is_system_admin is True
        assert second.is_system_admin is False
        assert _account_role(org_only_db, "second@example.com") == "admin"


class TestUsersAddAdminEscalationAudit:
    """FAR-1574: ``users add --admin`` escalates the seeded membership AFTER
    the seeder returns — that privilege grant must leave a durable record of
    its own, without double-recording what ``user_seeded`` already covers."""

    @pytest.fixture
    def audit_append_spy(self, monkeypatch: pytest.MonkeyPatch) -> Any:
        """Intercept the shared in-transaction audit append.

        The hermetic harness below creates only four tables, so the real
        append would fail-open on a missing ``audit_events``; spying here
        asserts the WIRING (event type, actor, payload) directly — the same
        seam the seeder's own audit tests use.
        """
        spy = AsyncMock(return_value=MagicMock())
        monkeypatch.setattr("farna.core.audit_logger.append_audit_event", spy)
        return spy

    def _event_types(self, spy: Any) -> list[str]:
        return [call.kwargs["event_type"] for call in spy.await_args_list]

    def test_add_admin_records_the_escalation_separately_from_the_seed(self, seeded_db: str, audit_append_spy: Any) -> None:
        result = _invoke("add", "chief@example.com", "--admin", "--password", PASSWORD)
        assert result.exit_code == 0, result.output

        # Two events: the seed's own record, then the escalation.
        assert self._event_types(audit_append_spy) == ["user_seeded", "user_admin_escalated"]

        escalation = audit_append_spy.await_args_list[1].kwargs
        assert escalation["actor_user_id"] is None
        assert escalation["resource_type"] == "user"
        assert escalation["resource_id"] is not None
        payload = escalation["payload_json"]
        assert payload["actor"] == "system"
        assert payload["actor_source"] == "cli_admin_escalation"
        assert payload["email"] == "chief@example.com"
        assert payload["role"] == "admin"
        assert payload["previous_role"] == "runner"
        assert "escalated from runner to admin" in payload["summary"]
        assert _account_role(seeded_db, "chief@example.com") == "admin"

    def test_add_without_admin_records_no_escalation(self, seeded_db: str, audit_append_spy: Any) -> None:
        result = _invoke("add", "ops@example.com", "--password", PASSWORD)
        assert result.exit_code == 0, result.output

        # Only the seeder's record — no privilege was granted by the CLI.
        assert self._event_types(audit_append_spy) == ["user_seeded"]

    def test_add_admin_never_double_records_the_seeder_admin_special_case(self, seeded_db: str, audit_append_spy: Any) -> None:
        # The seeder already grants admin for admin@modulo.run, so --admin
        # escalates nothing: one event, the one that already records it.
        result = _invoke("add", "admin@modulo.run", "--admin", "--password", PASSWORD)
        assert result.exit_code == 0, result.output

        assert self._event_types(audit_append_spy) == ["user_seeded"]
        assert audit_append_spy.await_args_list[0].kwargs["payload_json"]["role"] == "admin"
        assert _account_role(seeded_db, "admin@modulo.run") == "admin"

    def test_escalation_audit_failure_never_blocks_the_grant(self, seeded_db: str, audit_append_spy: Any, caplog: pytest.LogCaptureFixture) -> None:
        # Fail-open with a loud log (the same contract the seeder's append
        # has): the grant is still made and the command still succeeds.
        audit_append_spy.side_effect = RuntimeError("audit db down")

        with caplog.at_level("ERROR"):
            result = _invoke("add", "chief@example.com", "--admin", "--password", PASSWORD)

        assert result.exit_code == 0, result.output
        assert _account_role(seeded_db, "chief@example.com") == "admin"
        assert any("cli.users.admin_escalation_audit_failed" in record.message for record in caplog.records)


class TestUsersList:
    def test_list_shows_created_users_with_org(self, seeded_db: str) -> None:
        assert _invoke("add", "a@example.com", "--admin", "--password", PASSWORD).exit_code == 0
        assert _invoke("add", "b@example.com", "--password", PASSWORD).exit_code == 0

        result = _invoke("list")
        assert result.exit_code == 0, result.output
        lines = result.output.splitlines()
        header = lines[0]
        assert "email" in header
        assert "admin" in header
        assert "system_admin" in header
        assert "last_login" in header
        assert "org" in header
        a_row = next(line for line in lines if line.startswith("a@example.com"))
        b_row = next(line for line in lines if line.startswith("b@example.com"))
        assert " never" in a_row
        assert a_row.rstrip().endswith("Primary")
        assert b_row.rstrip().endswith("Primary")
        # Assert the admin and system_admin columns DISTINCTLY, not by a shared
        # " no" substring that either column would satisfy.
        a_tokens = a_row.split()
        b_tokens = b_row.split()
        # columns: email display_name admin system_admin last_login org
        assert a_tokens[2] == "yes"  # admin
        assert a_tokens[3] == "no"  # system_admin (subsequent human, FAR-348)
        assert b_tokens[2] == "no"  # admin
        assert b_tokens[3] == "no"  # system_admin
        assert PASSWORD not in result.output

    def test_list_annotates_org_less_rows(self, seeded_db: str) -> None:
        from farna.auth.passwords import hash_password
        from farna.db.models.account import Account

        assert _invoke("add", "member@example.com", "--password", PASSWORD).exit_code == 0

        def make_org_less_account() -> None:
            async def go() -> None:
                engine = create_engine_for(seeded_db)
                try:
                    maker = async_session_maker(engine)
                    async with maker() as session, session.begin():
                        session.add(
                            Account(
                                email="orphan@example.com",
                                display_name="orphan",
                                password_hash=hash_password(PASSWORD),
                                auth_provider="local",
                            )
                        )
                finally:
                    await engine.dispose()

            return go()

        run_db(make_org_less_account)
        result = _invoke("list")
        assert result.exit_code == 0, result.output
        orphan_row = next(line for line in result.output.splitlines() if line.startswith("orphan@example.com"))
        assert "no membership in Primary" in orphan_row

    def test_list_on_empty_org_reports_no_members(self, org_only_db: str) -> None:
        result = _invoke("list")
        assert result.exit_code == 0, result.output
        assert "no members" in result.output
        assert "Primary" in result.output

    def test_list_shows_system_admin_flag(self, org_only_db: str) -> None:
        # The FIRST human on an empty install is admin AND system admin (FAR-348).
        assert _invoke("add", "owner@example.com", "--password", PASSWORD).exit_code == 0

        result = _invoke("list")
        assert result.exit_code == 0, result.output
        assert "system_admin" in result.output.splitlines()[0]
        row = next(line for line in result.output.splitlines() if line.startswith("owner@example.com"))
        tokens = row.split()
        # columns: email display_name admin system_admin last_login org
        assert tokens[2] == "yes"  # org admin
        assert tokens[3] == "yes"  # system admin

    def test_list_renders_service_account_with_null_email(self, seeded_db: str) -> None:
        # A service principal has a NULL email (ADR 058); the table must render
        # it as an empty cell, not crash on len()/ljust() of None.
        run_db(lambda: _seed_service_account_null_email(seeded_db))
        result = _invoke("list")
        assert result.exit_code == 0, result.output
        assert "svc-null" in result.output


class TestUsersGrantSystemAdmin:
    """FAR-3079: recovery grant for an existing install with no system admin."""

    @pytest.fixture
    def audit_append_spy(self, monkeypatch: pytest.MonkeyPatch) -> Any:
        """Intercept the shared in-transaction audit append (the hermetic
        harness has no ``audit_events`` table, so the real append would
        fail-open; the spy asserts the WIRING directly)."""
        spy = AsyncMock(return_value=MagicMock())
        monkeypatch.setattr("farna.core.audit_logger.append_audit_event", spy)
        return spy

    def test_grant_sets_flag_and_audits_once(self, seeded_db: str, audit_append_spy: Any) -> None:
        result = _invoke("grant-system-admin", "seed@example.com")
        assert result.exit_code == 0, result.output
        assert "Granted system admin to seed@example.com" in result.output

        account = run_db(lambda: _fetch_account(seeded_db, "seed@example.com"))
        assert account.is_system_admin is True

        events = audit_append_spy.await_args_list
        assert len(events) == 1
        kwargs = events[0].kwargs
        assert kwargs["event_type"] == "user_system_admin_granted"
        assert kwargs["actor_user_id"] is None
        assert kwargs["resource_type"] == "user"
        assert kwargs["resource_id"] == account.id
        payload = kwargs["payload_json"]
        assert payload["actor"] == "system"
        assert payload["actor_source"] == "cli_system_admin_grant"
        assert payload["email"] == "seed@example.com"
        assert payload["is_system_admin"] is True
        assert "granted system admin" in payload["summary"]

    def test_regrant_is_idempotent_and_not_reaudited(self, seeded_db: str, audit_append_spy: Any) -> None:
        first = _invoke("grant-system-admin", "seed@example.com")
        assert first.exit_code == 0, first.output
        assert len(audit_append_spy.await_args_list) == 1

        second = _invoke("grant-system-admin", "seed@example.com")
        assert second.exit_code == 0, second.output
        assert "already a system admin" in second.output
        # A no-op re-grant must NOT append a second audit event.
        assert len(audit_append_spy.await_args_list) == 1

    def test_unknown_email_fails(self, seeded_db: str) -> None:
        result = _invoke("grant-system-admin", "ghost@example.com")
        assert result.exit_code == 1
        assert "no user with email ghost@example.com" in result.output

    def test_refuses_service_account(self, seeded_db: str) -> None:
        # Production forbids a service row carrying an email
        # (ck_accounts_service_identity); the guard under test is defence in
        # depth for exactly that impossible shape, so the test inserts it with
        # CHECK enforcement off for the insert connection only.
        run_db(lambda: _insert_service_account_with_email(seeded_db, "svc@example.com"))

        result = _invoke("grant-system-admin", "svc@example.com")
        assert result.exit_code == 1
        assert "service" in result.output

        account = run_db(lambda: _fetch_account(seeded_db, "svc@example.com"))
        assert account.is_system_admin is False

    def test_refuses_demo_user_by_demo_org_membership(self, seeded_db: str) -> None:
        run_db(lambda: _seed_demo_org_member(seeded_db, "demo-user@example.com"))

        result = _invoke("grant-system-admin", "demo-user@example.com")
        assert result.exit_code == 1
        assert "demo" in result.output.lower()

        account = run_db(lambda: _fetch_account(seeded_db, "demo-user@example.com"))
        assert account.is_system_admin is False

    def test_refuses_demo_user_by_configured_email(self, seeded_db: str, monkeypatch: pytest.MonkeyPatch) -> None:
        # The demo seed identifies its account by the configured email; when the
        # demo feature is enabled the CLI must refuse that address even before
        # any demo org exists.
        monkeypatch.setenv("FARNA_CONTROL_DEMO_ENABLED", "true")
        monkeypatch.setenv("FARNA_CONTROL_DEMO_USER", "seed@example.com")
        monkeypatch.setenv("FARNA_CONTROL_DEMO_PASSWORD", "demo-passphrase-123")
        get_settings.cache_clear()

        result = _invoke("grant-system-admin", "seed@example.com")
        assert result.exit_code == 1
        assert "demo" in result.output.lower()

        account = run_db(lambda: _fetch_account(seeded_db, "seed@example.com"))
        assert account.is_system_admin is False

    def test_demo_guard_falls_back_to_org_membership_when_config_read_fails(self, seeded_db: str, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture) -> None:
        # A settings/config read failure must not silently disable the demo
        # guard: it is logged, then the demo-org membership marker (which needs
        # no settings) still refuses the account.
        def boom(_settings: Any) -> Any:
            raise RuntimeError("settings unavailable")

        monkeypatch.setattr("farna.core.demo.demo_login_config", boom)
        run_db(lambda: _seed_demo_org_member(seeded_db, "demo-user@example.com"))

        with caplog.at_level("WARNING"):
            result = _invoke("grant-system-admin", "demo-user@example.com")

        assert result.exit_code == 1
        assert "demo" in result.output.lower()
        assert any("demo_config_read_failed" in record.message for record in caplog.records)
        account = run_db(lambda: _fetch_account(seeded_db, "demo-user@example.com"))
        assert account.is_system_admin is False

    def test_grant_refuses_when_no_tenant_org_and_rolls_back(self, db_url: str) -> None:
        # An account exists but there is no tenant organisation to attach the
        # audit event to: the command refuses loudly and the grant rolls back.
        run_db(lambda: _setup_tables_and_account_no_org(db_url, "lonely@example.com"))

        result = _invoke("grant-system-admin", "lonely@example.com")
        assert result.exit_code == 1
        assert "no organisation exists" in result.output

        account = run_db(lambda: _fetch_account(db_url, "lonely@example.com"))
        assert account.is_system_admin is False

    def test_is_demo_user_with_null_email_falls_through(self, seeded_db: str) -> None:
        # ``_is_demo_user`` short-circuits only when the email is present; an
        # account with no email (service shape) must fall through to the demo-org
        # check without crashing.
        from farna.db.models.account import Account

        async def go() -> bool:
            engine = create_engine_for(seeded_db)
            try:
                maker = async_session_maker(engine)
                async with maker() as session:
                    account = Account(display_name="svc", email=None)
                    return await users_module._is_demo_user(session, account)
            finally:
                await engine.dispose()

        assert run_db(go) is False

    def test_grant_help_names_recovery_and_grant_only(self) -> None:
        result = _invoke("grant-system-admin", "--help")
        assert result.exit_code == 0
        normalized = " ".join(result.output.split())
        assert "system-admin" in normalized.lower() or "system admin" in normalized.lower()
        assert "revoke" in normalized.lower()


class TestListReadOnly:
    def test_launcher_inputs_readonly_reads_without_creating(self, tmp_path: Path) -> None:
        from farna.launcher.secrets_file import LauncherSecrets
        from farna.launcher.state import LauncherState, save_state

        data_dir = tmp_path / "launcher"
        data_dir.mkdir()
        secrets = LauncherSecrets(postgres_password="pg-pw", redis_password="redis-pw", state_hmac_key=bytes(range(32)))
        # Hand-write the secrets file — load_or_create would refuse Windows
        # and is exactly the generating side effect this loader must avoid.
        payload = {
            "postgres_password": secrets.postgres_password,
            "redis_password": secrets.redis_password,
            "state_hmac_key": secrets.state_hmac_key_hex,
        }
        (data_dir / "secrets.json").write_text(json.dumps(payload), encoding="utf-8")
        save_state(
            LauncherState(postgres_port=15432, redis_port=16379, api_port=18000),
            data_dir / STATE_FILENAME,
            secrets.state_hmac_key,
        )

        state, loaded = users_module._launcher_inputs_readonly(data_dir)
        assert loaded.postgres_password == "pg-pw"
        assert loaded.redis_password == "redis-pw"
        assert state.postgres_port == 15432

    def test_launcher_inputs_readonly_refuses_missing_files_and_creates_nothing(self, tmp_path: Path) -> None:
        empty = tmp_path / "empty"
        empty.mkdir()
        with pytest.raises(LauncherConfigError, match=r"no state\.json"):
            users_module._launcher_inputs_readonly(empty)
        assert not (empty / "secrets.json").exists()

        state_only = tmp_path / "state-only"
        state_only.mkdir()
        (state_only / STATE_FILENAME).write_text("{}", encoding="utf-8")
        with pytest.raises(LauncherConfigError, match=r"no secrets\.json"):
            users_module._launcher_inputs_readonly(state_only)
        assert not (state_only / "secrets.json").exists()

    def test_list_cli_refuses_secrets_free_launcher_dir_without_generating(self, isolated_launcher_root: Path) -> None:
        # state.json present + secrets.json absent: the CLI must refuse
        # loudly instead of GENERATING credentials (and must write nothing).
        data_dir = isolated_launcher_root / "partial"
        data_dir.mkdir()
        (data_dir / STATE_FILENAME).write_text("{}", encoding="utf-8")
        result = _invoke("list", "--data-dir", str(data_dir))
        assert result.exit_code == 1
        assert "secrets.json" in result.output
        assert not (data_dir / "secrets.json").exists()


class TestUsersResetPassword:
    def test_reset_changes_hash_and_signs_out_sessions(self, seeded_db: str) -> None:
        from farna.auth.passwords import verify_password
        from farna.db.crud.token_family import create_family
        from farna.db.models.organisation import Organisation

        assert _invoke("add", "rotates@example.com", "--password", PASSWORD).exit_code == 0
        account = run_db(lambda: _fetch_account(seeded_db, "rotates@example.com"))

        def make_family() -> Any:
            async def go() -> Any:
                engine = create_engine_for(seeded_db)
                try:
                    maker = async_session_maker(engine)
                    async with maker() as session, session.begin():
                        org = (await session.execute(select(Organisation))).scalar_one()
                        return await create_family(session, account.id, org.id)
                finally:
                    await engine.dispose()

            return go()

        run_db(make_family)

        result = _invoke("reset-password", "rotates@example.com", "--password", NEW_PASSWORD)
        assert result.exit_code == 0, result.output
        assert "1 active session" in result.output
        assert PASSWORD not in result.output
        assert NEW_PASSWORD not in result.output

        reloaded = run_db(lambda: _fetch_account(seeded_db, "rotates@example.com"))
        assert verify_password(NEW_PASSWORD, reloaded.password_hash)
        assert not verify_password(PASSWORD, reloaded.password_hash)

    def test_reset_refuses_break_glass_accounts(self, seeded_db: str) -> None:
        from farna.auth.passwords import hash_password, verify_password
        from farna.db.models.account import Account

        def make_break_glass() -> None:
            async def go() -> None:
                engine = create_engine_for(seeded_db)
                try:
                    maker = async_session_maker(engine)
                    async with maker() as session, session.begin():
                        session.add(
                            Account(
                                email="escape@example.com",
                                display_name="escape",
                                password_hash=hash_password(PASSWORD),
                                auth_provider="local",
                                is_break_glass=True,
                                break_glass_expires_at=datetime.now(UTC) + timedelta(days=1),
                            )
                        )
                finally:
                    await engine.dispose()

            return go()

        run_db(make_break_glass)
        result = _invoke("reset-password", "escape@example.com", "--password", NEW_PASSWORD)
        assert result.exit_code == 1
        assert "break-glass" in result.output
        assert "orphan" in result.output
        # the hash is untouched
        account = run_db(lambda: _fetch_account(seeded_db, "escape@example.com"))
        assert verify_password(PASSWORD, account.password_hash)

    def test_reset_unknown_user_fails(self, seeded_db: str) -> None:
        result = _invoke("reset-password", "ghost@example.com", "--password", NEW_PASSWORD)
        assert result.exit_code == 1
        assert "no user with email ghost@example.com" in result.output

    def test_reset_password_help_states_the_residual_access_token_window(self) -> None:
        result = _invoke("reset-password", "--help")
        assert result.exit_code == 0
        # Help output is line-wrapped — normalize whitespace before matching.
        normalized = " ".join(result.output.split())
        assert "until it expires" in normalized


class TestModuloUsersGuard:
    def test_add_refuses_without_force_when_modulo_users_set(self, seeded_db: str, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv("FARNA_CONTROL_USERS", "admin@example.com:seeded-password")
        get_settings.cache_clear()
        result = _invoke("add", "admin@example.com", "--password", PASSWORD)
        assert result.exit_code == 1
        assert "FARNA_CONTROL_USERS" in result.output
        assert "--force" in result.output

    def test_reset_refuses_without_force_when_modulo_users_set(self, seeded_db: str, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv("FARNA_CONTROL_USERS", "admin@example.com:seeded-password")
        get_settings.cache_clear()
        result = _invoke("reset-password", "ghost@example.com", "--password", NEW_PASSWORD)
        assert result.exit_code == 1
        assert "FARNA_CONTROL_USERS" in result.output

    def test_force_proceeds_with_loud_warning(self, seeded_db: str, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv("FARNA_CONTROL_USERS", "other@example.com:seeded-password")
        get_settings.cache_clear()
        result = _invoke("add", "forced@example.com", "--password", PASSWORD, "--force")
        assert result.exit_code == 0, result.output
        assert "FARNA_CONTROL_USERS is set" in result.output
        assert "Created user forced@example.com" in result.output
        assert "NOT reverted" in result.output
        assert PASSWORD not in result.output


class TestLauncherDbPrecedence:
    def test_default_data_dir_is_isolated_in_tests(self, isolated_launcher_root: Path) -> None:
        # The isolation redirect leaves the launcher root WITHOUT state.json,
        # so every default-path invocation takes the Settings branch.
        assert (isolated_launcher_root / STATE_FILENAME).exists() is False

    def test_state_json_beats_database_url(self, seeded_db: str, isolated_launcher_root: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        launcher_url = f"sqlite+aiosqlite:///{isolated_launcher_root / 'launcher.db'}"
        run_db(lambda: _setup_tables_and_org(launcher_url))
        _make_state_json(isolated_launcher_root)
        monkeypatch.setattr(users_module, "_launcher_url_for", lambda _data_dir, **_kwargs: launcher_url)

        result = _invoke("add", "precedence@example.com", "--password", PASSWORD)
        assert result.exit_code == 0, result.output
        assert "Created user precedence@example.com" in result.output

        # The write landed on the LAUNCHER-resolved DB...
        assert _account_exists(launcher_url, "precedence@example.com") is True
        # ...and NOT on the Settings (DATABASE_URL) one.
        assert _account_exists(seeded_db, "precedence@example.com") is False


class TestRegistration:
    def test_users_is_registered_on_the_top_level_group(self) -> None:
        assert "users" in cli_main.cli.commands

    def test_users_help_survives(self) -> None:
        result = _invoke("--help")
        assert result.exit_code == 0
        for command in ("add", "list", "reset-password", "grant-system-admin"):
            assert command in result.output


async def _org_membership(db_url: str, account_id: uuid.UUID, model: Any) -> Any:
    engine = create_engine_for(db_url)
    try:
        maker = async_session_maker(engine)
        async with maker() as session:
            return (await session.execute(select(model).where(model.account_id == account_id))).scalar_one()
    finally:
        await engine.dispose()


def _make_state_json(launcher_root: Path) -> None:
    """Plant a state.json marker (existence-only — the real composition is patched)."""
    (launcher_root / STATE_FILENAME).write_text("{}", encoding="utf-8")


async def _account_exists_or_not(db_url: str, email: str) -> bool:
    from farna.db.models.account import Account

    engine = create_engine_for(db_url)
    try:
        maker = async_session_maker(engine)
        async with maker() as session:
            existing = (await session.execute(select(Account).where(Account.email == email))).scalar_one_or_none()
            return existing is not None
    finally:
        await engine.dispose()


def _account_exists(db_url: str, email: str) -> bool:
    return run_db(lambda: _account_exists_or_not(db_url, email))


async def _insert_service_account_with_email(db_url: str, email: str) -> None:
    """Insert a service row that (only in this test) carries an email.

    The DB invariant (``ck_accounts_service_identity``) forbids a service row
    with an email, which is precisely why the ``grant-system-admin`` kind guard
    is defence in depth: a real service account can never be looked up by email.
    CHECK enforcement is disabled for this one insert connection so the guard
    can be exercised.
    """
    from sqlalchemy import text

    engine = create_engine_for(db_url)
    try:
        maker = async_session_maker(engine)
        async with maker() as session, session.begin():
            await session.execute(text("PRAGMA ignore_check_constraints = ON"))
            await session.execute(
                text("INSERT INTO accounts (id, email, kind, display_name, active, must_change_password, is_system_admin, is_break_glass) VALUES (lower(hex(randomblob(16))), :email, 'service', 'svc', 1, 0, 0, 0)"),
                {"email": email},
            )
    finally:
        await engine.dispose()


async def _seed_service_account_null_email(db_url: str) -> None:
    """Insert a VALID service principal: ``kind='service'`` with a NULL email.

    This is the real ADR 058 shape (no email, no password hash, no SSO subject)
    — distinct from :func:`_insert_service_account_with_email`, which violates
    the identity CHECK on purpose to exercise the grant kind guard.
    """
    from farna.db.models.account import KIND_SERVICE, Account

    engine = create_engine_for(db_url)
    try:
        maker = async_session_maker(engine)
        async with maker() as session, session.begin():
            session.add(
                Account(
                    kind=KIND_SERVICE,
                    email=None,
                    display_name="svc-null",
                    password_hash=None,
                    auth_provider=None,
                    is_system_admin=False,
                    is_break_glass=False,
                )
            )
    finally:
        await engine.dispose()


async def _seed_demo_org_member(db_url: str, email: str) -> None:
    """Create an account that is a viewer member of the ``demo`` organisation."""
    from farna.db.models.account import Account
    from farna.db.models.org_membership import OrgMembership
    from farna.db.models.organisation import Organisation
    from farna.db.rls import set_rls_org

    engine = create_engine_for(db_url)
    try:
        maker = async_session_maker(engine)
        async with maker() as session, session.begin():
            demo_org = Organisation(name="Demo", slug="demo")
            session.add(demo_org)
            await session.flush()
            account = Account(email=email, display_name=email.split("@", maxsplit=1)[0], password_hash="x", auth_provider="local")
            session.add(account)
            await session.flush()
            await set_rls_org(session, demo_org.id)
            session.add(OrgMembership(account_id=account.id, organisation_id=demo_org.id, role="viewer"))
    finally:
        await engine.dispose()


def _account_role(db_url: str, email: str) -> str:
    from farna.db.models.account import Account
    from farna.db.models.org_membership import OrgMembership

    async def go() -> str:
        engine = create_engine_for(db_url)
        try:
            maker = async_session_maker(engine)
            async with maker() as session:
                account = (await session.execute(select(Account).where(Account.email == email))).scalar_one()
                membership = (await session.execute(select(OrgMembership).where(OrgMembership.account_id == account.id))).scalar_one()
                return str(membership.role)
        finally:
            await engine.dispose()

    return run_db(go)


def test_engine_and_factory_translates_sslmode_for_tls_deploy() -> None:
    """FAR-1440: the CLI engine must translate a preserved ``sslmode`` into
    asyncpg's ``ssl`` connect arg (a raw URL raises TypeError at first connect)."""
    from unittest.mock import MagicMock, patch

    mock_engine = MagicMock()
    with patch.object(users_module, "create_async_engine", return_value=mock_engine) as mock_create:
        engine, _factory = users_module._engine_and_factory("postgresql+asyncpg://u:p@h/db?sslmode=require")

    args, kwargs = mock_create.call_args
    assert args[0] == "postgresql+asyncpg://u:p@h/db"
    assert kwargs["connect_args"]["ssl"] == "require"
    assert engine is mock_engine
