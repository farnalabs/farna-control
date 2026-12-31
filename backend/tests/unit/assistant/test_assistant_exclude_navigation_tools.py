"""Unit coverage for the assistant stream tool surface.

The assistant has no UI navigation or interaction capability: the stream
advertises only MCP tool definitions, and a model call for a removed navigation
or browser-driving tool fails fast instead of being executed.
"""

from __future__ import annotations

import contextlib
import json
import uuid
from collections.abc import AsyncIterator
from types import SimpleNamespace
from typing import Any, Self
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from langchain_core.messages import AIMessageChunk

from farna.api.routes.assistant import (
    REMOVED_TOOL_NAMES,
    StreamRequest,
    _get_all_tool_definitions,
    stream_chat,
)
from farna.auth.jwt import TenantPrincipal
from farna.db.models.assistant_message import ChatMessage


class _BeginContext:
    async def __aenter__(self) -> None:
        return None

    async def __aexit__(self, *_args: object) -> None:
        return None


class _FakeSession:
    def __init__(self, chat_session: SimpleNamespace | None = None) -> None:
        self.bind = object()
        self._chat_session = chat_session

    async def __aenter__(self) -> Self:
        return self

    async def __aexit__(self, *_args: object) -> None:
        return None

    def begin(self) -> _BeginContext:
        return _BeginContext()

    async def get(self, _model: object, _identifier: uuid.UUID) -> SimpleNamespace | None:
        return self._chat_session

    def add(self, value: object) -> None:
        if isinstance(value, ChatMessage) and value.id is None:
            value.id = uuid.uuid4()

    async def flush(self) -> None:
        return None


class _Request:
    async def is_disconnected(self) -> bool:
        return False


class _FullCapabilityPlan:
    """Explicit full-tier plan for direct stream-call tests."""

    def feature_enabled(self, _name: str) -> bool:
        return True

    def assistant_capability_tier(self) -> str:
        return "full"


class _Backend:
    supports_tools = True

    def __init__(self, first_turn_calls: list[dict[str, Any]]) -> None:
        self._first_turn_calls = first_turn_calls
        self.turns = 0

    async def stream(self, _messages: list[object], **_kwargs: object) -> AsyncIterator[AIMessageChunk]:
        self.turns += 1
        if self.turns == 1 and self._first_turn_calls:
            yield AIMessageChunk(content="Working", tool_call_chunks=self._first_turn_calls)
        else:
            yield AIMessageChunk(content="Finished")


def _tool_call(name: str, call_id: str, index: int) -> dict[str, Any]:
    return {"name": name, "args": "{}", "id": call_id, "index": index}


async def _read_sse(response: object) -> list[tuple[str, dict[str, Any]]]:
    chunks: list[str] = [
        chunk.decode() if isinstance(chunk, bytes) else chunk
        async for chunk in response.body_iterator  # type: ignore[attr-defined]
    ]

    events: list[tuple[str, dict[str, Any]]] = []
    for block in "".join(chunks).split("\n\n"):
        if not block:
            continue
        lines = block.splitlines()
        event = lines[0].removeprefix("event: ")
        data = json.loads(lines[1].removeprefix("data: "))
        events.append((event, data))
    return events


def _make_principal(account_id: uuid.UUID, organisation_id: uuid.UUID) -> TenantPrincipal:
    return TenantPrincipal(
        username="user@example.com",
        organisation_id=organisation_id,
        account_id=account_id,
        org_role="admin",
    )


def _make_request(mcp_api_key: str | None = None) -> StreamRequest:
    return StreamRequest(
        content="Help me",
        provider="stub",
        model="stub-model",
        api_key="provider-key",
        mcp_api_key=mcp_api_key,
    )


async def _run_stream(
    *,
    backend: _Backend,
    captured_tool_defs: dict[str, Any] | None = None,
) -> tuple[list[tuple[str, dict[str, Any]]], AsyncMock]:
    session_id = uuid.uuid4()
    account_id = uuid.uuid4()
    organisation_id = uuid.uuid4()
    chat_session = SimpleNamespace(
        account_id=account_id,
        context_window_tokens=200_000,
        name="Existing session",
    )
    request_session = _FakeSession(chat_session)
    stream_session = _FakeSession()
    loader = MagicMock()
    loader.build_system_prompt = AsyncMock(return_value="")

    principal = _make_principal(account_id, organisation_id)
    request = _make_request()
    settings = SimpleNamespace(public_url="http://test", fernet_key="unused")

    tool_defs_mock = MagicMock(side_effect=None)
    if captured_tool_defs is not None:

        def _capture(**kwargs: Any) -> list[dict[str, Any]]:
            captured_tool_defs.update(kwargs)
            return []

        tool_defs_mock.side_effect = _capture
    else:
        tool_defs_mock.return_value = []

    call_mcp_tool = AsyncMock()
    patches = [
        patch("farna.api.routes.assistant.AsyncSession", return_value=stream_session),
        patch("farna.api.routes.assistant.set_rls_org", new_callable=AsyncMock),
        patch("farna.api.routes.assistant.set_rls_user_context", new_callable=AsyncMock),
        patch("farna.api.routes.assistant._build_backend", return_value=backend),
        patch("farna.api.routes.assistant.SkillLoader", return_value=loader),
        patch("farna.api.routes.assistant._reconstruct_messages", new_callable=AsyncMock, return_value=[]),
        patch("farna.api.routes.assistant._call_mcp_tool", call_mcp_tool),
        patch("farna.api.routes.assistant._get_all_tool_definitions", tool_defs_mock),
    ]

    with contextlib.ExitStack() as stack:
        for p in patches:
            stack.enter_context(p)
        response = await stream_chat(
            session_id=session_id,
            req=request,
            request=_Request(),  # type: ignore[arg-type]
            session=request_session,  # type: ignore[arg-type]
            principal=principal,
            settings=settings,  # type: ignore[arg-type]
            plan_ctx=_FullCapabilityPlan(),  # type: ignore[arg-type]
        )
        events = await _read_sse(response)
    return events, call_mcp_tool


# -- tool assembly -------------------------------------------------------


@pytest.mark.asyncio
async def test_stream_tool_definitions_are_built_without_navigation() -> None:
    captured: dict[str, Any] = {}
    backend = _Backend([])
    events, _ = await _run_stream(
        backend=backend,
        captured_tool_defs=captured,
    )
    assert captured == {}
    assert backend.turns == 1
    assert events[-1][0] == "done"
    assert all(event != "error" for event, _data in events)


def test_stream_request_has_no_exclude_navigation_tools_flag() -> None:
    assert "exclude_navigation_tools" not in StreamRequest.model_fields


def test_get_all_tool_definitions_returns_only_mcp_tools() -> None:
    mcp_tools = [
        {"type": "function", "function": {"name": "list_pipelines", "parameters": {}}},
        {"type": "function", "function": {"name": "wait", "parameters": {}}},
        {"type": "function", "function": {"name": "click", "parameters": {}}},
        {"type": "function", "function": {"name": "search_documentation", "parameters": {}}},
    ]
    with patch("farna.api.routes.assistant.get_mcp_tool_definitions", return_value=mcp_tools):
        tools = _get_all_tool_definitions()

    names = [tool["function"]["name"] for tool in tools]
    assert names == ["list_pipelines", "search_documentation"]
    assert not set(names) & REMOVED_TOOL_NAMES


def test_removed_tool_names_cover_navigation_and_browser_driving() -> None:
    expected = {"get_manifest", "navigate", "go_back", "get_url", "click", "fill", "select", "press", "extract", "wait"}
    assert expected <= REMOVED_TOOL_NAMES


# -- removed navigation and interaction calls fail fast ------------------


@pytest.mark.asyncio
async def test_get_manifest_tool_call_fails_fast() -> None:
    backend = _Backend([_tool_call("get_manifest", "nav-1", 0)])
    events, call_mcp_tool = await _run_stream(backend=backend)

    assert [event for event, _data in events if event == "tool_call"] == []
    assert events[-1][0] == "error"
    assert "get_manifest" in events[-1][1]["detail"]
    assert "not available" in events[-1][1]["detail"]
    call_mcp_tool.assert_not_awaited()
    assert backend.turns == 1


@pytest.mark.asyncio
async def test_ui_driving_tool_call_fails_fast() -> None:
    backend = _Backend([_tool_call("click", "ui-1", 0)])
    events, call_mcp_tool = await _run_stream(backend=backend)

    assert [event for event, _data in events if event == "tool_call"] == []
    assert events[-1][0] == "error"
    assert "click" in events[-1][1]["detail"]
    call_mcp_tool.assert_not_awaited()
    assert backend.turns == 1


@pytest.mark.asyncio
async def test_mcp_tool_call_still_executes() -> None:
    backend = _Backend([_tool_call("list_pipelines", "mcp-1", 0)])
    events, call_mcp_tool = await _run_stream(backend=backend)

    tool_events = [data for event, data in events if event == "tool_call"]
    assert len(tool_events) == 1
    assert tool_events[0]["tool_name"] == "list_pipelines"
    assert tool_events[0]["success"] is False
    assert "MCP API key" in tool_events[0]["error"]
    call_mcp_tool.assert_not_awaited()
    assert events[-1][0] == "done"
