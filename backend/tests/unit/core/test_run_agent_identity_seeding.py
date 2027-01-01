from __future__ import annotations

import uuid
from contextlib import asynccontextmanager
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

from farna.connectors.credential_issuance import current_agent_identity, set_run_agent_identities
from farna.core.pipeline_engine import executor as executor_module
from farna.core.pipeline_engine.executor import PipelineExecutor

_ORG = uuid.UUID("11111111-1111-4111-8111-111111111111")
_PIPELINE = uuid.UUID("22222222-2222-4222-8222-222222222222")
_RUN = uuid.UUID("33333333-3333-4333-8333-333333333333")
_NODE = "node-review"
_VERSION = "44444444-4444-4444-8444-444444444444"


def _snapshot() -> SimpleNamespace:
    return SimpleNamespace(
        organisation_id=_ORG,
        pipeline_id=_PIPELINE,
        environment_profile_id=None,
        environment_profile_pins_json=None,
        graph_json={"nodes": [{"id": _NODE}]},
        agent_pins_json={"nodes": {_NODE: {"agent_version_id": _VERSION}}},
        connector_bindings_json=None,
    )


class _AsyncSession:
    def __init__(self) -> None:
        self.executed: list[tuple[object, object]] = []

    async def execute(self, statement, params=None) -> None:
        self.executed.append((statement, params))

    def begin(self):
        outer = self

        @asynccontextmanager
        async def _tx():
            yield outer

        return _tx()


class _SessionFactory:
    def __init__(self) -> None:
        self.session = _AsyncSession()

    def __call__(self):
        session = self.session

        @asynccontextmanager
        async def _ctx():
            yield session

        return _ctx()


def _executor(session_factory: _SessionFactory) -> PipelineExecutor:
    executor = PipelineExecutor.__new__(PipelineExecutor)
    executor._session_factory = session_factory
    executor._load_claimed_conformance_guardrails = AsyncMock(return_value=([], False))
    return executor


async def test_seed_run_scoped_context_seeds_agent_identities_for_the_run(monkeypatch) -> None:
    factory = _SessionFactory()
    executor = _executor(factory)
    monkeypatch.setattr(executor_module, "set_conformance_ctx", MagicMock(), raising=False)
    monkeypatch.setattr(executor_module, "set_rls_org", AsyncMock(), raising=False)
    monkeypatch.setattr(executor_module, "set_rls_execution_context", AsyncMock(), raising=False)
    monkeypatch.setattr(executor_module, "text", lambda sql: sql, raising=False)
    scope = SimpleNamespace(org_id=_ORG, pipeline_id=_PIPELINE, run_id=_RUN)
    config = SimpleNamespace(snapshot=_snapshot())
    set_run_agent_identities(None)
    try:
        await executor._seed_run_scoped_context(scope=scope, config=config)

        identity = current_agent_identity(_NODE)
        assert identity is not None
        assert identity.agent_version == _VERSION
        assert factory.session.executed
    finally:
        set_run_agent_identities(None)


async def test_resume_setup_runtime_seeds_agent_identities_for_the_run(monkeypatch) -> None:
    factory = _SessionFactory()
    executor = _executor(factory)
    executor._open_event_store = AsyncMock(return_value=(object(), 0))
    executor._check_db_cancellation = MagicMock(return_value="cancel")
    executor._dispatch_context_write_audit = MagicMock(return_value="audit")
    executor._init_model_backend_hub = AsyncMock(return_value=None)
    executor._otel_bridge = MagicMock()
    broker = object()
    registry = MagicMock()
    registry.get_or_create.return_value = broker
    monkeypatch.setattr(executor_module, "set_conformance_ctx", MagicMock(), raising=False)
    monkeypatch.setattr(executor_module, "get_registry", lambda: registry, raising=False)
    monkeypatch.setattr(executor_module, "set_cancellation_check", MagicMock(), raising=False)
    monkeypatch.setattr(executor_module, "set_audit_hook", MagicMock(), raising=False)
    set_run_agent_identities(None)
    try:
        result = await executor._resume_setup_runtime(
            org_id=_ORG,
            pipeline_id=_PIPELINE,
            pipeline_name="pipeline",
            snapshot=_snapshot(),
            run_id=_RUN,
        )

        assert result == (broker, None)
        identity = current_agent_identity(_NODE)
        assert identity is not None
        assert identity.agent_version == _VERSION
        registry.get_or_create.assert_called_once()
    finally:
        set_run_agent_identities(None)
