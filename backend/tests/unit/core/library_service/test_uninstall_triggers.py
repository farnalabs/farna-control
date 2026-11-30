"""Unit tests for FAR-2931 trigger uninstall symmetry.

Proves an installed trigger is deleted on uninstall, a trigger with run history
is DISABLED (never silently deleted) with a reason, and — the acceptance
guarantee — no ACTIVE trigger survives the uninstall.
"""

from __future__ import annotations

import uuid
from typing import Any, Self
from unittest.mock import AsyncMock, MagicMock

import pytest

from farna.core.library_service.uninstall import uninstall_collection

_ORG_ID = uuid.UUID("00000000-0000-0000-0000-0000000000b1")
_INSTALL_ID = uuid.UUID("00000000-0000-0000-0000-0000000000b2")
_TRIGGER_ID = uuid.UUID("00000000-0000-0000-0000-0000000000b3")


class _FakeScalarResult:
    def __init__(self, values: list[Any]) -> None:
        self._values = values

    def __iter__(self):
        return iter(self._values)

    def all(self) -> list[Any]:
        return list(self._values)


class _FakeSavepoint:
    async def __aenter__(self) -> Self:
        return self

    async def __aexit__(self, *args: object) -> bool:
        return False


def _install() -> MagicMock:
    inst = MagicMock(name="install")
    inst.install_id = _INSTALL_ID
    inst.organisation_id = _ORG_ID
    inst.collection_id = uuid.uuid4()
    inst.deleted_at = None
    return inst


def _entity_row() -> MagicMock:
    row = MagicMock(name="entity")
    row.entity_type = "trigger"
    row.entity_id = _TRIGGER_ID
    row.install_id = _INSTALL_ID
    return row


def _trigger(*, deleted_at: Any = None, active: bool = True) -> MagicMock:
    trigger = MagicMock(name="trigger")
    trigger.id = _TRIGGER_ID
    trigger.deleted_at = deleted_at
    trigger.active = active
    return trigger


def _session(trigger: Any, run_count: int) -> MagicMock:
    """Mock session for the trigger uninstall path.

    ``session.scalar`` dispatches between the two select forms the trigger
    handler issues: the ``Trigger`` lookup and the ``Run`` count query.
    """
    session = MagicMock(name="session")
    session.get = AsyncMock(return_value=_install())
    session.execute = AsyncMock(return_value=MagicMock(scalars=MagicMock(return_value=_FakeScalarResult([_entity_row()]))))
    session.delete = AsyncMock()
    session.flush = AsyncMock()
    session.begin_nested = MagicMock(return_value=_FakeSavepoint())

    async def _scalar(stmt: Any) -> Any:
        if "from runs" in str(stmt).lower():
            return run_count
        return trigger

    session.scalar = AsyncMock(side_effect=_scalar)
    return session


class TestUninstallTriggerWithoutRuns:
    @pytest.mark.asyncio
    async def test_deletes_trigger(self) -> None:
        trigger = _trigger()
        session = _session(trigger, run_count=0)

        result = await uninstall_collection(session, _ORG_ID, _INSTALL_ID)

        session.delete.assert_awaited_once_with(trigger)
        assert result["deleted"] == [{"entity_type": "trigger", "entity_id": str(_TRIGGER_ID)}]
        assert not result["blocked"]


class TestUninstallTriggerWithRunHistory:
    @pytest.mark.asyncio
    async def test_disables_and_reports_not_deletes(self) -> None:
        trigger = _trigger(active=True)
        session = _session(trigger, run_count=2)

        result = await uninstall_collection(session, _ORG_ID, _INSTALL_ID)

        session.delete.assert_not_awaited()
        # The acceptance guarantee: the trigger does NOT survive ACTIVE.
        assert trigger.active is False
        assert len(result["blocked"]) == 1
        assert result["blocked"][0]["entity_type"] == "trigger"
        assert result["blocked"][0]["blocked_by"] == "run_history"
        assert not result["deleted"]


class TestUninstallTriggerDeleteBlocked:
    @pytest.mark.asyncio
    async def test_integrity_error_fallback_reports_delete_blocked_not_run_history(self) -> None:
        """The IntegrityError fallback must not be misattributed to run history.

        The trigger had no runs (the count was 0); a DB block stopped the delete.
        The report therefore names ``delete_blocked``, not ``run_history``.
        """
        from sqlalchemy.exc import IntegrityError

        trigger = _trigger(active=True)
        session = _session(trigger, run_count=0)
        session.delete = AsyncMock(side_effect=IntegrityError("DELETE FROM triggers", {}, Exception("fk block")))

        result = await uninstall_collection(session, _ORG_ID, _INSTALL_ID)

        # The acceptance guarantee still holds: no ACTIVE trigger survives.
        assert trigger.active is False
        assert len(result["blocked"]) == 1
        assert result["blocked"][0]["blocked_by"] == "delete_blocked"
        assert not result["deleted"]


class TestUninstallTriggerOutOfBand:
    @pytest.mark.asyncio
    async def test_missing_trigger_is_skipped(self) -> None:
        session = _session(None, run_count=0)

        result = await uninstall_collection(session, _ORG_ID, _INSTALL_ID)

        session.delete.assert_not_awaited()
        assert not result["deleted"]
        assert not result["blocked"]

    @pytest.mark.asyncio
    async def test_already_soft_deleted_trigger_is_skipped(self) -> None:
        session = _session(_trigger(deleted_at="2026-11-30T00:00:00+00:00"), run_count=0)

        result = await uninstall_collection(session, _ORG_ID, _INSTALL_ID)

        session.delete.assert_not_awaited()
        assert not result["deleted"]
        assert not result["blocked"]
