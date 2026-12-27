"""FAR-3521 - token isolation: fetch-only env never reaches the harness command."""

from __future__ import annotations

import json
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


async def test_sandbox_exec_command_maps_bootstrap_fetch_env_once(monkeypatch: pytest.MonkeyPatch) -> None:
    class _PrefixMappingProvider(_RecordingProvider):
        def __init__(self) -> None:
            super().__init__()
            self.map_calls: list[dict[str, str]] = []

        def map_sandbox_env(self, provider_ref: str, environment: dict[str, str]) -> dict[str, str]:
            self.map_calls.append(dict(environment))
            mapped: dict[str, str] = {}
            for key, value in environment.items():
                if value == "/home/user":
                    mapped[key] = "/workspace/host-home"
                elif value.startswith("/home/user/"):
                    mapped[key] = "/workspace/host-home" + value[len("/home/user") :]
                elif value.startswith("/workspace/"):
                    mapped[key] = "/workspace/host-home" + value[len("/workspace") :]
                else:
                    mapped[key] = value
            return mapped

    provider = _PrefixMappingProvider()
    bootstrap = _bootstrap()
    state = SimpleNamespace(dispatch_provider=provider, sandbox_id="sbx-prefix", agent_bundle_bootstrap=bootstrap)
    prepared = _SandboxPreparedCommand(
        sandbox_envs={"FARNA_CONTROL_RUN_ID": "run-1", AGENT_BUNDLE_PATH_ENV: bootstrap.bundle_path},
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
        node_id="n-prefix",
        run_id="run-1",
        sandbox_mode="llm",
        rendered_agent_command="echo hi",
        sandbox_timeout=60,
    )
    assert outcome == ("done", None)
    assert len(provider.map_calls) == 1
    fetch_env = provider.calls[0][2]
    expected = "/workspace/host-home/.farna/agent-bundle.json"
    assert fetch_env[AGENT_BUNDLE_PATH_ENV] == expected
    assert bootstrap.fetch_env[AGENT_BUNDLE_PATH_ENV] == expected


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


async def test_sandbox_prepare_wraps_pinned_agent_node_through_wrapper(monkeypatch: pytest.MonkeyPatch) -> None:
    from farna.core.bundled_runner.runner_wrapper import RUNNER_COMMAND_PATH, RUNNER_MANIFEST_PATH
    from farna.core.pipeline_engine.sandbox_agent import execution

    bootstrap = _bootstrap()
    grant = bootstrap.grant
    object.__setattr__(grant, "agent_harness", "opencodev1")
    object.__setattr__(grant, "agent_persona", "builder")
    object.__setattr__(grant, "model_id", "deepseek")
    writes: list[tuple[str, str]] = []

    async def _write(sandbox_id: str | None, path: str, content: str, *, provider_type: str | None = None, borrowed_provider: object = None) -> None:
        writes.append((path, content))

    monkeypatch.setattr(execution._provider_seams, "_write_file_via_provider", _write)
    preflight_calls: list[tuple[list[str], str | None]] = []

    async def _exec(sandbox_id: str | None, command: list[str], *, provider_type: str | None = None, borrowed_provider: object = None, cmd_timeout: int = 30):
        preflight_calls.append((command, provider_type))
        return SimpleNamespace(exit_code=0)

    monkeypatch.setattr(execution._provider_seams, "_exec_command_via_provider", _exec)
    state = SimpleNamespace(agent_bundle_bootstrap=bootstrap, sandbox_id="sbx", dispatch_provider=None)
    wrapped = await execution._maybe_wrap_agent_bundle_command(state, "echo harness", _resolved_provider="e2b")

    assert wrapped == runner_wrapper_command_for_test(RUNNER_MANIFEST_PATH, RUNNER_COMMAND_PATH)
    assert len(preflight_calls) == 1
    preflight_command, preflight_provider = preflight_calls[0]
    assert preflight_command[:2] == ["bash", "-c"]
    assert "command -v python3" in preflight_command[2]
    assert "--preflight" in preflight_command[2]
    assert "command -v farna-bootstrapper" in preflight_command[2]
    assert preflight_provider == "e2b"
    paths = [path for path, _content in writes]
    assert paths == [RUNNER_MANIFEST_PATH, RUNNER_COMMAND_PATH]
    manifest = json.loads(writes[0][1])
    assert manifest["agent_version_id"] == str(grant.agent_version_id)
    assert manifest["expected_bundle_digest"] == grant.bundle_digest
    assert manifest["harness"] == "opencodev1"
    assert manifest["persona"] == "builder"
    assert manifest["model"] == "deepseek"
    assert manifest["source"] == "farna-control"
    assert writes[1] == (RUNNER_COMMAND_PATH, "echo harness")


def runner_wrapper_command_for_test(manifest_path: str, command_path: str) -> str:
    from farna.core.bundled_runner.runner_wrapper import runner_wrapper_command

    return runner_wrapper_command(manifest_path, command_path)


async def test_sandbox_prepare_leaves_legacy_node_command_unchanged(monkeypatch: pytest.MonkeyPatch) -> None:
    from farna.core.pipeline_engine.sandbox_agent import execution

    async def _unexpected(*_args: object, **_kwargs: object) -> None:
        raise AssertionError("legacy node must not write runner wrapper files")

    monkeypatch.setattr(execution._provider_seams, "_write_file_via_provider", _unexpected)

    async def _unexpected_exec(*_args: object, **_kwargs: object) -> None:
        raise AssertionError("legacy node must not run the wrapper preflight")

    monkeypatch.setattr(execution._provider_seams, "_exec_command_via_provider", _unexpected_exec)
    state = SimpleNamespace(agent_bundle_bootstrap=None, sandbox_id="sbx", dispatch_provider=None)
    assert await execution._maybe_wrap_agent_bundle_command(state, "echo legacy", _resolved_provider="e2b") == "echo legacy"


async def test_sandbox_prepare_maps_manifest_prompt_path_through_provider(monkeypatch: pytest.MonkeyPatch) -> None:
    from farna.core.pipeline_engine.sandbox_agent import execution

    writes: list[tuple[str, str]] = []

    async def _write(sandbox_id: str | None, path: str, content: str, *, provider_type: str | None = None, borrowed_provider: object = None) -> None:
        writes.append((path, content))

    monkeypatch.setattr(execution._provider_seams, "_write_file_via_provider", _write)

    async def _exec(*_args: object, **_kwargs: object) -> SimpleNamespace:
        return SimpleNamespace(exit_code=0)

    monkeypatch.setattr(execution._provider_seams, "_exec_command_via_provider", _exec)

    class _MappingProvider:
        def map_agent_path(self, provider_ref: str, path: str) -> str:
            assert provider_ref == "sbx-mapped"
            assert path == "/home/user/prompt.md"
            return "/control/prompt.md"

    state = SimpleNamespace(agent_bundle_bootstrap=_bootstrap(), sandbox_id="sbx-mapped", dispatch_provider=_MappingProvider())
    await execution._maybe_wrap_agent_bundle_command(state, "echo harness", _resolved_provider="local")
    payload = json.loads(writes[0][1])
    assert payload["prompt_path"] == "/control/prompt.md"


async def test_sandbox_wrapper_error_envelope_is_typed(monkeypatch: pytest.MonkeyPatch) -> None:
    from farna.core.agent_bundle_grants import AgentBundleGrantError
    from farna.core.pipeline_engine.sandbox_agent import execution

    async def _read(sandbox_id: str | None, path: str, *, provider_type: str | None = None, borrowed_provider: object = None) -> str:
        return '{"schema_version": 1, "error_code": "bootstrap.digest_mismatch", "detail": "tampered"}'

    monkeypatch.setattr(execution._provider_seams, "_read_file_via_provider", _read)
    state = SimpleNamespace(agent_bundle_bootstrap=_bootstrap(), sandbox_id="sbx", dispatch_provider=None, exit_code=78)
    with pytest.raises(AgentBundleGrantError) as exc:
        await execution._raise_on_runner_wrapper_error(state, provider_type="e2b")
    assert exc.value.code == "bootstrap.digest_mismatch"
    assert "tampered" in str(exc.value)


async def test_sandbox_wrapper_missing_envelope_with_exit_78_is_wrapper_failed(monkeypatch: pytest.MonkeyPatch) -> None:
    from farna.core.agent_bundle_grants import AgentBundleGrantError
    from farna.core.pipeline_engine.sandbox_agent import execution

    async def _read(sandbox_id: str | None, path: str, *, provider_type: str | None = None, borrowed_provider: object = None) -> str:
        raise OSError("missing")

    monkeypatch.setattr(execution._provider_seams, "_read_file_via_provider", _read)
    state = SimpleNamespace(agent_bundle_bootstrap=_bootstrap(), sandbox_id="sbx", dispatch_provider=None, exit_code=78)
    with pytest.raises(AgentBundleGrantError) as exc:
        await execution._raise_on_runner_wrapper_error(state, provider_type="e2b")
    assert exc.value.code == "bootstrap.wrapper_failed"


async def test_sandbox_wrapper_error_envelope_invalid_json_is_ignored_without_exit_78(monkeypatch: pytest.MonkeyPatch) -> None:
    from farna.core.pipeline_engine.sandbox_agent import execution

    async def _read(sandbox_id: str | None, path: str, *, provider_type: str | None = None, borrowed_provider: object = None) -> str:
        return "not-json"

    monkeypatch.setattr(execution._provider_seams, "_read_file_via_provider", _read)
    state = SimpleNamespace(agent_bundle_bootstrap=_bootstrap(), sandbox_id="sbx", dispatch_provider=None, exit_code=0)
    assert await execution._raise_on_runner_wrapper_error(state, provider_type="e2b") is None


async def test_sandbox_wrapper_error_envelope_propagates_cancellation(monkeypatch: pytest.MonkeyPatch) -> None:
    import asyncio

    from farna.core.pipeline_engine.sandbox_agent import execution

    async def _read(sandbox_id: str | None, path: str, *, provider_type: str | None = None, borrowed_provider: object = None) -> str:
        raise asyncio.CancelledError

    monkeypatch.setattr(execution._provider_seams, "_read_file_via_provider", _read)
    state = SimpleNamespace(agent_bundle_bootstrap=_bootstrap(), sandbox_id="sbx", dispatch_provider=None, exit_code=78)
    with pytest.raises(asyncio.CancelledError):
        await execution._raise_on_runner_wrapper_error(state, provider_type="e2b")


async def test_sandbox_agent_impl_propagates_agent_bundle_grant_error(monkeypatch: pytest.MonkeyPatch) -> None:
    from farna.core.agent_bundle_grants import AgentBundleGrantError
    from farna.core.pipeline_engine.sandbox_agent import entrypoint as sandbox_entrypoint

    config = MagicMock()
    for name, value in {
        "node_id": "node-1",
        "node_def": {},
        "sandbox_mode": "script",
        "agent_command": [],
        "agent_prompt_template": "",
        "template_id": "opencode",
        "egress_policy": None,
        "egress_allowlist": None,
        "resource_limits": None,
        "read_only": False,
        "git_credentials": False,
        "wallclock_budget_seconds": None,
        "output_schema_json": None,
        "sandbox_timeout": 60,
        "stall_timeout_override": None,
        "context_files": None,
        "enable_heartbeat": False,
        "watch_log_path": None,
        "stdout_percentage_delta": None,
        "watch_globs": None,
        "stdout_retention_mode": "tail",
        "stdout_max_bytes": None,
        "delivery_sentinel": None,
        "single_pr_per_run": False,
        "loop_intercept_config": None,
        "session_factory": None,
        "workspace_inputs": None,
        "schema_id": None,
        "schema_version": None,
    }.items():
        setattr(config, name, value)

    async def _identity(value):
        return value

    monkeypatch.setattr(sandbox_entrypoint, "_resolve_sandbox_git_content_config", _identity)
    monkeypatch.setattr(sandbox_entrypoint, "_resolve_schema_validator_mode", AsyncMock(return_value="lenient"))
    monkeypatch.setattr(sandbox_entrypoint, "_read_org_stdout_retention_ceiling", AsyncMock(return_value=None))
    monkeypatch.setattr(sandbox_entrypoint, "_run_conformance_gate", AsyncMock())
    monkeypatch.setattr(sandbox_entrypoint._provider_seams, "_is_legacy_e2b_route", lambda _provider: False)
    monkeypatch.setattr(
        sandbox_entrypoint,
        "_render_sandbox_prompt_and_command",
        lambda **_kwargs: ("prompt", "echo hi"),
    )
    monkeypatch.setattr(
        sandbox_entrypoint,
        "_sandbox_prepare_dispatch",
        AsyncMock(side_effect=AgentBundleGrantError("bootstrap.runtime_missing", "missing runtime")),
    )
    state = {"_run_id": "run-1", "_pipeline_id": "pipe-1", "_org_id": str(uuid.uuid4()), "run_context": {}}
    with pytest.raises(AgentBundleGrantError, match=r"bootstrap\.runtime_missing"):
        await sandbox_entrypoint._sandbox_agent_impl(state, config=config)


async def test_sandbox_prepare_missing_wrapper_runtime_fails_typed(monkeypatch: pytest.MonkeyPatch) -> None:
    from farna.core.agent_bundle_grants import AgentBundleGrantError
    from farna.core.pipeline_engine.sandbox_agent import execution

    async def _exec(*_args: object, **_kwargs: object):
        return SimpleNamespace(exit_code=127)

    monkeypatch.setattr(execution._provider_seams, "_exec_command_via_provider", _exec)
    state = SimpleNamespace(agent_bundle_bootstrap=_bootstrap(), sandbox_id="sbx", dispatch_provider=None)
    with pytest.raises(AgentBundleGrantError) as exc:
        await execution._maybe_wrap_agent_bundle_command(state, "echo harness", _resolved_provider="e2b")
    assert exc.value.code == "bootstrap.runtime_missing"
    assert "python3" in str(exc.value)


async def test_sandbox_prepare_preflight_transport_error_maps_runtime_missing(monkeypatch: pytest.MonkeyPatch) -> None:
    from farna.core.agent_bundle_grants import AgentBundleGrantError
    from farna.core.pipeline_engine.sandbox_agent import execution

    async def _exec(*_args: object, **_kwargs: object):
        raise RuntimeError("provider down")

    monkeypatch.setattr(execution._provider_seams, "_exec_command_via_provider", _exec)
    state = SimpleNamespace(agent_bundle_bootstrap=_bootstrap(), sandbox_id="sbx", dispatch_provider=None)
    with pytest.raises(AgentBundleGrantError) as exc:
        await execution._maybe_wrap_agent_bundle_command(state, "echo harness", _resolved_provider="e2b")
    assert exc.value.code == "bootstrap.runtime_missing"
    assert "RuntimeError" in str(exc.value)


async def test_exec_command_seam_runs_bounded_provider_command(monkeypatch: pytest.MonkeyPatch) -> None:
    from contextlib import asynccontextmanager

    from farna.core.pipeline_engine import node_provider_seams

    calls: list[tuple[str, list[str], int]] = []

    class _Provider:
        async def exec_command(self, ref: str, command: list[str], *, cmd_timeout: int = 0):
            calls.append((ref, command, cmd_timeout))
            return SimpleNamespace(exit_code=0, stdout="", stderr="")

    @asynccontextmanager
    async def _session(sandbox_id: str | None, *, provider_type: str | None = None, borrowed_provider: object = None):
        yield _Provider(), sandbox_id or ""

    monkeypatch.setattr(node_provider_seams, "_file_io_provider_session", _session)
    result = await node_provider_seams._exec_command_via_provider(
        "sbx-1",
        ["bash", "-c", "echo preflight"],
        provider_type="e2b",
        borrowed_provider=object(),
        cmd_timeout=17,
    )
    assert result.exit_code == 0
    assert calls == [("sbx-1", ["bash", "-c", "echo preflight"], 17)]
