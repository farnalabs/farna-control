"""E2B dispatch handling of per-agent runner bindings and egress broker tokens.

Fake-sandbox acceptance: resolved provider bindings stay host-side on the
egress broker and the sandbox env receives only the per-run broker token; a
resolution failure or Local-tier refusal raises BEFORE ``AsyncSandbox.create``.
"""

import asyncio
import logging
import uuid
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from farna.core.model_backend_hub import AirGapModelBackendRefusedError
from farna.core.pipeline_engine import node_runner
from farna.core.pipeline_engine.node_runner import (
    SandboxBindingResolutionError,
    SandboxQueueTimeoutError,
    SandboxTierRefusedError,
    make_sandbox_agent_fn,
)
from farna.core.pipeline_engine.sandbox_agent import dispatch as sandbox_dispatch
from farna.core.pipeline_engine.sandbox_agent import provisioning as sandbox_provisioning
from farna.core.runner_bindings import AgentBindingResolutionError, LocalProviderBindingsRefusedError

_ORG_ID = str(uuid.UUID("11111111-2222-3333-4444-555555555555"))
_AGENT_ID = str(uuid.uuid4())


@pytest.fixture(autouse=True)
def _remote_e2b_provider(monkeypatch: pytest.MonkeyPatch) -> None:
    """Script mode requires a remote E2B provider (same seam as the script tests)."""
    monkeypatch.setenv("FARNA_CONTROL_E2B_API_KEY", "test-e2b-key")


def _read_router(output_json: str):
    def _read(path, format="text", **kwargs):
        if str(path).endswith("output.json"):
            return output_json
        return ""

    return _read


def _script_sandbox_mock(*, output_json: str = '{"result": "ok"}'):
    cmd_result = MagicMock()
    cmd_result.exit_code = 0
    cmd_result.stdout = "script stdout"
    cmd_result.stderr = ""

    handle = MagicMock()
    handle.wait = AsyncMock(return_value=cmd_result)

    sandbox = MagicMock()
    sandbox.files.write = AsyncMock()
    sandbox.files.read = AsyncMock(side_effect=_read_router(output_json))
    sandbox.files.get_info = AsyncMock(return_value=MagicMock(size=0))
    sandbox.commands.run = AsyncMock(return_value=handle)
    sandbox.kill = AsyncMock()
    sandbox.get_metrics = AsyncMock(return_value=MagicMock(cpu_used_pct=1.0, mem_used=1, disk_used=1))
    return sandbox


def _run_state() -> dict:
    return {
        "run_context": {"input": {"task": "x"}},
        "_run_id": str(uuid.UUID("aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee")),
        "_pipeline_id": "pipe-1",
        "_org_id": _ORG_ID,
    }


def _script_node_def(**overrides) -> dict:
    node_def: dict = {
        "id": str(uuid.uuid4()),
        "node_type": "sandbox_agent",
        "position": {"x": 0, "y": 0},
        "template_id": "opencode",
        "mode": "script",
        "script_command": "python3 /home/user/main.py",
        "agent_id": _AGENT_ID,
        "env_vars": {"GH_TOKEN": "node-token"},
    }
    node_def.update(overrides)
    return node_def


async def test_e2b_dispatch_keeps_provider_binding_host_side_and_node_wins() -> None:
    """Resolved provider bindings stay host-side; the container gets the broker token."""
    from farna.core.egress_broker import (
        EGRESS_BROKER_TOKEN_ENV,
        default_egress_broker,
        reset_default_egress_broker,
    )

    reset_default_egress_broker()
    node_def: dict[str, Any] = {
        "id": str(uuid.uuid4()),
        "node_type": "sandbox_agent",
        "position": {"x": 0, "y": 0},
        "template_id": "opencode",
        "mode": "llm",
        "agent_commands": ["opencode run --auto --format json < /home/user/prompt.md"],
        "agent_prompt": "Do the thing",
        "agent_id": _AGENT_ID,
        "env_vars": {"GH_TOKEN": "node-token"},
    }
    fn = make_sandbox_agent_fn(node_def)
    sandbox = _script_sandbox_mock()

    async def _resolve(**kwargs):
        assert str(kwargs["agent_id"]) == _AGENT_ID
        assert str(kwargs["org_id"]) == _ORG_ID
        return {"OPENCODE_API_KEY": "stanza-secret"}

    with (
        patch("e2b.AsyncSandbox.create", new=AsyncMock(return_value=sandbox)) as create_mock,
        patch("farna.core.runner_bindings.resolve_agent_bindings", new=_resolve),
    ):
        result = await fn(_run_state())

    assert result["telemetry"]["status"] == "completed"
    create_mock.assert_called_once()
    envs = sandbox.commands.run.call_args.kwargs["envs"]
    assert "OPENCODE_API_KEY" not in envs
    assert "stanza-secret" not in envs.values()
    assert EGRESS_BROKER_TOKEN_ENV in envs
    assert envs["GH_TOKEN"] == "node-token"
    assert envs["FARNA_CONTROL_ORG_ID"] == _ORG_ID
    assert "OPENCODE_CONFIG_CONTENT" in envs
    assert envs["OPENCODE_CONFIG_CONTENT"].count(envs[EGRESS_BROKER_TOKEN_ENV]) == 2
    host_credentials = default_egress_broker().resolve_host_credentials(
        envs[EGRESS_BROKER_TOKEN_ENV],
        run_id=_run_state()["_run_id"],
        audience="model-egress",
    )
    assert host_credentials["OPENCODE_API_KEY"] == "stanza-secret"


async def test_local_tier_refusal_raises_before_sandbox_create() -> None:
    """A Local-tier refusal raises the typed error; the sandbox is NEVER created."""
    fn = make_sandbox_agent_fn(_script_node_def())
    sandbox = _script_sandbox_mock()

    async def _refuse(**kwargs):
        raise LocalProviderBindingsRefusedError("BindAgent")

    with (
        patch("e2b.AsyncSandbox.create", new=AsyncMock(return_value=sandbox)) as create_mock,
        patch("farna.core.runner_bindings.resolve_agent_bindings", new=_refuse),
        pytest.raises(SandboxTierRefusedError),
    ):
        await fn(_run_state())

    create_mock.assert_not_called()


async def test_unsupported_binding_target_refused_before_sandbox_create() -> None:
    """An unmediable runner binding fails closed BEFORE the E2B sandbox is created."""
    fn = make_sandbox_agent_fn(_script_node_def())
    sandbox = _script_sandbox_mock()

    with (
        patch("e2b.AsyncSandbox.create", new=AsyncMock(return_value=sandbox)) as create_mock,
        patch(
            "farna.core.runner_bindings.resolve_agent_bindings",
            new=AsyncMock(return_value={"CUSTOM_SECRET": "binding-secret"}),
        ),
    ):
        result = await fn(_run_state())

    assert result["telemetry"]["status"] == "failed"
    assert result["telemetry"]["error_type"] == "EgressBrokerBindingUnsupportedError"
    create_mock.assert_not_called()


async def test_script_mode_binding_refused_before_sandbox_create() -> None:
    """A script-mode runner binding is refused before E2B provisioning, not after create."""
    fn = make_sandbox_agent_fn(_script_node_def())
    sandbox = _script_sandbox_mock()

    with (
        patch("e2b.AsyncSandbox.create", new=AsyncMock(return_value=sandbox)) as create_mock,
        patch(
            "farna.core.runner_bindings.resolve_agent_bindings",
            new=AsyncMock(return_value={"OPENCODE_API_KEY": "binding-secret"}),
        ),
    ):
        result = await fn(_run_state())

    assert result["telemetry"]["status"] == "failed"
    assert result["telemetry"]["error_type"] == "EgressBrokerBindingUnsupportedError"
    create_mock.assert_not_called()


async def test_resolution_failure_raises_before_sandbox_create() -> None:
    """A resolution failure raises the retryable error; the sandbox is NEVER created."""
    fn = make_sandbox_agent_fn(_script_node_def())
    sandbox = _script_sandbox_mock()

    async def _fail(**kwargs):
        raise AgentBindingResolutionError("source field 'api_key' unavailable for model backend 'X'")

    with (
        patch("e2b.AsyncSandbox.create", new=AsyncMock(return_value=sandbox)) as create_mock,
        patch("farna.core.runner_bindings.resolve_agent_bindings", new=_fail),
        pytest.raises(SandboxBindingResolutionError),
    ):
        await fn(_run_state())

    create_mock.assert_not_called()


async def test_generic_binding_resolution_error_classifies_retryable() -> None:
    """A bare Exception from resolve_agent_bindings (secrets-backend hard
    failure) hits the NEW generic branch and classifies as the RETRYABLE
    ``SandboxBindingResolutionError`` — never the terminal ``harness.unknown``
    path. The sandbox is NEVER created (pre-claim, re-dispatch safe)."""
    fn = make_sandbox_agent_fn(_script_node_def())
    sandbox = _script_sandbox_mock()

    with (
        patch("e2b.AsyncSandbox.create", new=AsyncMock(return_value=sandbox)) as create_mock,
        patch(
            "farna.core.runner_bindings.resolve_agent_bindings",
            new=AsyncMock(side_effect=RuntimeError("secrets backend down")),
        ),
        pytest.raises(SandboxBindingResolutionError),
    ):
        await fn(_run_state())

    create_mock.assert_not_called()


async def test_agent_without_bindings_skips_resolution() -> None:
    """No agent_id on the node -> resolution is never invoked (zero overhead)."""
    node_def = _script_node_def()
    node_def.pop("agent_id")
    fn = make_sandbox_agent_fn(node_def)
    sandbox = _script_sandbox_mock()

    with (
        patch("e2b.AsyncSandbox.create", new=AsyncMock(return_value=sandbox)),
        patch("farna.core.runner_bindings.resolve_agent_bindings", new=AsyncMock()) as resolve_mock,
    ):
        result = await fn(_run_state())

    assert result["telemetry"]["status"] == "completed"
    resolve_mock.assert_not_called()


async def test_provisioning_watchdog_fires_on_stuck_dispatching(monkeypatch: pytest.MonkeyPatch) -> None:
    """FAR-766 prove-the-fix: a sandbox stuck in ``dispatching`` —
    ``AsyncSandbox.create`` never returning (E2B provider degradation) — fails the
    node RETRYABLY within the provisioning bound instead of riding to the slow
    35-min nodeless sweep.

    ``sink`` is a coroutine that only returns after the bound, so the old
    ``min(sandbox_timeout, 120)`` create await plus a node-level watchdog that
    stands down on the ``dispatching`` marker would let this ride (no
    checkpoint, claimed-but-never-dispatched). The fix wraps the create await in
    a dedicated provisioning watchdog.
    """
    fn = make_sandbox_agent_fn(_script_node_def())

    async def _hang_create(**kwargs: object) -> Any:
        await asyncio.sleep(30)
        raise AssertionError("create must have been cancelled by the provisioning watchdog")

    monkeypatch.setattr(sandbox_provisioning, "_sandbox_provisioning_timeout", lambda: 0.2)
    with (
        patch("e2b.AsyncSandbox.create", new=_hang_create),
        patch("farna.core.runner_bindings.resolve_agent_bindings", new=AsyncMock(return_value={})),
        pytest.raises(SandboxQueueTimeoutError),
    ):
        await fn(_run_state())


async def test_healthy_provisioning_is_not_falsely_failed(monkeypatch: pytest.MonkeyPatch) -> None:
    """FAR-766: a HEALTHY (fast) provisioning must NOT be failed by the new
    provisioning watchdog — the bound applies to the create await only, and a
    sandbox that returns promptly completes normally."""
    fn = make_sandbox_agent_fn(_script_node_def())
    sandbox = _script_sandbox_mock()

    monkeypatch.setattr(sandbox_provisioning, "_sandbox_provisioning_timeout", lambda: 0.2)
    monkeypatch.setattr(sandbox_dispatch, "_sandbox_binding_resolve_timeout", lambda: 0.2)
    with (
        patch("e2b.AsyncSandbox.create", new=AsyncMock(return_value=sandbox)),
        patch("farna.core.runner_bindings.resolve_agent_bindings", new=AsyncMock(return_value={})),
    ):
        result = await fn(_run_state())

    assert result["telemetry"]["status"] == "completed"


async def test_binding_resolution_timeout_classifies_retryable(monkeypatch: pytest.MonkeyPatch) -> None:
    """FAR-766: ``resolve_agent_bindings`` is now bounded. A resolution that
    never returns must classify as the RETRYABLE ``SandboxBindingResolutionError``
    (never the terminal ``harness.unknown`` path) and the sandbox is NEVER
    created (pre-claim, re-dispatch safe)."""
    fn = make_sandbox_agent_fn(_script_node_def())

    async def _hang_resolve(**kwargs: object) -> Any:
        await asyncio.sleep(30)
        raise AssertionError("resolve_agent_bindings must have been cancelled")

    monkeypatch.setattr(sandbox_dispatch, "_sandbox_binding_resolve_timeout", lambda: 0.2)
    with (
        patch("e2b.AsyncSandbox.create", new=AsyncMock(return_value=_script_sandbox_mock())) as create_mock,
        patch("farna.core.runner_bindings.resolve_agent_bindings", new=_hang_resolve),
        pytest.raises(SandboxBindingResolutionError),
    ):
        await fn(_run_state())

    assert create_mock.call_count == 0


async def test_real_e2b_provider_error_surfaced_in_failure_envelope() -> None:
    """FAR-766: a real provider error from ``AsyncSandbox.create`` (an e2b
    SandboxException, e.g. the Aug-30 ``400: Timeout cannot be greater than 1
    hours``) is surfaced in the failure envelope — error_type = the provider
    exception class and error_message carries the provider detail, not a generic
    ``Sandbox agent execution failed``."""
    from e2b.exceptions import SandboxException

    fn = make_sandbox_agent_fn(_script_node_def())

    async def _raise_provider(**kwargs: object) -> Any:
        raise SandboxException("400: Timeout cannot be greater than 1 hours")

    with (
        patch("e2b.AsyncSandbox.create", new=_raise_provider),
        patch("farna.core.runner_bindings.resolve_agent_bindings", new=AsyncMock(return_value={})),
    ):
        result = await fn(_run_state())

    assert result["telemetry"]["status"] == "failed"
    assert result["telemetry"]["error_type"] == "SandboxException"
    assert "400: Timeout cannot be greater than 1 hours" in result["telemetry"]["error_message"]


async def test_air_gap_refusal_fails_before_sandbox_create() -> None:
    """FAR-2978: an air-gap refusal of a bound backend is deterministic.

    The same typed ``AirGapModelBackendRefusedError`` the hub raises must
    surface as the node's failure (NOT the retryable
    ``sandbox.binding_resolution`` wrapper), and the sandbox is never created —
    so a retained cloud backend's credential is never provisioned while the
    mode is ON.
    """
    fn = make_sandbox_agent_fn(_script_node_def())
    sandbox = _script_sandbox_mock()

    def _refuse(**kwargs):
        raise AirGapModelBackendRefusedError(
            backend_id=uuid.uuid4(),
            backend_name="gpt-4",
            provider="openai",
        )

    with (
        patch("e2b.AsyncSandbox.create", new=AsyncMock(return_value=sandbox)) as create_mock,
        patch("farna.core.runner_bindings.resolve_agent_bindings", new=_refuse),
    ):
        result = await fn(_run_state())

    create_mock.assert_not_called()
    assert result["telemetry"]["status"] == "failed"
    # The typed refusal (config) — NOT the retryable binding-resolution wrapper.
    assert result["telemetry"]["error_type"] == "AirGapModelBackendRefusedError"
    assert "air-gap mode" in result["telemetry"]["error_message"]
    assert "gpt-4" in result["telemetry"]["error_message"]


async def test_e2b_dispatch_rejects_provider_key_in_context_files_before_upload() -> None:
    """Negative seed: a provider key value in a context file never reaches the sandbox."""
    node_def: dict[str, Any] = {
        "id": str(uuid.uuid4()),
        "node_type": "sandbox_agent",
        "position": {"x": 0, "y": 0},
        "template_id": "opencode",
        "mode": "llm",
        "agent_commands": ["opencode run --auto --format json < /home/user/prompt.md"],
        "agent_prompt": "Do the thing",
        "agent_id": _AGENT_ID,
        "context_files": {"config.env": "key=seeded-provider-key"},
    }
    fn = make_sandbox_agent_fn(node_def)
    sandbox = _script_sandbox_mock()

    with (
        patch("e2b.AsyncSandbox.create", new=AsyncMock(return_value=sandbox)) as create_mock,
        patch(
            "farna.core.runner_bindings.resolve_agent_bindings",
            new=AsyncMock(return_value={"OPENCODE_API_KEY": "seeded-provider-key"}),
        ),
    ):
        result = await fn(_run_state())

    assert result["telemetry"]["status"] == "failed"
    assert result["telemetry"]["error_type"] == "ProviderCredentialLeakError"
    create_mock.assert_not_called()
    sandbox.files.write.assert_not_awaited()


async def test_e2b_dispatch_rejects_provider_key_in_agent_commands_before_create() -> None:
    """Negative seed: a provider key seeded into agent_commands never reaches the sandbox."""
    node_def: dict[str, Any] = {
        "id": str(uuid.uuid4()),
        "node_type": "sandbox_agent",
        "position": {"x": 0, "y": 0},
        "template_id": "opencode",
        "mode": "llm",
        "agent_commands": ["OPENAI_API_KEY=seeded-provider-key opencode run --auto"],
        "agent_prompt": "Do the thing",
        "agent_id": _AGENT_ID,
    }
    fn = make_sandbox_agent_fn(node_def)
    sandbox = _script_sandbox_mock()

    with (
        patch("e2b.AsyncSandbox.create", new=AsyncMock(return_value=sandbox)) as create_mock,
        patch(
            "farna.core.runner_bindings.resolve_agent_bindings",
            new=AsyncMock(return_value={"OPENCODE_API_KEY": "seeded-provider-key"}),
        ),
    ):
        result = await fn(_run_state())

    assert result["telemetry"]["status"] == "failed"
    assert result["telemetry"]["error_type"] == "ProviderCredentialLeakError"
    create_mock.assert_not_called()


async def test_e2b_dispatch_rejects_provider_key_in_node_env_before_exec(caplog: pytest.LogCaptureFixture) -> None:
    """Negative seed: a provider key in node env_vars fails closed before exec."""
    node_def: dict[str, Any] = {
        "id": str(uuid.uuid4()),
        "node_type": "sandbox_agent",
        "position": {"x": 0, "y": 0},
        "template_id": "opencode",
        "mode": "llm",
        "agent_commands": ["opencode run --auto --format json < /home/user/prompt.md"],
        "agent_prompt": "Do the thing",
        "env_vars": {"OPENAI_API_KEY": "seeded-provider-key"},
    }
    fn = make_sandbox_agent_fn(node_def)
    sandbox = _script_sandbox_mock()

    with (
        caplog.at_level(logging.ERROR, logger="farna.core.pipeline_engine.node_runner"),
        patch("e2b.AsyncSandbox.create", new=AsyncMock(return_value=sandbox)),
    ):
        result = await fn(_run_state())

    assert result["telemetry"]["status"] == "failed"
    assert "ProviderCredentialLeakError" in caplog.text
    assert "provider credential found in job container environment" in caplog.text
    sandbox.commands.run.assert_not_awaited()


async def test_sandbox_runner_binding_resolution_receives_active_frozen_snapshot() -> None:
    """Node dispatch forwards the run's frozen snapshot to runner-binding resolution."""
    from farna.binding_snapshot import (
        build_slot_snapshots,
        clear_run_binding_snapshot,
        set_run_binding_snapshot,
    )

    snapshots = build_slot_snapshots()
    run_id = uuid.uuid4()
    captured: dict[str, Any] = {}

    async def _resolve(**kwargs: Any) -> dict[str, str]:
        captured.update(kwargs)
        return {"OPENCODE_API_KEY": "secret"}

    set_run_binding_snapshot(snapshots, run_id=run_id)
    try:
        with patch("farna.core.runner_bindings.resolve_agent_bindings", new=_resolve):
            resolved = await node_runner._sandbox_resolve_runner_bindings(
                agent_id=uuid.uuid4(),
                session_factory=None,
                org_id=_ORG_ID,
                run_id=str(run_id),
                node_id="n1",
            )
    finally:
        clear_run_binding_snapshot()
    assert resolved == {"OPENCODE_API_KEY": "secret"}
    assert captured["frozen_snapshot"] is snapshots


async def test_sandbox_runner_binding_resolution_refuses_live_fallback_on_mismatched_snapshot() -> None:
    """A snapshot bound to another run never degrades this run to live resolution."""
    from farna.binding_snapshot import (
        build_slot_snapshots,
        clear_run_binding_snapshot,
        set_run_binding_snapshot,
    )

    snapshots = build_slot_snapshots()
    captured: dict[str, Any] = {}

    async def _resolve(**kwargs: Any) -> dict[str, str]:
        captured.update(kwargs)
        return {}

    set_run_binding_snapshot(snapshots, run_id=uuid.uuid4())
    try:
        with patch("farna.core.runner_bindings.resolve_agent_bindings", new=_resolve), pytest.raises(SandboxBindingResolutionError, match="refusing live runner-binding dispatch"):
            await node_runner._sandbox_resolve_runner_bindings(
                agent_id=uuid.uuid4(),
                session_factory=None,
                org_id=_ORG_ID,
                run_id=str(uuid.uuid4()),
                node_id="n1",
            )
    finally:
        clear_run_binding_snapshot()
    assert not captured


async def test_sandbox_runner_binding_resolution_loads_missing_snapshot_for_run() -> None:
    """Run-scoped dispatch mints/loads the immutable snapshot instead of reading live config."""
    from farna.binding_snapshot import (
        build_slot_snapshots,
        clear_run_binding_snapshot,
        get_run_binding_snapshot,
    )

    snapshots = build_slot_snapshots()
    run_id = uuid.uuid4()
    org_id = uuid.uuid4()
    captured: dict[str, Any] = {}

    async def _resolve(**kwargs: Any) -> dict[str, str]:
        captured.update(kwargs)
        return {"OPENCODE_API_KEY": "secret"}

    clear_run_binding_snapshot()
    node_runner.set_conformance_ctx(None, str(org_id), None, None, [], False, run_id)
    try:
        with (
            patch("farna.binding_snapshot.ensure_run_binding_snapshot", new=AsyncMock(return_value=snapshots)),
            patch("farna.core.runner_bindings.resolve_agent_bindings", new=_resolve),
        ):
            resolved = await node_runner._sandbox_resolve_runner_bindings(
                agent_id=uuid.uuid4(),
                session_factory=object(),
                org_id=str(org_id),
                run_id=str(run_id),
                node_id="n1",
            )
        assert resolved == {"OPENCODE_API_KEY": "secret"}
        assert captured["frozen_snapshot"] is snapshots
        assert get_run_binding_snapshot() is snapshots
    finally:
        node_runner.set_conformance_ctx(None, None, None, None, [], False, None)
        clear_run_binding_snapshot()


async def test_sandbox_runner_binding_resolution_refuses_unresolved_snapshot() -> None:
    from farna.binding_snapshot import clear_run_binding_snapshot

    clear_run_binding_snapshot()
    run_id = uuid.uuid4()
    org_id = uuid.uuid4()
    node_runner.set_conformance_ctx(None, str(org_id), None, None, [], False, run_id)
    try:
        with patch("farna.binding_snapshot.ensure_run_binding_snapshot", new=AsyncMock(return_value=None)), pytest.raises(SandboxBindingResolutionError, match="could not be resolved"):
            await node_runner._sandbox_resolve_runner_bindings(
                agent_id=uuid.uuid4(),
                session_factory=object(),
                org_id=str(org_id),
                run_id=str(run_id),
                node_id="n1",
            )
    finally:
        node_runner.set_conformance_ctx(None, None, None, None, [], False, None)
        clear_run_binding_snapshot()


async def test_sandbox_runner_binding_resolution_refuses_run_scoped_missing_session() -> None:
    from farna.binding_snapshot import clear_run_binding_snapshot

    clear_run_binding_snapshot()
    run_id = uuid.uuid4()
    org_id = uuid.uuid4()
    node_runner.set_conformance_ctx(None, str(org_id), None, None, [], False, run_id)
    try:
        with pytest.raises(SandboxBindingResolutionError, match="could not be resolved"):
            await node_runner._sandbox_resolve_runner_bindings(
                agent_id=uuid.uuid4(),
                session_factory=None,
                org_id=str(org_id),
                run_id=str(run_id),
                node_id="n1",
            )
    finally:
        node_runner.set_conformance_ctx(None, None, None, None, [], False, None)
        clear_run_binding_snapshot()


def test_binding_resolve_timeout_falls_back_on_settings_error(monkeypatch: pytest.MonkeyPatch) -> None:
    """FAR-766: a settings read failure falls back to the safe default bound."""

    def _boom(**_kwargs: object) -> object:
        raise RuntimeError("settings unavailable")

    monkeypatch.setattr("farna.settings.get_settings", _boom)
    assert sandbox_dispatch._sandbox_binding_resolve_timeout() == sandbox_dispatch._SANDBOX_BINDING_RESOLVE_TIMEOUT_DEFAULT_S


async def test_runner_binding_resolution_cancellation_propagates() -> None:
    """A CancelledError during binding resolution re-raises; never wrapped retryably."""

    async def _cancel(**_kwargs: object) -> dict[str, str]:
        raise asyncio.CancelledError

    with (
        patch("farna.core.runner_bindings.resolve_agent_bindings", new=_cancel),
        pytest.raises(asyncio.CancelledError),
    ):
        await sandbox_dispatch._sandbox_resolve_runner_bindings(
            agent_id=uuid.uuid4(),
            session_factory=None,
            org_id=_ORG_ID,
            run_id=str(uuid.uuid4()),
            node_id="node-1",
        )
