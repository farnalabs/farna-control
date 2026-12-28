"""Unit coverage for ParameterSchema deletion guards and reference reads."""

from __future__ import annotations

import uuid
from unittest.mock import AsyncMock, MagicMock

from farna.db.crud.parameter_schema import delete_schema, get_schema_references


def _result(*, scalar=None, scalar_one=None, scalars=None) -> MagicMock:
    result = MagicMock()
    result.scalar_one_or_none = MagicMock(return_value=scalar)
    result.scalar_one = MagicMock(return_value=scalar_one)
    scalars_result = MagicMock()
    scalars_result.all = MagicMock(return_value=scalars or [])
    result.scalars = MagicMock(return_value=scalars_result)
    return result


async def test_delete_parameter_schema_blocked_by_soft_deleted_agent() -> None:
    session = AsyncMock()
    session.execute = AsyncMock(return_value=_result(scalar_one=1))
    assert await delete_schema(session, uuid.uuid4()) is False
    statement = session.execute.await_args_list[0].args[0]
    assert statement.get_execution_options().get("include_deleted") is True
    assert session.execute.await_count == 1


async def test_delete_parameter_schema_blocked_by_agent_version() -> None:
    session = AsyncMock()
    session.execute = AsyncMock(side_effect=[_result(scalar_one=0), _result(scalar_one=2)])
    assert await delete_schema(session, uuid.uuid4()) is False
    assert session.execute.await_count == 2


async def test_delete_parameter_schema_blocked_by_parameter_set() -> None:
    session = AsyncMock()
    session.execute = AsyncMock(side_effect=[_result(scalar_one=0), _result(scalar_one=0), _result(scalar_one=1)])
    assert await delete_schema(session, uuid.uuid4()) is False
    assert session.execute.await_count == 3


async def test_delete_parameter_schema_missing_returns_false() -> None:
    session = AsyncMock()
    session.execute = AsyncMock(side_effect=[_result(scalar_one=0), _result(scalar_one=0), _result(scalar_one=0), _result(scalar=None)])
    assert await delete_schema(session, uuid.uuid4()) is False
    session.delete.assert_not_awaited()


async def test_delete_parameter_schema_deletes_when_unreferenced() -> None:
    session = AsyncMock()
    schema = MagicMock()
    session.execute = AsyncMock(side_effect=[_result(scalar_one=0), _result(scalar_one=0), _result(scalar_one=0), _result(scalar=schema)])
    session.delete = AsyncMock()
    session.flush = AsyncMock()
    assert await delete_schema(session, uuid.uuid4()) is True
    session.delete.assert_awaited_once_with(schema)
    session.flush.assert_awaited_once()


async def test_get_schema_references_includes_soft_deleted_agents_and_versions() -> None:
    agent_id = uuid.uuid4()
    version_agent_id = uuid.uuid4()
    set_id = uuid.uuid4()
    session = AsyncMock()
    session.execute = AsyncMock(side_effect=[_result(scalars=[agent_id]), _result(scalars=[version_agent_id]), _result(scalars=[set_id])])
    refs = await get_schema_references(session, uuid.uuid4())
    assert refs == {"agents": sorted([agent_id, version_agent_id], key=str), "sets": [set_id]}
    agents_statement = session.execute.await_args_list[0].args[0]
    assert agents_statement.get_execution_options().get("include_deleted") is True
    version_statement = session.execute.await_args_list[1].args[0]
    assert "agent_versions" in str(version_statement)
