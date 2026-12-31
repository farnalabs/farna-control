"""Unit tests for the promoted FARNA_CONTROL_USERS seeder (FAR-671).

``farna.db.seed.seed_modulo_users`` / ``seed_modulo_user`` /
``rehash_existing_user`` are the single implementation (promoted verbatim from
``farna.api.main``); the API keeps thin aliases as its boot-path/test seam.
These tests exercise the promoted functions directly through the
``farna.api.dependencies`` seams — the same seam shape the pre-promotion
tests patched. ``farna.api.main`` is imported lazily inside the tests that
need it (Settings is constructed at import time): the minimal env is provided
by an autouse monkeypatch fixture, so the mutation is scoped to each test and
reverted instead of leaking into the whole pytest process.
"""

import asyncio
import threading
import uuid
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest

from farna.db.seed import rehash_existing_user, seed_modulo_users
from farna.db.seed import seed_modulo_user as _seed_user
from farna.settings import Settings

_VALID_32 = "a" * 32
_FERNET_KEY = "AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA="


@pytest.fixture(autouse=True)
def _scoped_bootstrap_env(monkeypatch: pytest.MonkeyPatch) -> None:
    """Minimal env so a lazy ``farna.api.main`` import can build Settings.

    Scoped + reverted per test (the former module-level
    ``os.environ.setdefault`` leaked a synthetic DATABASE_URL into every test
    in the process).
    """
    monkeypatch.setenv("DATABASE_URL", "postgresql+asyncpg://localhost/test")
    monkeypatch.setenv("SECRET_KEY", _VALID_32)
    monkeypatch.setenv("FERNET_KEY", "a" * 32)


@pytest.fixture(autouse=True)
def _configured_docker_provider(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("FARNA_CONTROL_DOCKER_HOST", "tcp://127.0.0.1:2375")
    monkeypatch.delenv("FARNA_CONTROL_KUBERNETES_ENABLED", raising=False)
    monkeypatch.delenv("FARNA_CONTROL_E2B_API_KEY", raising=False)


@pytest.fixture(autouse=True)
def audit_append_spy(monkeypatch: pytest.MonkeyPatch) -> AsyncMock:
    """Spy the audit append the seeder invokes (FAR-1561).

    Left in place the real append would run against the mocked session (and its
    ``session.add`` accounting, which these tests assert on), so it is replaced
    here and asserted on directly — the wiring assertions live in the new
    ``test_seed_modulo_user`` / ``test_rehash_existing_user`` tests below.
    """
    spy = AsyncMock(return_value=MagicMock())
    monkeypatch.setattr("farna.core.audit_logger.append_audit_event", spy)
    return spy


def _make_settings(**overrides: object) -> Settings:
    values: dict[str, object] = {
        "database_url": "postgresql+asyncpg://localhost/test",
        "secret_key": _VALID_32,
        "fernet_key": _FERNET_KEY,
        "fernet_key_old": "",
        "admin_password": "testpass",
        "redis_url": "redis://localhost:6379/0",
        "public_url": "http://localhost:8000",
        "watchdog_enabled": False,
    }
    values.update(overrides)
    return Settings(**values)  # type: ignore[arg-type]


def _result(
    *,
    scalar_one_or_none: object = None,
) -> MagicMock:
    result = MagicMock()
    result.scalar_one_or_none = MagicMock(return_value=scalar_one_or_none)
    return result


def _mock_session(result: MagicMock | None = None) -> AsyncMock:
    session = AsyncMock()
    session.in_transaction = MagicMock(return_value=True)
    session.get_bind = MagicMock(return_value=MagicMock(dialect=MagicMock(name="postgresql")))
    session.info = {}
    begin_cm = AsyncMock()
    begin_cm.__aenter__ = AsyncMock(return_value=None)
    begin_cm.__aexit__ = AsyncMock(return_value=False)
    session.begin = MagicMock(return_value=begin_cm)
    session.add = MagicMock()
    session.flush = AsyncMock()
    session.execute = AsyncMock(return_value=result if result is not None else _result())
    return session


def _session_with_results(results: list[MagicMock]) -> AsyncMock:
    session = _mock_session()
    queue = list(results)

    async def _execute(*_a: object, **_kw: object) -> MagicMock:
        return queue.pop(0) if len(queue) > 1 else queue[0]

    session.execute = AsyncMock(side_effect=_execute)
    return session


def _count_result(value: int) -> MagicMock:
    """A ``select(func.count())`` result whose ``scalar_one`` is *value*."""
    result = MagicMock()
    result.scalar_one = MagicMock(return_value=value)
    return result


def _env_profile_present_result() -> MagicMock:
    """A result for the runner-profile existence read (``.first()`` truthy)."""
    result = MagicMock()
    result.first = MagicMock(return_value=object())
    return result


def _creation_session(human_count: int) -> AsyncMock:
    """A session whose execute sequence models a NEW-account seed (FAR-348).

    Order inside ``seed_modulo_user``: the existing-account lookup, then the
    human count (``_human_account_count``), then the bundled-runner-profile
    existence read (skipped so no extra ``add`` happens).
    """
    session = _mock_session()
    queue = [
        _result(scalar_one_or_none=None),
        _count_result(human_count),
        _env_profile_present_result(),
    ]

    async def _execute(*_a: object, **_kw: object) -> MagicMock:
        return queue.pop(0) if len(queue) > 1 else queue[0]

    session.execute = AsyncMock(side_effect=_execute)
    return session


def _patch_db_seams(monkeypatch: pytest.MonkeyPatch, session: AsyncMock) -> None:
    """Patch the engine/factory seams the API boot wrapper resolves lazily."""
    engine = MagicMock()
    factory_cm = MagicMock()
    factory_cm.__aenter__ = AsyncMock(return_value=session)
    factory_cm.__aexit__ = AsyncMock(return_value=False)
    factory = MagicMock(return_value=factory_cm)
    monkeypatch.setattr("farna.api.dependencies.get_or_create_engine", lambda _settings: engine)
    monkeypatch.setattr("farna.api.dependencies.get_or_create_session_factory", lambda _engine: factory)
    return factory


def _mock_factory(session: AsyncMock) -> MagicMock:
    """Session factory whose ``factory()`` yields the given mock session."""
    factory_cm = MagicMock()
    factory_cm.__aenter__ = AsyncMock(return_value=session)
    factory_cm.__aexit__ = AsyncMock(return_value=False)
    return MagicMock(return_value=factory_cm)


@pytest.mark.anyio
async def test_seed_modulo_users_empty_users_string() -> None:
    session = _mock_session()
    await seed_modulo_users(_mock_factory(session), "")
    assert session.add.call_count == 0


@pytest.mark.anyio
async def test_seed_modulo_users_no_org_creates_default_org(monkeypatch: pytest.MonkeyPatch) -> None:
    """FAR-2581: with no TENANT org the seeder creates the default org, never skips into a sentinel."""
    from farna.db.models.organisation import Organisation

    session = _session_with_results(
        [
            _result(scalar_one_or_none=None),  # no tenant org yet -> create the default
            _result(scalar_one_or_none=None),  # account lookup -> new account
            _count_result(1),  # a human already exists (not the first-human path)
            _env_profile_present_result(),  # runner profile present -> no extra add
        ]
    )
    monkeypatch.setattr("farna.auth.passwords.hash_password", lambda pw: "$2b$12$fakehash")
    await seed_modulo_users(_mock_factory(session), "admin:secret1")
    created_org = session.add.call_args_list[0].args[0]
    assert isinstance(created_org, Organisation)
    assert created_org.slug == "default"
    assert session.add.call_count == 4  # default org + default workspace + account + membership


@pytest.mark.anyio
async def test_seed_modulo_users_new_user(monkeypatch: pytest.MonkeyPatch) -> None:
    org = SimpleNamespace(id=uuid.uuid4())
    session = _session_with_results([_result(scalar_one_or_none=org), _result(scalar_one_or_none=None), _count_result(1)])
    monkeypatch.setattr("farna.auth.passwords.hash_password", lambda pw: "$2b$12$fakehash")
    await seed_modulo_users(_mock_factory(session), "user@example.com:secret1")
    assert session.add.call_count == 2


@pytest.mark.anyio
async def test_seed_modulo_users_seeds_each_entry(monkeypatch: pytest.MonkeyPatch) -> None:
    org = SimpleNamespace(id=uuid.uuid4())
    session = _session_with_results(
        [
            _result(scalar_one_or_none=org),
            _result(scalar_one_or_none=None),
            _count_result(1),
            _env_profile_present_result(),
            _result(scalar_one_or_none=None),
            _count_result(1),
            _env_profile_present_result(),
        ]
    )
    monkeypatch.setattr("farna.auth.passwords.hash_password", lambda pw: "$2b$12$fakehash")
    await seed_modulo_users(_mock_factory(session), "a@example.com:pw1,b@example.com:pw2")
    assert session.add.call_count == 4  # account + membership per entry


@pytest.mark.anyio
async def test_seed_modulo_user_admin_email_gets_admin_role(monkeypatch: pytest.MonkeyPatch) -> None:
    org = SimpleNamespace(id=uuid.uuid4())
    session = _creation_session(human_count=1)
    monkeypatch.setattr("farna.auth.passwords.hash_password", lambda pw: "$2b$12$fakehash")
    await _seed_user(session, org, "admin:secret1")
    added_membership = session.add.call_args_list[1].args[0]
    assert added_membership.role == "admin"


@pytest.mark.anyio
async def test_seed_modulo_user_runner_role(monkeypatch: pytest.MonkeyPatch) -> None:
    org = SimpleNamespace(id=uuid.uuid4())
    session = _creation_session(human_count=1)
    monkeypatch.setattr("farna.auth.passwords.hash_password", lambda pw: "$2b$12$fakehash")
    await _seed_user(session, org, "user@example.com:secret1")
    added_membership = session.add.call_args_list[1].args[0]
    assert added_membership.role == "runner"


@pytest.mark.anyio
async def test_seed_modulo_user_skips_entries_without_colon() -> None:
    org = SimpleNamespace(id=uuid.uuid4())
    session = _mock_session(_result(scalar_one_or_none=None))
    await _seed_user(session, org, "no-colon-entry")
    await _seed_user(session, org, ":password-only")
    await _seed_user(session, org, "   ")
    assert session.add.call_count == 0


@pytest.mark.anyio
async def test_seed_modulo_user_existing_hashed_noop() -> None:
    org = SimpleNamespace(id=uuid.uuid4())
    existing = SimpleNamespace(id=uuid.uuid4(), password_hash="$2b$12$alreadyhashed")
    session = _mock_session(_result(scalar_one_or_none=existing))
    await _seed_user(session, org, "user@example.com:secret1")
    assert session.add.call_count == 0


@pytest.mark.anyio
async def test_seed_modulo_user_plaintext_gets_hashed(monkeypatch: pytest.MonkeyPatch) -> None:
    org = SimpleNamespace(id=uuid.uuid4())
    session = _creation_session(human_count=1)
    monkeypatch.setattr("farna.auth.passwords.hash_password", lambda pw: f"$2b$12$hashed({pw})")
    await _seed_user(session, org, "admin:secret1")
    added_account = session.add.call_args_list[0].args[0]
    assert added_account.password_hash.startswith("$2b$12$hashed(secret1)")


@pytest.mark.anyio
async def test_seed_modulo_user_bcrypt_hash_passthrough() -> None:
    org = SimpleNamespace(id=uuid.uuid4())
    session = _creation_session(human_count=1)
    pw_hash = "$2b$12$alreadyhashedvalue"
    await _seed_user(session, org, f"user@example.com:{pw_hash}")
    added_account = session.add.call_args_list[0].args[0]
    assert added_account.password_hash == pw_hash


@pytest.mark.anyio
async def test_seed_modulo_user_hashes_password_off_event_loop_thread(monkeypatch: pytest.MonkeyPatch) -> None:
    """FAR-3509: bcrypt hashing runs in a worker thread, not on the event loop."""
    loop_thread = threading.get_ident()
    seen_threads: list[int] = []

    def _hash(pw: str) -> str:
        seen_threads.append(threading.get_ident())
        return f"$2b$12$hashed({pw})"

    org = SimpleNamespace(id=uuid.uuid4())
    session = _creation_session(human_count=1)
    monkeypatch.setattr("farna.auth.passwords.hash_password", _hash)
    await _seed_user(session, org, "admin:secret1")
    assert len(seen_threads) == 1
    assert seen_threads[0] != loop_thread


# ---------------------------------------------------------------------------
# First human account is the system admin (FAR-348)
# ---------------------------------------------------------------------------


@pytest.mark.anyio
async def test_first_human_is_admin_and_system_admin_regardless_of_email(monkeypatch: pytest.MonkeyPatch) -> None:
    """Zero existing humans => the new account is org admin AND system admin.

    ``operator@example.com`` is deliberately NOT a literal admin address: the
    grant must come from "first human", never the email.
    """
    org = SimpleNamespace(id=uuid.uuid4())
    session = _creation_session(human_count=0)
    monkeypatch.setattr("farna.auth.passwords.hash_password", lambda pw: "$2b$12$fakehash")

    await _seed_user(session, org, "operator@example.com:secret1")

    account = session.add.call_args_list[0].args[0]
    membership = session.add.call_args_list[1].args[0]
    assert account.is_system_admin is True
    assert membership.role == "admin"


@pytest.mark.anyio
async def test_subsequent_human_is_runner_and_not_system_admin(monkeypatch: pytest.MonkeyPatch) -> None:
    """A human already exists => the legacy rule holds and no promotion happens."""
    org = SimpleNamespace(id=uuid.uuid4())
    session = _creation_session(human_count=1)
    monkeypatch.setattr("farna.auth.passwords.hash_password", lambda pw: "$2b$12$fakehash")

    await _seed_user(session, org, "operator@example.com:secret1")

    account = session.add.call_args_list[0].args[0]
    membership = session.add.call_args_list[1].args[0]
    assert account.is_system_admin is False
    assert membership.role == "runner"


@pytest.mark.anyio
async def test_second_human_admin_email_is_admin_but_not_system_admin(monkeypatch: pytest.MonkeyPatch) -> None:
    """The legacy admin-email rule still applies to a subsequent human, without
    granting system admin."""
    org = SimpleNamespace(id=uuid.uuid4())
    session = _creation_session(human_count=1)
    monkeypatch.setattr("farna.auth.passwords.hash_password", lambda pw: "$2b$12$fakehash")

    await _seed_user(session, org, "admin@farna.dev:secret1")

    account = session.add.call_args_list[0].args[0]
    assert account.is_system_admin is False
    assert session.add.call_args_list[1].args[0].role == "admin"


@pytest.mark.anyio
async def test_first_human_audit_records_the_system_admin_grant(
    audit_append_spy: AsyncMock,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The system-admin grant is recorded in the ``user_seeded`` payload."""
    org = SimpleNamespace(id=uuid.uuid4())
    session = _creation_session(human_count=0)
    monkeypatch.setattr("farna.auth.passwords.hash_password", lambda pw: "$2b$12$fakehash")

    await _seed_user(session, org, "operator@example.com:secret1")

    audit_append_spy.assert_awaited_once()
    kwargs = audit_append_spy.await_args.kwargs
    assert kwargs["event_type"] == "user_seeded"
    payload = kwargs["payload_json"]
    assert payload["role"] == "admin"
    assert payload["is_system_admin"] is True


@pytest.mark.anyio
async def test_subsequent_human_audit_records_no_system_admin_grant(
    audit_append_spy: AsyncMock,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    org = SimpleNamespace(id=uuid.uuid4())
    session = _creation_session(human_count=1)
    monkeypatch.setattr("farna.auth.passwords.hash_password", lambda pw: "$2b$12$fakehash")

    await _seed_user(session, org, "operator@example.com:secret1")

    payload = audit_append_spy.await_args.kwargs["payload_json"]
    assert payload["is_system_admin"] is False


@pytest.mark.anyio
async def test_rehash_existing_user_never_promotes_to_system_admin(monkeypatch: pytest.MonkeyPatch) -> None:
    """Rehashing an existing human via the boot seed never grants system admin.

    Drives the existing-account branch of :func:`seed_modulo_user` (not the
    helper directly) so a later change that sets ``is_system_admin`` inside
    :func:`rehash_existing_user` fails here: the plaintext password is rotated
    and the membership role reconciled, but the system-admin flag is left
    exactly as it was. ``operator@example.com`` is deliberately not a literal
    admin address, so any promotion could only come from the rehash path.
    """
    org = SimpleNamespace(id=uuid.uuid4())
    existing = SimpleNamespace(id=uuid.uuid4(), password_hash="plaintext-old", is_system_admin=False)
    membership = SimpleNamespace(role="runner")
    session = _session_with_results(
        [
            _result(scalar_one_or_none=existing),  # existing-account lookup in seed_modulo_user
            _result(scalar_one_or_none=membership),  # membership lookup in rehash_existing_user
        ]
    )
    monkeypatch.setattr("farna.auth.passwords.hash_password", lambda pw: "$2b$12$rehashed")

    await _seed_user(session, org, "operator@example.com:newsecret")

    assert existing.password_hash == "$2b$12$rehashed"
    assert membership.role == "runner"
    assert existing.is_system_admin is False


@pytest.mark.anyio
async def test_demo_account_is_never_system_admin(monkeypatch: pytest.MonkeyPatch) -> None:
    """The demo user is not created via ``seed_modulo_user`` and is forced off
    the system-admin flag on every demo seed (FAR-348 exclusion)."""
    from farna.db.seed_demo import _seed_demo_account

    existing = SimpleNamespace(
        email="demo@example.com",
        display_name="Demo",
        password_hash=None,
        active=True,
        is_system_admin=True,
        must_change_password=False,
    )
    session = _mock_session(_result(scalar_one_or_none=existing))
    monkeypatch.setattr("farna.auth.passwords.hash_password", lambda pw: "$2b$12$fakehash")

    account = await _seed_demo_account(session, "demo@example.com", "secret1")

    assert account.is_system_admin is False


@pytest.mark.anyio
async def test_rehash_existing_user_updates_role_for_admin_email() -> None:
    org = SimpleNamespace(id=uuid.uuid4())
    existing = SimpleNamespace(id=uuid.uuid4(), password_hash=None)
    membership = SimpleNamespace(role="runner")
    session = _mock_session(_result(scalar_one_or_none=membership))
    await rehash_existing_user(session, org, existing, "admin", "$2b$12$newhash")
    assert existing.password_hash == "$2b$12$newhash"
    assert membership.role == "admin"


@pytest.mark.anyio
async def test_rehash_existing_user_creates_missing_membership() -> None:
    org = SimpleNamespace(id=uuid.uuid4())
    existing = SimpleNamespace(id=uuid.uuid4(), password_hash=None)
    session = _mock_session(_result(scalar_one_or_none=None))
    await rehash_existing_user(session, org, existing, "ops@example.com", "$2b$12$newhash")
    added = session.add.call_args_list[0].args[0]
    assert added.role == "runner"
    assert added.account_id == existing.id


@pytest.mark.anyio
async def test_rehash_existing_user_keeps_runner_role() -> None:
    org = SimpleNamespace(id=uuid.uuid4())
    existing = SimpleNamespace(id=uuid.uuid4(), password_hash="old")
    membership = SimpleNamespace(role="runner")
    session = _mock_session(_result(scalar_one_or_none=membership))
    await rehash_existing_user(session, org, existing, "ops@example.com", "$2b$12$newhash")
    assert membership.role == "runner"
    assert session.add.call_count == 0


def test_main_seam_aliases_are_the_promoted_functions() -> None:
    """The API wrappers are the promoted functions themselves (zero drift)."""
    import farna.api.main as main_module

    assert main_module._seed_modulo_user is _seed_user
    assert main_module._rehash_existing_user is rehash_existing_user


@pytest.mark.anyio
async def test_main_users_wrapper_resolves_factory_and_delegates(monkeypatch: pytest.MonkeyPatch) -> None:
    """main._seed_modulo_users resolves the API-layer factory and delegates."""
    import farna.api.main as main_module

    called: dict[str, Any] = {}

    async def _fake_seeder(factory: Any, users: str) -> None:
        called["factory"] = factory
        called["users"] = users

    monkeypatch.setattr(main_module, "seed_modulo_users", _fake_seeder)
    session = _mock_session()
    factory = _patch_db_seams(monkeypatch, session)
    settings = _make_settings(users="x:y")
    await main_module._seed_modulo_users(settings)
    assert called["factory"] is factory
    assert called["users"] == "x:y"


@pytest.mark.anyio
async def test_main_users_wrapper_skips_empty_users_without_seams(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Empty FARNA_CONTROL_USERS returns before any engine/factory resolution."""
    import farna.api.main as main_module

    async def _fail(*_a: object, **_kw: object) -> None:
        raise AssertionError("seeder must not run for an empty FARNA_CONTROL_USERS")

    monkeypatch.setattr(main_module, "seed_modulo_users", _fail)
    settings = _make_settings(users="")
    await main_module._seed_modulo_users(settings)


# ---------------------------------------------------------------------------
# Boot-seed audit append (FAR-1561)
# ---------------------------------------------------------------------------


@pytest.mark.anyio
async def test_seed_modulo_user_records_system_actor_audit(audit_append_spy: AsyncMock, monkeypatch: pytest.MonkeyPatch) -> None:
    """A created account + role grant lands on the org's audit chain with the
    SYSTEM actor and an honest ``boot_seed`` actor source."""
    org = SimpleNamespace(id=uuid.uuid4())
    session = _creation_session(human_count=1)
    monkeypatch.setattr("farna.auth.passwords.hash_password", lambda pw: "$2b$12$fakehash")

    await _seed_user(session, org, "admin:secret1")

    audit_append_spy.assert_awaited_once()
    kwargs = audit_append_spy.await_args.kwargs
    assert kwargs["org_id"] == org.id
    assert kwargs["event_type"] == "user_seeded"
    assert kwargs["actor_user_id"] is None
    assert kwargs["resource_type"] == "user"
    payload = kwargs["payload_json"]
    assert payload["actor"] == "system"
    assert payload["actor_source"] == "boot_seed"
    assert payload["email"] == "admin"
    assert payload["role"] == "admin"


@pytest.mark.anyio
async def test_seed_modulo_user_records_runner_grant_as_runner_role(audit_append_spy: AsyncMock, monkeypatch: pytest.MonkeyPatch) -> None:
    """A non-admin seed records the runner role it actually granted."""
    org = SimpleNamespace(id=uuid.uuid4())
    session = _creation_session(human_count=1)
    monkeypatch.setattr("farna.auth.passwords.hash_password", lambda pw: "$2b$12$fakehash")

    await _seed_user(session, org, "user@example.com:secret1")

    audit_append_spy.assert_awaited_once()
    assert audit_append_spy.await_args.kwargs["payload_json"]["role"] == "runner"


@pytest.mark.anyio
async def test_seed_modulo_user_existing_account_records_nothing(audit_append_spy: AsyncMock) -> None:
    """Idempotent re-runs append no event — nothing changed."""
    org = SimpleNamespace(id=uuid.uuid4())
    existing = SimpleNamespace(id=uuid.uuid4(), password_hash="$2b$12$alreadyhashed")
    session = _mock_session(_result(scalar_one_or_none=existing))

    await _seed_user(session, org, "user@example.com:secret1")

    audit_append_spy.assert_not_awaited()


@pytest.mark.anyio
async def test_rehash_existing_user_records_credential_and_role_grant(audit_append_spy: AsyncMock) -> None:
    """A rehash can GRANT the admin role — the credential rotation and the role
    it landed on are recorded together."""
    org = SimpleNamespace(id=uuid.uuid4())
    existing = SimpleNamespace(id=uuid.uuid4(), password_hash=None)
    membership = SimpleNamespace(role="runner")
    session = _mock_session(_result(scalar_one_or_none=membership))

    await rehash_existing_user(session, org, existing, "admin", "$2b$12$newhash")

    audit_append_spy.assert_awaited_once()
    kwargs = audit_append_spy.await_args.kwargs
    assert kwargs["event_type"] == "user_rehashed"
    assert kwargs["actor_user_id"] is None
    assert kwargs["resource_id"] == existing.id
    payload = kwargs["payload_json"]
    assert payload["actor_source"] == "boot_seed"
    assert payload["role"] == "admin"
    assert payload["role_granted"] is True


@pytest.mark.anyio
async def test_rehash_existing_user_noop_role_records_role_granted_false(audit_append_spy: AsyncMock) -> None:
    """A rehash that grants nothing still records the credential change — with
    ``role_granted`` false so the chain never implies an escalation."""
    org = SimpleNamespace(id=uuid.uuid4())
    existing = SimpleNamespace(id=uuid.uuid4(), password_hash="old")
    membership = SimpleNamespace(role="runner")
    session = _mock_session(_result(scalar_one_or_none=membership))

    await rehash_existing_user(session, org, existing, "ops@example.com", "$2b$12$newhash")

    payload = audit_append_spy.await_args.kwargs["payload_json"]
    assert payload["role"] == "runner"
    assert payload["role_granted"] is False


@pytest.mark.anyio
async def test_rehash_existing_user_already_admin_records_role_granted_false(
    audit_append_spy: AsyncMock,
) -> None:
    """``role_granted`` reports the ACTUAL escalation, not the admin email: an
    admin account whose membership is ALREADY admin escalates nothing, so the
    chain must never imply a grant that did not happen."""
    org = SimpleNamespace(id=uuid.uuid4())
    existing = SimpleNamespace(id=uuid.uuid4(), password_hash=None)
    membership = SimpleNamespace(role="admin")
    session = _mock_session(_result(scalar_one_or_none=membership))

    await rehash_existing_user(session, org, existing, "admin", "$2b$12$newhash")

    payload = audit_append_spy.await_args.kwargs["payload_json"]
    assert membership.role == "admin"  # unchanged — nothing was escalated
    assert payload["role"] == "admin"
    assert payload["role_granted"] is False


@pytest.mark.anyio
async def test_rehash_existing_user_creates_admin_membership_records_role_granted_true(
    audit_append_spy: AsyncMock,
) -> None:
    """A missing membership created straight at ``admin`` IS an escalation
    (no membership -> admin), so ``role_granted`` must be true there too."""
    org = SimpleNamespace(id=uuid.uuid4())
    existing = SimpleNamespace(id=uuid.uuid4(), password_hash=None)
    session = _mock_session(_result(scalar_one_or_none=None))

    await rehash_existing_user(session, org, existing, "admin@farna.dev", "$2b$12$newhash")

    payload = audit_append_spy.await_args.kwargs["payload_json"]
    assert session.add.call_args_list[0].args[0].role == "admin"
    assert payload["role"] == "admin"
    assert payload["role_granted"] is True


@pytest.mark.anyio
async def test_audit_failure_never_fails_the_seed(audit_append_spy: AsyncMock, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture) -> None:
    """The grant commits even when its record cannot be written — fail-open
    with a loud log (mirrors the admin create-user route)."""
    audit_append_spy.side_effect = RuntimeError("audit db down")
    org = SimpleNamespace(id=uuid.uuid4())
    session = _creation_session(human_count=1)
    monkeypatch.setattr("farna.auth.passwords.hash_password", lambda pw: "$2b$12$fakehash")

    with caplog.at_level("ERROR"):
        await _seed_user(session, org, "admin:secret1")

    assert session.add.call_count == 2  # account + membership, unharmed
    assert any("db.seed.boot_user_audit_failed" in record.message for record in caplog.records)


@pytest.mark.anyio
async def test_audit_cancellation_is_never_swallowed(audit_append_spy: AsyncMock, monkeypatch: pytest.MonkeyPatch) -> None:
    """``CancelledError`` is the one exception the fail-open record must not
    swallow — a cancelled boot seed must actually stop."""
    audit_append_spy.side_effect = asyncio.CancelledError()
    org = SimpleNamespace(id=uuid.uuid4())
    session = _creation_session(human_count=1)
    monkeypatch.setattr("farna.auth.passwords.hash_password", lambda pw: "$2b$12$fakehash")

    with pytest.raises(asyncio.CancelledError):
        await _seed_user(session, org, "admin:secret1")


@pytest.mark.anyio
async def test_first_tenant_organisation_excludes_sentinel_orgs() -> None:
    """FAR-2581: the orphan + registry sentinel orgs are never a user's org."""
    from sqlalchemy.dialects import postgresql

    from farna.db.models.organisation import REGISTRY_ORG_ID, SYSTEM_ORG_ID
    from farna.db.seed import first_tenant_organisation

    captured: list[Any] = []

    async def _execute(stmt: Any) -> Any:
        captured.append(stmt)
        return _result(scalar_one_or_none=None)

    session = MagicMock()
    session.execute = _execute
    assert await first_tenant_organisation(session) is None
    sql = str(captured[0].compile(dialect=postgresql.dialect(), compile_kwargs={"literal_binds": True}))
    assert str(SYSTEM_ORG_ID) in sql
    assert str(REGISTRY_ORG_ID) in sql
    assert "NOT IN" in sql
    assert "deleted_at IS NULL" in sql
    # A suspended/archived tenant is never "the" tenant for a new admin; the
    # predicate is single-sourced with db.crud.organisation.is_login_active_org.
    assert "'active'" in sql


@pytest.mark.anyio
async def test_ensure_default_organisation_reuses_existing_tenant_org() -> None:
    from farna.db.seed import ensure_default_organisation

    org = SimpleNamespace(id=uuid.uuid4())
    session = _mock_session(_result(scalar_one_or_none=org))
    found, created = await ensure_default_organisation(session)
    assert found is org
    assert created is False
    assert session.add.call_count == 0


@pytest.mark.anyio
async def test_ensure_default_organisation_creates_org_and_default_workspace(monkeypatch: pytest.MonkeyPatch) -> None:
    from farna.db.models.organisation import Organisation
    from farna.db.models.workspace import Workspace
    from farna.db.seed import ensure_default_organisation

    session = _mock_session(_result(scalar_one_or_none=None))
    set_rls_org = AsyncMock()
    monkeypatch.setattr("farna.db.seed.set_rls_org", set_rls_org)

    org, created = await ensure_default_organisation(session)

    assert created is True
    assert isinstance(org, Organisation)
    assert org.slug == "default"
    added = [call.args[0] for call in session.add.call_args_list]
    assert len(added) == 2
    assert isinstance(added[0], Organisation)
    assert isinstance(added[1], Workspace)
    assert added[1].organisation_id == org.id
    set_rls_org.assert_awaited_once_with(session, org.id)
    assert session.flush.await_count == 2
