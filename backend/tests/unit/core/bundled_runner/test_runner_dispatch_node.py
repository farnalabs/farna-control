"""Unit tests for the Bundled Runner node execution adapter (FAR-590 D4).

Covers :func:`run_bundled_runner_node` (script + llm modes, idempotency
gate skip, dispatch-marker denial, wall-clock budget overrun, output parse
failures, schema-validation failure, delivery-sentinel retention, empty
command guard) and the streaming/file IO helpers
(:func:`_write_file_via_exec`, :func:`_read_file_via_exec`,
 :func:`_publish_stream_chunk`, :func:`_consume_stream`,
:func:`_resolve_stall_timeout`, :func:`_combine_raw_outputs`,
:func:`_source_contains_sentinel`), plus the FAR-792 per-node stdout/stderr
 retention cap (:func:`_resolve_stdout_cap`), the FAR-811
 stdout_artifact pointer persistence (over-cap writes to artifact store,
 under-cap stays inline), and the shared teardown guard
 (:func:`_teardown_one_resource`).
"""

from __future__ import annotations

import asyncio
import base64
import hashlib
import json
import logging
import uuid
from dataclasses import dataclass
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from farna.core.bundled_runner import runner_dispatch
from farna.core.bundled_runner.runner_dispatch import (
    RunnerDispatchRoute,
    _combine_raw_outputs,
    _consume_stream,
    _no_output_message,
    _publish_stream_chunk,
    _read_file_via_exec,
    _resolve_stall_timeout,
    _run_broker_for,
    _source_contains_sentinel,
    _write_file_via_exec,
)
from farna.core.credential_issuer import IssuedRunCredential
from farna.core.pipeline_engine.node_runner import (
    SandboxNodeFailedError as _RealSandboxNodeFailedError,
)
from farna.core.pipeline_engine.node_runner import (
    _build_sandbox_envs as _real_build_sandbox_envs,
)
from farna.core.pipeline_engine.node_runner import (
    _redact_raw_output as _real_redact_raw_output,
)
from farna.core.pipeline_engine.node_runner import (
    _validate_against_schema as _real_validate_against_schema,
)


class _FakeError(Exception):
    def __init__(self, msg: str = "", *, node_id: str | None = None) -> None:
        super().__init__(msg)
        self.node_id = node_id


@dataclass
class _FakeOutput:
    status: str = "completed"
    summary: str = ""
    exit_code: int = 0
    wall_clock_time_ms: int = 0
    cost_estimate_usd: float = 0.0
    cost_source: object = None
    output_json: object = None
    agent_stdout: str = ""
    agent_stderr: str = ""
    stdout_length: int = 0
    stderr_length: int = 0
    stdout_truncated: bool = False
    stdout_artifact: object = None
    stderr_artifact: object = None
    attempt_key: str | None = None
    agent_status: object = None
    agent_outcome: object = None
    changed_files: object = None
    pr_url: object = None
    sandbox_session_lost: bool = False
    modulo_synthetic_failure: bool = False


def _patch_node_runner(monkeypatch: pytest.MonkeyPatch) -> None:
    """Replace every ``farna.core.pipeline_engine.node_runner`` symbol that
    ``runner_dispatch`` imports - and every ``sandbox_agent.entrypoint``
    global that a moved shared helper resolves - with a deterministic test
    double.

    ``runner_dispatch`` imports its seams from ``node_runner`` lazily at call
    time, while helpers implemented in ``sandbox_agent.entrypoint`` (such as
    ``_resolve_stdout_cap``) resolve their module globals from ``entrypoint``.
    Stub both namespaces for any symbol the entrypoint module exposes.
    """
    import farna.core.pipeline_engine.node_runner as nrm
    import farna.core.pipeline_engine.sandbox_agent.entrypoint as sandbox_entrypoint

    stubs: dict[str, object] = {
        "_MAX_ARTIFACT_LOG": 2000,
        "_FULL_MODE_DEFAULT_MAX_BYTES": 5_242_880,
        "SandboxNodeFailedError": _FakeError,
        "ScriptBudgetKilledError": _FakeError,
        "ScriptFailedError": _FakeError,
        "ScriptInvalidOutputError": _FakeError,
        "ScriptSideEffectUnknownError": _FakeError,
        "SupersededNodeError": _FakeError,
        "_SandboxNodeOutput": _FakeOutput,
        "_build_sandbox_envs": lambda **kw: {"FARNA_CONTROL_RUN_ID": kw.get("run_id", "")},
        "_build_sandbox_node_envelope": lambda **kw: {"envelope": True, **kw},
        "_compute_sandbox_cost": lambda *a, **k: 0.0,
        "_configure_stall_detector": lambda **kw: SimpleNamespace(touch=lambda *a, **k: None),
        "_emit_script_span_event": lambda *a, **k: None,
        "_idempotency_gate_skipped_envelope": lambda node_id: {"status": "skipped", "node_id": node_id},
        "_is_sandbox_session_lost_echo": lambda out: False,
        "_marker_delivery_done_for_node": lambda *a, **k: False,
        "_persist_full_stderr_artifact": lambda **kw: None,
        "_persist_full_stdout_artifact": lambda **kw: None,
        "_read_run_raw_output_markers_for_gate": AsyncMock(return_value=[]),
        "_read_org_stdout_retention_ceiling": AsyncMock(return_value=None),
        "_redact_raw_output": lambda s: s,
        "_retain_raw_output_marker": AsyncMock(),
        "_run_identity_strs": lambda state: (
            state.get("_run_id", "run-1"),
            state.get("_pipeline_id", "pipe-1"),
            state.get("_org_id", str(uuid.uuid4())),
        ),
        "_sandbox_acquire_dispatch_marker": AsyncMock(return_value="attempt-key"),
        "_sandbox_clear_dispatch_marker": AsyncMock(),
        "_sandbox_issue_run_credential_for_sandbox": AsyncMock(return_value=IssuedRunCredential(run_id=uuid.uuid4(), node_id="node-1", secret="apikey")),
        "_sandbox_resolve_secret_ref": AsyncMock(return_value="secret"),
        "_sandbox_store_dispatch_marker_sandbox": AsyncMock(),
        "_sandbox_store_script_lease": AsyncMock(),
        "_sandbox_wallclock_budget_exceeded": lambda **kw: False,
        "_validate_against_schema": lambda *a, **k: None,
        "resolve_env_var_refs": AsyncMock(return_value={}),
        "_normalize_marker_text": lambda s: s or "",
        "_source_contains_delivery_sentinel": lambda text, sentinel: bool(text and sentinel and sentinel in text),
        "_SANDBOX_IDLE_TIMEOUT": 30,
    }
    for name, val in stubs.items():
        monkeypatch.setattr(nrm, name, val, raising=False)
        if hasattr(sandbox_entrypoint, name):
            monkeypatch.setattr(sandbox_entrypoint, name, val, raising=False)


@pytest.fixture
def patch_node_runner(monkeypatch: pytest.MonkeyPatch) -> None:
    _patch_node_runner(monkeypatch)
    import farna.core.capability_scope as cs

    monkeypatch.setattr(cs, "filter_run_context_scope", lambda rc, scope: rc, raising=False)
    import farna.core.pipeline_engine.event_broker as eb

    monkeypatch.setattr(eb, "get_registry", lambda: SimpleNamespace(get=lambda *a, **k: None), raising=False)
    import farna.settings as st

    monkeypatch.setattr(
        st,
        "get_settings",
        lambda: SimpleNamespace(idempotency_gate_enabled=True, max_local_concurrency=2),
        raising=False,
    )


@dataclass
class _ExecResult:
    exit_code: int = 0
    stdout: str = '{"summary":"ok"}'
    stderr: str = ""


class _FakeExecProcess:
    def __init__(self, chunks, *, exit_code=0, error=None):
        self._chunks = chunks
        self.exit_code = exit_code
        self.error = error
        self.done = asyncio.Event()
        self._killed = False

    async def _gen(self):
        for stream, data in self._chunks:
            yield SimpleNamespace(stream=stream, data=data)
        self.done.set()

    @property
    def chunks(self):
        return self._gen()

    async def kill(self):
        self._killed = True


class _FakeProvider:
    def __init__(self, *, exec_result=None, stream_chunks=None, stream_exit=0, stream_error=None):
        self._exec_result = exec_result or _ExecResult()
        self._stream_chunks = stream_chunks or []
        self._stream_exit = stream_exit
        self._stream_error = stream_error
        self.created = []
        self.destroyed = []
        self.closed = False
        self.exec_calls: list[list[str]] = []
        self.stream_commands: list[list[str]] = []
        self.stream_environments: list[dict[str, str]] = []
        self._workspaces = {"ws-1": "container-1"}

    async def create_workspace(self, spec):
        self.created.append(spec)
        return "ws-1"

    async def exec_command(self, ref, cmd, *, cmd_timeout=None):
        self.exec_calls.append(list(cmd))
        return self._exec_result

    async def exec_command_stream(self, ref, cmd, *, environment=None):
        self.stream_commands.append(list(cmd))
        self.stream_environments.append(dict(environment or {}))
        return _FakeExecProcess(self._stream_chunks, exit_code=self._stream_exit, error=self._stream_error)

    async def destroy_workspace(self, ref):
        self.destroyed.append(ref)

    async def close(self):
        self.closed = True


def _config(**overrides) -> SimpleNamespace:
    base = {
        "node_id": "node-1",
        "node_def": {"capability_scope": {}},
        "sandbox_mode": "script",
        "agent_command": "echo hi",
        "agent_prompt_template": "",
        "wallclock_budget_seconds": None,
        "output_schema_json": None,
        "sandbox_timeout": 60,
        "stall_timeout_override": None,
        "context_files": {},
        "delivery_sentinel": None,
        "session_factory": lambda: _session_cm(),
        "loop_intercept_config": None,
        "enable_heartbeat": True,
        "stdout_percentage_delta": 0.0,
    }
    base.update(overrides)
    return SimpleNamespace(**base)


class _NullTx:
    async def __aenter__(self) -> None:
        return None

    async def __aexit__(self, *args: object) -> None:
        return None


def _policy_decision_record() -> SimpleNamespace:
    from farna.core.policy_bundle import CONTROL_PLANE_POLICY_BUNDLE_ID, CONTROL_PLANE_POLICY_BUNDLE_VERSION
    from farna.core.policy_decision import control_plane_policy_bundle

    bundle = control_plane_policy_bundle()
    return SimpleNamespace(
        outcome="allow",
        policy_bundle_id=CONTROL_PLANE_POLICY_BUNDLE_ID,
        policy_bundle_version=CONTROL_PLANE_POLICY_BUNDLE_VERSION,
        policy_bundle_digest=bundle.digest,
    )


_DEFAULT_DECISION = object()


def _binding_snapshot_rows() -> list[SimpleNamespace]:
    from farna.binding_snapshot import build_slot_snapshots

    return [SimpleNamespace(**slot.to_record(), run_id=uuid.uuid4(), created_at=None) for slot in build_slot_snapshots()]


def _session_cm(decision: object = _DEFAULT_DECISION):
    record = _policy_decision_record() if decision is _DEFAULT_DECISION else decision
    snapshot_rows = _binding_snapshot_rows()

    def _result_for(stmt: object, *_args: object, **_kwargs: object) -> SimpleNamespace:
        sql = " ".join(str(stmt).split())
        if "FROM org_api_keys" in sql:
            return SimpleNamespace(scalars=lambda: SimpleNamespace(all=list))
        if "SELECT runs.account_id" in sql:
            return SimpleNamespace(scalar_one_or_none=lambda: None)
        if "FROM org_memberships" in sql:
            return SimpleNamespace(one_or_none=lambda: ("operator", "human"))
        if "run_binding_snapshots" in sql:
            rows = snapshot_rows
            return SimpleNamespace(scalars=lambda: SimpleNamespace(all=lambda: rows))
        return SimpleNamespace(scalar_one_or_none=lambda: record)

    session = SimpleNamespace(
        execute=AsyncMock(side_effect=_result_for),
        begin=lambda: _NullTx(),
        in_transaction=lambda: True,
        get_bind=lambda: SimpleNamespace(dialect=SimpleNamespace(name="sqlite")),
        info={},
        add=AsyncMock(),
        flush=AsyncMock(),
    )

    class _CM:
        async def __aenter__(self) -> SimpleNamespace:
            return session

        async def __aexit__(self, *args: object) -> bool:
            return False

    return _CM()


def _route(provider=None):
    return RunnerDispatchRoute(
        provider_type="runner_docker",
        profile=SimpleNamespace(
            id=uuid.uuid4(),
            provider_type="runner_docker",
            image_ref="modulo-runner:opencode@sha256:" + "0" * 64,
            capabilities_json=[],
            config_json={"timeout_seconds": 1800, "memory_mb": 1024, "workspace_network": "modulo-runner-workspace"},
            network_policy="outbound",
            persistence_policy="ephemeral",
            organisation_id=uuid.uuid4(),
        ),
        provider=provider or _FakeProvider(),
        hub=SimpleNamespace(aclose=AsyncMock()),
    )


def _state():
    return {
        "_run_id": str(uuid.uuid4()),
        "_pipeline_id": "pipe-1",
        "_org_id": str(uuid.uuid4()),
        "run_context": {"input": {"q": "hello"}},
        "_claim_lease": None,
    }


async def test_run_script_mode_happy_path(patch_node_runner) -> None:
    provider = _FakeProvider()
    out = await runner_dispatch.run_bundled_runner_node(_state(), _config(), _route(provider))
    assert out["envelope"] is True
    assert provider.created  # workspace was provisioned


async def test_bundled_runner_isolates_bundle_token_from_harness(patch_node_runner, monkeypatch) -> None:
    from datetime import UTC, datetime, timedelta

    from farna.core.agent_bundle_grants import (
        AGENT_BUNDLE_PATH_ENV,
        AGENT_BUNDLE_TOKEN_ENV,
        CONTROL_URL_ENV,
        AgentBundleBootstrap,
        IssuedAgentBundleGrant,
    )

    token = "abg_bundled_runner_secret_token"
    grant = IssuedAgentBundleGrant(
        grant_id=uuid.uuid4(),
        run_id=uuid.uuid4(),
        snapshot_id=uuid.uuid4(),
        node_id=uuid.uuid4(),
        attempt_id="run:r:node:n:1",
        agent_version_id=uuid.uuid4(),
        bundle_digest="b" * 64,
        audience="agent-bundle-fetch",
        expires_at=datetime.now(UTC) + timedelta(minutes=5),
        secret=token,
    )
    bootstrap = AgentBundleBootstrap(
        grant=grant,
        fetch_env={
            CONTROL_URL_ENV: "https://control.example.test",
            AGENT_BUNDLE_TOKEN_ENV: token,
            AGENT_BUNDLE_PATH_ENV: "/home/user/.farna/agent-bundle.json",
        },
    )
    prepare = AsyncMock(return_value=bootstrap)
    fetch = AsyncMock()
    monkeypatch.setattr("farna.core.agent_bundle_grants.prepare_agent_bundle_bootstrap", prepare)
    monkeypatch.setattr("farna.core.agent_bundle_grants.run_agent_bundle_bootstrap_fetch", fetch)
    provider = _FakeProvider()
    config = _config(
        node_def={
            "capability_scope": {},
            "_resolved_agent_version_id": str(grant.agent_version_id),
        }
    )
    state = _state()
    await runner_dispatch.run_bundled_runner_node(state, config, _route(provider))
    prepare.assert_awaited_once()
    assert fetch.await_args.args[2] is bootstrap
    assert "_agent_bundle_bootstrap" not in state
    assert token not in repr(state)
    assert len(provider.stream_environments) == 1
    harness_env = provider.stream_environments[0]
    harness_command = " ".join(provider.stream_commands[0])
    assert harness_env[AGENT_BUNDLE_PATH_ENV] == bootstrap.bundle_path
    assert AGENT_BUNDLE_TOKEN_ENV not in harness_env
    assert CONTROL_URL_ENV not in harness_env
    assert token not in harness_env.values()
    assert token not in harness_command


async def test_bundled_runner_pinned_node_invokes_wrapper_process(patch_node_runner, monkeypatch) -> None:
    """FAR-3522: a pinned agent node executes through the runner wrapper contract."""
    from datetime import UTC, datetime, timedelta

    from farna.core.agent_bundle_grants import AgentBundleBootstrap, IssuedAgentBundleGrant

    token = "abg_bundled_runner_wrapper_token"
    grant = IssuedAgentBundleGrant(
        grant_id=uuid.uuid4(),
        run_id=uuid.uuid4(),
        snapshot_id=uuid.uuid4(),
        node_id=uuid.uuid4(),
        attempt_id="run:r:node:n:1",
        agent_version_id=uuid.uuid4(),
        bundle_digest="c" * 64,
        audience="agent-bundle-fetch",
        expires_at=datetime.now(UTC) + timedelta(minutes=5),
        secret=token,
        agent_harness="opencodev1",
        agent_persona="builder",
        model_id="opencode-go/deepseek-v4.1-flash",
    )
    bootstrap = AgentBundleBootstrap(
        grant=grant,
        fetch_env={
            "FARNA_CONTROL_URL": "https://control.example.test",
            "FARNA_CONTROL_AGENT_BUNDLE_TOKEN": token,
            "FARNA_CONTROL_AGENT_BUNDLE_PATH": "/home/user/.farna/agent-bundle.json",
        },
    )
    fetch = AsyncMock()
    monkeypatch.setattr("farna.core.agent_bundle_grants.prepare_agent_bundle_bootstrap", AsyncMock(return_value=bootstrap))
    monkeypatch.setattr("farna.core.agent_bundle_grants.run_agent_bundle_bootstrap_fetch", fetch)
    provider = _FakeProvider()
    config = _config(
        node_def={
            "capability_scope": {},
            "_resolved_agent_version_id": str(grant.agent_version_id),
        }
    )
    await runner_dispatch.run_bundled_runner_node(_state(), config, _route(provider))

    fetch.assert_awaited_once()
    command = " ".join(provider.stream_commands[0])
    assert "/usr/local/bin/farna-runner-wrapper" in command
    assert "--manifest /home/user/.farna/runner-manifest.json" in command
    assert "--command-file /home/user/.farna/harness-command.sh" in command
    assert token not in command
    assert token not in provider.stream_environments[0].values()
    execs = [" ".join(call) for call in provider.exec_calls]
    preflight = [call for call in execs if "test -x /usr/local/bin/farna-runner-wrapper" in call]
    assert len(preflight) == 1
    assert "command -v python3" in preflight[0]
    assert "--preflight" in preflight[0]
    assert "command -v farna-bootstrapper" in preflight[0]
    assert "command -v node" in preflight[0]
    assert any("runner-manifest.json" in call for call in execs)
    assert any("harness-command.sh" in call for call in execs)


async def test_bundled_runner_legacy_unpinned_node_keeps_direct_command(patch_node_runner) -> None:
    provider = _FakeProvider()
    await runner_dispatch.run_bundled_runner_node(_state(), _config(), _route(provider))

    command = " ".join(provider.stream_commands[0])
    assert "farna-runner-wrapper" not in command


async def test_bundled_runner_consumes_wrapper_error_envelope_before_output(patch_node_runner, monkeypatch) -> None:
    """FAR-3522: a wrapper failure surfaces its typed code, not no_output_json."""
    from datetime import UTC, datetime, timedelta

    from farna.core.agent_bundle_grants import AgentBundleBootstrap, AgentBundleGrantError, IssuedAgentBundleGrant

    grant = IssuedAgentBundleGrant(
        grant_id=uuid.uuid4(),
        run_id=uuid.uuid4(),
        snapshot_id=uuid.uuid4(),
        node_id=uuid.uuid4(),
        attempt_id="run:r:node:n:1",
        agent_version_id=uuid.uuid4(),
        bundle_digest="d" * 64,
        audience="agent-bundle-fetch",
        expires_at=datetime.now(UTC) + timedelta(minutes=5),
        secret="abg_secret",
        agent_harness="opencodev1",
        agent_persona="builder",
        model_id="deepseek",
    )
    bootstrap = AgentBundleBootstrap(grant=grant, fetch_env={})
    monkeypatch.setattr("farna.core.agent_bundle_grants.prepare_agent_bundle_bootstrap", AsyncMock(return_value=bootstrap))
    monkeypatch.setattr("farna.core.agent_bundle_grants.run_agent_bundle_bootstrap_fetch", AsyncMock())
    provider = _FakeProvider(stream_exit=78)
    provider._exec_result = _ExecResult(
        stdout=json.dumps({"schema_version": 1, "error_code": "bootstrap.digest_mismatch", "detail": "tampered bundle"}),
    )
    config = _config(node_def={"capability_scope": {}, "_resolved_agent_version_id": str(grant.agent_version_id)})
    with pytest.raises(AgentBundleGrantError) as exc:
        await runner_dispatch.run_bundled_runner_node(_state(), config, _route(provider))
    assert exc.value.code == "bootstrap.digest_mismatch"
    assert "tampered bundle" in str(exc.value)


async def test_bundled_runner_missing_wrapper_runtime_fails_typed(patch_node_runner, monkeypatch) -> None:
    from datetime import UTC, datetime, timedelta

    from farna.core.agent_bundle_grants import AgentBundleBootstrap, AgentBundleGrantError, IssuedAgentBundleGrant

    grant = IssuedAgentBundleGrant(
        grant_id=uuid.uuid4(),
        run_id=uuid.uuid4(),
        snapshot_id=uuid.uuid4(),
        node_id=uuid.uuid4(),
        attempt_id="run:r:node:n:1",
        agent_version_id=uuid.uuid4(),
        bundle_digest="e" * 64,
        audience="agent-bundle-fetch",
        expires_at=datetime.now(UTC) + timedelta(minutes=5),
        secret="abg_secret",
    )
    bootstrap = AgentBundleBootstrap(grant=grant, fetch_env={})
    monkeypatch.setattr("farna.core.agent_bundle_grants.prepare_agent_bundle_bootstrap", AsyncMock(return_value=bootstrap))

    class _Provider(_FakeProvider):
        async def exec_command(self, ref, cmd, *, cmd_timeout=None):
            self.exec_calls.append(list(cmd))
            if any("farna-runner-wrapper" in part for part in cmd):
                return _ExecResult(exit_code=1, stdout="", stderr="missing")
            return _ExecResult()

    provider = _Provider()
    config = _config(node_def={"capability_scope": {}, "_resolved_agent_version_id": str(grant.agent_version_id)})
    with pytest.raises(AgentBundleGrantError) as exc:
        await runner_dispatch.run_bundled_runner_node(_state(), config, _route(provider))
    assert exc.value.code == "bootstrap.runtime_missing"


async def test_resolve_sandbox_envs_fail_open_when_credential_issuance_returns_none(patch_node_runner, monkeypatch) -> None:
    """FAR-1690 A1: a failed (``None``) issuance leaves the key and provenance absent."""
    import farna.core.pipeline_engine.node_runner as nrm

    monkeypatch.setattr(nrm, "_sandbox_issue_run_credential_for_sandbox", AsyncMock(return_value=None))
    envs, _claimed = await runner_dispatch._resolve_sandbox_envs_with_script_setup(
        runner_dispatch._SandboxEnvSetupRequest(
            node_def={"node_id": "node-1", "capability_scope": {}},
            run_id="run-1",
            pipeline_id="pipe-1",
            org_id=str(uuid.uuid4()),
            sandbox_mode="llm",
            state={},
            session_factory=lambda: _session_cm(),
            wallclock_budget_seconds=None,
            start_time=0.0,
            attempt_key="attempt-key",
            sandbox_timeout=60,
            input_json="{}",
            provider="runner_docker",
        )
    )
    assert "FARNA_CONTROL_API_KEY" not in envs
    assert "FARNA_CONTROL_CREDENTIAL_PROVENANCE" not in envs


async def test_resolve_sandbox_envs_replaces_runner_binding_with_broker_token(patch_node_runner, monkeypatch) -> None:
    """A per-agent binding is retained host-side and the runner env carries only the token."""
    import farna.core.pipeline_engine.node_runner as nrm
    from farna.core.egress_broker import (
        EGRESS_BROKER_TOKEN_ENV,
        default_egress_broker,
        reset_default_egress_broker,
    )

    reset_default_egress_broker()
    agent_id = uuid.uuid4()
    resolve_bindings = AsyncMock(return_value={"OPENCODE_API_KEY": "stanza-secret"})
    monkeypatch.setattr(nrm, "_sandbox_resolve_runner_bindings", resolve_bindings)
    monkeypatch.setattr(nrm, "_build_sandbox_envs", _real_build_sandbox_envs)
    monkeypatch.setattr(nrm, "resolve_env_var_refs", AsyncMock(return_value={"GH_TOKEN": "node-token"}))

    envs, _claimed = await runner_dispatch._resolve_sandbox_envs_with_script_setup(
        runner_dispatch._SandboxEnvSetupRequest(
            node_def={"node_id": "node-1", "agent_id": str(agent_id), "capability_scope": {}},
            run_id="run-1",
            pipeline_id="pipe-1",
            org_id=str(uuid.uuid4()),
            sandbox_mode="llm",
            state={},
            session_factory=lambda: _session_cm(),
            wallclock_budget_seconds=None,
            start_time=0.0,
            attempt_key="attempt-key",
            sandbox_timeout=60,
            input_json="{}",
            provider="runner_docker",
        )
    )
    assert "OPENCODE_API_KEY" not in envs
    assert "stanza-secret" not in envs.values()
    assert EGRESS_BROKER_TOKEN_ENV in envs
    assert envs["GH_TOKEN"] == "node-token"
    assert str(resolve_bindings.await_args.kwargs["agent_id"]) == str(agent_id)
    host_credentials = default_egress_broker().resolve_host_credentials(
        envs[EGRESS_BROKER_TOKEN_ENV],
        run_id="run-1",
        audience="model-egress",
    )
    assert host_credentials["OPENCODE_API_KEY"] == "stanza-secret"


async def test_run_bundled_runner_node_never_passes_provider_key_to_exec(patch_node_runner, monkeypatch) -> None:
    """End-to-end: the binding stays host-side and the exec environment has only the token."""
    import farna.core.pipeline_engine.node_runner as nrm
    from farna.core.egress_broker import EGRESS_BROKER_TOKEN_ENV, reset_default_egress_broker

    reset_default_egress_broker()
    agent_id = uuid.uuid4()
    monkeypatch.setattr(
        nrm,
        "_sandbox_resolve_runner_bindings",
        AsyncMock(return_value={"OPENCODE_API_KEY": "stanza-secret"}),
    )
    monkeypatch.setattr(nrm, "_build_sandbox_envs", _real_build_sandbox_envs)

    provider = _FakeProvider()
    cfg = _config(
        sandbox_mode="llm",
        agent_prompt_template="Do the thing",
        node_def={"node_id": "node-1", "agent_id": str(agent_id), "capability_scope": {}},
    )
    await runner_dispatch.run_bundled_runner_node(_state(), cfg, _route(provider))

    assert provider.stream_environments
    exec_env = provider.stream_environments[0]
    assert "OPENCODE_API_KEY" not in exec_env
    assert "stanza-secret" not in exec_env.values()
    assert EGRESS_BROKER_TOKEN_ENV in exec_env


async def test_run_bundled_runner_node_rejects_seeded_provider_key_in_context_files(patch_node_runner, monkeypatch) -> None:
    """Negative seed: a provider key value in a context file fails closed before workspace creation."""
    import farna.core.pipeline_engine.node_runner as nrm
    from farna.core.egress_broker import ProviderCredentialLeakError

    monkeypatch.setattr(
        nrm,
        "_sandbox_resolve_runner_bindings",
        AsyncMock(return_value={"OPENCODE_API_KEY": "seeded-provider-key"}),
    )
    provider = _FakeProvider()
    cfg = _config(context_files={"config.env": "key=seeded-provider-key"})
    with pytest.raises(ProviderCredentialLeakError, match="files"):
        await runner_dispatch.run_bundled_runner_node(_state(), cfg, _route(provider))
    assert not provider.created


async def test_run_bundled_runner_node_rejects_seeded_provider_key_in_agent_commands(patch_node_runner, monkeypatch) -> None:
    """Negative seed: a provider key seeded into agent_commands fails closed pre-workspace."""
    import farna.core.pipeline_engine.node_runner as nrm
    from farna.core.egress_broker import ProviderCredentialLeakError

    monkeypatch.setattr(
        nrm,
        "_sandbox_resolve_runner_bindings",
        AsyncMock(return_value={"OPENCODE_API_KEY": "seeded-provider-key"}),
    )
    provider = _FakeProvider()
    cfg = _config(
        agent_command="OPENAI_API_KEY=seeded-provider-key opencode run",
        node_def={"agent_commands": ["OPENAI_API_KEY=seeded-provider-key opencode run"], "capability_scope": {}},
    )
    with pytest.raises(ProviderCredentialLeakError, match="files"):
        await runner_dispatch.run_bundled_runner_node(_state(), cfg, _route(provider))
    assert not provider.created


async def test_run_bundled_runner_node_rejects_seeded_provider_key_before_exec(patch_node_runner, monkeypatch) -> None:
    """Negative seed: a provider key in node env vars fails closed before any exec."""
    import farna.core.pipeline_engine.node_runner as nrm
    from farna.core.egress_broker import ProviderCredentialLeakError, reset_default_egress_broker

    reset_default_egress_broker()
    monkeypatch.setattr(nrm, "_build_sandbox_envs", _real_build_sandbox_envs)
    monkeypatch.setattr(nrm, "resolve_env_var_refs", AsyncMock(return_value={"OPENAI_API_KEY": "seeded-provider-key"}))

    provider = _FakeProvider()
    cfg = _config(node_def={"node_id": "node-1", "capability_scope": {}})
    with pytest.raises(ProviderCredentialLeakError, match="environment"):
        await runner_dispatch.run_bundled_runner_node(_state(), cfg, _route(provider))
    assert not provider.stream_environments


async def test_run_bundled_runner_node_refuses_script_mode_binding_before_provisioning(patch_node_runner, monkeypatch) -> None:
    """Script-mode runner bindings fail closed before any workspace is created."""
    import farna.core.pipeline_engine.node_runner as nrm
    from farna.core.egress_broker import EgressBrokerBindingUnsupportedError

    monkeypatch.setattr(
        nrm,
        "_sandbox_resolve_runner_bindings",
        AsyncMock(return_value={"OPENCODE_API_KEY": "binding-key"}),
    )
    provider = _FakeProvider()
    cfg = _config(
        sandbox_mode="script",
        node_def={"node_id": "node-1", "agent_id": str(uuid.uuid4()), "capability_scope": {}},
    )
    with pytest.raises(EgressBrokerBindingUnsupportedError, match="script-mode sandbox"):
        await runner_dispatch.run_bundled_runner_node(_state(), cfg, _route(provider))
    assert not provider.created


async def test_run_bundled_runner_node_refuses_unmediated_binding_before_provisioning(patch_node_runner, monkeypatch) -> None:
    """Unsupported runner-binding targets fail closed before any workspace is created."""
    import farna.core.pipeline_engine.node_runner as nrm
    from farna.core.egress_broker import EgressBrokerBindingUnsupportedError

    monkeypatch.setattr(
        nrm,
        "_sandbox_resolve_runner_bindings",
        AsyncMock(return_value={"CUSTOM_SECRET": "binding-key"}),
    )
    provider = _FakeProvider()
    cfg = _config(
        sandbox_mode="llm",
        agent_prompt_template="Hello {{ input.q }}",
        node_def={"node_id": "node-1", "agent_id": str(uuid.uuid4()), "capability_scope": {}},
    )
    with pytest.raises(EgressBrokerBindingUnsupportedError, match="no mediated egress broker provider endpoint"):
        await runner_dispatch.run_bundled_runner_node(_state(), cfg, _route(provider))
    assert not provider.created


async def test_run_bundled_runner_node_fails_closed_without_policy_decision(patch_node_runner) -> None:
    from farna.core.policy_enforcement import PolicyEnforcementError

    provider = _FakeProvider()
    cfg = _config(session_factory=lambda: _session_cm(decision=None))
    with pytest.raises(PolicyEnforcementError) as exc_info:
        await runner_dispatch.run_bundled_runner_node(_state(), cfg, _route(provider))
    assert exc_info.value.reason == "no_control_plane_decision"
    assert not provider.created


@pytest.mark.parametrize(
    ("component", "module_path", "attribute"),
    [
        ("policy_decision_point", "farna.core.policy_decision.point", "PolicyDecisionPoint"),
        ("policy_enforcement_point", "farna.core.policy_enforcement.point", "PolicyEnforcementPoint"),
        ("egress_mediator", "farna.core.egress_broker", "default_egress_broker"),
    ],
)
async def test_run_bundled_runner_node_fails_closed_before_any_job_when_floor_component_absent(
    patch_node_runner,
    monkeypatch: pytest.MonkeyPatch,
    component: str,
    module_path: str,
    attribute: str,
) -> None:
    from farna.floor_components import FloorComponent, FloorComponentAbsentError

    monkeypatch.setattr(f"{module_path}.{attribute}", None)
    provider = _FakeProvider()
    with pytest.raises(FloorComponentAbsentError) as exc_info:
        await runner_dispatch.run_bundled_runner_node(_state(), _config(), _route(provider))
    assert exc_info.value.component is FloorComponent(component)
    assert not provider.created


async def test_run_llm_mode_happy_path(patch_node_runner) -> None:
    cfg = _config(sandbox_mode="llm", agent_prompt_template="Hello {{ input.q }}")
    out = await runner_dispatch.run_bundled_runner_node(_state(), cfg, _route())
    assert out["envelope"] is True


async def test_run_llm_mode_writes_prompt(patch_node_runner, monkeypatch) -> None:
    written = {}

    async def _fake_write(provider, ref, path, content):
        written[path] = content

    monkeypatch.setattr(runner_dispatch, "_write_file_via_exec", _fake_write)
    cfg = _config(sandbox_mode="llm", agent_prompt_template="Prompt: {{ input.q }}")
    await runner_dispatch.run_bundled_runner_node(_state(), cfg, _route())
    assert written.get("/home/user/prompt.md") == "Prompt: hello"


async def test_run_template_missing_input_skips(patch_node_runner) -> None:
    cfg = _config(sandbox_mode="llm", agent_prompt_template="Hello {{ missing.field }}")
    out = await runner_dispatch.run_bundled_runner_node(_state(), cfg, _route())
    assert out["status"] == "skipped"
    assert "missing input" in out["summary"]


async def test_run_empty_rendered_command_raises(patch_node_runner, monkeypatch) -> None:
    monkeypatch.setattr(runner_dispatch, "_write_file_via_exec", AsyncMock())
    cfg = _config(sandbox_mode="llm", agent_command="   ")
    with pytest.raises(ValueError, match="empty command"):
        await runner_dispatch.run_bundled_runner_node(_state(), cfg, _route())


async def test_run_dispatch_marker_denied_raises(patch_node_runner, monkeypatch) -> None:
    import farna.core.pipeline_engine.node_runner as nrm

    monkeypatch.setattr(nrm, "_sandbox_acquire_dispatch_marker", AsyncMock(return_value=None), raising=False)
    with pytest.raises(_FakeError):
        await runner_dispatch.run_bundled_runner_node(_state(), _config(), _route())


async def test_run_route_without_profile_provider_raises(patch_node_runner) -> None:
    route = RunnerDispatchRoute(provider_type="runner_docker", profile=None, provider=None, hub=None)
    with pytest.raises(RuntimeError):
        await runner_dispatch.run_bundled_runner_node(_state(), _config(), route)


async def test_run_idempotency_gate_skip(patch_node_runner, monkeypatch) -> None:
    import farna.core.pipeline_engine.node_runner as nrm

    monkeypatch.setattr(nrm, "_marker_delivery_done_for_node", lambda *a, **k: True, raising=False)
    cfg = _config(delivery_sentinel="DONE")
    out = await runner_dispatch.run_bundled_runner_node(_state(), cfg, _route())
    assert out["status"] == "skipped"


async def test_run_wallclock_budget_overrun_script(patch_node_runner, monkeypatch) -> None:
    import farna.core.pipeline_engine.node_runner as nrm

    monkeypatch.setattr(nrm, "_sandbox_wallclock_budget_exceeded", lambda **kw: True, raising=False)
    with pytest.raises(_FakeError):
        await runner_dispatch.run_bundled_runner_node(_state(), _config(), _route())


async def test_run_output_parse_failure_script_raises(patch_node_runner, monkeypatch) -> None:
    provider = _FakeProvider(exec_result=_ExecResult(exit_code=0, stdout="not-json"))
    monkeypatch.setattr(runner_dispatch, "_read_file_via_exec", AsyncMock(return_value="not valid json {"))
    with pytest.raises(_FakeError):
        await runner_dispatch.run_bundled_runner_node(_state(), _config(), _route(provider))


async def test_run_output_parse_failure_llm_raises(patch_node_runner, monkeypatch) -> None:
    monkeypatch.setattr(runner_dispatch, "_read_file_via_exec", AsyncMock(return_value="not json {"))
    cfg = _config(sandbox_mode="llm")
    provider = _FakeProvider(exec_result=_ExecResult(exit_code=0))
    with pytest.raises(_FakeError):
        await runner_dispatch.run_bundled_runner_node(_state(), cfg, _route(provider))


async def test_run_schema_validation_failure_script_raises(patch_node_runner, monkeypatch) -> None:
    import farna.core.pipeline_engine.node_runner as nrm

    def _bad_schema(*a, **k):
        raise ValueError("schema mismatch")

    monkeypatch.setattr(nrm, "_validate_against_schema", _bad_schema, raising=False)
    monkeypatch.setattr(runner_dispatch, "_read_file_via_exec", AsyncMock(return_value='{"summary":"ok"}'))
    cfg = _config(output_schema_json={"type": "object"})
    with pytest.raises(_FakeError):
        await runner_dispatch.run_bundled_runner_node(_state(), cfg, _route(_FakeProvider()))


async def test_run_schema_validation_failure_llm_raises_retryable(patch_node_runner, monkeypatch) -> None:
    import farna.core.pipeline_engine.node_runner as nrm

    def _bad_schema(*a, **k):
        raise ValueError("schema mismatch")

    retained = {}

    async def _retain(_session_factory, request):
        retained["request"] = request

    monkeypatch.setattr(nrm, "_validate_against_schema", _bad_schema, raising=False)
    monkeypatch.setattr(nrm, "_retain_raw_output_marker", _retain, raising=False)
    monkeypatch.setattr(runner_dispatch, "_read_file_via_exec", AsyncMock(return_value='{"summary":"ok"}'))
    cfg = _config(sandbox_mode="llm", output_schema_json={"type": "object", "required": ["pr_url"]})
    with pytest.raises(_FakeError) as excinfo:
        await runner_dispatch.run_bundled_runner_node(_state(), cfg, _route(_FakeProvider()))
    assert "schema validation" in str(excinfo.value)
    assert retained["request"].parse_error == "schema mismatch"
    assert '{"summary":"ok"}' in retained["request"].source


async def test_run_schema_validation_failure_llm_retryable_real_schema(patch_node_runner, monkeypatch) -> None:
    """FAR-780 regression: an llm-mode output that violates the node's DECLARED
    output schema (a required field such as ``pr_url`` missing) raises the
    retryable :class:`SandboxNodeFailedError` — ``runtime_retry`` re-dispatches
    the node in a fresh sandbox — instead of returning the synthetic ``status=
    failed`` envelope that completed the node non-retryably and check-blocked the
    run (``CheckBlockedError`` is a never-retryable control flow fault)."""
    import farna.core.pipeline_engine.node_runner as nrm
    from farna.core.pipeline_engine import runtime_retry

    monkeypatch.setattr(nrm, "SandboxNodeFailedError", _RealSandboxNodeFailedError, raising=False)
    monkeypatch.setattr(nrm, "_validate_against_schema", _real_validate_against_schema, raising=False)
    monkeypatch.setattr(
        runner_dispatch,
        "_read_file_via_exec",
        AsyncMock(return_value='{"summary": "done"}'),
    )
    cfg = _config(
        sandbox_mode="llm",
        output_schema_json={"type": "object", "required": ["pr_url"]},
        # No schema_validator_mode override — graduated lenient mode raises
        # on "required" violations (pre-existing enforcement contract).
    )
    with pytest.raises(_RealSandboxNodeFailedError) as excinfo:
        await runner_dispatch.run_bundled_runner_node(_state(), cfg, _route(_FakeProvider()))
    assert "required" in str(excinfo.value)
    assert runtime_retry.failure_event(excinfo.value) == "error"


async def test_run_script_mode_nonzero_exit_raises(patch_node_runner, monkeypatch) -> None:
    monkeypatch.setattr(runner_dispatch, "_read_file_via_exec", AsyncMock(return_value='{"summary":"ok"}'))
    with pytest.raises(_FakeError):
        await runner_dispatch.run_bundled_runner_node(_state(), _config(), _route(_FakeProvider(stream_exit=3)))


async def test_run_delivery_sentinel_retained(patch_node_runner, monkeypatch) -> None:
    import farna.core.pipeline_engine.node_runner as nrm

    retained = {}

    async def _retain(_session_factory, request):
        retained["request"] = request

    monkeypatch.setattr(nrm, "_retain_raw_output_marker", _retain, raising=False)
    monkeypatch.setattr(runner_dispatch, "_read_file_via_exec", AsyncMock(return_value='{"summary":"done"}'))
    await runner_dispatch.run_bundled_runner_node(
        _state(),
        _config(sandbox_mode="llm", delivery_sentinel="DONE"),
        _route(_FakeProvider(stream_chunks=[("stdout", "DONE observed")], stream_exit=0)),
    )
    assert retained["request"].delivery_sentinel == "DONE"


async def test_run_stream_error_raises_retryable(patch_node_runner, monkeypatch) -> None:
    monkeypatch.setattr(runner_dispatch, "_read_file_via_exec", AsyncMock(return_value=""))
    cfg = _config()
    provider = _FakeProvider(stream_chunks=[("stdout", "x")], stream_error="engine drop")
    with pytest.raises(_FakeError):
        await runner_dispatch.run_bundled_runner_node(_state(), cfg, _route(provider))


async def test_run_llm_mode_surfaces_agent_status_and_outcome(patch_node_runner, monkeypatch) -> None:
    monkeypatch.setattr(
        runner_dispatch,
        "_read_file_via_exec",
        AsyncMock(return_value='{"summary":"boom","status":"failed","outcome":"error"}'),
    )
    cfg = _config(sandbox_mode="llm")
    out = await runner_dispatch.run_bundled_runner_node(_state(), cfg, _route(_FakeProvider()))
    # A1 elevation input: the agent's RAW verdict is surfaced verbatim (FAR-188
    # parity with the E2B path) so the executor's _node_output_agent_failure can
    # fire — a self-reported failure must NOT be silently swallowed as complete.
    assert out["output"].agent_status == "failed"
    assert out["output"].agent_outcome == "error"
    # Node-level status still tracks exit_code (the executor elevates the run).
    assert out["output"].status == "completed"


async def test_run_llm_mode_surfaces_changed_files_and_pr_url(patch_node_runner, monkeypatch) -> None:
    monkeypatch.setattr(
        runner_dispatch,
        "_read_file_via_exec",
        AsyncMock(return_value='{"summary":"done","changed_files":["a.py"],"pr_url":"https://x"}'),
    )
    cfg = _config(sandbox_mode="llm")
    out = await runner_dispatch.run_bundled_runner_node(_state(), cfg, _route(_FakeProvider()))
    assert out["output"].changed_files == ["a.py"]
    assert out["output"].pr_url == "https://x"


async def test_run_llm_mode_non_dict_output_continues(patch_node_runner, monkeypatch) -> None:
    # FAR-188 parity: a parseable-but-non-dict output.json (a list here) retains
    # the raw evidence marker and CONTINUES (agent_status stays None) rather than
    # being misclassified as a no-output retryable SandboxNodeFailedError.
    monkeypatch.setattr(runner_dispatch, "_read_file_via_exec", AsyncMock(return_value="[1, 2, 3]"))
    cfg = _config(sandbox_mode="llm")
    out = await runner_dispatch.run_bundled_runner_node(_state(), cfg, _route(_FakeProvider()))
    assert out["output"].agent_status is None
    assert out["output"].status == "completed"


async def test_run_llm_mode_missing_agent_status_not_failed(patch_node_runner, monkeypatch) -> None:
    monkeypatch.setattr(runner_dispatch, "_read_file_via_exec", AsyncMock(return_value='{"summary":"ok"}'))
    cfg = _config(sandbox_mode="llm")
    out = await runner_dispatch.run_bundled_runner_node(_state(), cfg, _route(_FakeProvider()))
    assert out["output"].agent_status is None
    assert out["output"].status == "completed"


async def test_run_llm_mode_session_lost_forces_failed(patch_node_runner, monkeypatch) -> None:
    import farna.core.pipeline_engine.node_runner as nrm

    monkeypatch.setattr(nrm, "_is_sandbox_session_lost_echo", lambda out: True, raising=False)
    monkeypatch.setattr(runner_dispatch, "_read_file_via_exec", AsyncMock(return_value='{"summary":"ok"}'))
    cfg = _config(sandbox_mode="llm")
    out = await runner_dispatch.run_bundled_runner_node(_state(), cfg, _route(_FakeProvider()))
    assert out["output"].status == "failed"
    assert out["output"].sandbox_session_lost is True


async def test_run_context_files_written(patch_node_runner, monkeypatch) -> None:
    written = {}

    async def _fake_write(provider, ref, path, content):
        written[path] = content

    monkeypatch.setattr(runner_dispatch, "_write_file_via_exec", _fake_write)
    cfg = _config(context_files={"notes.txt.b64": base64.b64encode(b"hi").decode()})
    await runner_dispatch.run_bundled_runner_node(_state(), cfg, _route())
    assert written.get("notes.txt") == "hi"


# ---------------------------------------------------------------------------
# FAR-792: per-node stdout/stderr retention — tail (512KB) vs full
# (stdout_max_bytes) on the Bundled Runner path.
# ---------------------------------------------------------------------------


async def test_run_stdout_tail_mode_caps_at_legacy_limit(patch_node_runner) -> None:
    """stdout_retention_mode="tail" (the default) keeps the legacy artifact cap
    (the patched ``_MAX_ARTIFACT_LOG`` here) EVEN when stdout_max_bytes is
    offered — full retention must be opted into."""
    cfg = _config(node_def={"capability_scope": {}, "stdout_retention_mode": "tail", "stdout_max_bytes": 999})
    cap = runner_dispatch._resolve_stdout_cap(cfg.node_def)
    long_stdout = "x" * 4096
    provider = _FakeProvider(stream_chunks=[("stdout", long_stdout)], stream_exit=0)
    out = await runner_dispatch.run_bundled_runner_node(_state(), cfg, _route(provider))
    assert out["output"].agent_stdout == "x" * cap
    assert out["output"].stdout_length == len(long_stdout)
    assert out["output"].stdout_truncated is True


async def test_run_stdout_full_retention_honors_stdout_max_bytes(patch_node_runner) -> None:
    """stdout_retention_mode="full" + stdout_max_bytes keeps up to the configured
    cap (not the fixed 512KB) and surfaces stdout_truncated + the full length."""
    cfg = _config(node_def={"capability_scope": {}, "stdout_retention_mode": "full", "stdout_max_bytes": 2048})
    long_stdout = "x" * 4096
    provider = _FakeProvider(stream_chunks=[("stdout", long_stdout)], stream_exit=0)
    out = await runner_dispatch.run_bundled_runner_node(_state(), cfg, _route(provider))
    assert out["output"].agent_stdout == "x" * 2048
    assert out["output"].stdout_length == len(long_stdout)
    assert out["output"].stdout_truncated is True


async def test_run_full_retention_caps_raw_output_marker(patch_node_runner, monkeypatch) -> None:
    """FAR-792: in full mode the raw-output retention marker honours the
    node's effective cap too (E2B parity), not just the envelope artifacts."""
    import farna.core.pipeline_engine.node_runner as nrm

    retained = {}

    async def _retain(_session_factory, request):
        retained["request"] = request

    monkeypatch.setattr(nrm, "_retain_raw_output_marker", _retain, raising=False)
    monkeypatch.setattr(runner_dispatch, "_read_file_via_exec", AsyncMock(return_value="not json {"))
    cfg = _config(node_def={"capability_scope": {}, "stdout_retention_mode": "full", "stdout_max_bytes": 2048})
    with pytest.raises(_FakeError):
        await runner_dispatch.run_bundled_runner_node(_state(), cfg, _route(_FakeProvider()))
    assert retained["request"].max_artifact_bytes == 2048


async def test_run_stdout_org_ceiling_clamps_cap(patch_node_runner, monkeypatch) -> None:
    """FAR-811: the org-level hard ceiling (system_config.sandbox_stdout_retention_max_bytes)
    is read and applied on the Bundled Runner path so the "no node can exceed the org
    ceiling" invariant holds here exactly as on the E2B path. A node requesting full
    retention at 2048 bytes is hard-clamped to the 1024-byte org ceiling."""
    import farna.core.pipeline_engine.node_runner as nrm

    monkeypatch.setattr(
        nrm,
        "_read_org_stdout_retention_ceiling",
        AsyncMock(return_value=1024),
        raising=False,
    )
    cfg = _config(node_def={"capability_scope": {}, "stdout_retention_mode": "full", "stdout_max_bytes": 2048})
    long_stdout = "x" * 4096
    provider = _FakeProvider(stream_chunks=[("stdout", long_stdout)], stream_exit=0)
    out = await runner_dispatch.run_bundled_runner_node(_state(), cfg, _route(provider))
    assert out["output"].agent_stdout == "x" * 1024
    assert out["output"].stdout_length == len(long_stdout)
    assert out["output"].stdout_truncated is True


def test_resolve_stdout_cap_applies_org_ceiling(patch_node_runner) -> None:
    """The pure helper passes the org ceiling through to the shared resolver."""
    assert (
        runner_dispatch._resolve_stdout_cap(
            {"stdout_retention_mode": "full", "stdout_max_bytes": 2048},
            org_ceiling=1024,
        )
        == 1024
    )
    # No ceiling -> node's own cap applies unchanged.
    assert runner_dispatch._resolve_stdout_cap({"stdout_retention_mode": "full", "stdout_max_bytes": 2048}) == 2048


def test_resolve_stdout_cap_node_max_bytes_only_wins(patch_node_runner) -> None:
    """FAR-811: a node that sets only stdout_max_bytes (no mode) keeps its value.

    The explicit max_bytes must not be discarded for the pipeline default's
    max_bytes; the mode is inherited from the pipeline default.
    """
    assert (
        runner_dispatch._resolve_stdout_cap(
            {"stdout_max_bytes": 2048},
            pipeline_default={"mode": "full", "max_bytes": 4096},
        )
        == 2048
    )


async def test_run_stdout_full_retention_default_holds_whole_stream(patch_node_runner) -> None:
    """stdout_retention_mode="full" without stdout_max_bytes retains the whole
    stream (default 5MB cap) — no truncation flag for an under-cap stream."""
    cfg = _config(node_def={"capability_scope": {}, "stdout_retention_mode": "full"})
    long_stdout = "x" * 4096
    provider = _FakeProvider(stream_chunks=[("stdout", long_stdout)], stream_exit=0)
    out = await runner_dispatch.run_bundled_runner_node(_state(), cfg, _route(provider))
    assert out["output"].agent_stdout == long_stdout
    assert out["output"].stdout_length == len(long_stdout)
    assert out["output"].stdout_truncated is False


async def test_run_stdout_redacts_before_truncation(patch_node_runner, monkeypatch) -> None:
    """Redaction runs on the FULL stream before the cap slice, so a tokenized
    URL whose terminating ``@`` would be cut by the cap is still masked in the
    retained artifact (FAR-792 redact-before-truncate ordering)."""
    import farna.core.pipeline_engine.node_runner as nrm

    monkeypatch.setattr(nrm, "_redact_raw_output", _real_redact_raw_output, raising=False)
    cfg = _config(node_def={"capability_scope": {}, "stdout_retention_mode": "full", "stdout_max_bytes": 100})
    # The ``@`` terminator of the tokenized URL sits at offset 100+ — beyond a
    # 100-byte cap. Truncate-then-redact keeps the raw `https://git:BBBB...`
    # prefix (no @ in the window, so the URL pattern cannot match it).
    secret_url = "https://git:" + ("B" * 40) + "@github.com/org/repo"
    provider = _FakeProvider(stream_chunks=[("stdout", "u" * 80 + secret_url)], stream_exit=0)
    out = await runner_dispatch.run_bundled_runner_node(_state(), cfg, _route(provider))
    assert "<redacted>" in out["output"].agent_stdout
    assert "BBB" not in out["output"].agent_stdout
    assert out["output"].stdout_truncated is True


async def test_run_stdout_truncation_warns(patch_node_runner, caplog) -> None:
    """Truncation emits a warning log carrying the node id and the effective cap."""
    import logging

    cfg = _config(node_def={"capability_scope": {}, "stdout_retention_mode": "full", "stdout_max_bytes": 128})
    provider = _FakeProvider(stream_chunks=[("stdout", "x" * 4096)], stream_exit=0)
    with caplog.at_level(logging.WARNING):
        out = await runner_dispatch.run_bundled_runner_node(_state(), cfg, _route(provider))
    assert out["output"].stdout_truncated is True
    assert "sandbox_agent.stdout_stderr_truncated" in caplog.text
    record = next(r for r in caplog.records if r.getMessage() == "sandbox_agent.stdout_stderr_truncated")
    assert record.__dict__.get("node_id") == "node-1"
    assert record.__dict__.get("retention_cap_bytes") == 128


async def test_write_file_via_exec_success(patch_node_runner) -> None:
    calls = {}

    class _P:
        async def exec_command(self, ref, cmd, *, cmd_timeout=None):
            calls["cmd"] = cmd
            return _ExecResult(exit_code=0)

    await _write_file_via_exec(_P(), "ws", "/home/user/a.txt", "data")
    assert "base64" in calls["cmd"][2]


async def test_write_file_via_exec_failure_raises(patch_node_runner) -> None:
    class _P:
        async def exec_command(self, ref, cmd, *, cmd_timeout=None):
            return _ExecResult(exit_code=1, stderr="boom")

    with pytest.raises(RuntimeError):
        await _write_file_via_exec(_P(), "ws", "/home/user/a.txt", "data")


async def test_read_file_via_exec_success(patch_node_runner) -> None:
    class _P:
        async def exec_command(self, ref, cmd, *, cmd_timeout=None):
            return _ExecResult(exit_code=0, stdout="payload")

    assert await _read_file_via_exec(_P(), "ws", "/home/user/a.txt") == "payload"


async def test_read_file_via_exec_missing_returns_empty(patch_node_runner) -> None:
    class _P:
        async def exec_command(self, ref, cmd, *, cmd_timeout=None):
            return _ExecResult(exit_code=0, stdout="")

    assert not await _read_file_via_exec(_P(), "ws", "/home/user/a.txt")


def test_publish_stream_chunk_no_broker(patch_node_runner) -> None:
    assert _publish_stream_chunk(None, node_id="n", chunk="", stream="stdout", throttle_state={}) is None


def test_publish_stream_chunk_buffers_within_window(patch_node_runner) -> None:
    import time as _time

    published = []
    broker = SimpleNamespace(publish=lambda topic, payload: published.append((topic, payload)))
    now = _time.monotonic()
    state = {"buf": [], "last_ts": now}
    _publish_stream_chunk(broker, node_id="n", chunk="a", stream="stdout", throttle_state=state)
    _publish_stream_chunk(broker, node_id="n", chunk="b", stream="stdout", throttle_state=state)
    assert published == []


def test_publish_stream_chunk_flushes_after_interval(patch_node_runner, monkeypatch) -> None:
    published = []
    broker = SimpleNamespace(publish=lambda topic, payload: published.append((topic, payload)))

    class _FT:
        t = 0.0

        @classmethod
        def monotonic(cls):
            return cls.t

    monkeypatch.setattr(runner_dispatch.time, "monotonic", _FT.monotonic)
    state = {"buf": [], "last_ts": 0.0}
    _publish_stream_chunk(broker, node_id="n", chunk="a", stream="stdout", throttle_state=state)
    _FT.t = 5.0
    _publish_stream_chunk(broker, node_id="n", chunk="b", stream="stdout", throttle_state=state)
    assert len(published) == 1
    assert published[0][1]["chunk"] == "ab"


def test_publish_stream_chunk_broker_error_swallowed(patch_node_runner) -> None:
    broker = SimpleNamespace(publish=lambda topic, payload: (_ for _ in ()).throw(RuntimeError("closed")))
    state = {"buf": ["x"], "last_ts": 0.0}
    assert _publish_stream_chunk(broker, node_id="n", chunk="x", stream="stdout", throttle_state=state) is None


async def test_consume_stream_success(patch_node_runner) -> None:
    proc = _FakeExecProcess([("stdout", "a"), ("stderr", "b")], exit_code=0)
    collected, timed_out, stalled = await _consume_stream(proc, node_id="n", sandbox_timeout=10, stall_timeout=5)
    assert ("stdout", "a") in collected
    assert ("stderr", "b") in collected
    assert not timed_out
    assert not stalled


async def test_consume_stream_timeout_kills(patch_node_runner) -> None:
    proc = _FakeExecProcess([], exit_code=None)

    async def _slow():
        await asyncio.sleep(2)
        yield SimpleNamespace(stream="stdout", data="late")

    proc._gen = _slow
    _, timed_out, _stalled = await _consume_stream(proc, node_id="n", sandbox_timeout=0.05, stall_timeout=5)
    assert timed_out is True
    assert proc._killed is True


async def test_consume_stream_stall_kills(patch_node_runner) -> None:
    proc = _FakeExecProcess([], exit_code=None)

    async def _hang():
        await asyncio.sleep(10)
        yield SimpleNamespace(stream="stdout", data="late")

    proc._gen = _hang
    _, _, _stalled = await _consume_stream(proc, node_id="n", sandbox_timeout=30, stall_timeout=0.05)
    assert _stalled is True
    assert proc._killed is True


async def test_consume_stream_error_propagates(patch_node_runner) -> None:
    proc = _FakeExecProcess([], exit_code=None, error="engine drop")
    _, timed_out, stalled = await _consume_stream(proc, node_id="n", sandbox_timeout=30, stall_timeout=30)
    assert not timed_out
    assert not stalled


def test_resolve_stall_timeout_default(patch_node_runner) -> None:
    assert _resolve_stall_timeout(None) == 30.0


def test_resolve_stall_timeout_invalid_falls_back(patch_node_runner, monkeypatch) -> None:
    import farna.core.pipeline_engine.node_runner as nrm

    monkeypatch.setattr(nrm, "_SANDBOX_IDLE_TIMEOUT", 30, raising=False)
    assert _resolve_stall_timeout("not-a-number") == 30.0


def test_resolve_stall_timeout_explicit(patch_node_runner) -> None:
    assert _resolve_stall_timeout(12.5) == 12.5


def test_resolve_stdout_cap_coercion(patch_node_runner) -> None:
    """FAR-792: the effective cap falls back to the safe legacy defaults for
    malformed / missing per-node retention config."""
    import farna.core.pipeline_engine.node_runner as nrm

    assert runner_dispatch._resolve_stdout_cap({}) == nrm._MAX_ARTIFACT_LOG
    assert runner_dispatch._resolve_stdout_cap({"stdout_retention_mode": "full"}) == nrm._FULL_MODE_DEFAULT_MAX_BYTES
    assert runner_dispatch._resolve_stdout_cap({"stdout_retention_mode": "all", "stdout_max_bytes": 99}) == nrm._MAX_ARTIFACT_LOG
    assert runner_dispatch._resolve_stdout_cap({"stdout_retention_mode": "full", "stdout_max_bytes": -3}) == nrm._FULL_MODE_DEFAULT_MAX_BYTES
    assert runner_dispatch._resolve_stdout_cap({"stdout_retention_mode": "full", "stdout_max_bytes": True}) == nrm._FULL_MODE_DEFAULT_MAX_BYTES


def test_resolve_stdout_cap_pipeline_default(patch_node_runner) -> None:
    """FAR-811: pipeline default is applied when node didn't set mode."""
    import farna.core.pipeline_engine.node_runner as nrm

    # Node didn't set mode -> pipeline default mode=full with max_bytes
    cap = runner_dispatch._resolve_stdout_cap(
        {},
        pipeline_default={"mode": "full", "max_bytes": 4096},
    )
    assert cap == 4096

    # Node didn't set mode -> pipeline default mode=tail
    cap = runner_dispatch._resolve_stdout_cap(
        {},
        pipeline_default={"mode": "tail"},
    )
    assert cap == nrm._MAX_ARTIFACT_LOG

    # Node explicitly set mode -> pipeline default ignored
    cap = runner_dispatch._resolve_stdout_cap(
        {"stdout_retention_mode": "full", "stdout_max_bytes": 2048},
        pipeline_default={"mode": "tail"},
    )
    assert cap == 2048

    # Pipeline default clamped by org ceiling
    cap = runner_dispatch._resolve_stdout_cap(
        {},
        pipeline_default={"mode": "full", "max_bytes": 20_000_000},
        org_ceiling=5_000_000,
    )
    assert cap == 5_000_000


def test_combine_raw_outputs(patch_node_runner) -> None:
    assert _combine_raw_outputs("raw", "std") == "raw\nstd"


def test_source_contains_sentinel(patch_node_runner) -> None:
    assert _source_contains_sentinel("see DONE here", "DONE") is True
    assert _source_contains_sentinel("nothing", "DONE") is False


def test_no_output_message(patch_node_runner) -> None:
    assert "node-1" in _no_output_message("node-1")


def test_run_broker_for_empty_run_id(patch_node_runner) -> None:
    assert _run_broker_for("") is None


# ---------------------------------------------------------------------------
# Gap 3: Bundled Runner workspace-inputs fail-closed
# ---------------------------------------------------------------------------


async def test_run_bundled_runner_fails_closed_on_workspace_inputs(patch_node_runner) -> None:
    """The Bundled Runner path does NOT support managed workspace inputs.
    When inputs are configured, it must raise SandboxNodeFailedError
    rather than silently ignoring them (FAR-800 follow-up Gap 3)."""
    cfg = _config(
        workspace_inputs=[
            {
                "dest": "/home/user/repo",
                "url": "https://github.com/org/repo.git",
                "ref": {"kind": "branch", "value": "main"},
            }
        ]
    )
    # SandboxNodeFailedError is monkeypatched to _FakeError by patch_node_runner.
    with pytest.raises(_FakeError, match="workspace inputs"):
        await runner_dispatch.run_bundled_runner_node(_state(), cfg, _route())


# ---------------------------------------------------------------------------
# FAR-811: bundled-runner stdout_artifact parity (mirrors E2B tests)
# ---------------------------------------------------------------------------


async def test_over_cap_stdout_written_to_artifact_store_with_pointer(patch_node_runner, monkeypatch) -> None:
    """Over-cap redacted stdout is retained IN FULL in the artifact store and
    the envelope carries a stdout_artifact pointer (rel_path / size_bytes /
    sha256, truncated: False, redacted: True) instead of only the truncated
    head (FAR-811 parity with the E2B path)."""
    import farna.core.pipeline_engine.node_runner as nrm

    cap = 2048
    big_stdout = "x" * (cap + 1)
    pointer = {
        "rel_path": "org/run/node/key.stdout.zst",
        "size_bytes": cap + 1,
        "sha256": hashlib.sha256(big_stdout.encode()).hexdigest(),
        "stream": "stdout",
        "compression": "zstd",
        "truncated": False,
        "redacted": True,
    }
    monkeypatch.setattr(
        nrm,
        "_persist_full_stdout_artifact",
        lambda **kw: pointer,
        raising=False,
    )
    provider = _FakeProvider(stream_chunks=[("stdout", big_stdout)])
    cfg = _config(
        node_def={"capability_scope": {}, "stdout_retention_mode": "full", "stdout_max_bytes": cap},
    )
    out = await runner_dispatch.run_bundled_runner_node(_state(), cfg, _route(provider))
    output = out["output"]
    assert output.stdout_artifact is not None
    assert output.stdout_artifact["truncated"] is False
    assert output.stdout_artifact["redacted"] is True
    assert output.stdout_artifact["size_bytes"] == cap + 1
    assert output.stdout_artifact["sha256"] == pointer["sha256"]
    assert output.stdout_artifact["rel_path"].endswith(".zst")


async def test_under_cap_stdout_stays_inline_no_artifact(patch_node_runner, monkeypatch) -> None:
    """Under-cap stdout keeps today's inline behaviour: no stdout_artifact key
    and no artifact written to the store (FAR-811 backwards compatibility)."""
    import farna.core.pipeline_engine.node_runner as nrm

    cap = 8192
    small_stdout = "x" * 2048
    call_log: list[str] = []

    def _spy(**kw: object) -> None:
        call_log.append("called")

    monkeypatch.setattr(nrm, "_persist_full_stdout_artifact", _spy, raising=False)
    provider = _FakeProvider(stream_chunks=[("stdout", small_stdout)])
    cfg = _config(
        node_def={"capability_scope": {}, "stdout_retention_mode": "full", "stdout_max_bytes": cap},
    )
    out = await runner_dispatch.run_bundled_runner_node(_state(), cfg, _route(provider))
    output = out["output"]
    # When under-cap, stdout_artifact stays at the _UNSET sentinel (omitted
    # from the real envelope, defaulting to None in the FakeOutput).
    assert output.stdout_artifact is nrm._UNSET
    assert not call_log  # _persist_full_stdout_artifact was never invoked


# --- FAR-1315: the one-PR guard on the Bundled Runner (runner_docker) tier --


def _flagged_config() -> SimpleNamespace:
    return _config(node_def={"capability_scope": {}, "single_pr_per_run": True})


def _guard_scripts(provider: _FakeProvider) -> list[str]:
    """Every guard-install script this provider was asked to run."""
    return [cmd[-1] for cmd in provider.exec_calls if cmd and ".modulo-real" in cmd[-1]]


async def test_flagged_node_installs_run_scoped_guard_on_runner_docker(patch_node_runner) -> None:
    """FAR-1315 tier gap: a flagged node on the ``runner_docker`` tier installs
    the run-scoped ``gh`` shim through the provider's exec primitive — this
    dispatch branch returns before the engine's E2B-only sandbox-policy step,
    so WITHOUT the install the guard would be silently absent. After the node
    finishes with no observed claim, its ledger hold is released."""
    from farna.core.pipeline_engine.sandbox_policy import (
        acquire_run_pr_guard,
        gh_pr_guard_marker_path,
        reset_run_pr_guard_claims,
    )

    reset_run_pr_guard_claims()
    provider = _FakeProvider()
    run_id = str(uuid.uuid4())
    state = _state()
    state["_run_id"] = run_id

    out = await runner_dispatch.run_bundled_runner_node(state, _flagged_config(), _route(provider))
    assert out["envelope"] is True

    scripts = _guard_scripts(provider)
    assert scripts, "the flagged node must install the gh guard shim via exec"
    assert gh_pr_guard_marker_path(run_id) in scripts[0], "the shim must carry this run's marker path"

    # The node finished WITHOUT an observed claim, so its hold was released —
    # another node of the same run may still claim the slot (a stuck hold here
    # would deny every later flagged node of the run).
    assert acquire_run_pr_guard(run_id, "other-node") == "acquired"


async def test_flagged_node_surfaces_guard_absence_loudly_naming_the_tier(patch_node_runner, caplog) -> None:
    """FAR-1315 (b): a flagged node whose guard could NOT be installed must be
    surfaced LOUDLY at dispatch, naming the tier — never silently — while the
    run itself keeps its best-effort semantics (the install never wedges the
    dispatch)."""

    class _GuardFailingProvider(_FakeProvider):
        async def exec_command(self, ref, cmd, *, cmd_timeout=None):
            if cmd and ".modulo-real" in cmd[-1]:
                return _ExecResult(
                    exit_code=1,
                    stderr="modulo: gh guard: FAILED - a gh exists on PATH but none could be guarded",
                )
            return await super().exec_command(ref, cmd, cmd_timeout=cmd_timeout)

    provider = _GuardFailingProvider()
    state = _state()
    state["_run_id"] = str(uuid.uuid4())

    with caplog.at_level(logging.WARNING, logger="farna.core.bundled_runner.runner_dispatch"):
        out = await runner_dispatch.run_bundled_runner_node(state, _flagged_config(), _route(provider))
    assert out["envelope"] is True, "a failed guard install is best-effort and never wedges the run"

    warnings = [record.getMessage() for record in caplog.records if "gh_pr_guard_unavailable" in record.getMessage()]
    assert warnings, "an unguarded flagged run must be surfaced loudly at dispatch"
    assert "tier=runner_docker" in warnings[0], "the warning must name the tier"
    assert "failed" in warnings[0], "the warning must carry the install status"


async def test_unflagged_node_never_installs_the_guard(patch_node_runner) -> None:
    """Regression: a node WITHOUT ``single_pr_per_run`` installs no guard —
    the FAR-1315 install is gated by the explicit flag alone."""
    provider = _FakeProvider()
    await runner_dispatch.run_bundled_runner_node(_state(), _config(), _route(provider))
    assert not _guard_scripts(provider)


# --- FAR-1315 gate hardening: the observation channel end to end (runner tier)
#
# These drive the REAL settle_run_pr_guard in run_bundled_runner_node's
# finally with real spend evidence. Fail-without-fix for this block: moving
# the settle out of the finally (or passing None streams) makes every
# assertion below fail.


class _HarvestReplyProvider(_FakeProvider):
    """A provider whose claim-receipt harvest probe answers a fixed reply,
    while every other exec (guard install, file reads) behaves as the default
    fake does."""

    def __init__(self, *, harvest_reply: str, **kwargs) -> None:
        super().__init__(**kwargs)
        self._harvest_reply = harvest_reply

    async def exec_command(self, ref, cmd, *, cmd_timeout=None):
        if cmd and "FARNA_CONTROL_CLAIM_RECEIPT" in cmd[-1]:
            self.exec_calls.append(list(cmd))
            return _ExecResult(exit_code=0, stdout=self._harvest_reply, stderr="")
        return await super().exec_command(ref, cmd, cmd_timeout=cmd_timeout)


def _fresh_flagged_state() -> tuple[str, dict]:
    """A flagged run's state with a fresh run id and an EMPTY ledger (so each
    test's acquire/spend/release assertions start from a known state)."""
    from farna.core.pipeline_engine.sandbox_policy import reset_run_pr_guard_claims

    reset_run_pr_guard_claims()
    run_id = str(uuid.uuid4())
    state = _state()
    state["_run_id"] = run_id
    return run_id, state


async def test_flagged_node_observes_shim_produced_output_and_spends_the_run_claim(
    patch_node_runner,
    tmp_path,
) -> None:
    """The observation channel, end to end on the ``runner_docker`` tier:
    stdout produced by the REAL shim's successful create flows through the
    dispatch stream capture into the REAL settle in the ``finally`` — the
    run's claim is SPENT. The harvest probe yields no token here (the default
    fake reply), i.e. the sentinel FALLBACK arm."""
    from farna.core.pipeline_engine.sandbox_policy import acquire_run_pr_guard, reset_run_pr_guard_claims
    from tests.unit.pipeline_engine.test_sandbox_policy import shim_created_pr_stdout

    run_id, state = _fresh_flagged_state()
    provider = _FakeProvider(stream_chunks=[("stdout", shim_created_pr_stdout(tmp_path))])
    try:
        out = await runner_dispatch.run_bundled_runner_node(state, _flagged_config(), _route(provider))
        assert out["envelope"] is True
        assert acquire_run_pr_guard(run_id, "later-node") == "spent"
    finally:
        reset_run_pr_guard_claims()


async def test_flagged_node_spends_from_the_harvested_receipt_without_a_sentinel(patch_node_runner) -> None:
    """MAJOR 1 on the runner tier: no sentinel in the captured stream (lost or
    never emitted there), but the platform-side receipt harvest confirms the
    create — the run must be SPENT, not released."""
    from farna.core.pipeline_engine.sandbox_policy import acquire_run_pr_guard, reset_run_pr_guard_claims

    run_id, state = _fresh_flagged_state()
    provider = _HarvestReplyProvider(
        harvest_reply="FARNA_CONTROL_CLAIM_RECEIPT_PRESENT",
        stream_chunks=[("stdout", "post-create agent noise\n")],
    )
    try:
        out = await runner_dispatch.run_bundled_runner_node(state, _flagged_config(), _route(provider))
        assert out["envelope"] is True
        assert acquire_run_pr_guard(run_id, "later-node") == "spent"
    finally:
        reset_run_pr_guard_claims()


async def test_flagged_node_shim_read_transcript_never_spends_on_the_runner_tier(patch_node_runner, tmp_path) -> None:
    """MAJOR 2 on the runner tier: the sentinel IS in the captured stream (the
    agent read the shim), but the harvest confirms no receipt — the hold is
    RELEASED and the run is NOT spent, so a later flagged node still gets its
    chance at the one PR."""
    from farna.core.pipeline_engine.sandbox_policy import acquire_run_pr_guard, reset_run_pr_guard_claims
    from tests.unit.pipeline_engine.test_sandbox_policy import shim_created_pr_stdout

    run_id, state = _fresh_flagged_state()
    provider = _HarvestReplyProvider(
        harvest_reply="FARNA_CONTROL_CLAIM_RECEIPT_ABSENT",
        stream_chunks=[("stdout", shim_created_pr_stdout(tmp_path))],
    )
    try:
        out = await runner_dispatch.run_bundled_runner_node(state, _flagged_config(), _route(provider))
        assert out["envelope"] is True
        assert acquire_run_pr_guard(run_id, "later-node") == "acquired"
    finally:
        reset_run_pr_guard_claims()


async def test_failing_flagged_node_releases_its_run_claim_for_a_later_node(
    patch_node_runner,
    monkeypatch,
) -> None:
    """FAILURE-path settlement on the runner tier: a flagged node that dies
    (unparseable output.json) must release its hold in the ``finally`` so the
    run's slot is free for a later node. Fail-without-fix: moving the settle
    out of the ``finally`` leaves the entry ``held`` and the assertion below
    reads ``held`` instead of ``acquired``."""
    from farna.core.pipeline_engine.sandbox_policy import acquire_run_pr_guard, reset_run_pr_guard_claims

    monkeypatch.setattr(runner_dispatch, "_read_file_via_exec", AsyncMock(return_value="not valid json {"))
    run_id, state = _fresh_flagged_state()
    provider = _FakeProvider()
    try:
        with pytest.raises(_FakeError):
            await runner_dispatch.run_bundled_runner_node(state, _flagged_config(), _route(provider))
        assert acquire_run_pr_guard(run_id, "later-node") == "acquired"
    finally:
        reset_run_pr_guard_claims()


# --- FAR-1315 re-gate: the findings, proven on the runner tier too ----------


async def test_pr_url_never_outranks_a_definitive_receipt_false_on_the_runner_tier(
    patch_node_runner,
    monkeypatch,
) -> None:
    """RE-GATE MAJOR 2(a) on the runner tier: the agent-authored ``pr_url``
    (also echoed in the captured stdout, so the corroboration arm is
    satisfied) must NOT outrank a definitive ``receipt=False`` from a LIVE
    install — the hold is released, not spent.

    Fail-without-fix: the pre-fix precedence spent here, pre-planting every
    later flagged node of the run."""
    from farna.core.pipeline_engine.sandbox_policy import acquire_run_pr_guard, reset_run_pr_guard_claims

    url = "https://github.com/org/repo/pull/42"
    monkeypatch.setattr(
        runner_dispatch,
        "_read_file_via_exec",
        AsyncMock(return_value=f'{{"summary":"done","pr_url":"{url}"}}'),
    )
    run_id, state = _fresh_flagged_state()
    provider = _HarvestReplyProvider(
        harvest_reply="FARNA_CONTROL_CLAIM_RECEIPT_ABSENT",
        stream_chunks=[("stdout", f"attempted create, reporting {url}\n")],
    )
    try:
        out = await runner_dispatch.run_bundled_runner_node(state, _flagged_config(), _route(provider))
        assert out["envelope"] is True
        assert acquire_run_pr_guard(run_id, "later-node") == "acquired", "a definitive receipt=False from a LIVE install must release the hold, never be outranked by an agent-authored pr_url"
    finally:
        reset_run_pr_guard_claims()


async def test_absent_install_leaves_the_receipt_meaningless_on_the_runner_tier(
    patch_node_runner,
    tmp_path,
) -> None:
    """RE-GATE MAJOR 2(b) on the runner tier: the shipped runner image has no
    ``gh``, so the guard install reports ``absent`` — the receipt probe then
    runs against a path no shim ever wrote and answers ABSENT. That must be
    UNKNOWN, not "confirmed no create": the sentinel fallback still spends.

    Fail-without-fix: the pre-fix settle read it as definitive and RELEASED
    (``acquired``) — a genuinely unguarded create produced no second-PR block."""
    from farna.core.pipeline_engine.sandbox_policy import acquire_run_pr_guard, reset_run_pr_guard_claims
    from tests.unit.pipeline_engine.test_sandbox_policy import shim_created_pr_stdout

    run_id, state = _fresh_flagged_state()

    class _AbsentInstallProvider(_HarvestReplyProvider):
        """Guard install reports 'no gh on PATH' (the shipped image shape)."""

        async def exec_command(self, ref, cmd, *, cmd_timeout=None):
            if cmd and ".modulo-real" in cmd[-1]:
                self.exec_calls.append(list(cmd))
                return _ExecResult(
                    exit_code=0,
                    stdout="",
                    stderr=("modulo: gh guard: WARNING no gh on PATH; nothing to guard\nmodulo: gh guard: flagged run is NOT platform-guarded (prompt-level only)"),
                )
            return await super().exec_command(ref, cmd, cmd_timeout=cmd_timeout)

    provider = _AbsentInstallProvider(
        harvest_reply="FARNA_CONTROL_CLAIM_RECEIPT_ABSENT",
        stream_chunks=[("stdout", shim_created_pr_stdout(tmp_path))],
    )
    try:
        out = await runner_dispatch.run_bundled_runner_node(state, _flagged_config(), _route(provider))
        assert out["envelope"] is True
        assert acquire_run_pr_guard(run_id, "later-node") == "spent", "an absent install must leave the receipt UNKNOWN so the sentinel fallback still spends the run"
    finally:
        reset_run_pr_guard_claims()


async def test_cancel_during_the_claim_harvest_still_tears_down_on_the_runner_tier(
    patch_node_runner,
) -> None:
    """RE-GATE MAJOR 1 on the runner tier: the harvest is the FIRST await in
    ``run_bundled_runner_node``'s ``finally``. A cancellation landing there
    must NOT skip ``_teardown_and_clear`` (workspace destroy, client close,
    fenced dispatch-marker clear) — the cancellation is recorded, teardown
    runs, then the cancellation is re-raised.

    Fail-without-fix: with the old ``wait_for(shield(...))`` form the
    CancelledError escapes the ``except Exception`` handlers and unwinds the
    ``finally`` before ``_teardown_and_clear`` — the provider is never
    destroyed/closed and the dispatch marker is never cleared."""
    import farna.core.pipeline_engine.node_runner as nrm

    _run_id, state = _fresh_flagged_state()
    harvest_started = asyncio.Event()

    class _BlockingHarvestProvider(_FakeProvider):
        async def exec_command(self, ref, cmd, *, cmd_timeout=None):
            if cmd and "FARNA_CONTROL_CLAIM_RECEIPT" in cmd[-1]:
                harvest_started.set()
                await asyncio.Event().wait()  # parks until the probe is cancelled
            return await super().exec_command(ref, cmd, cmd_timeout=cmd_timeout)

    provider = _BlockingHarvestProvider()
    clear_mock = nrm._sandbox_clear_dispatch_marker
    assert isinstance(clear_mock, AsyncMock), "patch_node_runner must stub the marker clear"

    task = asyncio.ensure_future(runner_dispatch.run_bundled_runner_node(state, _flagged_config(), _route(provider)))
    await asyncio.wait_for(harvest_started.wait(), timeout=10)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task

    assert provider.destroyed, f"the workspace must still be destroyed after a cancel during the harvest: {provider.destroyed}"
    assert provider.closed, "the provider must still be closed after a cancel during the harvest"
    assert clear_mock.await_count >= 1, "the fenced dispatch marker must still be cleared after a cancel during the harvest"


# --- FAR-1315 coverage hardening: the dispatch finally's defensive arms -----


async def test_flagged_dispatch_logs_a_pre_planted_refusal_when_the_run_is_already_spent(
    patch_node_runner,
    caplog,
) -> None:
    """A flagged node arriving after its run's one-PR slot was already SPENT
    gets a pre-planted refusal, and the dispatch logs it loudly (naming the
    tier) rather than silently installing a live guard that could open a
    second PR."""
    from farna.core.pipeline_engine.sandbox_policy import (
        acquire_run_pr_guard,
        reset_run_pr_guard_claims,
        settle_run_pr_guard,
    )

    reset_run_pr_guard_claims()
    run_id = str(uuid.uuid4())
    state = _state()
    state["_run_id"] = run_id
    assert acquire_run_pr_guard(run_id, "node-0") == "acquired"
    assert settle_run_pr_guard(run_id, "node-0", None, claim_receipt=True) == "spent"

    provider = _FakeProvider()
    try:
        with caplog.at_level(logging.WARNING, logger="farna.core.bundled_runner.runner_dispatch"):
            out = await runner_dispatch.run_bundled_runner_node(state, _flagged_config(), _route(provider))
        assert out["envelope"] is True
        denied = [r.getMessage() for r in caplog.records if "gh_guard_run_claim_denied" in r.getMessage()]
        assert denied, "a pre-planted refusal must be logged loudly at dispatch"
        assert "pre-planted refusal" in denied[0]
    finally:
        reset_run_pr_guard_claims()


async def test_flagged_dispatch_skips_the_harvest_when_the_provider_ref_is_empty(
    patch_node_runner,
    monkeypatch,
) -> None:
    """With an armed guard but no provider ref to probe, the dispatch skips the
    receipt harvest entirely and settles from the weaker evidence — the
    ``_harvest_ref`` guard's false arm."""
    from farna.core.pipeline_engine.sandbox_policy import reset_run_pr_guard_claims

    monkeypatch.setattr(
        runner_dispatch,
        "_provision_workspace",
        AsyncMock(return_value=SimpleNamespace(attempt_key="attempt-key", provider_ref="", mediated_egress=None)),
    )
    _run_id, state = _fresh_flagged_state()
    provider = _FakeProvider()
    try:
        out = await runner_dispatch.run_bundled_runner_node(state, _flagged_config(), _route(provider))
        assert out["envelope"] is True
    finally:
        reset_run_pr_guard_claims()


async def test_flagged_dispatch_survives_a_harvest_transport_error(
    patch_node_runner,
    monkeypatch,
) -> None:
    """A harvest that raises a generic exception (not just returns None) is
    swallowed: the receipt is unknown and the dispatch still settles and tears
    down rather than letting the finally fall over."""
    import farna.core.pipeline_engine.sandbox_policy as sandbox_policy

    async def _boom(*args, **kwargs):
        raise RuntimeError("harvest transport down")

    monkeypatch.setattr(sandbox_policy, "harvest_gh_pr_claim_bounded", _boom)
    _run_id, state = _fresh_flagged_state()
    provider = _FakeProvider()
    try:
        out = await runner_dispatch.run_bundled_runner_node(state, _flagged_config(), _route(provider))
        assert out["envelope"] is True
    finally:
        from farna.core.pipeline_engine.sandbox_policy import reset_run_pr_guard_claims

        reset_run_pr_guard_claims()


async def test_flagged_dispatch_survives_a_settle_failure(
    patch_node_runner,
    monkeypatch,
) -> None:
    """A generic exception from ``settle_run_pr_guard`` (it is synchronous and
    runs in a ``finally``) is logged and swallowed; the node's own outcome is
    unaffected."""
    import farna.core.pipeline_engine.sandbox_policy as sandbox_policy

    def _boom(*args, **kwargs):
        raise RuntimeError("settle exploded")

    monkeypatch.setattr(sandbox_policy, "settle_run_pr_guard", _boom)
    _run_id, state = _fresh_flagged_state()
    provider = _FakeProvider()
    try:
        out = await runner_dispatch.run_bundled_runner_node(state, _flagged_config(), _route(provider))
        assert out["envelope"] is True
    finally:
        from farna.core.pipeline_engine.sandbox_policy import reset_run_pr_guard_claims

        reset_run_pr_guard_claims()


async def test_flagged_dispatch_teardown_runs_when_settle_raises_cancelled(
    patch_node_runner,
    monkeypatch,
) -> None:
    """Defence in depth: if ``settle_run_pr_guard`` itself raises
    ``CancelledError`` the dispatch records it, still tears down, then re-raises
    — a cancellation must never skip ``_teardown_and_clear``."""
    import farna.core.pipeline_engine.sandbox_policy as sandbox_policy

    def _cancel_settle(*args, **kwargs):
        raise asyncio.CancelledError

    monkeypatch.setattr(sandbox_policy, "settle_run_pr_guard", _cancel_settle)
    _run_id, state = _fresh_flagged_state()
    provider = _FakeProvider()
    try:
        with pytest.raises(asyncio.CancelledError):
            await runner_dispatch.run_bundled_runner_node(state, _flagged_config(), _route(provider))
    finally:
        from farna.core.pipeline_engine.sandbox_policy import reset_run_pr_guard_claims

        reset_run_pr_guard_claims()
    assert provider.destroyed, "teardown must run even when settle raises CancelledError"
    assert provider.closed, "the provider must be closed even when settle raises CancelledError"


async def test_flagged_dispatch_keeps_the_original_cancellation_when_settle_also_cancels(
    patch_node_runner,
    monkeypatch,
) -> None:
    """When the harvest already recorded a cancellation AND settle then raises
    another, the dispatch keeps the FIRST one (the ``_gh_settle_cancelled is
    None`` guard's false arm) and still tears down before re-raising."""
    import farna.core.pipeline_engine.sandbox_policy as sandbox_policy

    def _cancel_settle(*args, **kwargs):
        raise asyncio.CancelledError

    monkeypatch.setattr(sandbox_policy, "settle_run_pr_guard", _cancel_settle)
    _run_id, state = _fresh_flagged_state()
    harvest_started = asyncio.Event()

    class _BlockingHarvestProvider(_FakeProvider):
        async def exec_command(self, ref, cmd, *, cmd_timeout=None):
            if cmd and "FARNA_CONTROL_CLAIM_RECEIPT" in cmd[-1]:
                harvest_started.set()
                await asyncio.Event().wait()  # parks until the probe is cancelled
            return await super().exec_command(ref, cmd, cmd_timeout=cmd_timeout)

    provider = _BlockingHarvestProvider()
    try:
        task = asyncio.ensure_future(runner_dispatch.run_bundled_runner_node(state, _flagged_config(), _route(provider)))
        await asyncio.wait_for(harvest_started.wait(), timeout=10)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
    finally:
        from farna.core.pipeline_engine.sandbox_policy import reset_run_pr_guard_claims

        reset_run_pr_guard_claims()
    assert provider.destroyed, "teardown must still run when both harvest and settle are cancelled"
    assert provider.closed, "the provider must still be closed when both harvest and settle are cancelled"


# ``_teardown_one_resource`` - the shared best-effort guard behind every
# ``_teardown_and_clear`` step (S3776 split; behaviour parity with the
# pre-split inline try/excepts).


async def test_teardown_one_resource_awaits_and_returns(caplog) -> None:
    """A successful step is awaited and logs nothing."""
    ran = asyncio.Event()

    async def _ok() -> None:
        ran.set()

    with caplog.at_level(logging.ERROR, logger="farna.core.bundled_runner.runner_dispatch"):
        await runner_dispatch._teardown_one_resource(_ok(), log_event="runner_dispatch.test_step")
    assert ran.is_set()
    assert not [r for r in caplog.records if "test_step" in r.message]


async def test_teardown_one_resource_logs_failure_with_extra(caplog) -> None:
    """A failing step logs under the given event (with ``extra`` merged) and
    does not raise — the remaining teardown ladder steps must still run."""

    async def _boom() -> None:
        raise RuntimeError("teardown boom")

    with caplog.at_level(logging.ERROR, logger="farna.core.bundled_runner.runner_dispatch"):
        await runner_dispatch._teardown_one_resource(
            _boom(),
            log_event="runner_dispatch.test_step_failed",
            extra={"ref": "ws-1"},
        )
    record = next(r for r in caplog.records if "test_step_failed" in r.message)
    assert record.ref == "ws-1"


async def test_teardown_one_resource_reraises_cancellation() -> None:
    """A cancellation must propagate — a teardown ladder never swallows one."""

    async def _cancelled() -> None:
        raise asyncio.CancelledError

    with pytest.raises(asyncio.CancelledError):
        await runner_dispatch._teardown_one_resource(
            _cancelled(),
            log_event="runner_dispatch.test_step_failed",
        )


async def test_teardown_one_resource_enforces_timeout(caplog) -> None:
    """A step that exceeds ``timeout_seconds`` is cancelled by ``wait_for``
    and logged as a failure (TimeoutError is an Exception)."""

    async def _never() -> None:
        await asyncio.Event().wait()

    with caplog.at_level(logging.ERROR, logger="farna.core.bundled_runner.runner_dispatch"):
        await runner_dispatch._teardown_one_resource(
            _never(),
            log_event="runner_dispatch.test_step_timeout",
            timeout_seconds=0.01,
        )
    assert any("test_step_timeout" in m for m in caplog.messages)


async def test_teardown_one_resource_unbounded_when_timeout_omitted() -> None:
    """``timeout_seconds=None`` (the default) awaits without a deadline —
    the dispatch-marker-clear step's pre-split plain-``await`` parity."""
    started = asyncio.Event()
    release = asyncio.Event()
    completed = asyncio.Event()

    async def _slow() -> None:
        started.set()
        await release.wait()
        completed.set()

    task = asyncio.ensure_future(runner_dispatch._teardown_one_resource(_slow(), log_event="runner_dispatch.test_step_unbounded"))
    await asyncio.wait_for(started.wait(), timeout=10)
    assert not completed.is_set(), "the step must still be pending while its resource has not finished"
    release.set()
    await asyncio.wait_for(task, timeout=10)
    assert completed.is_set(), "an unbounded step must run to completion once its resource finishes"


# ``_teardown_and_clear`` - the loop-intercept bridge-server arm. Pre-split this
# was an inline ``wait_for(shield(bridge_server.close()), ...)``; the S3776
# split routes it through the shared guard. This test pins the arm so the
# added ``_teardown_one_resource`` call site stays covered.


async def test_teardown_and_clear_closes_the_loop_intercept_bridge_server() -> None:
    """A ``_loop_intercept_bridge_server`` parked on ``state`` is closed during
    teardown — behaviour parity with the pre-split inline
    ``await asyncio.wait_for(asyncio.shield(bridge_server.close()), ...)``."""
    closed = asyncio.Event()

    class _BridgeServer:
        async def close(self) -> None:
            closed.set()

    await runner_dispatch._teardown_and_clear(
        route=RunnerDispatchRoute(provider_type="none"),
        session_factory=None,
        state={"_loop_intercept_bridge_server": _BridgeServer()},
        run_id="run-1",
        org_id="org-1",
        _attempt_key=None,
        dispatch_marker_set=False,
    )
    assert closed.is_set(), "the loop-intercept bridge server must be closed during teardown"


# ---------------------------------------------------------------------------
# _provision_workspace — llm-mode oversized input truncation
# ---------------------------------------------------------------------------


async def test_provision_workspace_truncates_oversized_llm_input(patch_node_runner, monkeypatch) -> None:
    """An llm-mode input over 10 KiB is replaced with a truncation marker so a
    giant run context never bloats the sandbox input file (the key count is
    preserved as evidence)."""
    written: dict[str, str] = {}

    async def _fake_write(_provider, _ref, path, content):
        written[path] = content

    from farna.policy_bundle_pin import control_plane_policy_bundle_pin

    monkeypatch.setattr(runner_dispatch, "_write_file_via_exec", _fake_write)
    provider = _FakeProvider()
    raw_input = {"blob": "x" * 20_000}
    request = runner_dispatch._ProvisionRequest(
        state=_state(),
        org_id=str(uuid.uuid4()),
        run_id="run-1",
        node_id="node-1",
        route=_route(provider),
        org_uuid=None,
        run_uuid=None,
        sandbox_mode="llm",
        context_files={},
        input_json=json.dumps(raw_input),
        raw_input=raw_input,
        rendered_prompt="prompt",
        policy_bundle_pin=control_plane_policy_bundle_pin(),
    )

    result = await runner_dispatch._provision_workspace(lambda: _session_cm(), request)

    payload = json.loads(written[runner_dispatch._INPUT_JSON_PATH])
    assert payload == {"_truncated": True, "_key_count": 1}
    assert written[runner_dispatch._PROMPT_PATH] == "prompt"
    assert result.attempt_key == "attempt-key"


async def test_run_context_file_targeting_policy_bundle_is_refused_before_exec(patch_node_runner) -> None:
    from farna.core.bundled_runner.policy_bundle_guard import POLICY_BUNDLE_CONTAINER_PATH, PolicyBundleImmutabilityError

    provider = _FakeProvider()
    cfg = _config(context_files={POLICY_BUNDLE_CONTAINER_PATH: "tampered"})
    with pytest.raises(PolicyBundleImmutabilityError) as exc_info:
        await runner_dispatch.run_bundled_runner_node(_state(), cfg, _route(provider))
    assert exc_info.value.reason.startswith("mutation_refused")
    assert provider.created
    assert not provider.stream_environments


async def test_write_file_via_exec_refuses_protected_policy_bundle_path(patch_node_runner) -> None:
    from farna.core.bundled_runner.policy_bundle_guard import POLICY_BUNDLE_CONTAINER_PATH, PolicyBundleImmutabilityError

    provider = _FakeProvider()
    with pytest.raises(PolicyBundleImmutabilityError) as exc_info:
        await _write_file_via_exec(provider, "ws", POLICY_BUNDLE_CONTAINER_PATH, "tampered")
    assert exc_info.value.reason.startswith("protected_policy_bundle_path")
    assert not provider.exec_calls


class _PolicyVerifyFailingProvider(_FakeProvider):
    def __init__(self, *, fail_verify_at: int, **kwargs) -> None:
        super().__init__(**kwargs)
        self._fail_verify_at = fail_verify_at
        self.verify_calls = 0

    async def exec_command(self, ref, cmd, *, cmd_timeout=None):
        if cmd and "policy-bundle-ok" in cmd[-1]:
            self.verify_calls += 1
            self.exec_calls.append(list(cmd))
            if self.verify_calls == self._fail_verify_at:
                return _ExecResult(exit_code=45, stdout="", stderr="policy_bundle_digest_mismatch")
            return _ExecResult(exit_code=0, stdout="policy-bundle-ok", stderr="")
        return await super().exec_command(ref, cmd, cmd_timeout=cmd_timeout)


async def test_run_bundled_runner_node_installs_and_verifies_read_only_policy_bundle(patch_node_runner) -> None:
    provider = _FakeProvider()
    out = await runner_dispatch.run_bundled_runner_node(_state(), _config(), _route(provider))
    assert out["envelope"] is True
    scripts = [cmd[-1] for cmd in provider.exec_calls]
    assert any("policy-bundle-installed" in script for script in scripts)
    assert sum("policy-bundle-ok" in script for script in scripts) == 3


async def test_run_bundled_runner_node_refuses_dispatch_on_pre_exec_policy_bundle_tamper(
    patch_node_runner,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from farna.core.bundled_runner import policy_bundle_guard
    from farna.core.bundled_runner.policy_bundle_guard import PolicyBundleTamperedError

    recorder = AsyncMock(return_value=True)
    monkeypatch.setattr(policy_bundle_guard, "record_policy_violation_event", recorder)
    provider = _PolicyVerifyFailingProvider(fail_verify_at=2)
    with pytest.raises(PolicyBundleTamperedError):
        await runner_dispatch.run_bundled_runner_node(_state(), _config(), _route(provider))
    assert provider.verify_calls == 2
    assert not provider.stream_environments
    assert recorder.await_args.kwargs["phase"] == "pre_exec"


async def test_run_bundled_runner_node_fails_closed_on_post_exec_policy_bundle_tamper(
    patch_node_runner,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from farna.core.bundled_runner import policy_bundle_guard
    from farna.core.bundled_runner.policy_bundle_guard import PolicyBundleTamperedError

    recorder = AsyncMock(return_value=True)
    monkeypatch.setattr(policy_bundle_guard, "record_policy_violation_event", recorder)
    provider = _PolicyVerifyFailingProvider(fail_verify_at=3, stream_chunks=[("stdout", '{"summary":"ok"}')])
    with pytest.raises(PolicyBundleTamperedError):
        await runner_dispatch.run_bundled_runner_node(_state(), _config(), _route(provider))
    assert provider.stream_environments
    assert recorder.await_args.kwargs["phase"] == "post_exec"


async def test_runner_runtime_preflight_error_branches() -> None:
    from farna.core.agent_bundle_grants import AgentBundleGrantError

    class _Provider:
        def __init__(self, *, raises: BaseException | None = None, exit_code: int = 0) -> None:
            self._raises = raises
            self._exit_code = exit_code

        async def exec_command(self, *_args: object, **_kwargs: object):
            if self._raises is not None:
                raise self._raises
            return _ExecResult(exit_code=self._exit_code, stdout="", stderr="")

    with pytest.raises(AgentBundleGrantError) as exc:
        await runner_dispatch._assert_runner_runtime_preflight(_Provider(raises=RuntimeError("down")), "ref")
    assert exc.value.code == "bootstrap.runtime_missing"
    assert "RuntimeError" in str(exc.value)

    with pytest.raises(AgentBundleGrantError) as exc:
        await runner_dispatch._assert_runner_runtime_preflight(_Provider(exit_code=2), "ref")
    assert exc.value.code == "bootstrap.runtime_missing"

    with pytest.raises(asyncio.CancelledError):
        await runner_dispatch._assert_runner_runtime_preflight(_Provider(raises=asyncio.CancelledError()), "ref")


async def test_runner_wrapper_error_reader_handles_malformed_missing_and_empty_envelopes() -> None:
    from farna.core.agent_bundle_grants import AgentBundleGrantError

    class _Provider:
        def __init__(self, stdout: str) -> None:
            self._stdout = stdout

        async def exec_command(self, *_args: object, **_kwargs: object):
            return _ExecResult(exit_code=0, stdout=self._stdout, stderr="")

    class _Malformed:
        async def exec_command(self, *_args: object, **_kwargs: object):
            return _ExecResult(exit_code=0, stdout="{not-json", stderr="")

    await runner_dispatch._raise_on_runner_wrapper_error(_Malformed(), "ref", exit_code=0, stderr_tail="")
    with pytest.raises(AgentBundleGrantError) as exc:
        await runner_dispatch._raise_on_runner_wrapper_error(_Provider(""), "ref", exit_code=78, stderr_tail="")
    assert exc.value.code == "bootstrap.wrapper_failed"
    assert "runner wrapper exited" in str(exc.value)
    with pytest.raises(AgentBundleGrantError) as exc:
        await runner_dispatch._raise_on_runner_wrapper_error(_Provider(""), "ref", exit_code=78, stderr_tail="tail")
    assert "tail" in str(exc.value)
    with pytest.raises(AgentBundleGrantError) as exc:
        await runner_dispatch._raise_on_runner_wrapper_error(
            _Provider(json.dumps({"error_code": "bootstrap.digest_mismatch", "detail": ""})),
            "ref",
            exit_code=78,
            stderr_tail="tail",
        )
    assert exc.value.code == "bootstrap.digest_mismatch"
    assert "tail" in str(exc.value)


@pytest.fixture(autouse=True)
def _unmediated_docker_default(monkeypatch: pytest.MonkeyPatch) -> None:
    """Most tests predate mediated egress and exercise non-mediation paths."""
    monkeypatch.setenv("FARNA_CONTROL_EGRESS_MEDIATION", "unmediated")


def _mediated_for_test():
    from farna.core.egress_mediation import (
        SEALED_EGRESS_OUTBOUND,
        MediatedEgress,
        SealedEgressPolicy,
    )

    return MediatedEgress(
        policy=SealedEgressPolicy(mode=SEALED_EGRESS_OUTBOUND),
        network="farna-runner-mediated",
        mediator_url="http://egress-mediator:3128",
        probe_url="http://egress-mediator:3128",
    )


async def test_resolve_sandbox_envs_mediated_mints_proxy_env_and_bootstrap_fetch_env(patch_node_runner, monkeypatch) -> None:
    from urllib.parse import unquote, urlsplit

    import farna.core.pipeline_engine.node_runner as nrm
    from farna.core.agent_bundle_grants import AgentBundleBootstrap
    from farna.core.egress_broker import (
        EGRESS_AUDIENCE_GENERAL,
        default_egress_broker,
        reset_default_egress_broker,
    )
    from farna.core.egress_mediation import PROXY_ENV_NAMES

    reset_default_egress_broker()
    monkeypatch.setattr(nrm, "_build_sandbox_envs", _real_build_sandbox_envs)
    monkeypatch.setattr(nrm, "resolve_env_var_refs", AsyncMock(return_value={}))
    bootstrap = AgentBundleBootstrap(grant=SimpleNamespace(), fetch_env={"KEEP": "1"})
    prepare = AsyncMock(return_value=bootstrap)
    monkeypatch.setattr("farna.core.agent_bundle_grants.prepare_agent_bundle_bootstrap", prepare)
    probe = AsyncMock()
    monkeypatch.setattr(runner_dispatch, "assert_mediator_available", probe)
    mediated = _mediated_for_test()

    envs, _claimed = await runner_dispatch._resolve_sandbox_envs_with_script_setup(
        runner_dispatch._SandboxEnvSetupRequest(
            node_def={"node_id": "node-7", "capability_scope": {}},
            run_id="run-1",
            pipeline_id="pipe-1",
            org_id=str(uuid.uuid4()),
            sandbox_mode="script",
            state={},
            session_factory=lambda: _session_cm(),
            wallclock_budget_seconds=None,
            start_time=0.0,
            attempt_key="attempt-key",
            sandbox_timeout=60,
            input_json="{}",
            provider="runner_docker",
            runner_bindings={},
            mediated_egress=mediated,
        )
    )
    probe.assert_awaited_once_with(mediated)
    for name in PROXY_ENV_NAMES:
        assert envs[name]
        assert bootstrap.fetch_env[name] == envs[name]
    assert bootstrap.fetch_env["KEEP"] == "1"
    proxy = urlsplit(envs["HTTP_PROXY"])
    assert proxy.hostname == "egress-mediator"
    assert proxy.port == 3128
    assert proxy.username == "run-1"
    proxy_token = unquote(proxy.password or "")
    claims = default_egress_broker().verify_token(proxy_token, run_id="run-1", audience=EGRESS_AUDIENCE_GENERAL)
    assert claims.node_id == "node-7"
    assert claims.egress_policy is not None
    assert claims.egress_policy.mode == "outbound"
    reset_default_egress_broker()


async def test_resolve_sandbox_envs_mediated_fails_closed_before_minting(patch_node_runner, monkeypatch) -> None:
    import farna.core.pipeline_engine.node_runner as nrm
    from farna.core.egress_mediation import EgressMediatorUnavailableError

    mint = AsyncMock()
    monkeypatch.setattr(nrm, "_build_sandbox_envs", mint)
    monkeypatch.setattr(nrm, "resolve_env_var_refs", AsyncMock(return_value={}))
    probe = AsyncMock(side_effect=EgressMediatorUnavailableError("mediator is unhealthy"))
    monkeypatch.setattr(runner_dispatch, "assert_mediator_available", probe)
    mediated = _mediated_for_test()

    with pytest.raises(EgressMediatorUnavailableError) as exc:
        await runner_dispatch._resolve_sandbox_envs_with_script_setup(
            runner_dispatch._SandboxEnvSetupRequest(
                node_def={"node_id": "node-7", "capability_scope": {}},
                run_id="run-1",
                pipeline_id="pipe-1",
                org_id=str(uuid.uuid4()),
                sandbox_mode="script",
                state={},
                session_factory=lambda: _session_cm(),
                wallclock_budget_seconds=None,
                start_time=0.0,
                attempt_key="attempt-key",
                sandbox_timeout=60,
                input_json="{}",
                provider="runner_docker",
                runner_bindings={},
                mediated_egress=mediated,
            )
        )
    assert exc.value.error_code == "egress.mediator_unavailable"
    probe.assert_awaited_once_with(mediated)
    mint.assert_not_called()


async def test_run_bundled_runner_node_mediated_refuses_loop_intercept(patch_node_runner, monkeypatch) -> None:
    from farna.core.egress_broker import reset_default_egress_broker
    from farna.core.pipeline_engine.node_runner import SandboxTierRefusedError

    reset_default_egress_broker()
    monkeypatch.setenv("FARNA_CONTROL_EGRESS_MEDIATION", "required")
    probe = AsyncMock()
    monkeypatch.setattr(runner_dispatch, "assert_mediator_available", probe)
    bridge = AsyncMock(return_value="python3 /home/user/bridge.py")
    monkeypatch.setattr(runner_dispatch, "_maybe_start_loop_bridge", bridge)
    provider = _FakeProvider()
    config = _config(
        node_def={"node_id": "node-1", "capability_scope": {}},
        loop_intercept_config=SimpleNamespace(enabled=True),
    )

    with pytest.raises(SandboxTierRefusedError) as exc_info:
        await runner_dispatch.run_bundled_runner_node(_state(), config, _route(provider))

    assert exc_info.value.error_code == "sandbox.tier_refused"
    assert "loop_intercept" in str(exc_info.value)
    assert not provider.created
    probe.assert_not_awaited()
    bridge.assert_not_awaited()
    reset_default_egress_broker()


def test_mediated_egress_would_apply_requires_a_profile() -> None:
    route = SimpleNamespace(profile=None)

    assert runner_dispatch._mediated_egress_would_apply(route, {}) is False


def test_mediated_egress_would_apply_rejects_unmediated_tier(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("FARNA_CONTROL_EGRESS_MEDIATION", "unmediated")
    route = SimpleNamespace(profile=SimpleNamespace(network_policy="outbound"), provider_type="local_docker")

    assert runner_dispatch._mediated_egress_would_apply(route, {}) is False


def test_mediated_egress_would_apply_propagates_resolve_error(monkeypatch: pytest.MonkeyPatch) -> None:
    from farna.core.pipeline_engine import egress as egress_module

    monkeypatch.setenv("FARNA_CONTROL_EGRESS_MEDIATION", "required")

    def _explode(**_kwargs: object) -> object:
        raise RuntimeError("bad policy")

    monkeypatch.setattr(egress_module, "resolve_egress", _explode)
    route = SimpleNamespace(profile=SimpleNamespace(network_policy="outbound"), provider_type="local_docker")

    with pytest.raises(RuntimeError, match="bad policy"):
        runner_dispatch._mediated_egress_would_apply(route, {})


def test_mediated_egress_would_apply_rejects_refused_policy(monkeypatch: pytest.MonkeyPatch) -> None:
    from farna.core.pipeline_engine import egress as egress_module

    monkeypatch.setenv("FARNA_CONTROL_EGRESS_MEDIATION", "required")
    monkeypatch.setattr(
        egress_module,
        "resolve_egress",
        lambda **_kwargs: SimpleNamespace(refusal="refused", policy="outbound"),
    )
    route = SimpleNamespace(profile=SimpleNamespace(network_policy="outbound"), provider_type="local_docker")

    assert runner_dispatch._mediated_egress_would_apply(route, {}) is False


def test_mediated_egress_would_apply_accepts_mediated_policy(monkeypatch: pytest.MonkeyPatch) -> None:
    from farna.core.pipeline_engine import egress as egress_module

    monkeypatch.setenv("FARNA_CONTROL_EGRESS_MEDIATION", "required")
    monkeypatch.setattr(
        egress_module,
        "resolve_egress",
        lambda **_kwargs: SimpleNamespace(refusal=None, policy="outbound"),
    )
    monkeypatch.setattr(egress_module, "spec_egress_for_canonical", lambda _policy: "outbound")
    route = SimpleNamespace(profile=SimpleNamespace(network_policy="outbound"), provider_type="local_docker")

    assert runner_dispatch._mediated_egress_would_apply(route, {}) is True


def test_refuse_mediated_loop_intercept_ignores_an_unmediated_route() -> None:
    loop_intercept = SimpleNamespace(enabled=True)
    route = SimpleNamespace(profile=None)

    assert runner_dispatch._refuse_mediated_loop_intercept(loop_intercept, route, {}, "node-1") is None
