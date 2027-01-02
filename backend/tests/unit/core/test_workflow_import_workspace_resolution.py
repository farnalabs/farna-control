"""Unit tests: workflow import resolves one import workspace and reuses it.

FAR-3808 added the workspace requirement to schema/agent creation. The import
materialiser resolves the organisation's Default workspace once per import,
caches it on the frozen import context, and leaves a caller-supplied
``workspace_id`` untouched.
"""

from __future__ import annotations

import uuid
from unittest.mock import AsyncMock, MagicMock, patch

from farna.core.workflow_import_export import _create_agent_with_retry, _import_workspace_id, _ImportContext


def _ctx() -> _ImportContext:
    return _ImportContext(session=MagicMock(), org_id=uuid.uuid4(), created_by=uuid.uuid4(), warnings=[])


async def test_import_workspace_id_resolves_default_once_and_caches_it() -> None:
    ctx = _ctx()
    workspace = MagicMock()
    workspace.id = uuid.uuid4()

    with patch("farna.db.crud.workspace.ensure_default_workspace", new=AsyncMock(return_value=workspace)) as mock_ensure:
        first = await _import_workspace_id(ctx)
        second = await _import_workspace_id(ctx)

    assert first == workspace.id
    assert second == workspace.id
    assert ctx.workspace_id == workspace.id
    mock_ensure.assert_awaited_once()


async def test_create_agent_with_retry_keeps_a_caller_supplied_workspace_id() -> None:
    ctx = _ctx()
    supplied_workspace = uuid.uuid4()
    nested_cm = AsyncMock()
    nested_cm.__aenter__ = AsyncMock(return_value=None)
    nested_cm.__aexit__ = AsyncMock(return_value=False)
    ctx.session.begin_nested = MagicMock(return_value=nested_cm)  # type: ignore[method-assign]
    agent_args = {"name": "worker", "workspace_id": supplied_workspace}
    created = MagicMock()

    with (
        patch("farna.core.workflow_import_export.create_agent", new=AsyncMock(return_value=created)) as mock_create,
        patch("farna.core.workflow_import_export._import_workspace_id", new=AsyncMock()) as mock_resolve,
    ):
        result = await _create_agent_with_retry(ctx, agent_args, set(), "worker")

    assert result is created
    assert agent_args["workspace_id"] == supplied_workspace
    mock_resolve.assert_not_awaited()
    assert mock_create.await_args.kwargs["workspace_id"] == supplied_workspace
