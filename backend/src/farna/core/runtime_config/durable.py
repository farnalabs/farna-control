"""Durable runtime-config overrides persisted encrypted in ``system_config``.

Secret-bearing runtime-config overrides that must be shared across processes and
survive a restart are encrypted with the instance Fernet key and stored in the
deployment-wide ``system_config`` table. Loading them into a process's
:class:`~farna.core.runtime_config.store.RuntimeConfigStore` is explicit and
performed by the SCIM request path and startup, not by the store itself — this
keeps the navigation/key-bridge path independent of the database layer.
"""

from __future__ import annotations

import uuid
from typing import TYPE_CHECKING

from cryptography.fernet import Fernet, InvalidToken

from farna.fernet_key import canonicalise_fernet_key

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession

    from farna.core.runtime_config.store import RuntimeConfigStore
    from farna.settings import Settings

#: Runtime-config keys whose override is persisted in the deployment-wide
#: ``system_config`` table (encrypted) so a rotation is shared across processes
#: and survives a restart. Only secret-bearing keys belong here; a durable value
#: is encrypted with the instance Fernet key before it is written and is never
#: stored or logged in plaintext.
DURABLE_OVERRIDE_KEYS: frozenset[str] = frozenset({"FARNA_CONTROL_SCIM_TOKEN"})
_DURABLE_OVERRIDE_CONFIG_PREFIX = "runtime_config_override:"


class DurableOverrideError(RuntimeError):
    """A persisted runtime override is unreadable, malformed or cannot be decrypted."""


def _durable_override_config_key(key: str) -> str:
    """The ``system_config`` key holding the persisted override for *key*."""
    return f"{_DURABLE_OVERRIDE_CONFIG_PREFIX}{key}"


def _durable_fernet(settings: Settings) -> Fernet:
    """Build the Fernet cipher from the instance key, or fail closed."""
    try:
        return Fernet(canonicalise_fernet_key(settings.fernet_key).encode("utf-8"))
    except (TypeError, ValueError) as exc:
        raise DurableOverrideError("Runtime-config Fernet key is not usable for a persisted override") from exc


def _encrypt_override_value(settings: Settings, value: str) -> str:
    """Encrypt one durable override value for storage."""
    return _durable_fernet(settings).encrypt(value.encode("utf-8")).decode("ascii")


def _decrypt_override_value(settings: Settings, stored: object, *, key: str) -> str:
    """Decrypt one stored durable override, failing closed on any malformed shape."""
    if not isinstance(stored, dict):
        raise DurableOverrideError(f"Persisted runtime-config override for {key} is malformed")
    ciphertext = stored.get("ciphertext")
    if not isinstance(ciphertext, str) or not ciphertext:
        raise DurableOverrideError(f"Persisted runtime-config override for {key} has no ciphertext")
    try:
        return _durable_fernet(settings).decrypt(ciphertext.encode("ascii")).decode("utf-8")
    except (InvalidToken, ValueError, UnicodeDecodeError, TypeError) as exc:
        raise DurableOverrideError(f"Persisted runtime-config override for {key} could not be decrypted") from exc


async def hydrate_persisted_overrides(store: RuntimeConfigStore, session: AsyncSession, settings: Settings) -> None:
    """Load durable overrides from ``system_config`` into *store*.

    The persisted row is the cross-process source of truth: a stored override
    replaces the local value, and the absence of a stored override clears any
    stale local override so every process falls back to the boot-time value
    identically. Raises :class:`DurableOverrideError` when a stored value cannot
    be decrypted (callers decide fail-closed handling).
    """
    from farna.db.crud.system_config import get_config

    for key in sorted(DURABLE_OVERRIDE_KEYS):
        row = await get_config(session, _durable_override_config_key(key))
        value = None if row is None else _decrypt_override_value(settings, row.value, key=key)
        current = store.get_override(key)
        if value is None:
            if current is not None:
                store.clear_override(key)
        elif current != value:
            store.set_override(key, value)


async def persist_override(
    session: AsyncSession,
    settings: Settings,
    key: str,
    value: str,
    *,
    updated_by: uuid.UUID | None = None,
) -> None:
    """Persist a durable override (encrypted) in the deployment-wide store."""
    if key not in DURABLE_OVERRIDE_KEYS:
        raise ValueError(f"{key} is not a durable runtime-config override key")
    from farna.db.crud.system_config import update_config

    encrypted = _encrypt_override_value(settings, value)
    await update_config(session, _durable_override_config_key(key), {"ciphertext": encrypted}, updated_by=updated_by)


async def clear_persisted_override(session: AsyncSession, key: str) -> None:
    """Delete a durable override from the deployment-wide store."""
    if key not in DURABLE_OVERRIDE_KEYS:
        raise ValueError(f"{key} is not a durable runtime-config override key")
    from farna.db.crud.system_config import delete_config

    await delete_config(session, _durable_override_config_key(key))
