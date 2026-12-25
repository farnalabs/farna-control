"""FAR-3521 - token isolation: fetch-only env never reaches the harness command."""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

from farna.core.agent_bundle_grants import (
    AGENT_BUNDLE_PATH_ENV,
    AGENT_BUNDLE_TOKEN_ENV,
    CONTROL_URL_ENV,
    AgentBundleBootstrap,
    IssuedAgentBundleGrant,
)
from farna.core.pipeline_engine import node_runner as nr
from farna.core.pipeline_engine.sandbox_agent.execution import _SandboxPreparedCommand

_TOKEN = "abg_secret_bootstrap_token_value"


def _bootstrap() -> AgentBundleBootstrap:
    grant = IssuedAgentBundleGrant(
        grant_id=uuid.uuid4(),
        run_id=uuid.uuid4(),
        snapshot_id=uuid.uuid4(),
        node_id=uuid.uuid4(),
        attempt_id="run:r:node:n:1",
        agent_version_id=uuid.uuid4(),
        bundle_digest="a" * 64,
        audience="agent-bundle-fetch",
        expires_at=datetime.now(UTC) + timedelta(minutes=5),
        secret=_TOKEN,
    )
    fetch_env = {
        CONTROL_URL_ENV: "https://control.example.test",
        AGENT_BUNDLE_TOKEN_ENV: _TOKEN,
        "FARNA_CONTROL_AGENT_BUNDLE_VERSION_ID": str(grant.agent_version_id),
        "FARNA_CONTROL_AGENT_BUNDLE_DIGEST": grant.bundle_digest,
        AGENT_BUNDLE_PATH_ENV: "/home/user/.farna/agent-bundle.json",
        "PATH": "/usr/bin",
    }
    return AgentBundleBootstrap(grant=grant, fetch_env=fetch_env)


class _StreamProcess:
    def __init__(self, chunks: list[str] | None = None, *, exit_code: int = 0) -> None:
        self._chunks = chunks or []
        self.exit_code = exit_code
        self.error = None
        self.killed = False

    @property
    def chunks(self):
        async def _gen():
            for data in self._chunks:
                yield SimpleNamespace(data=data)

        return _gen()

    async def kill(self) -> None:
        self.killed = True


class _RecordingProvider:
    def __init__(self) -> None:
        self.calls: list[tuple[str, list[str], dict[str, str]]] = []

    async def exec_command_stream(self, provider_ref: str, command: list[str], *, environment: dict[str, str] | None = None, **_kwargs: object):
        self.calls.append((provider_ref, list(command), dict(environment or {})))
        return _StreamProcess()


async def test_sandbox_exec_command_runs_isolated_fetch_and_clean_harness_env(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    provider = _RecordingProvider()
    bootstrap = _bootstrap()
    state = SimpleNamespace(dispatch_provider=provider, sandbox_id="sbx-isolated", agent_bundle_bootstrap=bootstrap)
    prepared = _SandboxPreparedCommand(
        sandbox_envs={
            "FARNA_CONTROL_RUN_ID": "run-1",
            AGENT_BUNDLE_PATH_ENV: bootstrap.bundle_path,
        },
        wrapped_command="(echo hi) > /home/user/agent.log 2>&1",
        raw_command="echo hi",
    )
    runtime = SimpleNamespace(
        watchdog=MagicMock(),
        stall_timeout=30,
        stall=SimpleNamespace(last_activity=MagicMock(return_value=0.0)),
    )
    monkeypatch.setattr(
        "farna.core.pipeline_engine.sandbox_agent.execution._wait_command_with_exec_process",
        AsyncMock(return_value=("done", None)),
    )
    monkeypatch.setattr("farna.core.pipeline_engine.sandbox_agent.execution._emit_script_span_event", lambda *_a, **_k: None)
    outcome = await nr._sandbox_exec_command(
        state,
        prepared,
        runtime,
        node_id="n-isolated",
        run_id="run-1",
        sandbox_mode="llm",
        rendered_agent_command="echo hi",
        sandbox_timeout=60,
    )
    assert outcome == ("done", None)
    assert len(provider.calls) == 2
    fetch_ref, fetch_command, fetch_env = provider.calls[0]
    harness_ref, harness_command, harness_env = provider.calls[1]
    assert fetch_ref == "sbx-isolated"
    assert harness_ref == "sbx-isolated"
    assert fetch_env[AGENT_BUNDLE_TOKEN_ENV] == _TOKEN
    assert fetch_env[CONTROL_URL_ENV] == "https://control.example.test"
    assert _TOKEN not in " ".join(fetch_command)
    assert "https://control.example.test" not in " ".join(fetch_command)
    assert AGENT_BUNDLE_TOKEN_ENV not in harness_env
    assert CONTROL_URL_ENV not in harness_env
    assert "FARNA_CONTROL_AGENT_BUNDLE_VERSION_ID" not in harness_env
    assert "FARNA_CONTROL_AGENT_BUNDLE_DIGEST" not in harness_env
    assert harness_env[AGENT_BUNDLE_PATH_ENV] == bootstrap.bundle_path
    assert _TOKEN not in " ".join(harness_command)
    assert _TOKEN not in harness_env.values()


async def test_runner_env_resolution_never_puts_fetch_token_in_harness_env(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from farna.core.bundled_runner import runner_dispatch

    bootstrap = _bootstrap()
    prepare = AsyncMock(return_value=bootstrap)
    monkeypatch.setattr("farna.core.agent_bundle_grants.prepare_agent_bundle_bootstrap", prepare)
    import farna.core.pipeline_engine.node_runner as nrm

    monkeypatch.setattr(nrm, "_sandbox_issue_run_credential_for_sandbox", AsyncMock(return_value=None))
    monkeypatch.setattr(nrm, "_sandbox_resolve_runner_bindings", AsyncMock(return_value={}))
    state: dict[str, object] = {}
    bootstrap_sink: list[object] = []

    async def _session_cm():
        return SimpleNamespace(
            __aenter__=AsyncMock(return_value=SimpleNamespace()),
            __aexit__=AsyncMock(return_value=False),
        )

    envs, claimed = await runner_dispatch._resolve_sandbox_envs_with_script_setup(
        runner_dispatch._SandboxEnvSetupRequest(
            node_def={"node_id": "node-1", "id": "node-1", "_resolved_agent_version_id": str(bootstrap.grant.agent_version_id), "capability_scope": {}},
            run_id="run-1",
            pipeline_id="pipe-1",
            org_id=str(uuid.uuid4()),
            sandbox_mode="llm",
            state=state,
            session_factory=_session_cm,
            wallclock_budget_seconds=None,
            start_time=0.0,
            attempt_key="run:r:node:n:1",
            sandbox_timeout=60,
            input_json="{}",
            provider="runner_docker",
            bootstrap_sink=bootstrap_sink,
        )
    )
    assert claimed is False
    assert bootstrap_sink == [bootstrap]
    assert "_agent_bundle_bootstrap" not in state
    assert _TOKEN not in repr(state)
    assert envs[AGENT_BUNDLE_PATH_ENV] == bootstrap.bundle_path
    assert AGENT_BUNDLE_TOKEN_ENV not in envs
    assert CONTROL_URL_ENV not in envs
    assert _TOKEN not in envs.values()
    prepare.assert_awaited_once()
    assert prepare.await_args.kwargs["provider_type"] == "runner_docker"
