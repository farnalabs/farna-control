"""Unit tests: the definition list CRUD readers apply the optional workspace filter.

FAR-3808 added an optional ``workspace_id`` filter to the five batch-1
definition list readers. These compile the emitted SQL statements and assert the
workspace predicate is present (on every statement the reader runs), so a
dropped filter fails here instead of silently returning another workspace's
rows.
"""

from __future__ import annotations

import uuid
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

from sqlalchemy.ext.asyncio import AsyncSession

from tests.unit.crud.helpers import compile_sql

_ORG_ID = uuid.UUID("00000000-0000-0000-0000-000000000001")
_WORKSPACE_ID = uuid.UUID("00000000-0000-0000-0000-0000000000d1")
_WORKSPACE_SQL = f"workspace_id = '{_WORKSPACE_ID.hex}'"


def _session() -> AsyncMock:
    return AsyncMock(spec=AsyncSession)


def _count_result(total: int) -> MagicMock:
    result = MagicMock()
    result.scalar_one = MagicMock(return_value=total)
    return result


def _list_result(items: list[Any]) -> MagicMock:
    result = MagicMock()
    result.scalars = MagicMock(return_value=list(items))
    return result


def _paginator_result() -> tuple[MagicMock, AsyncMock]:
    paginator = MagicMock()
    paginator.paginate = AsyncMock(return_value=MagicMock(items=[], total=0, next_cursor=None, has_more=False))
    return paginator, paginator.paginate


def _compiled_statements(session: AsyncMock) -> list[str]:
    return [compile_sql(call.args[0]) for call in session.execute.await_args_list]


async def test_list_agents_workspace_filter_applies_to_count_and_page() -> None:
    session = _session()
    session.execute = AsyncMock(side_effect=[_count_result(0), _list_result([])])
    from farna.db.crud.agent import list_agents

    await list_agents(session, org_id=_ORG_ID, workspace_id=_WORKSPACE_ID, page=2, page_size=2)

    statements = _compiled_statements(session)
    assert len(statements) == 2
    assert all(_WORKSPACE_SQL in sql for sql in statements)


async def test_list_connector_instances_workspace_filter_applies_to_cursor_statement() -> None:
    session = _session()
    paginator, paginate = _paginator_result()
    from farna.db.crud.connector_instance import list_connector_instances

    with patch("farna.db.crud.connector_instance.CursorPaginator", return_value=paginator):
        await list_connector_instances(session, organisation_id=_ORG_ID, cursor="abc", workspace_id=_WORKSPACE_ID)

    stmt = paginate.await_args.args[1]
    assert _WORKSPACE_SQL in compile_sql(stmt)


async def test_list_environment_profiles_workspace_filter_applies_to_cursor_statement() -> None:
    session = _session()
    paginator, paginate = _paginator_result()
    from farna.db.crud.environment_profile import list_environment_profiles

    with patch("farna.db.crud.environment_profile.CursorPaginator", return_value=paginator):
        await list_environment_profiles(session, org_id=_ORG_ID, cursor="abc", workspace_id=_WORKSPACE_ID)

    stmt = paginate.await_args.args[1]
    assert _WORKSPACE_SQL in compile_sql(stmt)


async def test_list_model_backends_workspace_filter_applies_to_page_statements() -> None:
    session = _session()
    session.execute = AsyncMock(side_effect=[_count_result(0), _list_result([])])
    from farna.db.crud.model_backend import list_model_backends

    await list_model_backends(session, org_id=_ORG_ID, workspace_id=_WORKSPACE_ID)

    statements = _compiled_statements(session)
    assert len(statements) == 2
    assert all(_WORKSPACE_SQL in sql for sql in statements)


async def test_list_model_backends_workspace_filter_applies_to_cursor_statement() -> None:
    session = _session()
    paginator, paginate = _paginator_result()
    from farna.db.crud.model_backend import list_model_backends

    with patch("farna.db.crud.model_backend.CursorPaginator", return_value=paginator):
        await list_model_backends(session, org_id=_ORG_ID, cursor="abc", workspace_id=_WORKSPACE_ID)

    stmt_sql = compile_sql(paginate.await_args.args[1])
    assert _WORKSPACE_SQL in stmt_sql


async def test_list_schemas_workspace_filter_applies_to_count_and_page() -> None:
    session = _session()
    session.execute = AsyncMock(side_effect=[_count_result(0), _list_result([])])
    from farna.db.crud.schema import list_schemas

    await list_schemas(session, org_id=_ORG_ID, workspace_id=_WORKSPACE_ID)

    statements = _compiled_statements(session)
    assert len(statements) == 2
    assert all(_WORKSPACE_SQL in sql for sql in statements)
