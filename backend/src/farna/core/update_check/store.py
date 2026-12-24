"""Persistence for the version-notification update check.

The last known manifest and its fetch time survive a restart by living in the
existing ``system_config`` key/value store — no new table, no migration. Two
keys:

* ``update_check.config``      — the operator's ``{auto_check_enabled, feed_url, interval_seconds}``.
* ``update_check.last_result`` — the last verified (or failed) check result.

Each method opens and commits its own short transaction so a slow feed request
is never issued while holding a database transaction. ``get_config`` returns
``None`` when the operator has not set anything, letting the caller fall back to
the settings/environment defaults (feed URL and interval). Egress permission is
the environment ceiling and is never stored here.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any, Protocol

from sqlalchemy.ext.asyncio import AsyncSession

from farna.core.update_check.models import PersistedCheckResult, UpdateCheckConfig
from farna.db.crud.system_config import get_config, update_config

if TYPE_CHECKING:
    # Typing-only seam: the service depends on this interface so a unit test can
    # inject an in-memory store. Kept under TYPE_CHECKING so it is never executed
    # (and never counted as runtime code).
    class UpdateCheckStore(Protocol):
        """The persistence seam the service depends on (fakeable in unit tests)."""

        async def get_config(self) -> UpdateCheckConfig | None: ...

        async def set_config(self, config: UpdateCheckConfig) -> None: ...

        async def get_last_result(self) -> PersistedCheckResult | None: ...

        async def set_last_result(self, result: PersistedCheckResult) -> None: ...


CONFIG_KEY = "update_check.config"
LAST_RESULT_KEY = "update_check.last_result"


class SessionUpdateCheckStore:
    """``UpdateCheckStore`` backed by the ``system_config`` table."""

    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    async def get_config(self) -> UpdateCheckConfig | None:
        async with self._session.begin():
            row = await get_config(self._session, CONFIG_KEY)
            value: Any = row.value if row is not None else None
        if value is None:
            return None
        return UpdateCheckConfig.from_dict(value)

    async def set_config(self, config: UpdateCheckConfig) -> None:
        async with self._session.begin():
            await update_config(self._session, CONFIG_KEY, config.to_dict())

    async def get_last_result(self) -> PersistedCheckResult | None:
        async with self._session.begin():
            row = await get_config(self._session, LAST_RESULT_KEY)
            value: Any = row.value if row is not None else None
        return PersistedCheckResult.from_dict(value)

    async def set_last_result(self, result: PersistedCheckResult) -> None:
        async with self._session.begin():
            await update_config(self._session, LAST_RESULT_KEY, result.to_dict())


__all__ = [
    "CONFIG_KEY",
    "LAST_RESULT_KEY",
    "SessionUpdateCheckStore",
    "UpdateCheckStore",
]
