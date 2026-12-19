"""Branch coverage for the executor hubs mixin's binding-snapshot arms.

Exercises the run-scoped model-backend hub snapshot load (missing snapshot,
frozen-id filter, empty frozen ids), the live-arm non-list result guard, and
the connector-scope grant snapshot arms for malformed/missing agent entries.
"""

from __future__ import annotations

import uuid
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from farna.binding_snapshot import (
    BindingSnapshotError,
    build_slot_snapshots,
    clear_run_binding_snapshot,
    set_run_binding_snapshot,
)
from farna.core.pipeline_engine.executor import PipelineExecutor
from farna.core.pipeline_engine.executor_parts import hubs as hubs_mod
from farna.core.pipeline_engine.executor_parts.hubs import HubsMixin


class _AsyncCM:
    def __init__(self, value: Any = None) -> None:
        self._value = value

    async def __aenter__(self) -> Any:
        return self._value

    async def __aexit__(self, *_args: object) -> bool:
        return False


class _ScalarResult:
    def __init__(self, rows: Any) -> None:
        self._rows = rows

    def scalars(self) -> _ScalarResult:
        return self

    def all(self) -> Any:
        return self._rows


class _FakeSession:
    def __init__(self, *, rows: Any = None) -> None:
        self._rows = rows if rows is not None else []
        self.execute = AsyncMock(side_effect=self._execute)

    async def _execute(self, *_args: object, **_kwargs: object) -> _ScalarResult:
        return _ScalarResult(self._rows)

    def begin(self) -> _AsyncCM:
        return _AsyncCM(None)


class _SessionFactory:
    def __init__(self, session: _FakeSession) -> None:
        self._session = session

    def __call__(self) -> _AsyncCM:
        return _AsyncCM(self._session)


def _executor(session: _FakeSession | None = None) -> PipelineExecutor:
    executor = PipelineExecutor(MagicMock())
    if session is not None:
        executor._session_factory = _SessionFactory(session)  # type: ignore[assignment]
    return executor


class TestInitModelBackendHubBindingSnapshot:
    async def test_run_scoped_missing_snapshot_raises_binding_snapshot_error(self, monkeypatch: pytest.MonkeyPatch) -> None:
        executor = _executor(_FakeSession())
        monkeypatch.setattr(
            hubs_mod,
            "ensure_run_binding_snapshot_in_session",
            AsyncMock(return_value=None),
        )

        with (
            patch("farna.core.pipeline_engine.executor.set_rls_org", new=AsyncMock()),
            patch("farna.core.pipeline_engine.executor.set_rls_execution_context", new=AsyncMock()),
            pytest.raises(BindingSnapshotError, match="could not be loaded"),
        ):
            await executor._init_model_backend_hub(uuid.uuid4(), run_id=uuid.uuid4())

    async def test_run_scoped_frozen_ids_loads_and_applies_rows(self, monkeypatch: pytest.MonkeyPatch) -> None:
        backend_id = uuid.uuid4()
        snapshots = build_slot_snapshots(
            graph_json={"nodes": [{"id": "n1", "model_backend_id": str(backend_id)}], "edges": []},
            model_backend_pins_json=[{"model_backend_id": str(backend_id), "model_id": "frozen-model", "name": "Frozen Name"}],
            model_backend_lookup={
                str(backend_id): {
                    "name": "Frozen Name",
                    "provider": "frozen-provider",
                    "model_id": "frozen-model",
                    "default_params": {},
                    "fallback_backend_ids": None,
                }
            },
        )
        monkeypatch.setattr(
            hubs_mod,
            "ensure_run_binding_snapshot_in_session",
            AsyncMock(return_value=snapshots),
        )
        live_row = SimpleNamespace(
            id=backend_id,
            provider="live-provider",
            model_id="live-model",
            default_params={},
            credentials_ciphertext=b"cipher",
            name="Live Name",
            fallback_backend_ids=None,
        )
        session = _FakeSession(rows=[live_row])
        executor = _executor(session)
        hub = MagicMock()
        hub.__aenter__ = AsyncMock(return_value=hub)
        hub.initialise = AsyncMock()

        try:
            with (
                patch("farna.settings.get_settings", return_value=MagicMock(fernet_key="key")),
                patch("farna.core.secrets_backend.create_secrets_backend", return_value=MagicMock()),
                patch("farna.core.pipeline_engine.executor_parts.hubs.ModelBackendHub", return_value=hub),
                patch("farna.core.pipeline_engine.executor.set_rls_org", new=AsyncMock()),
                patch("farna.core.pipeline_engine.executor.set_rls_execution_context", new=AsyncMock()),
                patch("farna.core.pipeline_engine.executor.set_model_backend_hub", MagicMock()),
            ):
                result = await executor._init_model_backend_hub(uuid.uuid4(), run_id=uuid.uuid4())
        finally:
            clear_run_binding_snapshot()

        assert result is hub
        rows = hub.initialise.await_args.args[0]
        assert len(rows) == 1
        assert rows[0].provider == "frozen-provider"
        assert rows[0].model_id == "frozen-model"
        assert rows[0].name == "Frozen Name"

    async def test_run_scoped_frozen_ids_non_list_rows_builds_no_hub(self, monkeypatch: pytest.MonkeyPatch) -> None:
        backend_id = uuid.uuid4()
        snapshots = build_slot_snapshots(
            graph_json={"nodes": [{"id": "n1", "model_backend_id": str(backend_id)}], "edges": []},
            model_backend_pins_json=[{"model_backend_id": str(backend_id), "model_id": "frozen-model"}],
            model_backend_lookup={
                str(backend_id): {
                    "name": "Frozen Name",
                    "provider": "frozen-provider",
                    "model_id": "frozen-model",
                    "default_params": {},
                    "fallback_backend_ids": None,
                }
            },
        )
        monkeypatch.setattr(
            hubs_mod,
            "ensure_run_binding_snapshot_in_session",
            AsyncMock(return_value=snapshots),
        )
        live_row = SimpleNamespace(
            id=backend_id,
            provider="live-provider",
            model_id="live-model",
            default_params={},
            credentials_ciphertext=b"cipher",
            name="Live Name",
            fallback_backend_ids=None,
        )
        executor = _executor(_FakeSession(rows=(live_row,)))
        hub_cls = MagicMock()

        try:
            with (
                patch("farna.core.pipeline_engine.executor_parts.hubs.ModelBackendHub", hub_cls),
                patch("farna.core.pipeline_engine.executor.set_rls_org", new=AsyncMock()),
                patch("farna.core.pipeline_engine.executor.set_rls_execution_context", new=AsyncMock()),
            ):
                result = await executor._init_model_backend_hub(uuid.uuid4(), run_id=uuid.uuid4())
        finally:
            clear_run_binding_snapshot()

        assert result is None
        hub_cls.assert_not_called()

    async def test_run_scoped_empty_frozen_ids_does_not_query_or_build_hub(self, monkeypatch: pytest.MonkeyPatch) -> None:
        snapshots = build_slot_snapshots()
        monkeypatch.setattr(
            hubs_mod,
            "ensure_run_binding_snapshot_in_session",
            AsyncMock(return_value=snapshots),
        )
        session = _FakeSession()
        session.execute = AsyncMock(side_effect=AssertionError("no live backend query expected"))
        executor = _executor(session)
        hub_cls = MagicMock()

        try:
            with (
                patch("farna.core.pipeline_engine.executor_parts.hubs.ModelBackendHub", hub_cls),
                patch("farna.core.pipeline_engine.executor.set_rls_org", new=AsyncMock()),
                patch("farna.core.pipeline_engine.executor.set_rls_execution_context", new=AsyncMock()),
            ):
                result = await executor._init_model_backend_hub(uuid.uuid4(), run_id=uuid.uuid4())
        finally:
            clear_run_binding_snapshot()

        assert result is None
        hub_cls.assert_not_called()

    async def test_live_loaded_rows_not_a_list_yields_no_backend_rows(self) -> None:
        executor = _executor(_FakeSession(rows=(SimpleNamespace(id=uuid.uuid4()),)))
        hub_cls = MagicMock()

        with (
            patch("farna.core.pipeline_engine.executor_parts.hubs.ModelBackendHub", hub_cls),
            patch("farna.core.pipeline_engine.executor.set_rls_org", new=AsyncMock()),
            patch("farna.core.pipeline_engine.executor.set_rls_execution_context", new=AsyncMock()),
        ):
            result = await executor._init_model_backend_hub(uuid.uuid4())

        assert result is None
        hub_cls.assert_not_called()


class TestConnectorScopeGrantSnapshotBranches:
    async def test_snapshot_agents_not_a_list_yields_no_grants(self) -> None:
        agent_id = uuid.uuid4()
        snapshots = (
            SimpleNamespace(
                slot="execution_environment",
                binding_config={"environment_profile": None, "conformance_agents": None},
            ),
        )
        set_run_binding_snapshot(snapshots, run_id=uuid.uuid4())
        try:
            grants, gated = await HubsMixin()._load_connector_scope_grants(None, uuid.uuid4(), [agent_id])
        finally:
            clear_run_binding_snapshot()
        assert not grants
        assert not gated

    async def test_snapshot_skips_malformed_entries_and_absent_agents(self) -> None:
        agent_id = uuid.uuid4()
        missing_agent = uuid.uuid4()
        snapshots = (
            SimpleNamespace(
                slot="execution_environment",
                binding_config={
                    "environment_profile": None,
                    "conformance_agents": [
                        "not-a-dict",
                        {"agent_id": None, "present": True},
                        {"agent_id": str(missing_agent), "present": False},
                        {
                            "agent_id": str(agent_id),
                            "present": True,
                            "registry_gated": False,
                            "connector_type_refs": ["github"],
                        },
                    ],
                },
            ),
        )
        set_run_binding_snapshot(snapshots, run_id=uuid.uuid4())
        try:
            grants, gated = await HubsMixin()._load_connector_scope_grants(
                None,
                uuid.uuid4(),
                [missing_agent, agent_id],
            )
        finally:
            clear_run_binding_snapshot()
        assert grants == {str(agent_id): {"github"}}
        assert not gated
