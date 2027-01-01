"""Targeted coverage tests for ``farna.api.main`` (FAR-573).

Complements test_main.py (which covers ``_verify_db_connectivity``) by
exercising the boot path the existing suite leaves uncovered: the migration
runner + advisory lock, boot guards and seeds, the full lifespan (startup +
teardown), license/OTel configuration, plugin discovery, and the retention
loop. Unit tier: every external seam (DB engine/factory, alembic, Redis,
checkpointer, seed CRUD) is patched at its module boundary - nothing connects
to a database server (the alignment tests use a throwaway SQLite file).
"""

import asyncio
import logging
import os
import uuid
from contextlib import suppress
from pathlib import Path
from types import SimpleNamespace
from typing import Any, ClassVar, Self
from unittest.mock import ANY, AsyncMock, MagicMock

import pytest
from cryptography.fernet import Fernet
from sqlalchemy import create_engine, text
from sqlalchemy.exc import SQLAlchemyError

import farna.api.main as main
from farna.db import alignment
from farna.db import capacity as db_capacity
from farna.settings import Settings
from tests.unit.api.mock_session import configure_rls_preamble

# The unpatched in-process alignment evaluation, captured before any test
# helper replaces the seam with an AsyncMock (FAR-3349 tests exercise the real
# wiring against a SQLite database).
_REAL_ALIGNMENT_REPORT = main._alignment_report


@pytest.fixture(autouse=True)
def _audit_append_spy(monkeypatch: pytest.MonkeyPatch) -> AsyncMock:
    """Spy the FARNA_CONTROL_USERS seeder's audit append (FAR-1561).

    The real append would run against the mocked sessions here (and their
    ``session.add`` accounting, which the seed tests assert on), so it is
    replaced and asserted on through the same seam the promoted-seeder tests
    use (``tests/unit/db/test_seed_users.py``).
    """
    spy = AsyncMock(return_value=MagicMock())
    monkeypatch.setattr("farna.core.audit_logger.append_audit_event", spy)
    return spy


# ── _seed_modulo_users / _seed_modulo_user / _rehash_existing_user ──


@pytest.mark.anyio
async def test_seed_modulo_users_empty_env(monkeypatch: pytest.MonkeyPatch) -> None:
    settings = _make_settings(users="")
    session = _mock_session()
    _patch_db_seams(monkeypatch, _mock_engine(), _mock_factory(session))
    await main._seed_modulo_users(settings)
    assert session.add.call_count == 0


@pytest.mark.anyio
async def test_seed_modulo_users_no_org_creates_default_org(monkeypatch: pytest.MonkeyPatch) -> None:
    """FAR-2581: with no TENANT org the seeder creates the default org, never skips into a sentinel."""
    from farna.db.models.organisation import Organisation
    from farna.db.models.workspace import Workspace

    settings = _make_settings(users="admin:secret1")
    session = _mock_session(_result(scalar_one_or_none=None, scalar_one=1))
    _patch_db_seams(monkeypatch, _mock_engine(), _mock_factory(session))
    monkeypatch.setattr("farna.auth.passwords.hash_password", lambda pw: "$2b$12$fakehash")
    await main._seed_modulo_users(settings)
    created_org = session.add.call_args_list[0].args[0]
    assert isinstance(created_org, Organisation)
    assert created_org.slug == "default"
    created_workspace = session.add.call_args_list[1].args[0]
    assert isinstance(created_workspace, Workspace)
    assert created_workspace.organisation_id == created_org.id
    assert session.add.call_count == 4  # default org + default workspace + account + membership


@pytest.mark.anyio
async def test_seed_modulo_users_new_user(monkeypatch: pytest.MonkeyPatch) -> None:
    settings = _make_settings(users="user@example.com:secret1")
    org = SimpleNamespace(id=uuid.uuid4())
    session = _session_with_results([_result(scalar_one_or_none=org), _result(scalar_one_or_none=None, scalar_one=1)])
    _patch_db_seams(monkeypatch, _mock_engine(), _mock_factory(session))
    monkeypatch.setattr("farna.auth.passwords.hash_password", lambda pw: "$2b$12$fakehash")
    await main._seed_modulo_users(settings)
    assert session.add.call_count == 2


@pytest.mark.anyio
async def test_seed_modulo_user_admin_email_gets_admin_role(monkeypatch: pytest.MonkeyPatch) -> None:
    org = SimpleNamespace(id=uuid.uuid4())
    session = _mock_session(_result(scalar_one_or_none=None, scalar_one=1))
    monkeypatch.setattr("farna.auth.passwords.hash_password", lambda pw: "$2b$12$fakehash")
    await main._seed_modulo_user(session, org, "admin:secret1")
    added_membership = session.add.call_args_list[1].args[0]
    assert added_membership.role == "admin"


@pytest.mark.anyio
async def test_seed_modulo_user_runner_role(monkeypatch: pytest.MonkeyPatch) -> None:
    org = SimpleNamespace(id=uuid.uuid4())
    session = _mock_session(_result(scalar_one_or_none=None, scalar_one=1))
    monkeypatch.setattr("farna.auth.passwords.hash_password", lambda pw: "$2b$12$fakehash")
    await main._seed_modulo_user(session, org, "user@example.com:secret1")
    added_membership = session.add.call_args_list[1].args[0]
    assert added_membership.role == "runner"


@pytest.mark.anyio
async def test_seed_modulo_user_skips_entries_without_colon() -> None:
    org = SimpleNamespace(id=uuid.uuid4())
    session = _mock_session(_result(scalar_one_or_none=None))
    await main._seed_modulo_user(session, org, "no-colon-entry")
    await main._seed_modulo_user(session, org, ":password-only")
    await main._seed_modulo_user(session, org, "   ")
    assert session.add.call_count == 0


@pytest.mark.anyio
async def test_seed_modulo_user_existing_hashed_noop() -> None:
    org = SimpleNamespace(id=uuid.uuid4())
    existing = SimpleNamespace(id=uuid.uuid4(), password_hash="$2b$12$alreadyhashed")
    session = _mock_session(_result(scalar_one_or_none=existing))
    await main._seed_modulo_user(session, org, "user@example.com:secret1")
    assert session.add.call_count == 0


@pytest.mark.anyio
async def test_rehash_existing_user_updates_role_for_admin_email() -> None:
    org = SimpleNamespace(id=uuid.uuid4())
    existing = SimpleNamespace(id=uuid.uuid4(), password_hash=None)
    membership = SimpleNamespace(role="runner")
    session = _mock_session(_result(scalar_one_or_none=membership))
    await main._rehash_existing_user(session, org, existing, "admin", "$2b$12$newhash")
    assert existing.password_hash == "$2b$12$newhash"
    assert membership.role == "admin"


@pytest.mark.anyio
async def test_rehash_existing_user_creates_missing_membership() -> None:
    org = SimpleNamespace(id=uuid.uuid4())
    existing = SimpleNamespace(id=uuid.uuid4(), password_hash=None)
    session = _mock_session(_result(scalar_one_or_none=None))
    await main._rehash_existing_user(session, org, existing, "user@example.com", "$2b$12$newhash")
    added = session.add.call_args.args[0]
    assert added.role == "runner"
    assert added.organisation_id == org.id


# ── _seed_sso_providers ──


@pytest.mark.anyio
async def test_seed_sso_providers_empty(monkeypatch: pytest.MonkeyPatch) -> None:
    session = _mock_session()
    _patch_db_seams(monkeypatch, _mock_engine(), _mock_factory(session))
    await main._seed_sso_providers(_make_settings(oidc_providers=""))
    await main._seed_sso_providers(_make_settings(oidc_providers="[]"))
    assert session.add.call_count == 0


@pytest.mark.anyio
async def test_seed_sso_providers_already_exist(monkeypatch: pytest.MonkeyPatch) -> None:
    settings = _make_settings(oidc_providers='[{"provider_id": "p1", "client_id": "c1", "client_secret": "s1", "discovery_url": "https://d"}]')
    session = _mock_session(_result(scalar_one_or_none=MagicMock()))
    _patch_db_seams(monkeypatch, _mock_engine(), _mock_factory(session))
    await main._seed_sso_providers(settings)
    assert session.add.call_count == 0


@pytest.mark.anyio
async def test_seed_sso_providers_no_org(monkeypatch: pytest.MonkeyPatch) -> None:
    settings = _make_settings(oidc_providers='[{"provider_id": "p1", "client_id": "c1", "client_secret": "s1", "discovery_url": "https://d"}]')
    session = _mock_session(_result(scalar_one_or_none=None))
    _patch_db_seams(monkeypatch, _mock_engine(), _mock_factory(session))
    await main._seed_sso_providers(settings)
    assert session.add.call_count == 0


@pytest.mark.anyio
async def test_seed_sso_providers_invalid_json(monkeypatch: pytest.MonkeyPatch) -> None:
    settings = _make_settings(oidc_providers="not-json")
    org = SimpleNamespace(id=uuid.uuid4())
    session = _mock_session(_result(scalar_one_or_none=org))
    _patch_db_seams(monkeypatch, _mock_engine(), _mock_factory(session))
    await main._seed_sso_providers(settings)
    assert session.add.call_count == 0


@pytest.mark.anyio
async def test_seed_sso_providers_entry_missing_fields_skipped(monkeypatch: pytest.MonkeyPatch) -> None:
    settings = _make_settings(oidc_providers='[{"provider_id": "p1"}]')
    org = SimpleNamespace(id=uuid.uuid4())
    session = _mock_session(_result(scalar_one_or_none=org))
    _patch_db_seams(monkeypatch, _mock_engine(), _mock_factory(session))
    await main._seed_sso_providers(settings)
    assert session.add.call_count == 0


@pytest.mark.anyio
async def test_seed_sso_providers_valid_entry_seeded(monkeypatch: pytest.MonkeyPatch) -> None:
    settings = _make_settings(oidc_providers='[{"provider_id": "p1", "client_id": "c1", "client_secret": "s1", "discovery_url": "https://d"}]')
    org = SimpleNamespace(id=uuid.uuid4())
    session = _session_with_results([_result(scalar_one_or_none=None), _result(scalar_one_or_none=org)])
    _patch_db_seams(monkeypatch, _mock_engine(), _mock_factory(session))
    await main._seed_sso_providers(settings)
    assert session.add.call_count == 1


# ── _seed_system_schemas / _seed_environment_profiles ──


@pytest.mark.anyio
async def test_seed_system_schemas_no_accounts(monkeypatch: pytest.MonkeyPatch) -> None:
    session = _mock_session(_result(scalars=[], scalar_one_or_none=None))
    _patch_db_seams(monkeypatch, _mock_engine(), _mock_factory(session))
    seed = AsyncMock()
    monkeypatch.setattr("farna.db.seed.seed_system_schemas", seed)
    await main._seed_system_schemas(_make_settings())
    assert seed.await_count == 0


@pytest.mark.anyio
async def test_seed_system_schemas_admin_found(monkeypatch: pytest.MonkeyPatch) -> None:
    orgs = [SimpleNamespace(id=uuid.uuid4()), SimpleNamespace(id=uuid.uuid4())]
    admin = SimpleNamespace(id=uuid.uuid4())
    session = _mock_session()
    results = [_result(scalars=orgs), _result(scalar_one_or_none=admin)]

    async def _execute(*_a: object, **_kw: object) -> MagicMock:
        return results.pop(0) if results else results[-1]

    session.execute = AsyncMock(side_effect=_execute)
    _patch_db_seams(monkeypatch, _mock_engine(), _mock_factory(session))
    seed = AsyncMock()
    monkeypatch.setattr("farna.db.seed.seed_system_schemas", seed)
    await main._seed_system_schemas(_make_settings())
    assert seed.await_count == 2


def _patch_env_profile_seed(
    monkeypatch: pytest.MonkeyPatch,
    *,
    session: AsyncMock,
    org: Any,
    admin: Any,
    calls: list[str] | None = None,
) -> AsyncMock:
    """Wire the seeder's seams (FAR-2803): org resolver, RLS bind, template seed."""
    _patch_db_seams(monkeypatch, _mock_engine(), _mock_factory(session))
    record = calls if calls is not None else []

    async def _first_tenant_organisation(_session: object) -> Any:
        record.append("org")
        return org

    async def _set_rls_org(_session: object, org_id: uuid.UUID) -> None:
        assert org is not None
        assert org_id == org.id
        record.append("rls")

    seeded = AsyncMock(side_effect=lambda *_a, **_kw: record.append("seed"))
    monkeypatch.setattr("farna.db.seed.first_tenant_organisation", _first_tenant_organisation)
    monkeypatch.setattr("farna.db.rls.set_rls_org", _set_rls_org)
    monkeypatch.setattr("farna.db.seed.seed_bundled_runner_profile", seeded)
    return seeded


@pytest.mark.anyio
async def test_seed_environment_profiles_no_org(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[str] = []
    seeded = _patch_env_profile_seed(monkeypatch, session=_mock_session(_result()), org=None, admin=None, calls=calls)
    await main._seed_environment_profiles(_make_settings())
    assert calls == ["org"]
    assert seeded.await_count == 0


@pytest.mark.anyio
async def test_seed_environment_profiles_binds_rls_before_seeding(monkeypatch: pytest.MonkeyPatch) -> None:
    """FAR-2803: the RLS bind must precede the template seed (and its existence read)."""
    org = SimpleNamespace(id=uuid.uuid4())
    admin = SimpleNamespace(id=uuid.uuid4())
    calls: list[str] = []
    seeded = _patch_env_profile_seed(
        monkeypatch,
        session=_mock_session(_result(scalar_one_or_none=admin)),
        org=org,
        admin=admin,
        calls=calls,
    )
    await main._seed_environment_profiles(_make_settings())
    assert calls == ["org", "rls", "seed"]
    seeded.assert_awaited_once_with(ANY, org.id, admin.id)


@pytest.mark.anyio
async def test_seed_environment_profiles_no_admin(monkeypatch: pytest.MonkeyPatch) -> None:
    org = SimpleNamespace(id=uuid.uuid4())
    calls: list[str] = []
    seeded = _patch_env_profile_seed(
        monkeypatch,
        session=_mock_session(_result(scalar_one_or_none=None)),
        org=org,
        admin=None,
        calls=calls,
    )
    await main._seed_environment_profiles(_make_settings())
    assert calls == ["org", "rls"]
    assert seeded.await_count == 0


@pytest.mark.anyio
async def test_seed_environment_profiles_first_account_fallback(monkeypatch: pytest.MonkeyPatch) -> None:
    org = SimpleNamespace(id=uuid.uuid4())
    first_account = SimpleNamespace(id=uuid.uuid4())
    session = _mock_session()
    results = [_result(scalar_one_or_none=None), _result(scalar_one_or_none=first_account)]

    async def _execute(*_a: object, **_kw: object) -> MagicMock:
        return results.pop(0) if results else results[-1]

    session.execute = AsyncMock(side_effect=_execute)
    seeded = _patch_env_profile_seed(monkeypatch, session=session, org=org, admin=first_account)
    await main._seed_environment_profiles(_make_settings())
    seeded.assert_awaited_once_with(ANY, org.id, first_account.id)


# ── _init_checkpointer / _run_retention_loop ──


def _checkpointer_mock() -> MagicMock:
    saver = MagicMock()
    saver.setup = AsyncMock()
    cm = MagicMock()
    cm.__aenter__ = AsyncMock(return_value=saver)
    cm.__aexit__ = AsyncMock(return_value=False)
    cls = MagicMock()
    cls.from_conn_string = MagicMock(return_value=cm)
    return cls


@pytest.mark.anyio
async def test_init_checkpointer_success(monkeypatch: pytest.MonkeyPatch) -> None:
    from farna.core import health as health_mod

    monkeypatch.setattr(health_mod, "_checkpointer_boot_state", dict(health_mod._checkpointer_boot_state))
    cls = _checkpointer_mock()
    monkeypatch.setattr("farna.core.pipeline_engine.modulo_saver.ModuloPostgresSaver", cls)
    await main._init_checkpointer("postgresql://u:p@h/db", _FERNET_KEY, "")
    assert cls.from_conn_string.call_count == 1
    assert health_mod._checkpointer_boot_state["status"] == "ok"


@pytest.mark.anyio
async def test_init_checkpointer_failure_is_non_fatal(monkeypatch: pytest.MonkeyPatch) -> None:
    from farna.core import health as health_mod

    monkeypatch.setattr(health_mod, "_checkpointer_boot_state", dict(health_mod._checkpointer_boot_state))
    cls = MagicMock()
    cls.from_conn_string = MagicMock(side_effect=RuntimeError("conn refused"))
    monkeypatch.setattr("farna.core.pipeline_engine.modulo_saver.ModuloPostgresSaver", cls)
    await main._init_checkpointer("postgresql://u:p@h/db", _FERNET_KEY, "")
    assert cls.from_conn_string.call_count == 1
    assert health_mod._checkpointer_boot_state["status"] == "failed"
    assert "RuntimeError" in health_mod._checkpointer_boot_state["detail"]


@pytest.mark.anyio
async def test_run_retention_loop_logs_and_exits_on_cancel(monkeypatch: pytest.MonkeyPatch) -> None:
    session = _mock_session()
    _patch_db_seams(monkeypatch, _mock_engine(), _mock_factory(session))
    batch = AsyncMock(side_effect=[RuntimeError("blip"), 3])
    monkeypatch.setattr("farna.db.crud.run.batch_delete_old_terminal_runs", batch)

    sleep_calls = {"n": 0}

    async def _fake_sleep(_seconds: int) -> None:
        sleep_calls["n"] += 1
        if sleep_calls["n"] >= 2:
            raise asyncio.CancelledError

    monkeypatch.setattr(main, "asyncio", SimpleNamespace(sleep=_fake_sleep, CancelledError=asyncio.CancelledError))
    with suppress(asyncio.CancelledError):
        await main._run_retention_loop()
    assert batch.await_count == 2


# ── _configure_license_and_otel / _discover_plugins ──


def test_configure_license_and_otel_defaults(monkeypatch: pytest.MonkeyPatch) -> None:
    setup_otel = MagicMock()
    monkeypatch.setattr(main, "setup_otel", setup_otel)
    monkeypatch.setattr("farna.core.license.check_production_public_key", MagicMock())
    main._configure_license_and_otel(_make_settings())
    assert setup_otel.call_count == 1


def test_configure_license_sets_public_key(monkeypatch: pytest.MonkeyPatch) -> None:
    setup_otel = MagicMock()
    monkeypatch.setattr(main, "setup_otel", setup_otel)
    set_public_key = MagicMock()
    monkeypatch.setattr("farna.core.license.set_public_key", set_public_key)
    monkeypatch.setattr("farna.core.license.check_production_public_key", MagicMock())
    settings = _make_settings(license_public_key="test-public-key")
    main._configure_license_and_otel(settings)
    assert set_public_key.call_count == 1


def test_configure_license_production_check_failure_is_non_fatal(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(main, "setup_otel", MagicMock())
    check = MagicMock(side_effect=RuntimeError("bad key"))
    monkeypatch.setattr("farna.core.license.check_production_public_key", check)
    main._configure_license_and_otel(_make_settings())
    assert check.call_count == 1


def test_configure_license_sqlite_mode(monkeypatch: pytest.MonkeyPatch) -> None:
    setup_otel = MagicMock()
    monkeypatch.setattr(main, "setup_otel", setup_otel)
    monkeypatch.setattr("farna.core.license.check_production_public_key", MagicMock())
    main._configure_license_and_otel(_make_settings(db="sqlite"))
    assert setup_otel.call_count == 1


def test_configure_license_requires_redis() -> None:
    settings = _make_settings(redis_url="")
    with pytest.raises(RuntimeError, match="REDIS_URL"):
        main._configure_license_and_otel(settings)


# ── _discover_plugins ──


def test_discover_plugins_disabled(monkeypatch: pytest.MonkeyPatch) -> None:
    get_registry = MagicMock()
    monkeypatch.setattr("farna.core.plugin_registry.get_plugin_registry", get_registry)
    main._discover_plugins(_make_settings(plugin_discovery=False))
    assert get_registry.call_count == 0


def test_discover_plugins_none_found(monkeypatch: pytest.MonkeyPatch) -> None:
    registry = MagicMock()
    registry.discover_plugins = MagicMock(return_value=[])
    monkeypatch.setattr("farna.core.plugin_registry.get_plugin_registry", MagicMock(return_value=registry))
    main._discover_plugins(_make_settings(plugin_discovery=True))
    assert registry.discover_plugins.call_count == 1


def test_discover_plugins_found(monkeypatch: pytest.MonkeyPatch) -> None:
    plugin = MagicMock()
    plugin.PLUGIN_ID = "p1"
    registry = MagicMock()
    registry.discover_plugins = MagicMock(return_value=[plugin])
    monkeypatch.setattr("farna.core.plugin_registry.get_plugin_registry", MagicMock(return_value=registry))
    main._discover_plugins(_make_settings(plugin_discovery=True))
    assert registry.discover_plugins.call_count == 1


# ── _register_shutdown_manager / _start_background_tasks / _teardown ──


@pytest.mark.anyio
async def test_register_shutdown_manager_and_shutdown(monkeypatch: pytest.MonkeyPatch) -> None:
    engine = MagicMock()
    engine.dispose = AsyncMock()
    monkeypatch.setattr(main, "get_or_create_engine", lambda _s: engine)
    main._register_shutdown_manager(_make_settings())
    await main._shutdown_manager.shutdown()
    assert engine.dispose.await_count == 1


def test_register_shutdown_manager_failure_is_non_fatal(monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture) -> None:
    monkeypatch.setattr(main, "get_or_create_engine", MagicMock(side_effect=RuntimeError("boom")))
    with caplog.at_level(logging.WARNING, logger="farna.api.main"):
        main._register_shutdown_manager(_make_settings())
    assert any("shutdown_manager_init_failed" in rec.message for rec in caplog.records)


@pytest.mark.anyio
async def test_start_and_teardown_background_tasks_with_watchdog(monkeypatch: pytest.MonkeyPatch) -> None:
    settings = _make_settings(watchdog_enabled=True)

    async def _fake_watchdog(_settings: object) -> None:
        await asyncio.sleep(3600)

    monkeypatch.setattr("farna.core.watchdog.worker_liveness.run_worker_liveness_watchdog", _fake_watchdog)
    monkeypatch.setattr(main, "configure_event_bus", AsyncMock())
    monkeypatch.setattr("farna.core.events.redis_broker.RedisEventBroker", MagicMock())

    expiry_instance = MagicMock()
    expiry_instance.start = MagicMock()
    expiry_instance.stop = AsyncMock()
    monkeypatch.setattr(main, "ClaimExpiryJob", MagicMock(return_value=expiry_instance))

    session = _mock_session()
    _patch_db_seams(monkeypatch, _mock_engine(), _mock_factory(session))

    tasks = await main._start_background_tasks(settings)
    assert tasks["watchdog_task"] is not None
    assert expiry_instance.start.call_count == 1
    await main._teardown_tasks(tasks)
    assert expiry_instance.stop.await_count == 1


# ── Full lifespan (startup + teardown) ──


def _patch_lifespan_seams(monkeypatch: pytest.MonkeyPatch, settings: Settings) -> None:
    engine = _mock_engine(_result(scalar_one=1))
    session = _mock_session()
    _patch_db_seams(monkeypatch, engine, _mock_factory(session))
    monkeypatch.setattr(main, "get_settings", lambda: settings)
    monkeypatch.setattr(main, "_db_is_at_migration_head", AsyncMock(return_value=True))
    monkeypatch.setattr(main, "_alignment_report", AsyncMock(return_value=None))
    monkeypatch.setattr("farna.settings.validate_break_glass_boot", MagicMock())
    monkeypatch.setattr(main, "setup_otel", MagicMock())
    monkeypatch.setattr("farna.core.license.check_production_public_key", MagicMock())
    monkeypatch.setattr("farna.core.license.set_public_key", MagicMock())
    monkeypatch.setattr("farna.db.seed_demo.seed_demo_runtime", AsyncMock(return_value=None))
    monkeypatch.setattr("farna.core.seed_data.cost_components.seed_cost_components", AsyncMock())
    monkeypatch.setattr("farna.core.pipeline_engine.modulo_saver.ModuloPostgresSaver", _checkpointer_mock())
    monkeypatch.setattr("farna.core.runtime_config.store.get_runtime_config_store", MagicMock(return_value=MagicMock()))
    monkeypatch.setattr(main, "configure_event_bus", AsyncMock())
    monkeypatch.setattr("farna.core.events.redis_broker.RedisEventBroker", MagicMock())
    expiry_instance = MagicMock()
    expiry_instance.start = MagicMock()
    expiry_instance.stop = AsyncMock()
    monkeypatch.setattr("farna.core.hitl_manager.expiry_job.ClaimExpiryJob", MagicMock(return_value=expiry_instance))
    monkeypatch.setattr("sqlalchemy.ext.asyncio.AsyncSession", _FakeAsyncSession)


@pytest.mark.anyio
async def test_lifespan_full_boot_and_teardown(monkeypatch: pytest.MonkeyPatch) -> None:
    settings = _make_settings()
    _patch_lifespan_seams(monkeypatch, settings)
    async with main._lifespan(main.app):
        pass
    assert main.app.title == "Farna Control"


@pytest.mark.anyio
async def test_lifespan_primes_cached_hostname_off_the_event_loop(monkeypatch: pytest.MonkeyPatch) -> None:
    """FAR-3509: lifespan startup warms the cached hostname syscall in a worker thread.

    The readiness path calls ``resolve_instance_identity()`` on the event loop;
    priming the cache during startup moves ``socket.gethostname()`` off the
    loop thread so later calls are cache hits.
    """
    import threading

    import farna.settings as settings_mod

    calls: list[int] = []

    def _hostname() -> str:
        calls.append(threading.get_ident())
        return "primed-box"

    settings = _make_settings()
    monkeypatch.delenv("HOSTNAME", raising=False)
    monkeypatch.setattr(settings_mod.socket, "gethostname", _hostname)
    monkeypatch.setattr(main, "get_settings", lambda: settings)
    monkeypatch.setattr(main, "validate_scim_boot_config", lambda settings: None)
    monkeypatch.setattr(main, "_configure_license_and_otel", lambda settings: None)
    monkeypatch.setattr(main, "_discover_plugins", lambda settings: None)
    monkeypatch.setattr(main, "_configure_capacity_platform_probe", lambda settings: None)
    monkeypatch.setattr(main, "_run_boot_guards_and_seeds", AsyncMock())
    monkeypatch.setattr(main, "_register_shutdown_manager", lambda settings: None)
    monkeypatch.setattr(main, "_start_background_tasks", AsyncMock(return_value={}))
    monkeypatch.setattr(main, "_teardown_tasks", AsyncMock())
    monkeypatch.setattr("farna.core.license_bootstrap.restore_persisted_license", AsyncMock())
    monkeypatch.setattr("farna.core.health_alerts.install_event_loop_stall_attribution", MagicMock())

    settings_mod._cached_socket_hostname.cache_clear()
    loop_thread = threading.get_ident()
    try:
        async with main._lifespan(main.app):
            pass
        assert len(calls) == 1
        assert calls[0] != loop_thread
        assert settings_mod.resolve_instance_identity() == "primed-box"
        assert len(calls) == 1
    finally:
        settings_mod._cached_socket_hostname.cache_clear()


@pytest.mark.anyio
async def test_lifespan_seeds_demo_orgs_when_enabled(monkeypatch: pytest.MonkeyPatch) -> None:
    settings = _make_settings(seed_demo_orgs=True)
    _patch_lifespan_seams(monkeypatch, settings)
    seed_demo_orgs = AsyncMock()
    monkeypatch.setattr("farna.core.seed_data.demo_data.seed_demo_orgs", seed_demo_orgs)
    async with main._lifespan(main.app):
        assert main.app.title == "Farna Control"
    assert seed_demo_orgs.await_count == 1


@pytest.mark.anyio
async def test_lifespan_is_fail_open_when_stall_attribution_install_fails(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """FAR-1771: stall attribution is observability, never a boot requirement.
    An install failure is logged and the app still finishes booting instead of
    the exception propagating out of the lifespan."""
    settings = _make_settings()
    _patch_lifespan_seams(monkeypatch, settings)
    monkeypatch.setattr(
        "farna.core.health_alerts.install_event_loop_stall_attribution",
        MagicMock(side_effect=RuntimeError("install boom")),
    )
    with caplog.at_level(logging.ERROR, logger="farna.api.main"):
        async with main._lifespan(main.app):
            pass

    assert "startup.event_loop_stall_attribution_install_failed" in caplog.text


# ── FAR-1992: capacity platform probe installation ──


@pytest.mark.anyio
async def test_lifespan_installs_the_capacity_platform_probe(monkeypatch: pytest.MonkeyPatch) -> None:
    """The API lifespan is one of the TWO production wiring points for the
    platform capacity probe (the other is the SAQ worker startup hook). Both
    call sites are fail-open, so a deleted or typo'd call would leave the whole
    suite green while the feature silently stopped existing in production:
    asserting the installed port is what distinguishes wired from absent.
    """
    settings = _make_settings()
    _patch_lifespan_seams(monkeypatch, settings)
    probe = object()
    factory = MagicMock(return_value=probe)
    monkeypatch.setattr("farna.core.capacity_providers.build_platform_capacity_probe", factory)
    monkeypatch.setattr(db_capacity, "_platform_probe", None)

    async with main._lifespan(main.app):
        assert db_capacity._platform_probe is probe

    factory.assert_called_once_with(settings)


@pytest.mark.anyio
async def test_lifespan_is_fail_open_when_the_capacity_probe_factory_raises(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    settings = _make_settings()
    _patch_lifespan_seams(monkeypatch, settings)
    monkeypatch.setattr(
        "farna.core.capacity_providers.build_platform_capacity_probe",
        MagicMock(side_effect=RuntimeError("factory boom")),
    )
    monkeypatch.setattr(db_capacity, "_platform_probe", None)

    with caplog.at_level(logging.WARNING, logger="farna.api.main"):
        async with main._lifespan(main.app):
            pass

    assert db_capacity._platform_probe is None
    assert "startup.capacity_platform_probe_failed" in caplog.text


_VALID_32 = "a" * 32
_FERNET_KEY = Fernet.generate_key().decode()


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
    # SQLite is test-only: Settings refuses it unless BOTH the ``db``
    # knob and the test-only opt-in agree (ADR 068).
    if values.get("db") == "sqlite":
        values.setdefault("allow_sqlite", True)
    return Settings(**values)  # type: ignore[arg-type]


def _result(
    *,
    scalar: Any = 0,
    scalar_one: Any = True,
    scalar_one_or_none: Any = None,
    rows: list[Any] | None = None,
    scalars: list[Any] | None = None,
) -> MagicMock:
    """A mocked execute() result covering every accessor main.py uses."""
    r = MagicMock()
    r.scalar = MagicMock(return_value=scalar)
    r.scalar_one = MagicMock(return_value=scalar_one)
    r.scalar_one_or_none = MagicMock(return_value=scalar_one_or_none)
    r.fetchall = MagicMock(return_value=rows if rows is not None else [])
    sc = MagicMock()
    sc.all = MagicMock(return_value=scalars if scalars is not None else [])
    r.scalars = MagicMock(return_value=sc)
    return r


def _mock_session(result: MagicMock | None = None) -> AsyncMock:
    session = AsyncMock()
    configure_rls_preamble(session)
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


def _mock_engine(conn_execute_result: MagicMock | None = None) -> MagicMock:
    """Engine whose connect() yields a working async connection."""
    engine = MagicMock()
    conn = AsyncMock()
    conn.execute = AsyncMock(return_value=conn_execute_result if conn_execute_result is not None else MagicMock())
    cm = MagicMock()
    cm.__aenter__ = AsyncMock(return_value=conn)
    cm.__aexit__ = AsyncMock(return_value=None)
    engine.connect = MagicMock(return_value=cm)
    return engine


def _session_with_results(results: list[MagicMock]) -> AsyncMock:
    """Mock session whose execute() pops from ``results`` (last repeats)."""
    session = _mock_session()
    queue = list(results)

    async def _execute(*_a: object, **_kw: object) -> MagicMock:
        return queue.pop(0) if len(queue) > 1 else queue[0]

    session.execute = AsyncMock(side_effect=_execute)
    return session


def _mock_factory(session: AsyncMock) -> MagicMock:
    """Session factory whose ``factory()`` yields the given mock session."""
    cm = MagicMock()
    cm.__aenter__ = AsyncMock(return_value=session)
    cm.__aexit__ = AsyncMock(return_value=False)
    return MagicMock(return_value=cm)


def _patch_db_seams(monkeypatch: pytest.MonkeyPatch, engine: MagicMock, factory: MagicMock) -> None:
    """Patch the engine/factory seams both at module level and function-local."""
    monkeypatch.setattr(main, "get_or_create_engine", lambda _settings: engine)
    monkeypatch.setattr("farna.api.dependencies.get_or_create_engine", lambda _settings: engine)
    monkeypatch.setattr("farna.api.dependencies.get_or_create_session_factory", lambda _engine: factory)


class _FakeAsyncSession:
    """Drop-in for ``sqlalchemy.ext.asyncio.AsyncSession`` in _seed_tier_catalog."""

    instantiations: ClassVar[list["_FakeAsyncSession"]] = []

    def __init__(self, *_a: object, **_kw: object) -> None:
        _FakeAsyncSession.instantiations.append(self)
        self.begin_cm = AsyncMock()
        self.begin_cm.__aenter__ = AsyncMock(return_value=None)
        self.begin_cm.__aexit__ = AsyncMock(return_value=False)

    async def __aenter__(self) -> Self:
        return self

    async def __aexit__(self, *_exc: object) -> bool:
        return False

    def begin(self) -> AsyncMock:
        return self.begin_cm

    async def execute(self, *_a: object, **_kw: object) -> MagicMock:
        return MagicMock()


# ── _resolve_alembic_ini / _db_is_at_migration_head ──


def test_resolve_alembic_ini_finds_backend_config() -> None:
    path = main._resolve_alembic_ini()
    assert path.name == "alembic.ini"
    assert path.exists() is True


@pytest.mark.anyio
async def test_db_is_at_migration_head_true(monkeypatch: pytest.MonkeyPatch) -> None:
    script_dir = MagicMock()
    script_dir.get_current_head = MagicMock(return_value="head123")
    monkeypatch.setattr("alembic.script.ScriptDirectory.from_config", MagicMock(return_value=script_dir))
    monkeypatch.setattr(main, "get_or_create_engine", lambda _s: _mock_engine(_result(rows=[("head123",)])))
    assert await main._db_is_at_migration_head(_make_settings()) is True


@pytest.mark.anyio
async def test_db_is_at_migration_head_false_on_version_mismatch(monkeypatch: pytest.MonkeyPatch) -> None:
    script_dir = MagicMock()
    script_dir.get_current_head = MagicMock(return_value="head123")
    monkeypatch.setattr("alembic.script.ScriptDirectory.from_config", MagicMock(return_value=script_dir))
    monkeypatch.setattr(main, "get_or_create_engine", lambda _s: _mock_engine(_result(rows=[("old123",)])))
    assert await main._db_is_at_migration_head(_make_settings()) is False


@pytest.mark.anyio
async def test_db_is_at_migration_head_false_when_query_fails(monkeypatch: pytest.MonkeyPatch) -> None:
    script_dir = MagicMock()
    script_dir.get_current_head = MagicMock(return_value="head123")
    monkeypatch.setattr("alembic.script.ScriptDirectory.from_config", MagicMock(return_value=script_dir))
    engine = MagicMock()
    conn = AsyncMock()
    conn.execute = AsyncMock(side_effect=RuntimeError("no table"))
    cm = MagicMock()
    cm.__aenter__ = AsyncMock(return_value=conn)
    cm.__aexit__ = AsyncMock(return_value=None)
    engine.connect = MagicMock(return_value=cm)
    monkeypatch.setattr(main, "get_or_create_engine", lambda _s: engine)
    assert await main._db_is_at_migration_head(_make_settings()) is False


@pytest.mark.anyio
async def test_db_is_at_migration_head_false_when_head_unresolvable(monkeypatch: pytest.MonkeyPatch) -> None:
    script_dir = MagicMock()
    script_dir.get_current_head = MagicMock(return_value=None)
    monkeypatch.setattr("alembic.script.ScriptDirectory.from_config", MagicMock(return_value=script_dir))
    assert await main._db_is_at_migration_head(_make_settings()) is False


@pytest.mark.anyio
async def test_db_is_at_migration_head_false_when_scriptdir_raises(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("alembic.script.ScriptDirectory.from_config", MagicMock(side_effect=RuntimeError("bad ini")))
    assert await main._db_is_at_migration_head(_make_settings()) is False


# ── _assert_single_alembic_head (FAR-902) ──


@pytest.mark.anyio
async def test_alembic_head_guard_single_head_logs_info(monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture) -> None:
    """Single head → info log, no warning, no error."""
    script_dir = MagicMock()
    script_dir.get_heads = MagicMock(return_value=["abc123"])
    monkeypatch.setattr("alembic.script.ScriptDirectory.from_config", MagicMock(return_value=script_dir))
    monkeypatch.setattr("farna.db.migrations.env._to_sync_url", lambda url: url)
    monkeypatch.setattr("alembic.config.Config", MagicMock())

    with caplog.at_level(logging.INFO, logger="farna.api.main"):
        await main._assert_single_alembic_head(_make_settings())

    assert any("startup.single_alembic_head" in rec.message for rec in caplog.records)
    assert not any("startup.multiple_alembic_heads" in rec.message for rec in caplog.records)
    assert not any("startup.alembic_head_check_failed" in rec.message for rec in caplog.records)


@pytest.mark.anyio
async def test_alembic_head_guard_multiple_heads_logs_warning(monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture) -> None:
    """Multiple heads → loud WARNING (non-fatal, not a crash)."""
    script_dir = MagicMock()
    script_dir.get_heads = MagicMock(return_value=["head_a", "head_b"])
    monkeypatch.setattr("alembic.script.ScriptDirectory.from_config", MagicMock(return_value=script_dir))
    monkeypatch.setattr("farna.db.migrations.env._to_sync_url", lambda url: url)
    monkeypatch.setattr("alembic.config.Config", MagicMock())

    with caplog.at_level(logging.WARNING, logger="farna.api.main"):
        await main._assert_single_alembic_head(_make_settings())

    assert any("startup.multiple_alembic_heads" in rec.message for rec in caplog.records)
    assert not any("startup.alembic_head_check_failed" in rec.message for rec in caplog.records)


@pytest.mark.anyio
async def test_alembic_head_guard_get_heads_returns_list_not_string(monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture) -> None:
    """get_heads() returning list[str] must NOT raise AttributeError.

    Before the fix, _get_heads called .split(",") on the list, which raised
    AttributeError — caught by the outer except Exception and silently swallowed.
    This test verifies the guard actually executes with a real list return.
    """
    script_dir = MagicMock()
    script_dir.get_heads = MagicMock(return_value=["head_a", "head_b", "head_c"])
    monkeypatch.setattr("alembic.script.ScriptDirectory.from_config", MagicMock(return_value=script_dir))
    monkeypatch.setattr("farna.db.migrations.env._to_sync_url", lambda url: url)
    monkeypatch.setattr("alembic.config.Config", MagicMock())

    with caplog.at_level(logging.WARNING, logger="farna.api.main"):
        await main._assert_single_alembic_head(_make_settings())

    assert any("startup.multiple_alembic_heads" in rec.message for rec in caplog.records)
    assert not any("startup.alembic_head_check_failed" in rec.message for rec in caplog.records)


@pytest.mark.anyio
async def test_alembic_head_guard_exception_logs_error_not_warning(monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture) -> None:
    """When the guard itself fails, the error must be observable at ERROR level."""
    monkeypatch.setattr("alembic.script.ScriptDirectory.from_config", MagicMock(side_effect=RuntimeError("broken")))
    monkeypatch.setattr("farna.db.migrations.env._to_sync_url", lambda url: url)
    monkeypatch.setattr("alembic.config.Config", MagicMock())

    with caplog.at_level(logging.ERROR, logger="farna.api.main"):
        await main._assert_single_alembic_head(_make_settings())

    assert any("startup.alembic_head_check_failed" in rec.message for rec in caplog.records)


def test_alembic_head_guard_old_code_would_raise_attribute_error() -> None:
    """Proof that the OLD code (list.split(',')) raised AttributeError.

    The old _get_heads returned ``heads.split(",") if heads else []`` where
    heads is list[str]. Calling .split(",") on a list raises AttributeError.
    This test reproduces that failure directly.
    """
    heads: list[str] = ["head_a", "head_b"]
    with pytest.raises(AttributeError, match="split"):
        heads.split(",")  # type: ignore[attr-defined]


@pytest.mark.anyio
async def test_alembic_head_guard_get_heads_returns_string(monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture) -> None:
    """A legacy string return from ``get_heads()`` is split, not iterated.

    Covers the ``isinstance(heads, str)`` compatibility arm: an older/broken
    ScriptDirectory returning ``"a,b"`` must be split into two heads and warn.
    """
    script_dir = MagicMock()
    script_dir.get_heads = MagicMock(return_value="head_a,head_b")
    monkeypatch.setattr("alembic.script.ScriptDirectory.from_config", MagicMock(return_value=script_dir))
    monkeypatch.setattr("farna.db.migrations.env._to_sync_url", lambda url: url)
    monkeypatch.setattr("alembic.config.Config", MagicMock())

    with caplog.at_level(logging.WARNING, logger="farna.api.main"):
        await main._assert_single_alembic_head(_make_settings())

    assert any("startup.multiple_alembic_heads" in rec.message for rec in caplog.records)
    assert not any("startup.alembic_head_check_failed" in rec.message for rec in caplog.records)


@pytest.mark.anyio
async def test_alembic_head_guard_reraises_cancelled(monkeypatch: pytest.MonkeyPatch) -> None:
    """A CancelledError during the guard propagates — it is never swallowed.

    Covers the ``except asyncio.CancelledError: raise`` arm; a shutdown must not
    be converted into the benign "guard could not run" error log.
    """
    monkeypatch.setattr(
        "alembic.script.ScriptDirectory.from_config",
        MagicMock(side_effect=asyncio.CancelledError()),
    )
    monkeypatch.setattr("farna.db.migrations.env._to_sync_url", lambda url: url)
    monkeypatch.setattr("alembic.config.Config", MagicMock())

    with pytest.raises(asyncio.CancelledError):
        await main._assert_single_alembic_head(_make_settings())


# ── _migration_advisory_lock / _run_migrations ──


def _alignment_report(state: str, *, direction: str = "aligned", releases_apart: int | None = 0, message: str | None = None) -> alignment.AlignmentReport:
    """A canned AlignmentReport for the mocked alignment seam."""
    return alignment.AlignmentReport(
        state=state,
        alignment=alignment.AlignmentResult(frozenset(), frozenset()),
        skew=alignment.SkewStatus(direction, releases_apart, True, "test detail"),
        database_release="0.4.10",
        database_release_source="schema_release",
        image_release="0.4.10",
        readable=True,
        message=message,
    )


def _patch_migration_env(monkeypatch: pytest.MonkeyPatch, engine: MagicMock) -> None:
    _patch_db_seams(monkeypatch, engine, _mock_factory(_mock_session()))
    monkeypatch.setattr(main, "_alignment_report", AsyncMock(return_value=_alignment_report(alignment.STATE_OK)))
    monkeypatch.setattr("alembic.command.upgrade", MagicMock())
    monkeypatch.setattr("farna.db.migrations.env._to_sync_url", lambda url: url)
    monkeypatch.setattr("farna.db.migrations.env.set_lock_held_by_caller", MagicMock())


@pytest.mark.anyio
async def test_run_migrations_bootstraps_even_when_already_at_head(monkeypatch: pytest.MonkeyPatch) -> None:
    """FAR-1519: a warm boot must still run the role bootstrap.

    The head fast-path skips the alembic run and the migration lock — but the
    bootstrap sits BEFORE it so a warm boot that later adds
    FARNA_CONTROL_SYSTEM_DATABASE_URL reconciles the farna_control_system password without a
    manual ``python -m farna.db.bootstrap_role`` step.
    """
    monkeypatch.delenv("FARNA_CONTROL_SKIP_BOOT_MIGRATION", raising=False)
    monkeypatch.setattr(main, "_alignment_report", AsyncMock(return_value=_alignment_report(alignment.STATE_OK)))
    monkeypatch.setattr(main, "_db_is_at_migration_head", AsyncMock(return_value=True))
    upgrade = MagicMock()
    monkeypatch.setattr("alembic.command.upgrade", upgrade)
    bootstrap = AsyncMock()
    monkeypatch.setattr(main, "_run_bootstrap", bootstrap)
    await main._run_migrations(_make_settings())
    assert bootstrap.await_count == 1
    assert upgrade.call_count == 0


@pytest.mark.anyio
async def test_run_migrations_acquires_lock_and_upgrades(monkeypatch: pytest.MonkeyPatch) -> None:
    settings = _make_settings()
    monkeypatch.setattr(main, "_db_is_at_migration_head", AsyncMock(return_value=False))
    bootstrap = AsyncMock()
    monkeypatch.setattr(main, "_run_bootstrap", bootstrap)
    _patch_migration_env(monkeypatch, _mock_engine(_result(scalar_one=True)))
    monkeypatch.setattr(
        main,
        "asyncio",
        SimpleNamespace(sleep=AsyncMock(), to_thread=AsyncMock(), CancelledError=asyncio.CancelledError),
    )
    await main._run_migrations(settings)
    assert bootstrap.await_count == 2


@pytest.mark.anyio
async def test_run_migrations_retries_then_fatal(monkeypatch: pytest.MonkeyPatch) -> None:
    settings = _make_settings()
    monkeypatch.setattr(main, "_db_is_at_migration_head", AsyncMock(return_value=False))
    monkeypatch.setattr(main, "_run_bootstrap", AsyncMock())
    _patch_migration_env(monkeypatch, _mock_engine(_result(scalar_one=True)))
    fake_asyncio = SimpleNamespace(
        sleep=AsyncMock(),
        to_thread=AsyncMock(side_effect=SQLAlchemyError("db down")),
        CancelledError=asyncio.CancelledError,
    )
    monkeypatch.setattr(main, "asyncio", fake_asyncio)
    with pytest.raises(RuntimeError, match="FATAL"):
        await main._run_migrations(settings)


@pytest.mark.anyio
async def test_run_migrations_unexpected_error_no_retry(monkeypatch: pytest.MonkeyPatch) -> None:
    settings = _make_settings()
    monkeypatch.setattr(main, "_db_is_at_migration_head", AsyncMock(return_value=False))
    monkeypatch.setattr(main, "_run_bootstrap", AsyncMock())
    _patch_migration_env(monkeypatch, _mock_engine(_result(scalar_one=True)))
    monkeypatch.setattr("alembic.command.upgrade", MagicMock(side_effect=ValueError("boom")))
    fake_asyncio = SimpleNamespace(
        sleep=AsyncMock(),
        to_thread=AsyncMock(side_effect=ValueError("boom")),
        CancelledError=asyncio.CancelledError,
    )
    monkeypatch.setattr(main, "asyncio", fake_asyncio)
    with pytest.raises(RuntimeError, match="FATAL"):
        await main._run_migrations(settings)


def _sqlite_url_with_versions(tmp_path: Path, versions: tuple[str, ...]) -> str:
    """A SQLite database whose alembic_version holds *versions*."""
    url = f"sqlite:///{tmp_path.as_posix()}/lifespan_alignment.db"
    engine = create_engine(url)
    try:
        with engine.begin() as connection:
            connection.execute(text("CREATE TABLE alembic_version (version_num VARCHAR(255) NOT NULL PRIMARY KEY)"))
            for version in versions:
                connection.execute(text("INSERT INTO alembic_version (version_num) VALUES (:v)"), {"v": version})
    finally:
        engine.dispose()
    return url


def _sqlite_url_with_release(tmp_path: Path, versions: tuple[str, ...], release: str) -> str:
    """A SQLite database with a stamped schema_release identity row."""
    url = _sqlite_url_with_versions(tmp_path, versions)
    engine = create_engine(url)
    try:
        with engine.begin() as connection:
            connection.execute(text("CREATE TABLE schema_release (id SMALLINT PRIMARY KEY, release VARCHAR(32) NOT NULL, stamped_at TEXT NOT NULL)"))
            connection.execute(text("INSERT INTO schema_release VALUES (1, :release, '2026-12-15T00:00:00Z')"), {"release": release})
    finally:
        engine.dispose()
    return url


@pytest.mark.parametrize("value", ["1", "true", "TRUE", "yes"])
def test_boot_migration_skip_env_matches_the_entrypoint_truthy_set(value: str, monkeypatch: pytest.MonkeyPatch) -> None:
    """FAR-3349: the lifespan env guard matches the entrypoints' shell case values."""
    monkeypatch.setenv("FARNA_CONTROL_SKIP_BOOT_MIGRATION", value)
    assert main._boot_migration_owned_by_a_separate_step() is True


@pytest.mark.parametrize("value", ["", "0", "false"])
def test_boot_migration_skip_env_ignores_falsy_values(value: str, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("FARNA_CONTROL_SKIP_BOOT_MIGRATION", value)
    assert main._boot_migration_owned_by_a_separate_step() is False


@pytest.mark.anyio
async def test_alignment_report_fails_open_on_unexpected_error(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """ADR 072 Decision 6: an unexpected alignment error is not-ahead, never a boot failure."""

    def _boom(_url: str) -> alignment.AlignmentReport:
        raise RuntimeError("unexpected alignment failure")

    monkeypatch.setattr("farna.db.alignment.evaluate_alignment", _boom)

    with caplog.at_level(logging.WARNING, logger="farna.api.main"):
        report = await _REAL_ALIGNMENT_REPORT(_make_settings())

    assert report is None
    assert "startup.alignment_check_failed" in caplog.text


@pytest.mark.anyio
async def test_run_migrations_skips_when_database_is_ahead(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """FAR-3349 / ADR 072 Decision 3: an ahead database skips the migration loudly.

    Uses the REAL shared alignment evaluation (against SQLite) to prove the
    lifespan path calls it in-process and carries the direction and release
    distance into the log. No alembic run and no at-head probe happen.
    """
    url = _sqlite_url_with_release(tmp_path, ("9999_far_future_release",), "0.4.10")
    monkeypatch.delenv("DATABASE_ADMIN_URL", raising=False)
    monkeypatch.delenv("FARNA_CONTROL_SKIP_BOOT_MIGRATION", raising=False)
    monkeypatch.setattr(alignment, "release_revision_ids", lambda: frozenset({"0001_baseline"}))
    monkeypatch.setattr(alignment, "app_version", lambda: "0.4.9")
    monkeypatch.setattr(main, "_alignment_report", _REAL_ALIGNMENT_REPORT)
    monkeypatch.setattr(main, "_run_bootstrap", AsyncMock())
    head_probe = AsyncMock(return_value=False)
    monkeypatch.setattr(main, "_db_is_at_migration_head", head_probe)
    upgrade = MagicMock()
    monkeypatch.setattr("alembic.command.upgrade", upgrade)

    with caplog.at_level(logging.WARNING, logger="farna.api.main"):
        await main._run_migrations(_make_settings(database_url=url, db="sqlite"))

    assert upgrade.call_count == 0
    assert head_probe.await_count == 0
    assert "startup.migrations_skipped_database_ahead" in caplog.text
    assert "direction=ahead" in caplog.text
    assert "releases_apart=1" in caplog.text
    assert "DATABASE AHEAD" in caplog.text
    assert "by 1 release(s)" in caplog.text


@pytest.mark.anyio
async def test_run_migrations_migrates_when_database_is_behind(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """FAR-3349: a database behind the image still migrates as before.

    Real alignment evaluation reports STATE_OK (behind by release distance) and
    the migration runner executes ``alembic upgrade heads``.
    """
    url = _sqlite_url_with_release(tmp_path, ("0001_baseline",), "0.4.8")
    monkeypatch.delenv("DATABASE_ADMIN_URL", raising=False)
    monkeypatch.delenv("FARNA_CONTROL_SKIP_BOOT_MIGRATION", raising=False)
    monkeypatch.setattr(alignment, "release_revision_ids", lambda: frozenset({"0001_baseline", "0002_head"}))
    monkeypatch.setattr(alignment, "app_version", lambda: "0.4.10")
    monkeypatch.setattr(main, "_alignment_report", _REAL_ALIGNMENT_REPORT)
    bootstrap = AsyncMock()
    monkeypatch.setattr(main, "_run_bootstrap", bootstrap)
    monkeypatch.setattr(main, "_db_is_at_migration_head", AsyncMock(return_value=False))
    _patch_db_seams(monkeypatch, _mock_engine(_result(scalar_one=True)), _mock_factory(_mock_session()))
    monkeypatch.setattr("farna.db.migrations.env._to_sync_url", lambda url: url)
    monkeypatch.setattr("farna.db.migrations.env.set_lock_held_by_caller", MagicMock())
    upgrade = MagicMock()
    monkeypatch.setattr("alembic.command.upgrade", upgrade)

    with caplog.at_level(logging.INFO, logger="farna.api.main"):
        await main._run_migrations(_make_settings(database_url=url, db="sqlite"))

    assert upgrade.call_count == 1
    assert bootstrap.await_count == 2
    assert "startup.migrations_complete" in caplog.text
    assert "migrations_skipped_database_ahead" not in caplog.text


@pytest.mark.anyio
async def test_lifespan_serves_when_database_is_ahead(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """FAR-3349 acceptance: an ahead database skips the migration and the app serves."""
    url = _sqlite_url_with_release(tmp_path, ("9999_far_future_release",), "0.4.10")
    settings = _make_settings(database_url=url, db="sqlite")
    _patch_lifespan_seams(monkeypatch, settings)
    monkeypatch.delenv("DATABASE_ADMIN_URL", raising=False)
    monkeypatch.delenv("FARNA_CONTROL_SKIP_BOOT_MIGRATION", raising=False)
    monkeypatch.setattr(alignment, "release_revision_ids", lambda: frozenset({"0001_baseline"}))
    monkeypatch.setattr(alignment, "app_version", lambda: "0.4.9")
    monkeypatch.setattr(main, "_alignment_report", _REAL_ALIGNMENT_REPORT)
    monkeypatch.setattr(main, "_run_bootstrap", AsyncMock())
    monkeypatch.setattr(main, "_db_is_at_migration_head", AsyncMock(return_value=False))
    upgrade = MagicMock()
    monkeypatch.setattr("alembic.command.upgrade", upgrade)

    async with main._lifespan(main.app):
        pass

    assert upgrade.call_count == 0


@pytest.mark.anyio
async def test_run_migrations_skips_when_a_separate_step_owns_the_schema(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """FAR-3349 single-owner: the Helm Job's skip env wins in the lifespan too.

    The chart sets FARNA_CONTROL_SKIP_BOOT_MIGRATION=1 on every workload and the
    entrypoint already skips; the lifespan must not migrate on the pod's behalf,
    even before consulting alignment or the head probe.
    """
    monkeypatch.setenv("FARNA_CONTROL_SKIP_BOOT_MIGRATION", "1")
    alignment_probe = AsyncMock(return_value=_alignment_report(alignment.STATE_OK))
    monkeypatch.setattr(main, "_alignment_report", alignment_probe)
    bootstrap = AsyncMock()
    monkeypatch.setattr(main, "_run_bootstrap", bootstrap)
    head_probe = AsyncMock(return_value=False)
    monkeypatch.setattr(main, "_db_is_at_migration_head", head_probe)
    upgrade = MagicMock()
    monkeypatch.setattr("alembic.command.upgrade", upgrade)

    with caplog.at_level(logging.INFO, logger="farna.api.main"):
        await main._run_migrations(_make_settings())

    assert bootstrap.await_count == 1
    assert upgrade.call_count == 0
    assert head_probe.await_count == 0
    assert alignment_probe.await_count == 0
    assert "startup.migrations_skipped_external_owner" in caplog.text
    assert "FARNA_CONTROL_SKIP_BOOT_MIGRATION" in caplog.text


@pytest.mark.anyio
async def test_migration_advisory_lock_times_out(monkeypatch: pytest.MonkeyPatch) -> None:
    """A lock that never acquires exhausts the poll loop and fails the boot."""
    settings = _make_settings()
    monkeypatch.setattr(main, "_db_is_at_migration_head", AsyncMock(return_value=False))
    monkeypatch.setattr(main, "_run_bootstrap", AsyncMock())
    _patch_migration_env(monkeypatch, _mock_engine(_result(scalar_one=False)))
    monkeypatch.setattr(
        main,
        "asyncio",
        SimpleNamespace(sleep=AsyncMock(), to_thread=AsyncMock(), CancelledError=asyncio.CancelledError),
    )
    with pytest.raises(RuntimeError, match="FATAL"):
        await main._run_migrations(settings)


# ── _run_bootstrap / _run_break_glass_watchdog ──


def _admin_env_file(tmp_path: Path, admin_url: str) -> Path:
    env_file = tmp_path / ".env"
    env_file.write_text(f"DATABASE_ADMIN_URL={admin_url}\n", encoding="utf-8")
    return env_file


@pytest.mark.anyio
async def test_run_bootstrap_success(monkeypatch: pytest.MonkeyPatch) -> None:
    bootstrap_roles = AsyncMock()
    monkeypatch.setattr("farna.db.bootstrap_role.bootstrap_roles", bootstrap_roles)
    await main._run_bootstrap(_make_settings())
    assert bootstrap_roles.await_count == 1


@pytest.mark.anyio
async def test_run_bootstrap_uses_admin_url_from_env_file(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    admin_url = "postgresql+asyncpg://farna_control:farna_control@localhost:5434/farna_control"
    env_file = _admin_env_file(tmp_path, admin_url)
    monkeypatch.delenv("DATABASE_ADMIN_URL", raising=False)
    monkeypatch.setattr("farna.db.migrations.env._env_file_candidates", lambda: [env_file])
    bootstrap_roles = AsyncMock()
    monkeypatch.setattr("farna.db.bootstrap_role.bootstrap_roles", bootstrap_roles)
    settings = _make_settings()
    await main._run_bootstrap(settings)
    bootstrap_roles.assert_awaited_once_with(admin_url, settings.database_url)


@pytest.mark.anyio
async def test_run_bootstrap_process_env_admin_url_beats_env_file(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    env_file = _admin_env_file(tmp_path, "postgresql+asyncpg://fromfile:pw@localhost:5434/farna_control")
    exported = "postgresql+asyncpg://exported:pw@localhost:5434/farna_control"
    monkeypatch.setenv("DATABASE_ADMIN_URL", exported)
    monkeypatch.setattr("farna.db.migrations.env._env_file_candidates", lambda: [env_file])
    bootstrap_roles = AsyncMock()
    monkeypatch.setattr("farna.db.bootstrap_role.bootstrap_roles", bootstrap_roles)
    settings = _make_settings()
    await main._run_bootstrap(settings)
    bootstrap_roles.assert_awaited_once_with(exported, settings.database_url)


@pytest.mark.anyio
async def test_run_bootstrap_admin_url_falls_back_to_app_url(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    env_file = _admin_env_file(tmp_path, "")
    monkeypatch.delenv("DATABASE_ADMIN_URL", raising=False)
    monkeypatch.setattr("farna.db.migrations.env._env_file_candidates", lambda: [env_file])
    bootstrap_roles = AsyncMock()
    monkeypatch.setattr("farna.db.bootstrap_role.bootstrap_roles", bootstrap_roles)
    settings = _make_settings()
    await main._run_bootstrap(settings)
    bootstrap_roles.assert_awaited_once_with(settings.database_url, settings.database_url)


@pytest.mark.anyio
async def test_run_bootstrap_exports_env_file_role_urls_for_bootstrap(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    system_url = "postgresql+asyncpg://farna_control_system:farna_control@localhost:5434/farna_control"
    admin_url = "postgresql+asyncpg://farna_control:farna_control@localhost:5434/farna_control"
    env_file = tmp_path / ".env"
    env_file.write_text(
        f"DATABASE_ADMIN_URL={admin_url}\nFARNA_CONTROL_SYSTEM_DATABASE_URL={system_url}\n",
        encoding="utf-8",
    )
    monkeypatch.delenv("DATABASE_ADMIN_URL", raising=False)
    monkeypatch.delenv("FARNA_CONTROL_SYSTEM_DATABASE_URL", raising=False)
    monkeypatch.setattr("farna.db.migrations.env._env_file_candidates", lambda: [env_file])
    observed: dict[str, str] = {}

    async def _bootstrap(_admin_url: str, _app_url: str) -> None:
        observed["system"] = os.environ.get("FARNA_CONTROL_SYSTEM_DATABASE_URL", "")
        observed["admin"] = os.environ.get("DATABASE_ADMIN_URL", "")

    monkeypatch.setattr("farna.db.bootstrap_role.bootstrap_roles", _bootstrap)
    await main._run_bootstrap(_make_settings())
    assert observed["system"] == system_url
    assert observed["admin"] == admin_url
    assert "FARNA_CONTROL_SYSTEM_DATABASE_URL" not in os.environ
    assert "DATABASE_ADMIN_URL" not in os.environ


@pytest.mark.anyio
async def test_alignment_report_uses_admin_url_from_env_file(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    admin_url = "postgresql+asyncpg://farna_control:farna_control@localhost:5434/farna_control"
    env_file = _admin_env_file(tmp_path, admin_url)
    monkeypatch.delenv("DATABASE_ADMIN_URL", raising=False)
    monkeypatch.setattr("farna.db.migrations.env._env_file_candidates", lambda: [env_file])
    seen: list[str] = []

    def _evaluate(url: str) -> alignment.AlignmentReport:
        seen.append(url)
        return _alignment_report(alignment.STATE_OK)

    monkeypatch.setattr("farna.db.alignment.evaluate_alignment", _evaluate)
    report = await _REAL_ALIGNMENT_REPORT(_make_settings())
    assert report is not None
    assert seen == [admin_url]


@pytest.mark.anyio
async def test_run_bootstrap_ignores_ambient_dotenv_without_opt_in(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    (tmp_path / ".env").write_text(
        "DATABASE_ADMIN_URL=postgresql+asyncpg://ambient_admin:pw@localhost:5434/farna_control\nFARNA_CONTROL_SYSTEM_DATABASE_URL=postgresql+asyncpg://ambient_system:pw@localhost:5434/farna_control\n",
        encoding="utf-8",
    )
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("DATABASE_ADMIN_URL", raising=False)
    monkeypatch.delenv("FARNA_CONTROL_SYSTEM_DATABASE_URL", raising=False)
    bootstrap_roles = AsyncMock()
    monkeypatch.setattr("farna.db.bootstrap_role.bootstrap_roles", bootstrap_roles)
    settings = _make_settings()
    await main._run_bootstrap(settings)
    bootstrap_roles.assert_awaited_once_with(settings.database_url, settings.database_url)
    assert "FARNA_CONTROL_SYSTEM_DATABASE_URL" not in os.environ


@pytest.mark.anyio
async def test_run_bootstrap_treats_empty_process_env_as_unset(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    admin_url = "postgresql+asyncpg://farna_control:farna_control@localhost:5434/farna_control"
    system_url = "postgresql+asyncpg://farna_control_system:farna_control@localhost:5434/farna_control"
    env_file = tmp_path / ".env"
    env_file.write_text(
        f"DATABASE_ADMIN_URL={admin_url}\nFARNA_CONTROL_SYSTEM_DATABASE_URL={system_url}\n",
        encoding="utf-8",
    )
    monkeypatch.setenv("DATABASE_ADMIN_URL", "")
    monkeypatch.setenv("FARNA_CONTROL_SYSTEM_DATABASE_URL", "")
    monkeypatch.setattr("farna.db.migrations.env._env_file_candidates", lambda: [env_file])
    observed: dict[str, str] = {}

    async def _bootstrap(admin: str, _app_url: str) -> None:
        observed["admin_arg"] = admin
        observed["system"] = os.environ.get("FARNA_CONTROL_SYSTEM_DATABASE_URL", "")

    monkeypatch.setattr("farna.db.bootstrap_role.bootstrap_roles", _bootstrap)
    settings = _make_settings()
    await main._run_bootstrap(settings)
    assert observed["admin_arg"] == admin_url
    assert observed["system"] == system_url
    assert not os.environ["DATABASE_ADMIN_URL"]
    assert not os.environ["FARNA_CONTROL_SYSTEM_DATABASE_URL"]


def test_database_admin_url_treats_empty_process_env_as_unset(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    admin_url = "postgresql+asyncpg://farna_control:farna_control@localhost:5434/farna_control"
    env_file = _admin_env_file(tmp_path, admin_url)
    monkeypatch.setenv("DATABASE_ADMIN_URL", "")
    monkeypatch.setattr("farna.db.migrations.env._env_file_candidates", lambda: [env_file])
    assert main._database_admin_url(_make_settings()) == admin_url


def test_database_admin_url_prefers_exported_value(monkeypatch: pytest.MonkeyPatch) -> None:
    exported = "postgresql+asyncpg://exported:pw@localhost:5434/farna_control"
    monkeypatch.setenv("DATABASE_ADMIN_URL", exported)
    assert main._database_admin_url(_make_settings()) == exported


@pytest.mark.anyio
async def test_alignment_report_fails_open_when_env_file_read_fails(monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture) -> None:
    monkeypatch.delenv("DATABASE_ADMIN_URL", raising=False)

    def _boom(*_args: object, **_kwargs: object) -> None:
        raise RuntimeError("dotenv unavailable")

    monkeypatch.setattr("farna.db.migrations.env.load_env_file", _boom)
    seen: list[str] = []

    def _evaluate(url: str) -> alignment.AlignmentReport:
        seen.append(url)
        return _alignment_report(alignment.STATE_OK)

    monkeypatch.setattr("farna.db.alignment.evaluate_alignment", _evaluate)
    settings = _make_settings()

    with caplog.at_level(logging.WARNING, logger="farna.api.main"):
        report = await _REAL_ALIGNMENT_REPORT(settings)

    assert report is not None
    assert seen == [settings.database_url]
    assert "startup.role_env_file_read_failed" in caplog.text


@pytest.mark.anyio
async def test_run_bootstrap_fails_open_when_env_file_read_fails(monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture) -> None:
    monkeypatch.delenv("DATABASE_ADMIN_URL", raising=False)
    monkeypatch.delenv("FARNA_CONTROL_SYSTEM_DATABASE_URL", raising=False)

    def _boom(*_args: object, **_kwargs: object) -> None:
        raise RuntimeError("dotenv unavailable")

    monkeypatch.setattr("farna.db.migrations.env.load_env_file", _boom)
    bootstrap_roles = AsyncMock()
    monkeypatch.setattr("farna.db.bootstrap_role.bootstrap_roles", bootstrap_roles)
    settings = _make_settings()

    with caplog.at_level(logging.WARNING, logger="farna.api.main"):
        await main._run_bootstrap(settings)

    bootstrap_roles.assert_awaited_once_with(settings.database_url, settings.database_url)
    assert "startup.role_env_file_read_failed" in caplog.text


@pytest.mark.anyio
async def test_run_bootstrap_break_glass_posture_is_non_fatal(monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture) -> None:
    monkeypatch.setattr(
        "farna.db.bootstrap_role.bootstrap_roles",
        AsyncMock(side_effect=RuntimeError("Break-glass role posture assertion FAILED: superuser")),
    )
    await main._run_bootstrap(_make_settings())
    assert any("break_glass_role_posture_failed" in rec.message for rec in caplog.records)


@pytest.mark.anyio
async def test_run_bootstrap_generic_failure_is_non_fatal(monkeypatch: pytest.MonkeyPatch) -> None:
    bootstrap_roles = AsyncMock(side_effect=RuntimeError("db blip"))
    monkeypatch.setattr("farna.db.bootstrap_role.bootstrap_roles", bootstrap_roles)
    await main._run_bootstrap(_make_settings())
    assert bootstrap_roles.await_count == 1


@pytest.mark.anyio
async def test_run_break_glass_watchdog_ok(monkeypatch: pytest.MonkeyPatch) -> None:
    validate = MagicMock()
    monkeypatch.setattr("farna.settings.validate_break_glass_boot", validate)
    await main._run_break_glass_watchdog(_make_settings())
    assert validate.call_count == 1


@pytest.mark.anyio
async def test_run_break_glass_watchdog_failure_raises(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("farna.settings.validate_break_glass_boot", MagicMock(side_effect=RuntimeError("missing config")))
    with pytest.raises(RuntimeError, match="missing config"):
        await main._run_break_glass_watchdog(_make_settings())


# ── _assert_no_owner_rows / _ensure_default_org ──


@pytest.mark.anyio
async def test_assert_no_owner_rows_zero(monkeypatch: pytest.MonkeyPatch) -> None:
    session = _mock_session(_result(scalars=[]))
    _patch_db_seams(monkeypatch, _mock_engine(), _mock_factory(session))
    await main._assert_no_owner_rows(_make_settings())
    assert session.execute.await_count == 1


@pytest.mark.anyio
async def test_assert_no_owner_rows_present_fatal(monkeypatch: pytest.MonkeyPatch) -> None:
    owner = SimpleNamespace(account_id=uuid.uuid4())
    session = _mock_session(_result(scalars=[owner]))
    _patch_db_seams(monkeypatch, _mock_engine(), _mock_factory(session))
    with pytest.raises(RuntimeError, match="owner"):
        await main._assert_no_owner_rows(_make_settings())


@pytest.mark.anyio
async def test_ensure_default_org_exists(monkeypatch: pytest.MonkeyPatch) -> None:
    org = SimpleNamespace(id=uuid.uuid4())
    session = _mock_session(_result(scalar_one_or_none=org))
    _patch_db_seams(monkeypatch, _mock_engine(), _mock_factory(session))
    await main._ensure_default_org(_make_settings())
    assert session.add.call_count == 0


@pytest.mark.anyio
async def test_ensure_default_org_creates(monkeypatch: pytest.MonkeyPatch) -> None:
    session = _mock_session(_result(scalar_one_or_none=None))
    _patch_db_seams(monkeypatch, _mock_engine(), _mock_factory(session))
    seed_components = AsyncMock()
    monkeypatch.setattr("farna.core.seed_data.cost_components.seed_cost_components_for_org", seed_components)
    await main._ensure_default_org(_make_settings())
    from farna.db.models.organisation import Organisation
    from farna.db.models.workspace import Workspace

    added = [call.args[0] for call in session.add.call_args_list]
    assert session.add.call_count == 2
    assert isinstance(added[0], Organisation)
    assert isinstance(added[1], Workspace)
    assert added[1].organisation_id == added[0].id
    assert seed_components.await_count == 1


@pytest.mark.anyio
async def test_ensure_default_org_seed_failure_is_non_fatal(monkeypatch: pytest.MonkeyPatch) -> None:
    session = _mock_session(_result(scalar_one_or_none=None))
    _patch_db_seams(monkeypatch, _mock_engine(), _mock_factory(session))
    monkeypatch.setattr(
        "farna.core.seed_data.cost_components.seed_cost_components_for_org",
        AsyncMock(side_effect=RuntimeError("seed blip")),
    )
    await main._ensure_default_org(_make_settings())
    from farna.db.models.organisation import Organisation
    from farna.db.models.workspace import Workspace

    added = [call.args[0] for call in session.add.call_args_list]
    assert session.add.call_count == 2
    assert isinstance(added[0], Organisation)
    assert isinstance(added[1], Workspace)
    assert added[1].organisation_id == added[0].id


# ── _boot_seed / _seed_tier_catalog / demo + cost seeds ──


@pytest.mark.anyio
async def test_boot_seed_ok(capsys: pytest.CaptureFixture[str]) -> None:
    async def _coro() -> str:
        return "3 rows"

    await main._boot_seed("thing", _coro())
    out = capsys.readouterr().out
    assert "[boot] seed thing: ok (3 rows)" in out


@pytest.mark.anyio
async def test_boot_seed_failed(capsys: pytest.CaptureFixture[str]) -> None:
    async def _coro() -> None:
        raise RuntimeError("boom")

    await main._boot_seed("thing", _coro())
    out = capsys.readouterr().out
    assert "[boot] seed thing: FAILED" in out


@pytest.mark.anyio
async def test_warn_when_setup_flag_off_and_no_human_account(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """FAR-3080: a fresh install with no browser bootstrap must log both remedies."""
    session = _mock_session(_result(scalar_one=0))
    _patch_db_seams(monkeypatch, _mock_engine(), _mock_factory(session))
    with caplog.at_level(logging.ERROR, logger="farna.api.main"):
        await main._warn_if_first_run_setup_unavailable(_make_settings(first_run_setup=False, admin_password="", users=""))
    assert "startup.first_run_setup_unavailable" in caplog.text
    assert any(record.levelno == logging.ERROR for record in caplog.records if "startup.first_run_setup_unavailable" in record.getMessage())
    out = capsys.readouterr().out
    assert "FARNA_CONTROL_USERS" in out
    assert "farna-control users add" in out
    assert "current/launcher users add" in out


@pytest.mark.anyio
async def test_setup_warning_is_demoted_when_an_env_seed_is_configured(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """A seed- or CLI-driven deployment must not be alarmed with a boot ERROR.

    With an env seed configured but no human yet (the seed has not landed, e.g.
    missing tables on a first boot), the operator already declared a bootstrap
    path, so the same message is logged at WARNING (FAR-3080 review).
    """
    session = _mock_session(_result(scalar_one=0))
    _patch_db_seams(monkeypatch, _mock_engine(), _mock_factory(session))
    with caplog.at_level(logging.WARNING, logger="farna.api.main"):
        await main._warn_if_first_run_setup_unavailable(_make_settings(first_run_setup=False, admin_password="", users="ops@example.com:secret"))
    assert "startup.first_run_setup_unavailable" in caplog.text
    assert not any(record.levelno == logging.ERROR for record in caplog.records)
    assert any(record.levelno == logging.WARNING for record in caplog.records if "startup.first_run_setup_unavailable" in record.getMessage())
    out = capsys.readouterr().out
    assert "FARNA_CONTROL_USERS" in out


@pytest.mark.anyio
async def test_admin_password_alone_does_not_demote_the_setup_warning(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """FAR-3085 review: ADMIN_PASSWORD has no seeder, so it is still a dead end.

    The boot user-seeder reads only ``settings.users``; ``settings.admin_password``
    is consumed by nothing that creates an account. A deployment with only
    ``FARNA_CONTROL_ADMIN_PASSWORD`` and zero human accounts has no way in, so
    the message must stay a loud ERROR - demoting it on a field with no runtime
    consumer would hide exactly the dead end the warning exists to surface.
    """
    session = _mock_session(_result(scalar_one=0))
    _patch_db_seams(monkeypatch, _mock_engine(), _mock_factory(session))
    with caplog.at_level(logging.WARNING, logger="farna.api.main"):
        await main._warn_if_first_run_setup_unavailable(_make_settings(first_run_setup=False, admin_password="testpass", users=""))
    assert "startup.first_run_setup_unavailable" in caplog.text
    assert any(record.levelno == logging.ERROR for record in caplog.records if "startup.first_run_setup_unavailable" in record.getMessage())


@pytest.mark.anyio
async def test_no_warning_when_setup_flag_is_on(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    session = _mock_session(_result(scalar_one=0))
    _patch_db_seams(monkeypatch, _mock_engine(), _mock_factory(session))
    with caplog.at_level(logging.ERROR, logger="farna.api.main"):
        await main._warn_if_first_run_setup_unavailable(_make_settings(first_run_setup=True))
    assert "startup.first_run_setup_unavailable" not in caplog.text


@pytest.mark.anyio
async def test_no_warning_when_a_human_account_exists(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    session = _mock_session(_result(scalar_one=1))
    _patch_db_seams(monkeypatch, _mock_engine(), _mock_factory(session))
    with caplog.at_level(logging.ERROR, logger="farna.api.main"):
        await main._warn_if_first_run_setup_unavailable(_make_settings(first_run_setup=False))
    assert "startup.first_run_setup_unavailable" not in caplog.text


@pytest.mark.anyio
async def test_setup_warning_check_is_fail_open(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A DB probe failure must warn, never crash the boot."""
    session = _mock_session()
    session.execute = AsyncMock(side_effect=RuntimeError("no table"))
    _patch_db_seams(monkeypatch, _mock_engine(), _mock_factory(session))
    with caplog.at_level(logging.WARNING, logger="farna.api.main"):
        await main._warn_if_first_run_setup_unavailable(_make_settings(first_run_setup=False))
    assert "startup.first_run_setup_check_failed" in caplog.text


@pytest.mark.anyio
async def test_seed_tier_catalog(monkeypatch: pytest.MonkeyPatch) -> None:
    _FakeAsyncSession.instantiations.clear()
    monkeypatch.setattr("sqlalchemy.ext.asyncio.AsyncSession", _FakeAsyncSession)
    await main._seed_tier_catalog()
    assert _FakeAsyncSession.instantiations


@pytest.mark.anyio
async def test_seed_cost_components(monkeypatch: pytest.MonkeyPatch) -> None:
    session = _mock_session()
    _patch_db_seams(monkeypatch, _mock_engine(), _mock_factory(session))
    seed_cost_components = AsyncMock()
    monkeypatch.setattr("farna.core.seed_data.cost_components.seed_cost_components", seed_cost_components)
    await main._seed_cost_components(_make_settings())
    assert seed_cost_components.await_count == 1


@pytest.mark.anyio
async def test_seed_demo_orgs(monkeypatch: pytest.MonkeyPatch) -> None:
    session = _mock_session()
    _patch_db_seams(monkeypatch, _mock_engine(), _mock_factory(session))
    seed_demo_orgs = AsyncMock()
    monkeypatch.setattr("farna.core.seed_data.demo_data.seed_demo_orgs", seed_demo_orgs)
    await main._seed_demo_orgs(_make_settings())
    assert seed_demo_orgs.await_count == 1


@pytest.mark.anyio
async def test_seed_demo_login_success(monkeypatch: pytest.MonkeyPatch) -> None:
    session = _mock_session()
    _patch_db_seams(monkeypatch, _mock_engine(), _mock_factory(session))
    monkeypatch.setattr("farna.db.seed_demo.seed_demo_runtime", AsyncMock(return_value="demo seeded"))
    result = await main._seed_demo_login(_make_settings())
    assert result == "demo seeded"


@pytest.mark.anyio
async def test_seed_demo_login_failure_sanitized(monkeypatch: pytest.MonkeyPatch) -> None:
    from farna.db.seed_demo import DemoSeedError

    session = _mock_session()
    _patch_db_seams(monkeypatch, _mock_engine(), _mock_factory(session))
    monkeypatch.setattr(
        "farna.db.seed_demo.seed_demo_runtime",
        AsyncMock(side_effect=RuntimeError("INSERT failed [parameters: (...)]")),
    )
    with pytest.raises(DemoSeedError):
        await main._seed_demo_login(_make_settings())


# ── _seed_default_workspaces ──


@pytest.mark.anyio
async def test_seed_default_workspaces_binds_each_org_rls_context(monkeypatch: pytest.MonkeyPatch) -> None:
    org_a = uuid.uuid4()
    org_b = uuid.uuid4()
    org_ids_result = _result()
    org_ids_result.all = MagicMock(return_value=[(org_a,), (org_b,)])
    session = _mock_session(org_ids_result)
    _patch_db_seams(monkeypatch, _mock_engine(), _mock_factory(session))
    set_rls_org = AsyncMock()
    set_execution_context = AsyncMock()
    ensure_default_workspace = AsyncMock()
    monkeypatch.setattr("farna.db.rls.set_rls_org", set_rls_org)
    monkeypatch.setattr("farna.db.rls.set_rls_execution_context", set_execution_context)
    monkeypatch.setattr("farna.db.crud.workspace.ensure_default_workspace", ensure_default_workspace)

    await main._seed_default_workspaces(_make_settings())

    assert [call.args[1] for call in set_rls_org.await_args_list] == [org_a, org_b]
    assert set_execution_context.await_count == 2
    assert [call.kwargs["org_id"] for call in ensure_default_workspace.await_args_list] == [org_a, org_b]


@pytest.mark.anyio
async def test_seed_default_workspaces_logs_failure_and_continues(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    org_a = uuid.uuid4()
    org_b = uuid.uuid4()
    org_ids_result = _result()
    org_ids_result.all = MagicMock(return_value=[(org_a,), (org_b,)])
    session = _mock_session(org_ids_result)
    _patch_db_seams(monkeypatch, _mock_engine(), _mock_factory(session))
    monkeypatch.setattr("farna.db.rls.set_rls_org", AsyncMock())
    monkeypatch.setattr("farna.db.rls.set_rls_execution_context", AsyncMock())
    ensure_default_workspace = AsyncMock(side_effect=RuntimeError("workspace seed boom"))
    monkeypatch.setattr("farna.db.crud.workspace.ensure_default_workspace", ensure_default_workspace)

    with caplog.at_level(logging.ERROR, logger="farna.api.main"):
        await main._seed_default_workspaces(_make_settings())

    assert ensure_default_workspace.await_count == 2
    records = [record for record in caplog.records if "startup.default_workspace_seed_org_failed" in record.getMessage()]
    assert len(records) == 2
    assert {record.org_id for record in records} == {str(org_a), str(org_b)}
