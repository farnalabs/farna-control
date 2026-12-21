"""Unit coverage for the farna_agents read-compatibility path on Agent read routes."""

from __future__ import annotations

import uuid
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, patch

import pytest

from farna.api.routes.agents import _build_agent_response

_ORG_ID = uuid.UUID("00000000-0000-0000-0000-000000000001")
_ACCOUNT_ID = uuid.UUID("00000000-0000-0000-0000-000000000002")
_VERSION_ID = uuid.UUID("00000000-0000-0000-0000-000000000003")
_NOW = datetime(2026, 1, 1, tzinfo=UTC)
_PATCH_PREFIX = "farna.api.routes.agents."


def _agent(**overrides: Any) -> SimpleNamespace:
    data: dict[str, Any] = {
        "id": uuid.uuid4(),
        "organisation_id": _ORG_ID,
        "name": "Legacy Agent",
        "description": "legacy description",
        "is_executable": True,
        "input_schema_id": None,
        "input_schema_version": "latest",
        "output_schema_id": None,
        "output_schema_version": "latest",
        "prompt_template": "legacy prompt",
        "prompt_version_history": [],
        "model_backend_id": None,
        "connector_type_refs": [],
        "checks": None,
        "retry_policy": {},
        "token_budget": None,
        "max_input_length": None,
        "library_id": None,
        "prompt_always_visible": False,
        "required_environment_capabilities": [],
        "template_id": None,
        "agent_commands": None,
        "parameter_schema_id": None,
        "schema_profile": None,
        "account_id": _ACCOUNT_ID,
        "created_at": _NOW,
        "updated_at": _NOW,
    }
    data.update(overrides)
    return SimpleNamespace(**data)


def _version(**overrides: Any) -> SimpleNamespace:
    data: dict[str, Any] = {
        "status": "published",
        "prompt_template": "frozen prompt",
        "model_backend_id": None,
        "agent_commands": ["frozen-command"],
        "token_budget": 4096,
        "parameter_schema_id": None,
        "input_schema_id": None,
        "input_schema_version": "1.0",
        "output_schema_id": None,
        "output_schema_version": "1.0",
        "schema_profile": "provider-strict",
        "required_environment_capabilities": ["docker"],
    }
    data.update(overrides)
    return SimpleNamespace(**data)


class _Session:
    def __init__(self, version: Any = None) -> None:
        self.version = version
        self.get_calls: list[tuple[Any, Any]] = []

    async def get(self, model: Any, ident: Any) -> Any:
        self.get_calls.append((model, ident))
        return self.version


async def test_legacy_agent_without_version_attribute_returns_legacy_response() -> None:
    session = _Session()
    with patch(f"{_PATCH_PREFIX}resolve_farna_agents", AsyncMock(return_value=True)) as resolve:
        response = await _build_agent_response(session, _agent(), org_id=_ORG_ID)  # type: ignore[arg-type]
    assert response.prompt_template == "legacy prompt"
    assert not session.get_calls
    resolve.assert_not_awaited()


async def test_non_uuid_current_version_id_skips_flag_resolution() -> None:
    session = _Session()
    agent = _agent(current_version_id="not-a-uuid")
    with patch(f"{_PATCH_PREFIX}resolve_farna_agents", AsyncMock(return_value=True)) as resolve:
        response = await _build_agent_response(session, agent, org_id=_ORG_ID)  # type: ignore[arg-type]
    assert response.prompt_template == "legacy prompt"
    resolve.assert_not_awaited()


async def test_missing_current_version_with_flag_off_keeps_legacy() -> None:
    session = _Session()
    agent = _agent(current_version_id=None)
    with (
        patch(f"{_PATCH_PREFIX}resolve_farna_agents", AsyncMock(return_value=False)) as resolve,
        patch(f"{_PATCH_PREFIX}backfill_existing_agents", AsyncMock()) as backfill,
    ):
        response = await _build_agent_response(session, agent, org_id=_ORG_ID)  # type: ignore[arg-type]
    assert response.prompt_template == "legacy prompt"
    resolve.assert_awaited_once_with(org_id=_ORG_ID, session=session)
    backfill.assert_not_awaited()


async def test_missing_current_version_with_flag_on_backfills_org() -> None:
    session = _Session()
    agent = _agent(current_version_id=None)
    with (
        patch(f"{_PATCH_PREFIX}resolve_farna_agents", AsyncMock(return_value=True)),
        patch(f"{_PATCH_PREFIX}backfill_existing_agents", AsyncMock()) as backfill,
    ):
        response = await _build_agent_response(session, agent, org_id=_ORG_ID)  # type: ignore[arg-type]
    assert response.prompt_template == "legacy prompt"
    backfill.assert_awaited_once_with(session, organisation_id=_ORG_ID)


async def test_versioned_agent_with_flag_off_reads_legacy_fields() -> None:
    session = _Session(_version())
    agent = _agent(current_version_id=_VERSION_ID)
    with patch(f"{_PATCH_PREFIX}resolve_farna_agents", AsyncMock(return_value=False)):
        response = await _build_agent_response(session, agent, org_id=_ORG_ID)  # type: ignore[arg-type]
    assert response.prompt_template == "legacy prompt"
    assert not session.get_calls


async def test_versioned_agent_with_flag_on_overlays_frozen_version_fields() -> None:
    session = _Session(_version())
    agent = _agent(current_version_id=_VERSION_ID)
    with patch(f"{_PATCH_PREFIX}resolve_farna_agents", AsyncMock(return_value=True)):
        response = await _build_agent_response(session, agent, org_id=_ORG_ID)  # type: ignore[arg-type]
    assert response.name == "Legacy Agent"
    assert response.prompt_template == "frozen prompt"
    assert response.agent_commands == ["frozen-command"]
    assert response.token_budget == 4096
    assert response.input_schema_version == "1.0"
    assert response.output_schema_version == "1.0"
    assert response.schema_profile == "provider-strict"
    assert response.required_environment_capabilities == ["docker"]
    assert len(session.get_calls) == 1
    assert session.get_calls[0][1] == _VERSION_ID


@pytest.mark.parametrize(
    "version",
    [
        None,
        _version(status="draft"),
        _version(status="archived"),
        _version(prompt_template=None),
    ],
)
async def test_unusable_version_falls_back_to_legacy_fields(version: Any) -> None:
    session = _Session(version)
    agent = _agent(current_version_id=_VERSION_ID)
    with patch(f"{_PATCH_PREFIX}resolve_farna_agents", AsyncMock(return_value=True)):
        response = await _build_agent_response(session, agent, org_id=_ORG_ID)  # type: ignore[arg-type]
    assert response.prompt_template == "legacy prompt"
    assert len(session.get_calls) == 1
