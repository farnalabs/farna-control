"""Durable runtime-config overrides persisted encrypted in ``system_config``.

Secret-bearing runtime-config overrides that must be shared across processes and
survive a restart are encrypted with the instance Fernet key and stored in the
deployment-wide ``system_config`` table. Loading them into a process's
:class:`~farna.core.runtime_config.store.RuntimeConfigStore` is explicit and
performed by the SCIM request path and startup, not by the store itself — this
keeps the navigation/key-bridge path independent of the database layer.
"""

from __future__ import annotations

import asyncio
import time
import uuid
from collections.abc import AsyncGenerator, Callable
from contextlib import asynccontextmanager
from typing import TYPE_CHECKING, Final

from cryptography.fernet import Fernet, InvalidToken

from farna.core.runtime_config.store import get_runtime_config_store, register_store_reset_listener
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
#: Prefix of the ``system_config`` rows holding a durable override. Exported so
#: Fernet key rotation selects exactly these rows without duplicating the literal.
DURABLE_OVERRIDE_CONFIG_PREFIX = "runtime_config_override:"

#: How long a process reuses the outcome (success or failure) of a durable
#: override refresh before it reads ``system_config`` again. Bounds both the
#: rotation-propagation delay and the database load a SCIM traffic burst can
#: cause: at most one transaction per window per process (single-flight).
DURABLE_OVERRIDE_REFRESH_TTL_SECONDS: Final[float] = 5.0

#: An async generator function yielding a fresh isolated session (the FastAPI
#: ``audit_session`` dependency seam, honouring test overrides).
SessionProvider = Callable[[], AsyncGenerator["AsyncSession", None]]


class DurableOverrideError(RuntimeError):
    """A persisted runtime override is unreadable, malformed or cannot be decrypted."""


def _durable_override_config_key(key: str) -> str:
    """The ``system_config`` key holding the persisted override for *key*."""
    return f"{DURABLE_OVERRIDE_CONFIG_PREFIX}{key}"


def _build_durable_fernet(key: str) -> Fernet:
    """Build a Fernet cipher from *key*, or fail closed."""
    try:
        return Fernet(canonicalise_fernet_key(key).encode("utf-8"))
    except (TypeError, ValueError) as exc:
        raise DurableOverrideError("Runtime-config Fernet key is not usable for a persisted override") from exc


def _durable_fernet(settings: Settings) -> Fernet:
    """Build the Fernet cipher from the current instance key, or fail closed."""
    return _build_durable_fernet(settings.fernet_key)


def _durable_decrypt_fernets(settings: Settings) -> tuple[Fernet, ...]:
    """Ciphers that may have encrypted a durable override.

    Matches the no-downtime rotation window of the sibling stores: reads try
    the current ``FERNET_KEY`` first, then fall back to ``FERNET_KEY_OLD`` until
    a rotation re-encrypts the row under the current key.
    """
    fernets = [_durable_fernet(settings)]
    if settings.fernet_key_old:
        fernets.append(_build_durable_fernet(settings.fernet_key_old))
    return tuple(fernets)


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
    fernets = _durable_decrypt_fernets(settings)
    last_error: Exception | None = None
    for fernet in fernets:
        try:
            return fernet.decrypt(ciphertext.encode("ascii")).decode("utf-8")
        except (InvalidToken, ValueError, UnicodeDecodeError, TypeError) as exc:
            last_error = exc
    raise DurableOverrideError(f"Persisted runtime-config override for {key} could not be decrypted") from last_error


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


# ── TTL-cached, single-flight refresh for the request path ─────────────────

_refresh_expires_at: float = 0.0
_refresh_error: Exception | None = None
_refresh_lock: asyncio.Lock | None = None
_refresh_lock_loop: asyncio.AbstractEventLoop | None = None


def reset_durable_override_refresh_cache() -> None:
    """Clear the in-process refresh cache and its lock (test isolation / re-arm)."""
    global _refresh_expires_at, _refresh_error, _refresh_lock, _refresh_lock_loop
    _refresh_expires_at = 0.0
    _refresh_error = None
    _refresh_lock = None
    _refresh_lock_loop = None


_listener_registered = False


def _ensure_reset_listener_registered() -> None:
    """Register the refresh-cache reset listener once, on first refresh.

    Registration is deferred until a refresh can actually populate the
    process-global cache so importing this module has no side effect and never
    reaches the store's listener list on cold bootstrap.
    """
    global _listener_registered
    if _listener_registered:
        return
    register_store_reset_listener(reset_durable_override_refresh_cache)
    _listener_registered = True


def _refresh_lock_for_current_loop() -> asyncio.Lock:
    """The refresh lock for the running event loop (re-created across test loops)."""
    global _refresh_lock, _refresh_lock_loop
    loop = asyncio.get_running_loop()
    if _refresh_lock is None or _refresh_lock_loop is not loop:
        _refresh_lock = asyncio.Lock()
        _refresh_lock_loop = loop
    return _refresh_lock


def _use_cached_refresh(now: float) -> bool:
    """Whether a cached refresh outcome is still fresh; re-raise a cached failure."""
    if now >= _refresh_expires_at:
        return False
    if _refresh_error is not None:
        raise _refresh_error
    return True


async def refresh_persisted_overrides(
    session_provider: SessionProvider,
    settings: Settings,
) -> None:
    """Refresh durable overrides from ``system_config``, at most once per TTL.

    Success and failure are both cached for
    :data:`DURABLE_OVERRIDE_REFRESH_TTL_SECONDS` so a SCIM traffic burst —
    including unauthenticated, locked-out or throttled requests — cannot drive
    one database transaction per request, and a store outage cannot hammer the
    database either. Concurrent callers share a single attempt (single-flight):
    the first caller performs the read and the rest observe its cached outcome.

    Raises the load error (or the cached failure within the TTL) so callers can
    fail closed. A cancelled attempt is never cached.
    """
    global _refresh_expires_at, _refresh_error

    _ensure_reset_listener_registered()
    if _use_cached_refresh(time.monotonic()):
        return
    lock = _refresh_lock_for_current_loop()
    async with lock:
        started_at = time.monotonic()
        if _use_cached_refresh(started_at):
            return
        store = get_runtime_config_store()
        try:
            async with asynccontextmanager(session_provider)() as session, session.begin():
                await hydrate_persisted_overrides(store, session, settings)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            _refresh_expires_at = started_at + DURABLE_OVERRIDE_REFRESH_TTL_SECONDS
            _refresh_error = exc
            raise
        _refresh_expires_at = started_at + DURABLE_OVERRIDE_REFRESH_TTL_SECONDS
        _refresh_error = None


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
