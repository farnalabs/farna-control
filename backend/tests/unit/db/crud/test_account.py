"""CRUD shape tests for account helpers (FAR-1478 service provisioning)."""

from __future__ import annotations

import uuid
from unittest.mock import AsyncMock, MagicMock

import pytest
from sqlalchemy.dialects import postgresql

from farna.db.crud.account import create_service_account, get_account_by_id
from farna.db.models.account import KIND_SERVICE


@pytest.mark.asyncio
async def test_create_service_account_shape() -> None:
    """A service row carries no human-shaped identity and kind='service'."""
    session = AsyncMock()
    session.add = MagicMock()
    session.flush = AsyncMock()

    account = await create_service_account(session, display_name="ci-bot")

    assert account.kind == KIND_SERVICE
    assert account.display_name == "ci-bot"
    assert account.email is None
    assert account.password_hash is None
    assert account.auth_provider is None
    assert account.sso_subject is None
    session.add.assert_called_once_with(account)
    session.flush.assert_awaited_once()


@pytest.mark.asyncio
async def test_get_account_by_id_plain_read_issues_no_lock() -> None:
    session = AsyncMock()
    result = MagicMock()
    result.scalar_one_or_none.return_value = None
    session.execute = AsyncMock(return_value=result)

    assert await get_account_by_id(session, uuid.uuid4()) is None

    statement = session.execute.await_args.args[0]
    assert "FOR UPDATE" not in str(statement.compile(dialect=postgresql.dialect()))


@pytest.mark.asyncio
async def test_get_account_by_id_for_update_locks_and_refreshes_identity_map() -> None:
    session = AsyncMock()
    result = MagicMock()
    result.scalar_one_or_none.return_value = None
    session.execute = AsyncMock(return_value=result)

    assert await get_account_by_id(session, uuid.uuid4(), for_update=True) is None

    statement = session.execute.await_args.args[0]
    assert "FOR UPDATE" in str(statement.compile(dialect=postgresql.dialect()))
    assert statement.get_execution_options()["populate_existing"] is True
