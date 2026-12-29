"""Durable SCIM bearer rotation: encrypted in ``system_config``, shared across stores.

FAR-3661: the SCIM token rotation must not live only in one process's memory.
These tests drive the real persistence helpers against a real SQLite-backed
``system_config`` table (the same ORM model and CRUD path Postgres uses) to
prove the rotated token is stored encrypted, survives an engine restart, is
seen by a second ``RuntimeConfigStore`` instance, drives real SCIM auth, and
fails closed when a persisted value cannot be decrypted.
"""

from __future__ import annotations

import uuid
from pathlib import Path

import pytest
from cryptography.fernet import Fernet
from fastapi import Depends, FastAPI, HTTPException
from fastapi.security import HTTPAuthorizationCredentials
from fastapi.testclient import TestClient
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker, create_async_engine

from farna.api.scim.refusal_audit import ScimRefusalAuditMiddleware
from farna.auth.scim_auth import ScimPrincipal, get_scim_principal
from farna.core.runtime_config.durable import (
    DURABLE_OVERRIDE_KEYS,
    DurableOverrideError,
    clear_persisted_override,
    hydrate_persisted_overrides,
    persist_override,
)
from farna.core.runtime_config.store import RuntimeConfigStore, get_runtime_config_store
from farna.db.models.system_config import SystemConfig
from farna.settings import Settings

_KEY = "FARNA_CONTROL_SCIM_TOKEN"
_CONFIG_KEY = f"runtime_config_override:{_KEY}"
_ORG_ID = uuid.UUID("00000000-0000-0000-0000-000000000001")
_OLD_TOKEN = "scim-boot-0b6e2f4c9a8d7e6f5c4b3a29180706f5"
_NEW_TOKEN = "scim-rotated-7d41c9a2f0b84e63a15c7d90e2b64f18"
_VALID_FERNET = "AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA="


def _settings(*, fernet_key: str = _VALID_FERNET) -> Settings:
    return Settings(
        database_url="postgresql+asyncpg://localhost/test",
        secret_key="a" * 32,
        fernet_key=fernet_key,
        scim_token=_OLD_TOKEN,
        scim_default_org_id=str(_ORG_ID),
        scim_enabled=True,
    )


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


async def test_durable_persistence_rejects_non_durable_keys() -> None:
    with pytest.raises(ValueError, match="not a durable"):
        await persist_override(None, _settings(), "FARNA_CONTROL_LOG_LEVEL", "DEBUG")  # type: ignore[arg-type]
    with pytest.raises(ValueError, match="not a durable"):
        await clear_persisted_override(None, "FARNA_CONTROL_LOG_LEVEL")  # type: ignore[arg-type]
    assert "FARNA_CONTROL_SCIM_TOKEN" in DURABLE_OVERRIDE_KEYS


async def test_per_request_refresh_uses_the_persisted_rotation_in_a_fresh_process() -> None:
    """A fresh process whose memory only has the boot token adopts the persisted rotation."""
    from farna.core.audit_coverage import audit_session
    from farna.settings import get_settings

    settings = _settings()
    fernet = Fernet(_VALID_FERNET.encode())
    row = type("Row", (), {"value": {"ciphertext": fernet.encrypt(_NEW_TOKEN.encode()).decode("ascii")}})()

    class _Result:
        def scalar_one_or_none(self) -> object:
            return row

    class _Begin:
        async def __aenter__(self) -> None:
            return None

        async def __aexit__(self, *_exc: object) -> bool:
            return False

    class _Session:
        def __init__(self) -> None:
            self.info: dict[str, object] = {}

        def begin(self) -> _Begin:
            return _Begin()

        async def execute(self, *_args: object, **_kwargs: object) -> _Result:
            return _Result()

    async def _session() -> _Session:
        yield _Session()

    app = FastAPI()

    @app.get("/scim/v2/Users")
    async def _users(principal: ScimPrincipal = Depends(get_scim_principal)) -> dict[str, str]:
        return {"org": str(principal.organisation_id)}

    app.add_middleware(ScimRefusalAuditMiddleware)
    app.dependency_overrides[get_settings] = lambda: settings
    app.dependency_overrides[audit_session] = _session

    RuntimeConfigStore.reset()
    try:
        client = TestClient(app)
        accepted = client.get("/scim/v2/Users", headers={"Authorization": f"Bearer {_NEW_TOKEN}"})
        assert accepted.status_code == 200
        assert accepted.json() == {"org": str(_ORG_ID)}
        refused = client.get("/scim/v2/Users", headers={"Authorization": f"Bearer {_OLD_TOKEN}"})
        assert refused.status_code == 401
    finally:
        RuntimeConfigStore.reset()
