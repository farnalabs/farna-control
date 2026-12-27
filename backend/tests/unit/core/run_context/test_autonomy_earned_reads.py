"""Unit tests for the FAR-1175 live-read seams (no DB).

The HITL gate resolves earned autonomy at gate time by calling two helpers:

* ``read_live_earned_autonomy`` — reads the pipeline's live
  ``earned_autonomy_level`` (``None`` only when no level has been earned), and
* ``is_autonomy_gating_enabled`` — resolves the ``autonomy_gating`` feature
  flag.

Both fail closed (FAR-3625): an unreadable level or flag raises
``AutonomyStateUnavailableError`` so the caller requires a human. These tests pin that contract with a fake
session factory and patched crud/flag seams — the gate-time wiring that calls
these helpers is exercised in
``tests/unit/pipeline_engine/test_node_runner_hitl.py``.
"""

from __future__ import annotations

import asyncio
import uuid
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest

from farna.core.run_context import autonomy as at

pytestmark = pytest.mark.asyncio


class _NullBegin:
    """Async context manager returned by ``_NullSession.begin()``."""

    async def __aenter__(self) -> Any:
        return self

    async def __aexit__(self, *exc: object) -> bool:
        return False


class _NullSession:
    """Minimal session stand-in: supports ``async with factory() as s, s.begin():``."""

    def begin(self) -> _NullBegin:
        return _NullBegin()

    async def __aenter__(self) -> Any:
        return self

    async def __aexit__(self, *exc: object) -> bool:
        return False


def _session_factory() -> _NullSession:
    return _NullSession()


def _pipeline(earned: Any) -> MagicMock:
    pipeline = MagicMock()
    pipeline.earned_autonomy_level = earned
    return pipeline


def _patch_rls(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("farna.db.rls.set_rls_org", AsyncMock())
    monkeypatch.setattr("farna.db.rls.set_rls_execution_context", AsyncMock())


class TestReadLiveEarnedAutonomy:
    """``read_live_earned_autonomy`` reads the live pipeline row, fail-closed."""

    async def test_missing_session_factory_is_unreadable(self) -> None:
        with pytest.raises(at.AutonomyStateUnavailableError) as exc_info:
            await at.read_live_earned_autonomy(None, org_id=uuid.uuid4(), pipeline_id=uuid.uuid4())
        assert exc_info.value.reason == at.EARNED_AUTONOMY_UNREADABLE

    async def test_missing_ids_are_unreadable(self, monkeypatch: pytest.MonkeyPatch) -> None:
        _patch_rls(monkeypatch)
        get_pipeline = AsyncMock(return_value=_pipeline("fully_autonomous"))
        monkeypatch.setattr("farna.db.crud.pipeline.get_pipeline", get_pipeline)

        with pytest.raises(at.AutonomyStateUnavailableError):
            await at.read_live_earned_autonomy(_session_factory, org_id=None, pipeline_id=uuid.uuid4())
        with pytest.raises(at.AutonomyStateUnavailableError):
            await at.read_live_earned_autonomy(_session_factory, org_id=uuid.uuid4(), pipeline_id=None)
        get_pipeline.assert_not_awaited()

    async def test_reads_the_live_level(self, monkeypatch: pytest.MonkeyPatch) -> None:
        _patch_rls(monkeypatch)
        org_id = uuid.uuid4()
        pipeline_id = uuid.uuid4()
        get_pipeline = AsyncMock(return_value=_pipeline("notify_on_complete"))
        monkeypatch.setattr("farna.db.crud.pipeline.get_pipeline", get_pipeline)

        result = await at.read_live_earned_autonomy(_session_factory, org_id=org_id, pipeline_id=pipeline_id)

        assert result == "notify_on_complete"
        get_pipeline.assert_awaited_once()
        # The read is org-scoped (never a cross-tenant lookup).
        assert get_pipeline.await_args.kwargs["organisation_id"] == org_id
        assert get_pipeline.await_args.args[1] == pipeline_id

    async def test_missing_pipeline_is_unreadable(self, monkeypatch: pytest.MonkeyPatch) -> None:
        _patch_rls(monkeypatch)
        monkeypatch.setattr("farna.db.crud.pipeline.get_pipeline", AsyncMock(return_value=None))
        with pytest.raises(at.AutonomyStateUnavailableError):
            await at.read_live_earned_autonomy(_session_factory, org_id=uuid.uuid4(), pipeline_id=uuid.uuid4())

    @pytest.mark.parametrize("earned", [None, "", 42, ["fully_autonomous"]])
    async def test_non_string_or_empty_level_returns_none(self, monkeypatch: pytest.MonkeyPatch, earned: Any) -> None:
        _patch_rls(monkeypatch)
        monkeypatch.setattr("farna.db.crud.pipeline.get_pipeline", AsyncMock(return_value=_pipeline(earned)))
        result = await at.read_live_earned_autonomy(_session_factory, org_id=uuid.uuid4(), pipeline_id=uuid.uuid4())
        assert result is None

    async def test_db_error_is_unreadable(self, monkeypatch: pytest.MonkeyPatch) -> None:
        _patch_rls(monkeypatch)
        monkeypatch.setattr(
            "farna.db.crud.pipeline.get_pipeline",
            AsyncMock(side_effect=RuntimeError("db down")),
        )
        with pytest.raises(at.AutonomyStateUnavailableError) as exc_info:
            await at.read_live_earned_autonomy(_session_factory, org_id=uuid.uuid4(), pipeline_id=uuid.uuid4())
        assert exc_info.value.reason == at.EARNED_AUTONOMY_UNREADABLE

    async def test_cancellation_propagates(self, monkeypatch: pytest.MonkeyPatch) -> None:
        _patch_rls(monkeypatch)
        monkeypatch.setattr(
            "farna.db.crud.pipeline.get_pipeline",
            AsyncMock(side_effect=asyncio.CancelledError()),
        )
        with pytest.raises(asyncio.CancelledError):
            await at.read_live_earned_autonomy(_session_factory, org_id=uuid.uuid4(), pipeline_id=uuid.uuid4())


class _FlagRegistry:
    """Feature-flag registry double recording ``resolve_flag`` calls."""

    def __init__(self, value: bool) -> None:
        self.value = value
        self.calls: list[tuple[str, Any, bool]] = []

    async def resolve_flag(self, flag_name: str, org_id: Any = None, *, raise_on_error: bool = False) -> bool:
        self.calls.append((flag_name, org_id, raise_on_error))
        return self.value


class TestIsAutonomyGatingEnabled:
    """``is_autonomy_gating_enabled`` resolves the flag strictly."""

    async def test_resolves_the_flag(self, monkeypatch: pytest.MonkeyPatch) -> None:
        registry = _FlagRegistry(True)
        monkeypatch.setattr("farna.core.feature_flags.get_registry", lambda: registry)
        org_id = uuid.uuid4()

        assert await at.is_autonomy_gating_enabled(org_id=org_id) is True
        assert registry.calls == [(at.AUTONOMY_GATING_FLAG, org_id, True)]

    async def test_flag_off_returns_false(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr("farna.core.feature_flags.get_registry", lambda: _FlagRegistry(False))
        assert await at.is_autonomy_gating_enabled(org_id=uuid.uuid4()) is False

    async def test_registry_error_is_unreadable(self, monkeypatch: pytest.MonkeyPatch) -> None:
        def _boom() -> Any:
            raise RuntimeError("registry unavailable")

        monkeypatch.setattr("farna.core.feature_flags.get_registry", _boom)
        with pytest.raises(at.AutonomyStateUnavailableError) as exc_info:
            await at.is_autonomy_gating_enabled(org_id=uuid.uuid4())
        assert exc_info.value.reason == at.AUTONOMY_FLAG_UNREADABLE

    async def test_cancellation_propagates(self, monkeypatch: pytest.MonkeyPatch) -> None:
        def _boom() -> Any:
            raise asyncio.CancelledError

        monkeypatch.setattr("farna.core.feature_flags.get_registry", _boom)
        with pytest.raises(asyncio.CancelledError):
            await at.is_autonomy_gating_enabled(org_id=uuid.uuid4())
