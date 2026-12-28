"""Unit coverage for the farna_agents Community behaviour flag and resolver (FAR-3516)."""

from __future__ import annotations

import asyncio
import uuid
from typing import Any

import pytest

from farna.core import feature_flags as ff
from farna.db.crud.agent_version import FARNA_AGENTS_FLAG as BACKFILL_FARNA_AGENTS_FLAG


@pytest.fixture(autouse=True)
def _clean_global_overrides() -> Any:
    ff.FeatureFlagRegistry._overrides.clear()
    yield
    ff.FeatureFlagRegistry._overrides.clear()


class _OrganisationSession:
    def __init__(self, settings_json: Any) -> None:
        self.settings_json = settings_json
        self.statements: list[str] = []

    async def execute(self, statement: Any) -> Any:
        self.statements.append(str(statement))
        return type("_Result", (), {"scalar_one_or_none": staticmethod(lambda: self.settings_json)})()


class _RecordingRegistry:
    def __init__(self, result: bool = True) -> None:
        self.result = result
        self.calls: list[tuple[str, Any]] = []

    async def resolve_flag(self, flag_name: str, org_id: Any = None, **_kwargs: Any) -> bool:
        self.calls.append((flag_name, org_id))
        return self.result


class _RaisingRegistry:
    def __init__(self, exc: BaseException) -> None:
        self.exc = exc

    async def resolve_flag(self, *_args: Any, **_kwargs: Any) -> bool:
        raise self.exc


def test_farna_agents_flag_is_registered_community_default_off_and_org_settable() -> None:
    registry = ff.FeatureFlagRegistry(current_tier="community")
    flag = registry.get_flag("farna_agents")
    assert flag is not None
    assert flag.tier == "community"
    assert flag.org_admin_settable is True
    assert flag.description
    assert flag.currently_active is False
    assert "farna_agents" in ff.DEFAULT_OFF_FLAGS
    assert ff.FARNA_AGENTS_FLAG == BACKFILL_FARNA_AGENTS_FLAG


async def test_resolve_farna_agents_defaults_off_and_honors_system_override(monkeypatch: pytest.MonkeyPatch) -> None:
    registry = ff.FeatureFlagRegistry(current_tier="community")
    monkeypatch.setattr(ff, "get_registry", lambda: registry)
    assert await ff.resolve_farna_agents(org_id=None) is False
    registry.set_override("farna_agents", True)
    assert await ff.resolve_farna_agents(org_id=None) is True


async def test_resolve_farna_agents_passes_org_id_to_registry(monkeypatch: pytest.MonkeyPatch) -> None:
    registry = _RecordingRegistry(result=True)
    monkeypatch.setattr(ff, "get_registry", lambda: registry)
    org_id = uuid.uuid4()
    assert await ff.resolve_farna_agents(org_id=org_id) is True
    assert registry.calls == [("farna_agents", org_id)]


async def test_resolve_farna_agents_reads_org_override_from_supplied_session(monkeypatch: pytest.MonkeyPatch) -> None:
    registry = ff.FeatureFlagRegistry(current_tier="community")
    monkeypatch.setattr(ff, "get_registry", lambda: registry)
    org_id = uuid.uuid4()
    session_on = _OrganisationSession({"feature_overrides": {"farna_agents": True}})
    assert await ff.resolve_farna_agents(org_id=org_id, session=session_on) is True
    assert session_on.statements
    session_off = _OrganisationSession({"feature_overrides": {"farna_agents": False}})
    assert await ff.resolve_farna_agents(org_id=org_id, session=session_off) is False


async def test_resolve_farna_agents_fails_closed_when_resolution_errors(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(ff, "get_registry", lambda: _RaisingRegistry(RuntimeError("db down")))
    assert await ff.resolve_farna_agents(org_id=uuid.uuid4()) is False


async def test_resolve_farna_agents_fails_closed_when_session_read_errors(monkeypatch: pytest.MonkeyPatch) -> None:
    registry = ff.FeatureFlagRegistry(current_tier="community")
    monkeypatch.setattr(ff, "get_registry", lambda: registry)

    class _FailingSession:
        async def execute(self, _statement: Any) -> Any:
            raise RuntimeError("session failed")

    assert await ff.resolve_farna_agents(org_id=uuid.uuid4(), session=_FailingSession()) is False


async def test_resolve_farna_agents_reraises_cancelled_error(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(ff, "get_registry", lambda: _RaisingRegistry(asyncio.CancelledError()))
    with pytest.raises(asyncio.CancelledError):
        await ff.resolve_farna_agents(org_id=uuid.uuid4())
