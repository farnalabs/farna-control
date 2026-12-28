"""Unit tests for the instance-wide last-system-admin guard (FAR-3577).

Covers the counting logic against a fake session and pins the ``FOR UPDATE``
locking contract on the counted rows so two concurrent revokes cannot both
observe a surviving system admin and both pass.
"""

from __future__ import annotations

import uuid
from typing import Any

import pytest
from sqlalchemy.dialects import postgresql

from farna.db.crud.last_admin_guard import (
    LastSystemAdminLockoutError,
    assert_not_last_system_admin,
)

_TARGET_ID = uuid.UUID("00000000-0000-0000-0000-000000000002")
_OTHER_ID = uuid.UUID("00000000-0000-0000-0000-000000000003")


class _FakeScalars:
    def __init__(self, ids: list[uuid.UUID]) -> None:
        self._ids = ids

    def all(self) -> list[uuid.UUID]:
        return self._ids


class _FakeResult:
    def __init__(self, ids: list[uuid.UUID]) -> None:
        self._ids = ids

    def scalars(self) -> _FakeScalars:
        return _FakeScalars(self._ids)


class _FakeSession:
    def __init__(self, locked_ids: list[uuid.UUID]) -> None:
        self._locked_ids = locked_ids
        self.statements: list[Any] = []

    async def execute(self, stmt: Any, *args: Any, **kwargs: Any) -> _FakeResult:
        self.statements.append(stmt)
        return _FakeResult(self._locked_ids)


class TestAssertNotLastSystemAdmin:
    @pytest.mark.asyncio
    async def test_allows_revoke_when_another_active_system_admin_remains(self) -> None:
        session = _FakeSession([_TARGET_ID, _OTHER_ID])
        result = await assert_not_last_system_admin(session, target_account_id=_TARGET_ID)
        assert result is None

    @pytest.mark.asyncio
    async def test_blocks_revoke_of_the_last_active_system_admin(self) -> None:
        session = _FakeSession([_TARGET_ID])
        with pytest.raises(LastSystemAdminLockoutError) as exc:
            await assert_not_last_system_admin(session, target_account_id=_TARGET_ID)
        assert "last system admin" in exc.value.reason.lower()

    @pytest.mark.asyncio
    async def test_blocks_when_no_active_system_admin_rows_are_locked(self) -> None:
        session = _FakeSession([])
        with pytest.raises(LastSystemAdminLockoutError):
            await assert_not_last_system_admin(session, target_account_id=_TARGET_ID)

    @pytest.mark.asyncio
    async def test_allows_when_target_is_not_locked_but_another_remains(self) -> None:
        session = _FakeSession([_OTHER_ID])
        result = await assert_not_last_system_admin(session, target_account_id=_TARGET_ID)
        assert result is None

    @pytest.mark.asyncio
    async def test_counted_rows_are_locked_for_update_in_id_order(self) -> None:
        session = _FakeSession([_OTHER_ID])
        await assert_not_last_system_admin(session, target_account_id=_TARGET_ID)
        assert len(session.statements) == 1
        sql = str(session.statements[0].compile(dialect=postgresql.dialect()))
        assert "FOR UPDATE" in sql
        assert "ORDER BY accounts.id" in sql
        assert "accounts.is_system_admin IS true" in sql
        assert "accounts.kind =" in sql
        assert "accounts.is_break_glass IS false" in sql
        assert "accounts.active IS true" in sql
