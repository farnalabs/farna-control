"""FAR-3489: a connector query node's output persists and reads back as JSON."""

from __future__ import annotations

import json
import uuid
from collections.abc import AsyncGenerator
from datetime import date, datetime
from decimal import Decimal
from enum import Enum
from pathlib import Path, PureWindowsPath
from typing import Any
from unittest.mock import AsyncMock, patch

import pytest
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.pool import StaticPool

from farna.api.routes.runs import get_run_node_output
from farna.auth.jwt import TenantPrincipal
from farna.connectors.base import ConnectorQuery, ConnectorResult
from farna.core.node_output_split import split_node_output
from farna.core.pipeline_engine.decorator import set_connector_hub
from farna.core.pipeline_engine.node_runner import make_connector_fn
from farna.db.crud.run_node_outputs import replace_run_node_outputs
from farna.db.models.run import Run
from farna.db.models.run_node_outputs import RunNodeOutput
from farna.db.rls import set_rls_org

_ORG = uuid.uuid4()


class _Priority(Enum):
    HIGH = "high"


class _QueryConnector:
    def __init__(self, result: ConnectorResult | None = None) -> None:
        self._result = result or ConnectorResult(
            records=[{"id": "rec-1", "title": "First record"}],
            next_cursor="cursor-2",
            total=1,
            metadata={"source": "stub"},
        )

    async def query(self, _query: ConnectorQuery) -> ConnectorResult:
        return self._result


class _Hub:
    def __init__(self, connector: Any) -> None:
        self._connector = connector

    def get(self, _instance_id: uuid.UUID) -> Any:
        return self._connector


def _query_node_def(node_id: str) -> dict[str, Any]:
    return {
        "id": node_id,
        "node_type": "connector",
        "connector_binding": {
            "instance_id": str(uuid.uuid4()),
            "type": "stub",
            "operation": "query",
        },
    }


@pytest.fixture
async def engine() -> AsyncGenerator[AsyncEngine, None]:
    eng = create_async_engine("sqlite+aiosqlite://", poolclass=StaticPool, echo=False)
    async with eng.begin() as conn:
        await conn.run_sync(lambda sync_conn: RunNodeOutput.__table__.create(sync_conn))
        await conn.run_sync(lambda sync_conn: Run.__table__.create(sync_conn))
    yield eng
    await eng.dispose()


@pytest.fixture
async def session(engine: AsyncEngine) -> AsyncGenerator[AsyncSession, None]:
    maker = async_sessionmaker(engine, expire_on_commit=False, autobegin=False)
    async with maker() as s:
        yield s


@pytest.mark.asyncio
async def test_connector_query_node_output_persists_and_is_readable(session: AsyncSession) -> None:
    node_id = "connector-query"
    connector_fn = make_connector_fn(_query_node_def(node_id))
    set_connector_hub(_Hub(_QueryConnector()))
    try:
        envelope = await connector_fn({"run_context": {"input": {}}})
    finally:
        set_connector_hub(None)

    assert envelope["artifacts"][0]["status"] == "completed"
    assert envelope["artifacts"][0]["output"] == envelope["output"]
    pure_return, telemetry = split_node_output(
        envelope,
        "connector",
        None,
        run_id=str(uuid.uuid4()),
        node_id=node_id,
    )
    expected = {
        "records": [{"id": "rec-1", "title": "First record"}],
        "next_cursor": "cursor-2",
        "total": 1,
        "metadata": {"source": "stub"},
    }
    assert pure_return == expected
    assert json.loads(json.dumps({node_id: pure_return}))[node_id] == expected

    run_id = uuid.uuid4()
    async with session.begin():
        await set_rls_org(session, _ORG)
        await replace_run_node_outputs(
            session,
            run_id=run_id,
            organisation_id=_ORG,
            outputs={node_id: pure_return},
            telemetry={node_id: telemetry},
        )

    principal = TenantPrincipal(
        username="stub-user",
        organisation_id=_ORG,
        account_id=uuid.uuid4(),
        org_role="admin",
    )
    with patch("farna.api.routes.runs._load_run_in_scope", new=AsyncMock(return_value=object())):
        response = await get_run_node_output(
            run_id=run_id,
            node_id=node_id,
            session=session,
            principal=principal,
        )
    assert response.output == expected


@pytest.mark.asyncio
async def test_connector_query_stores_windows_path_leaf_with_forward_slashes() -> None:
    node_id = "connector-query-windows-path"
    connector = _QueryConnector(ConnectorResult(records=[{"path": PureWindowsPath("tickets", "rec-1")}]))
    connector_fn = make_connector_fn(_query_node_def(node_id))
    set_connector_hub(_Hub(connector))
    try:
        envelope = await connector_fn({"run_context": {"input": {}}})
    finally:
        set_connector_hub(None)

    assert envelope["output"]["records"] == [{"path": "tickets/rec-1"}]


@pytest.mark.asyncio
async def test_connector_query_normalises_json_unsafe_leaves(session: AsyncSession) -> None:
    node_id = "connector-query-datetime"
    ticket_id = uuid.UUID("12345678-1234-5678-1234-567812345678")
    connector = _QueryConnector(
        ConnectorResult(
            records=[
                {
                    "id": "rec-1",
                    "title": "Ticket with datetime",
                    "created_at": datetime(2024, 1, 2, 3, 4, 5),
                    "updated_at": date(2024, 1, 2),
                    "labels": {"bug"},
                    "watchers": (ticket_id,),
                    "priority": _Priority.HIGH,
                    "path": Path("tickets/rec-1"),
                    "cost": Decimal("12.50"),
                    "owner_id": ticket_id,
                }
            ],
            total=1,
            metadata={"source": "ticket-tracker"},
        )
    )
    connector_fn = make_connector_fn(_query_node_def(node_id))
    set_connector_hub(_Hub(connector))
    try:
        envelope = await connector_fn({"run_context": {"input": {}}})
    finally:
        set_connector_hub(None)

    assert envelope["artifacts"][0]["status"] == "completed"
    pure_return, telemetry = split_node_output(
        envelope,
        "connector",
        None,
        run_id=str(uuid.uuid4()),
        node_id=node_id,
    )
    expected = {
        "records": [
            {
                "id": "rec-1",
                "title": "Ticket with datetime",
                "created_at": "2024-01-02T03:04:05",
                "updated_at": "2024-01-02",
                "labels": ["bug"],
                "watchers": [str(ticket_id)],
                "priority": "high",
                "path": "tickets/rec-1",
                "cost": "12.50",
                "owner_id": str(ticket_id),
            }
        ],
        "next_cursor": None,
        "total": 1,
        "metadata": {"source": "ticket-tracker"},
    }
    assert pure_return == expected
    assert json.loads(json.dumps({node_id: pure_return}))[node_id] == expected

    run_id = uuid.uuid4()
    async with session.begin():
        await set_rls_org(session, _ORG)
        await replace_run_node_outputs(
            session,
            run_id=run_id,
            organisation_id=_ORG,
            outputs={node_id: pure_return},
            telemetry={node_id: telemetry},
        )

    principal = TenantPrincipal(
        username="stub-user",
        organisation_id=_ORG,
        account_id=uuid.uuid4(),
        org_role="admin",
    )
    with patch("farna.api.routes.runs._load_run_in_scope", new=AsyncMock(return_value=object())):
        response = await get_run_node_output(
            run_id=run_id,
            node_id=node_id,
            session=session,
            principal=principal,
        )
    assert response.output == expected
