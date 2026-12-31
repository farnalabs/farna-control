"""Integration test: Fernet rotation re-encrypts the durable runtime-config override.

FAR-3661: the durable SCIM bearer override lives encrypted in
``system_config`` (``runtime_config_override:FARNA_CONTROL_SCIM_TOKEN``). A
Fernet key rotation that skipped it would report success while leaving the row
undecryptable under the retired key, failing every SCIM request closed. This
runs ``_rotate_system_config`` against a real Postgres (Testcontainers, real
migrations) and proves the row is re-encrypted under the new key and readable
through ``hydrate_persisted_overrides`` with no old-key fallback.
"""

from __future__ import annotations

import json
import uuid
from collections.abc import Generator

import pytest
from cryptography.fernet import Fernet, InvalidToken
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine, async_sessionmaker

from farna.core.fernet_rotation import _rotate_system_config
from farna.core.runtime_config.durable import (
    DURABLE_OVERRIDE_CONFIG_PREFIX,
    hydrate_persisted_overrides,
)
from farna.core.runtime_config.store import RuntimeConfigStore
from farna.settings import Settings

pytestmark = pytest.mark.integration

_KEY = "FARNA_CONTROL_SCIM_TOKEN"
_CONFIG_KEY = f"{DURABLE_OVERRIDE_CONFIG_PREFIX}{_KEY}"
_TOKEN = "scim-rotated-integration-7d41c9a2f0b84e63a15c7d90"


@pytest.fixture(autouse=True)
def _reset_runtime_config_store() -> Generator[None, None, None]:
    RuntimeConfigStore.reset()
    yield
    RuntimeConfigStore.reset()


async def test_rotates_durable_runtime_config_override(db_engine: AsyncEngine) -> None:
    old_key = Fernet.generate_key().decode()
    new_key = Fernet.generate_key().decode()
    old_ct = Fernet(old_key.encode()).encrypt(_TOKEN.encode()).decode("ascii")
    factory = async_sessionmaker(db_engine, expire_on_commit=False)

    try:
        async with db_engine.connect() as conn, conn.begin():
            await conn.execute(
                text("INSERT INTO system_config (key, value) VALUES (:key, (:value)::jsonb) ON CONFLICT (key) DO UPDATE SET value = EXCLUDED.value"),
                {"key": _CONFIG_KEY, "value": json.dumps({"ciphertext": old_ct})},
            )

        async with factory() as session, session.begin():
            count = await _rotate_system_config(session, Fernet(new_key.encode()), Fernet(old_key.encode()))

        assert count >= 1
        async with db_engine.connect() as conn:
            row = (await conn.execute(text("SELECT value FROM system_config WHERE key = :key"), {"key": _CONFIG_KEY})).one()
        rotated = row.value if isinstance(row.value, dict) else json.loads(row.value)
        rotated_ct = rotated["ciphertext"]
        assert Fernet(new_key.encode()).decrypt(rotated_ct.encode()) == _TOKEN.encode()
        with pytest.raises(InvalidToken):
            Fernet(old_key.encode()).decrypt(rotated_ct.encode())

        settings = Settings(
            database_url=db_engine.url.render_as_string(hide_password=False),
            secret_key="a" * 32,
            fernet_key=new_key,
            scim_token="",
            scim_default_org_id=str(uuid.uuid4()),
        )
        store = RuntimeConfigStore()
        async with factory() as session, session.begin():
            await hydrate_persisted_overrides(store, session, settings)
        assert store.get_override(_KEY) == _TOKEN
    finally:
        async with db_engine.connect() as conn, conn.begin():
            await conn.execute(text("DELETE FROM system_config WHERE key = :key"), {"key": _CONFIG_KEY})
