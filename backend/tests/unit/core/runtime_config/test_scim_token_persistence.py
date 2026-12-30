"""Durable SCIM bearer rotation: encrypted in ``system_config``, shared across stores.

FAR-3661: the SCIM token rotation must not live only in one process's memory.
These tests drive the real persistence helpers against a real SQLite-backed
``system_config`` table (the same ORM model and CRUD path Postgres uses) to
prove the rotated token is stored encrypted, survives an engine restart, is
seen by a second ``RuntimeConfigStore`` instance, drives real SCIM auth, and
fails closed when a persisted value cannot be decrypted.
"""

from __future__ import annotations

import asyncio
import subprocess
import sys
import uuid
from collections.abc import AsyncGenerator, Callable, Iterator
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from cryptography.fernet import Fernet
from fastapi import Depends, FastAPI, HTTPException
from fastapi.security import HTTPAuthorizationCredentials
from httpx import ASGITransport, AsyncClient
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker, create_async_engine

from farna.api.middleware.rate_limiter import (
    ScimRateLimitMiddleware,
    ScimTokenOverrideMiddleware,
    _NoopRateLimiter,
)
from farna.api.scim.refusal_audit import ScimRefusalAuditMiddleware
from farna.auth.scim_auth import ScimPrincipal, get_scim_principal
from farna.core import fernet_rotation
from farna.core.audit_coverage import audit_session
from farna.core.runtime_config import durable as durable_module
from farna.core.runtime_config.durable import (
    DURABLE_OVERRIDE_KEYS,
    DURABLE_OVERRIDE_REFRESH_TTL_SECONDS,
    DurableOverrideError,
    clear_persisted_override,
    hydrate_persisted_overrides,
    persist_override,
    refresh_persisted_overrides,
)
from farna.core.runtime_config.store import RuntimeConfigStore, get_runtime_config_store
from farna.db.crud.system_config import update_config
from farna.db.models.system_config import SystemConfig
from farna.settings import Settings, get_settings

_KEY = "FARNA_CONTROL_SCIM_TOKEN"
_CONFIG_KEY = f"runtime_config_override:{_KEY}"
_ORG_ID = uuid.UUID("00000000-0000-0000-0000-000000000001")
_OLD_TOKEN = "scim-boot-0b6e2f4c9a8d7e6f5c4b3a29180706f5"
_NEW_TOKEN = "scim-rotated-7d41c9a2f0b84e63a15c7d90e2b64f18"
_VALID_FERNET = "AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA="


def _settings(*, fernet_key: str = _VALID_FERNET, fernet_key_old: str = "", **extra: object) -> Settings:
    values: dict[str, object] = {
        "database_url": "postgresql+asyncpg://localhost/test",
        "secret_key": "a" * 32,
        "fernet_key": fernet_key,
        "fernet_key_old": fernet_key_old,
        "scim_token": _OLD_TOKEN,
        "scim_default_org_id": str(_ORG_ID),
        "scim_enabled": True,
        "redis_url": "",
    }
    values.update(extra)
    return Settings(**values)  # type: ignore[arg-type]


def _engine(path: Path) -> AsyncEngine:
    return create_async_engine(f"sqlite+aiosqlite:///{path}")


async def _create_schema(engine: AsyncEngine) -> None:
    async with engine.begin() as conn:
        await conn.run_sync(SystemConfig.__table__.create)


def _maker(engine: AsyncEngine) -> async_sessionmaker[AsyncSession]:
    return async_sessionmaker(engine, expire_on_commit=False, autobegin=False)


async def test_rotation_persists_encrypted_and_survives_restart_and_a_second_store(tmp_path: Path) -> None:
    """The rotated token is ciphertext at rest, survives a new engine, and is seen by a second store."""
    db_path = tmp_path / "runtime_config.db"
    settings = _settings()
    first_engine = _engine(db_path)
    await _create_schema(first_engine)
    first_maker = _maker(first_engine)
    first_store = RuntimeConfigStore()
    try:
        async with first_maker() as session, session.begin():
            await persist_override(session, settings, _KEY, _NEW_TOKEN)
            await hydrate_persisted_overrides(first_store, session, settings)
        assert first_store.get_override(_KEY) == _NEW_TOKEN

        async with first_maker() as session, session.begin():
            row = (await session.execute(select(SystemConfig).where(SystemConfig.key == _CONFIG_KEY))).scalar_one()
            ciphertext = row.value["ciphertext"]
            assert _NEW_TOKEN not in str(row.value)
            assert ciphertext != _NEW_TOKEN
            assert Fernet(_VALID_FERNET.encode()).decrypt(ciphertext.encode()).decode() == _NEW_TOKEN

            # A second store instance reading the same database sees the rotation.
            second_store = RuntimeConfigStore()
            assert second_store is not first_store
            await hydrate_persisted_overrides(second_store, session, settings)
            assert second_store.get_override(_KEY) == _NEW_TOKEN
    finally:
        await first_engine.dispose()

    # A fresh engine on the same file simulates a process restart.
    restarted_engine = _engine(db_path)
    restarted_maker = _maker(restarted_engine)
    try:
        restarted_store = RuntimeConfigStore()
        async with restarted_maker() as session, session.begin():
            await hydrate_persisted_overrides(restarted_store, session, settings)
        assert restarted_store.get_override(_KEY) == _NEW_TOKEN
        # Hydrating the identical value again is a no-op (no churn).
        async with restarted_maker() as session, session.begin():
            await hydrate_persisted_overrides(restarted_store, session, settings)
        assert restarted_store.get_override(_KEY) == _NEW_TOKEN

        # Clearing the durable override lets the next hydration clear stale memory.
        async with restarted_maker() as session, session.begin():
            await clear_persisted_override(session, _KEY)
        assert restarted_store.get_override(_KEY) == _NEW_TOKEN
        async with restarted_maker() as session, session.begin():
            await hydrate_persisted_overrides(restarted_store, session, settings)
        assert restarted_store.get_override(_KEY) is None
    finally:
        await restarted_engine.dispose()


async def test_hydrated_override_drives_scim_auth_after_restart(tmp_path: Path) -> None:
    """After a restart, the persisted token authenticates and the boot token is refused."""
    db_path = tmp_path / "auth_restart.db"
    settings = _settings()
    engine = _engine(db_path)
    await _create_schema(engine)
    maker = _maker(engine)
    RuntimeConfigStore.reset()
    try:
        async with maker() as session, session.begin():
            await persist_override(session, settings, _KEY, _NEW_TOKEN)
        RuntimeConfigStore.reset()
        store = get_runtime_config_store()
        async with maker() as session, session.begin():
            await hydrate_persisted_overrides(store, session, settings)

        principal = get_scim_principal(
            HTTPAuthorizationCredentials(scheme="Bearer", credentials=_NEW_TOKEN),
            settings,
        )
        assert principal.organisation_id == _ORG_ID
        with pytest.raises(HTTPException) as exc:
            get_scim_principal(
                HTTPAuthorizationCredentials(scheme="Bearer", credentials=_OLD_TOKEN),
                settings,
            )
        assert exc.value.status_code == 401
    finally:
        RuntimeConfigStore.reset()
        await engine.dispose()


async def test_hydration_clears_a_stale_in_memory_override_when_no_row_exists(tmp_path: Path) -> None:
    engine = _engine(tmp_path / "empty.db")
    await _create_schema(engine)
    store = RuntimeConfigStore()
    store.set_override(_KEY, "stale-in-memory-token")
    try:
        async with _maker(engine)() as session, session.begin():
            await hydrate_persisted_overrides(store, session, _settings())
        assert store.get_override(_KEY) is None
    finally:
        await engine.dispose()


@pytest.mark.parametrize(
    "stored_value",
    [
        pytest.param("plaintext-not-an-object", id="not-a-mapping"),
        pytest.param({}, id="missing-ciphertext"),
        pytest.param({"ciphertext": ""}, id="empty-ciphertext"),
        pytest.param({"ciphertext": "bm90LWEtdmFsaWQtZmVybmV0LXRva2Vu"}, id="invalid-ciphertext"),
        pytest.param("invalid-utf8", id="non-utf8-plaintext"),
    ],
)
async def test_corrupt_persisted_override_fails_closed(tmp_path: Path, stored_value: object) -> None:
    """A malformed/undecryptable row raises rather than falling back to the boot token."""
    db_path = tmp_path / f"corrupt-{uuid.uuid4().hex}.db"
    settings = _settings()
    engine = _engine(db_path)
    await _create_schema(engine)
    try:
        if stored_value == "invalid-utf8":
            token_bytes = Fernet(_VALID_FERNET.encode()).encrypt(b"\xff\xfe")
            payload: object = {"ciphertext": token_bytes.decode("ascii")}
        else:
            payload = stored_value
        async with _maker(engine)() as session, session.begin():
            session.add(SystemConfig(key=_CONFIG_KEY, value=payload))
            await session.flush()
        with pytest.raises(DurableOverrideError):
            async with _maker(engine)() as session, session.begin():
                await hydrate_persisted_overrides(RuntimeConfigStore(), session, settings)
    finally:
        await engine.dispose()


async def test_unusable_fernet_key_fails_persist_closed(tmp_path: Path) -> None:
    engine = _engine(tmp_path / "bad-key.db")
    await _create_schema(engine)
    try:
        with pytest.raises(DurableOverrideError):
            async with _maker(engine)() as session, session.begin():
                await persist_override(session, _settings(fernet_key="a" * 32), _KEY, _NEW_TOKEN)
    finally:
        await engine.dispose()


def test_importing_durable_does_not_register_a_reset_listener_at_import_time() -> None:
    """FAR-3661: the module import must not execute a store-reset registration."""
    script = "import farna.core.runtime_config.store as store\nbefore = list(store._store_reset_listeners)\nimport farna.core.runtime_config.durable\nassert list(store._store_reset_listeners) == before\n"
    result = subprocess.run(  # noqa: S603 — fixed interpreter and inline source, not user input
        [sys.executable, "-c", script],
        capture_output=True,
        text=True,
        timeout=120,
        check=False,
    )
    assert result.returncode == 0, result.stderr


async def test_durable_persistence_rejects_non_durable_keys() -> None:
    with pytest.raises(ValueError, match="not a durable"):
        await persist_override(None, _settings(), "FARNA_CONTROL_LOG_LEVEL", "DEBUG")  # type: ignore[arg-type]
    with pytest.raises(ValueError, match="not a durable"):
        await clear_persisted_override(None, "FARNA_CONTROL_LOG_LEVEL")  # type: ignore[arg-type]
    assert "FARNA_CONTROL_SCIM_TOKEN" in DURABLE_OVERRIDE_KEYS


# ── Durable override rotation across a Fernet key rotation ───────────────────


async def test_decrypt_falls_back_to_fernet_key_old_during_rotation_window(tmp_path: Path) -> None:
    """A row encrypted under the retired key still decrypts while FERNET_KEY_OLD is set."""
    old_key = Fernet.generate_key().decode()
    new_key = Fernet.generate_key().decode()
    engine = _engine(tmp_path / "rotation-window.db")
    await _create_schema(engine)
    try:
        async with _maker(engine)() as session, session.begin():
            await persist_override(session, _settings(fernet_key=old_key), _KEY, _NEW_TOKEN)

        # FERNET_KEY switched to the new key alone cannot read the old ciphertext.
        with pytest.raises(DurableOverrideError):
            async with _maker(engine)() as session, session.begin():
                await hydrate_persisted_overrides(RuntimeConfigStore(), session, _settings(fernet_key=new_key))

        # During the rotation window (FERNET_KEY_OLD set) the override is readable.
        store = RuntimeConfigStore()
        async with _maker(engine)() as session, session.begin():
            await hydrate_persisted_overrides(store, session, _settings(fernet_key=new_key, fernet_key_old=old_key))
        assert store.get_override(_KEY) == _NEW_TOKEN
    finally:
        await engine.dispose()


async def test_durable_override_survives_fernet_key_rotation(tmp_path: Path) -> None:
    """The system_config rotator re-encrypts the durable override so it reads under the new key."""
    old_key = Fernet.generate_key().decode()
    new_key = Fernet.generate_key().decode()
    old_settings = _settings(fernet_key=old_key)
    new_settings = _settings(fernet_key=new_key)
    engine = _engine(tmp_path / "rotate.db")
    await _create_schema(engine)
    try:
        async with _maker(engine)() as session, session.begin():
            await persist_override(session, old_settings, _KEY, _NEW_TOKEN)
            row = (await session.execute(select(SystemConfig).where(SystemConfig.key == _CONFIG_KEY))).scalar_one()
            old_ct = row.value["ciphertext"]

        calls: list[tuple[str, dict[str, object]]] = []

        class _FakeRotationSession:
            async def execute(self, statement: object, params: dict[str, object] | None = None) -> SimpleNamespace:
                calls.append((str(statement), dict(params or {})))
                rows = [SimpleNamespace(key=_CONFIG_KEY, ciphertext=old_ct)]
                return SimpleNamespace(all=lambda: rows)

        count = await fernet_rotation._rotate_system_config(
            _FakeRotationSession(),  # type: ignore[arg-type]
            Fernet(new_key.encode()),
            Fernet(old_key.encode()),
        )
        assert count == 1
        update_sql, update_params = calls[1]
        assert "UPDATE system_config" in update_sql
        assert update_params["key"] == _CONFIG_KEY

        async with _maker(engine)() as session, session.begin():
            await update_config(session, _CONFIG_KEY, {"ciphertext": update_params["ct"]})

        # The rotated ciphertext is readable under the new key with NO old-key fallback.
        store = RuntimeConfigStore()
        async with _maker(engine)() as session, session.begin():
            await hydrate_persisted_overrides(store, session, new_settings)
        assert store.get_override(_KEY) == _NEW_TOKEN

        # And the old key can no longer read it.
        with pytest.raises(DurableOverrideError):
            async with _maker(engine)() as session, session.begin():
                await hydrate_persisted_overrides(RuntimeConfigStore(), session, old_settings)
    finally:
        await engine.dispose()


# ── Request-path refresh: TTL cache, single-flight, failure handling ─────────


class _Begin:
    async def __aenter__(self) -> None:
        return None

    async def __aexit__(self, *_exc: object) -> bool:
        return False


class _EmptyResult:
    def scalar_one_or_none(self) -> object:
        return None


class _NoOverrideSession:
    """Minimal session double whose durable-override read finds no row."""

    def __init__(self) -> None:
        self.info: dict[str, object] = {}

    def begin(self) -> _Begin:
        return _Begin()

    async def execute(self, *_args: object, **_kwargs: object) -> _EmptyResult:
        return _EmptyResult()


class _RowResult:
    def __init__(self, row: object) -> None:
        self._row = row

    def scalar_one_or_none(self) -> object:
        return self._row


class _RowSession(_NoOverrideSession):
    def __init__(self, row: object) -> None:
        super().__init__()
        self._row = row

    async def execute(self, *_args: object, **_kwargs: object) -> _RowResult:
        return _RowResult(self._row)


class _LockedTracker:
    """Failure-tracker double that is already locked for every identity."""

    def __init__(self, retry_after: int = 30) -> None:
        self.retry_after = retry_after
        self.checks = 0

    async def check(self, _key: str) -> tuple[bool, int]:
        self.checks += 1
        return False, self.retry_after

    async def check_global(self) -> tuple[bool, int]:
        self.checks += 1
        return False, self.retry_after

    async def record_failure(self, _key: str) -> None:
        return None

    async def record_global_failure(self) -> None:
        return None

    async def record_success(self, _key: str) -> None:
        return None


class _DeniedRegistry:
    def __init__(self, retry_after: int = 42) -> None:
        self.retry_after = retry_after
        self.checked: list[str] = []

    async def check(self, key: str, _max_requests: int, _window_s: int = 60) -> tuple[bool, int]:
        self.checked.append(key)
        return False, self.retry_after


async def _empty_provider() -> AsyncGenerator[_NoOverrideSession, None]:
    yield _NoOverrideSession()


async def _failing_provider() -> AsyncGenerator[Any, None]:
    raise DurableOverrideError("persisted override store unavailable")
    yield None


def _sqlite_provider(maker: async_sessionmaker[AsyncSession]) -> Callable[[], AsyncGenerator[AsyncSession, None]]:
    async def _provider() -> AsyncGenerator[AsyncSession, None]:
        async with maker() as session:
            yield session

    return _provider


def _scim_stack_app(
    settings: Settings,
    provider: Callable[[], AsyncGenerator[Any, None]],
    *,
    registry: Any | None = None,
    failure_tracker: Any | None = None,
) -> tuple[FastAPI, list[str]]:
    """A SCIM app carrying the real token-override, refusal-audit and limiter stack."""
    app = FastAPI()
    provider_calls: list[str] = []

    async def _audit_session() -> AsyncGenerator[Any, None]:
        provider_calls.append("session")
        async for session in provider():
            yield session

    @app.get("/scim/v2/Users")
    async def _users(principal: ScimPrincipal = Depends(get_scim_principal)) -> dict[str, str]:
        return {"org": str(principal.organisation_id)}

    app.add_middleware(
        ScimRateLimitMiddleware,
        settings=settings,
        registry=registry if registry is not None else _NoopRateLimiter(),
        failure_tracker=failure_tracker,
    )
    app.add_middleware(ScimTokenOverrideMiddleware, settings=settings)
    app.add_middleware(ScimRefusalAuditMiddleware)
    app.dependency_overrides[get_settings] = lambda: settings
    app.dependency_overrides[audit_session] = _audit_session
    return app, provider_calls


@pytest.fixture(autouse=True)
def _reset_runtime_config_state() -> Iterator[None]:
    RuntimeConfigStore.reset()
    yield
    RuntimeConfigStore.reset()


async def test_durable_refresh_uses_the_persisted_rotation_in_a_fresh_process() -> None:
    """A fresh process whose memory only has the boot token adopts the persisted rotation."""
    settings = _settings()
    fernet = Fernet(_VALID_FERNET.encode())
    row = SimpleNamespace(value={"ciphertext": fernet.encrypt(_NEW_TOKEN.encode()).decode("ascii")})

    async def _row_provider() -> AsyncGenerator[_RowSession, None]:
        yield _RowSession(row)

    app, _provider_calls = _scim_stack_app(settings, _row_provider)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        accepted = await client.get("/scim/v2/Users", headers={"Authorization": f"Bearer {_NEW_TOKEN}"})
        assert accepted.status_code == 200
        assert accepted.json() == {"org": str(_ORG_ID)}
        refused = await client.get("/scim/v2/Users", headers={"Authorization": f"Bearer {_OLD_TOKEN}"})
        assert refused.status_code == 401


async def test_refresh_is_ttl_cached_and_adopts_a_rotation_after_the_window(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A rotation is picked up after the short refresh window, not per request."""
    clock = [1000.0]
    monkeypatch.setattr(durable_module, "time", SimpleNamespace(monotonic=lambda: clock[0]))
    settings = _settings()
    engine = _engine(tmp_path / "ttl.db")
    await _create_schema(engine)
    app, provider_calls = _scim_stack_app(settings, _sqlite_provider(_maker(engine)))
    try:
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            first = await client.get("/scim/v2/Users", headers={"Authorization": f"Bearer {_OLD_TOKEN}"})
            assert first.status_code == 200
            assert provider_calls == ["session"]

            async with _maker(engine)() as session, session.begin():
                await persist_override(session, settings, _KEY, _NEW_TOKEN)

            # Within the TTL no store read happens and the new token is not adopted yet.
            clock[0] = 1000.0 + DURABLE_OVERRIDE_REFRESH_TTL_SECONDS - 0.001
            within = await client.get("/scim/v2/Users", headers={"Authorization": f"Bearer {_NEW_TOKEN}"})
            assert within.status_code == 401
            assert provider_calls == ["session"]

            # Once the window expires the next bearer request refreshes and adopts it.
            clock[0] = 1000.0 + DURABLE_OVERRIDE_REFRESH_TTL_SECONDS + 0.001
            after = await client.get("/scim/v2/Users", headers={"Authorization": f"Bearer {_NEW_TOKEN}"})
            assert after.status_code == 200
            assert provider_calls == ["session", "session"]
    finally:
        await engine.dispose()


async def test_refresh_propagates_cancellation_and_does_not_cache_it(monkeypatch: pytest.MonkeyPatch) -> None:
    """A cancelled refresh is never cached as a completed attempt."""
    calls: list[int] = []

    async def _cancel(*_args: object, **_kwargs: object) -> None:
        raise asyncio.CancelledError

    async def _ok(*_args: object, **_kwargs: object) -> None:
        calls.append(1)

    monkeypatch.setattr(durable_module, "hydrate_persisted_overrides", _cancel)
    with pytest.raises(asyncio.CancelledError):
        await refresh_persisted_overrides(_empty_provider, _settings())
    monkeypatch.setattr(durable_module, "hydrate_persisted_overrides", _ok)
    await refresh_persisted_overrides(_empty_provider, _settings())
    assert calls == [1]


async def test_concurrent_refresh_callers_share_one_store_read() -> None:
    """Single-flight: concurrent misses run one durable-store read, not one each."""
    attempts: list[int] = []
    started = asyncio.Event()
    release = asyncio.Event()

    class _SlowSession(_NoOverrideSession):
        async def execute(self, *_args: object, **_kwargs: object) -> _EmptyResult:
            attempts.append(1)
            started.set()
            await release.wait()
            return _EmptyResult()

    async def _provider() -> AsyncGenerator[_SlowSession, None]:
        yield _SlowSession()

    tasks = [asyncio.create_task(refresh_persisted_overrides(_provider, _settings())) for _ in range(3)]
    await started.wait()
    release.set()
    await asyncio.gather(*tasks)

    assert len(attempts) == 1


async def test_unauthenticated_scim_requests_never_trigger_the_override_store() -> None:
    """Missing-bearer 401s open no durable-override session at all."""
    settings = _settings(scim_auth_max_failures=500)
    app, provider_calls = _scim_stack_app(settings, _empty_provider)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        responses = [await client.get("/scim/v2/Users") for _ in range(25)]
    assert {response.status_code for response in responses} == {401}
    assert not provider_calls


async def test_locked_out_scim_traffic_does_not_open_a_session_per_request(monkeypatch: pytest.MonkeyPatch) -> None:
    """A burst of wrong-token traffic opens at most one refresh session, not one per request."""
    monkeypatch.setattr(durable_module, "DURABLE_OVERRIDE_REFRESH_TTL_SECONDS", 3600.0)
    settings = _settings(scim_auth_max_failures=2)
    app, provider_calls = _scim_stack_app(settings, _empty_provider)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        responses = [await client.get("/scim/v2/Users", headers={"Authorization": "Bearer wrong-token"}) for _ in range(20)]
    statuses = [response.status_code for response in responses]
    assert statuses[:2] == [401, 401]
    assert set(statuses[2:]) == {429}
    assert len(provider_calls) == 1


async def test_refresh_failure_fails_closed_503_for_a_bearer_scim_api_request() -> None:
    """An unreadable override store returns the SCIM 503 envelope for a bearer request."""
    app, provider_calls = _scim_stack_app(_settings(), _failing_provider)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        first = await client.get("/scim/v2/Users", headers={"Authorization": f"Bearer {_OLD_TOKEN}"})
        second = await client.get("/scim/v2/Users", headers={"Authorization": f"Bearer {_OLD_TOKEN}"})
    assert first.status_code == 503
    assert first.headers["content-type"] == "application/scim+json"
    body = first.json()
    assert body["status"] == "503"
    assert body["detail"] == "SCIM authentication configuration is temporarily unavailable"
    # The failure is cached too: the second request does not retry the store.
    assert second.status_code == 503
    assert len(provider_calls) == 1


async def test_refresh_failure_leaves_missing_bearer_401_and_bare_scim_404() -> None:
    """Paths that need no bearer comparison are not turned into a 503."""
    app, provider_calls = _scim_stack_app(_settings(), _failing_provider)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        unauth = await client.get("/scim/v2/Users")
        assert not provider_calls
        bare = await client.get("/scim", headers={"Authorization": f"Bearer {_OLD_TOKEN}"})
    assert unauth.status_code == 401
    assert bare.status_code == 404


async def test_refresh_failure_still_enforces_the_failed_auth_lockout() -> None:
    """An already-locked identity is 429 even while the override store cannot be read."""
    tracker = _LockedTracker(retry_after=17)
    app, provider_calls = _scim_stack_app(_settings(), _failing_provider, failure_tracker=tracker)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        response = await client.get("/scim/v2/Users", headers={"Authorization": f"Bearer {_OLD_TOKEN}"})
    assert response.status_code == 429
    assert response.headers["content-type"] == "application/scim+json"
    assert response.headers["retry-after"] == "17"
    assert response.json()["detail"] == "Too many failed SCIM authentication attempts. Try again later."
    assert tracker.checks == 1
    assert len(provider_calls) == 1


async def test_refresh_failure_still_enforces_the_request_ceiling() -> None:
    """An exhausted request bucket is 429 even while the override store cannot be read."""
    registry = _DeniedRegistry(retry_after=42)
    app, _provider_calls = _scim_stack_app(_settings(), _failing_provider, registry=registry)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        response = await client.get("/scim/v2/Users", headers={"Authorization": f"Bearer {_OLD_TOKEN}"})
    assert response.status_code == 429
    assert response.headers["content-type"] == "application/scim+json"
    assert response.headers["retry-after"] == "42"
    assert response.json()["detail"] == "SCIM rate limit exceeded. Try again later."
    assert registry.checked
