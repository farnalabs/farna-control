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


# ── FAR-3764: opt-in Langfuse trace destination in sandbox envs ─────────────

_LANGFUSE_TRACE_CONFIG = {
    "agent_trace": {
        "enabled": True,
        "provider": "langfuse",
        "host": "https://langfuse.example.com",
        "project_id": "proj-1",
        "public_key_ref": "secretref://langfuse-public",
        "secret_key_ref": "secretref://langfuse-secret",
    }
}


def _fake_trace_session_factory(*, slug: Any = None, slug_error: BaseException | None = None) -> MagicMock:
    session = MagicMock()
    begin_cm = MagicMock()
    begin_cm.__aenter__ = AsyncMock(return_value=None)
    begin_cm.__aexit__ = AsyncMock(return_value=False)
    session.begin = MagicMock(return_value=begin_cm)
    slug_result = MagicMock()
    slug_result.scalar_one_or_none = MagicMock(return_value=slug)
    session.execute = AsyncMock(side_effect=slug_error, return_value=slug_result) if slug_error is None else AsyncMock(side_effect=slug_error)
    factory_cm = MagicMock()
    factory_cm.__aenter__ = AsyncMock(return_value=session)
    factory_cm.__aexit__ = AsyncMock(return_value=False)
    return MagicMock(return_value=factory_cm)


def _trace_payload() -> "object":
    from farna.core.opencode_trace_config import LangfuseDestination

    return LangfuseDestination(
        base_url="https://langfuse.example.com",
        public_key="pk-lf-test-value",
        secret_key="sk-lf-test-value",
        tags=("farna:run_id=run-1", "farna:node_id=node-1", "farna:attempt=4"),
    )


async def test_resolve_agent_trace_payload_returns_none_when_disabled() -> None:
    from farna.core.pipeline_engine.node_sandbox_commands import _resolve_agent_trace_payload

    factory = _fake_trace_session_factory()
    with (
        patch("farna.db.crud.observability.get_otel_config", new=AsyncMock(return_value={"agent_trace": {"enabled": False}})),
        patch("farna.db.rls.set_rls_org", new=AsyncMock()),
    ):
        payload = await _resolve_agent_trace_payload(
            session_factory=factory,
            org_id=_ORG_ID,
            run_id="run-1",
            node_id="node-1",
            attempt_key="run:run-1:node:node-1:4",
            node_def={"template_id": "opencode"},
            sandbox_mode="llm",
        )
    assert payload is None


async def test_resolve_agent_trace_payload_resolves_refs_and_tags() -> None:
    from farna.core.pipeline_engine.node_sandbox_commands import _resolve_agent_trace_payload

    factory = _fake_trace_session_factory()
    with (
        patch("farna.db.crud.observability.get_otel_config", new=AsyncMock(return_value=_LANGFUSE_TRACE_CONFIG)),
        patch("farna.db.rls.set_rls_org", new=AsyncMock()),
        patch("farna.core.secrets_backend.create_secrets_backend", new=MagicMock(return_value=MagicMock())),
        patch(
            "farna.core.secrets_backend.resolve_credential",
            new=AsyncMock(side_effect=["pk-lf-public", "sk-lf-secret"]),
        ) as resolve_mock,
        patch("farna.settings.get_settings", new=MagicMock(return_value=MagicMock(fernet_key="a" * 32))),
        patch("farna.core.pipeline_engine.node_sandbox_commands._read_org_slug_best_effort", new=AsyncMock(return_value="acme-prod")),
    ):
        payload = await _resolve_agent_trace_payload(
            session_factory=factory,
            org_id=_ORG_ID,
            run_id="run-1",
            node_id="node-1",
            attempt_key="run:run-1:node:node-1:4",
            node_def={"template_id": "opencode"},
            sandbox_mode="llm",
        )
    assert payload is not None
    assert payload.base_url == "https://langfuse.example.com"
    assert payload.public_key == "pk-lf-public"
    assert payload.secret_key == "sk-lf-secret"
    assert payload.tags == (
        "farna:run_id=run-1",
        "farna:node_id=node-1",
        "farna:attempt=4",
        "farna:instance=acme-prod",
    )
    assert resolve_mock.await_args_list[0].args[1] == "secretref://langfuse-public"
    assert resolve_mock.await_args_list[1].args[1] == "secretref://langfuse-secret"
    assert "sk-lf-secret" not in repr(payload)


async def test_resolve_agent_trace_payload_includes_instance_tag_when_slug_readable() -> None:
    from farna.core.pipeline_engine.node_sandbox_commands import _resolve_agent_trace_payload

    factory = _fake_trace_session_factory(slug="  acme-org_1.prod:eu  ")
    with (
        patch("farna.db.crud.observability.get_otel_config", new=AsyncMock(return_value=_LANGFUSE_TRACE_CONFIG)),
        patch("farna.db.rls.set_rls_org", new=AsyncMock()),
        patch("farna.core.secrets_backend.create_secrets_backend", new=MagicMock(return_value=MagicMock())),
        patch("farna.core.secrets_backend.resolve_credential", new=AsyncMock(side_effect=["pk-lf-public", "sk-lf-secret"])),
        patch("farna.settings.get_settings", new=MagicMock(return_value=MagicMock(fernet_key="a" * 32))),
    ):
        payload = await _resolve_agent_trace_payload(
            session_factory=factory,
            org_id=_ORG_ID,
            run_id="run-1",
            node_id="node-1",
            attempt_key="run:run-1:node:node-1:4",
            node_def={"template_id": "opencode"},
            sandbox_mode="llm",
        )

    assert payload is not None
    assert payload.tags == (
        "farna:run_id=run-1",
        "farna:node_id=node-1",
        "farna:attempt=4",
        "farna:instance=acme-org_1.prod:eu",
    )
    assert "sk-lf-secret" not in repr(payload)


async def test_read_org_slug_best_effort_returns_none_and_logs_on_read_failure(caplog: pytest.LogCaptureFixture) -> None:
    from farna.core.pipeline_engine.node_sandbox_commands import _read_org_slug_best_effort

    factory = _fake_trace_session_factory(slug_error=RuntimeError("db down"))
    with (
        patch("farna.db.rls.set_rls_org", new=AsyncMock()),
        caplog.at_level(logging.WARNING, logger="farna.core.pipeline_engine.node_runner"),
    ):
        slug = await _read_org_slug_best_effort(factory, uuid.UUID(_ORG_ID))

    assert slug is None
    assert "sandbox_agent.agent_trace.instance_slug_read_failed" in caplog.text


async def test_read_org_slug_best_effort_propagates_cancellation() -> None:
    from farna.core.pipeline_engine.node_sandbox_commands import _read_org_slug_best_effort

    factory = _fake_trace_session_factory(slug_error=asyncio.CancelledError())
    with (
        patch("farna.db.rls.set_rls_org", new=AsyncMock()),
        pytest.raises(asyncio.CancelledError),
    ):
        await _read_org_slug_best_effort(factory, uuid.UUID(_ORG_ID))


@pytest.mark.parametrize("slug", [None, "", 123])
async def test_read_org_slug_best_effort_returns_none_for_unusable_scalar(slug: Any) -> None:
    from farna.core.pipeline_engine.node_sandbox_commands import _read_org_slug_best_effort

    factory = _fake_trace_session_factory(slug=slug)
    with patch("farna.db.rls.set_rls_org", new=AsyncMock()):
        result = await _read_org_slug_best_effort(factory, uuid.UUID(_ORG_ID))

    assert result is None


async def test_resolve_agent_trace_payload_omits_unreadable_instance_slug() -> None:
    from farna.core.pipeline_engine.node_sandbox_commands import _resolve_agent_trace_payload

    factory = _fake_trace_session_factory()
    with (
        patch("farna.db.crud.observability.get_otel_config", new=AsyncMock(return_value=_LANGFUSE_TRACE_CONFIG)),
        patch("farna.db.rls.set_rls_org", new=AsyncMock()),
        patch("farna.core.secrets_backend.create_secrets_backend", new=MagicMock(return_value=MagicMock())),
        patch("farna.core.secrets_backend.resolve_credential", new=AsyncMock(side_effect=["pk-lf-public", "sk-lf-secret"])),
        patch("farna.settings.get_settings", new=MagicMock(return_value=MagicMock(fernet_key="a" * 32))),
        patch("farna.core.pipeline_engine.node_sandbox_commands._read_org_slug_best_effort", new=AsyncMock(return_value=None)),
    ):
        payload = await _resolve_agent_trace_payload(
            session_factory=factory,
            org_id=_ORG_ID,
            run_id="run-1",
            node_id="node-1",
            attempt_key="run:run-1:node:node-1:4",
            node_def={"template_id": "opencode"},
            sandbox_mode="llm",
        )

    assert payload is not None
    assert len(payload.tags) == 3
    assert all(not tag.startswith("farna:instance=") for tag in payload.tags)


async def test_resolve_agent_trace_payload_fails_loud_for_non_opencode_node() -> None:
    from farna.core.opencode_trace_config import AgentTraceUnavailableError
    from farna.core.pipeline_engine.node_sandbox_commands import _resolve_agent_trace_payload

    factory = _fake_trace_session_factory()
    with (
        patch("farna.db.crud.observability.get_otel_config", new=AsyncMock(return_value=_LANGFUSE_TRACE_CONFIG)),
        patch("farna.db.rls.set_rls_org", new=AsyncMock()),
        pytest.raises(AgentTraceUnavailableError) as exc_info,
    ):
        await _resolve_agent_trace_payload(
            session_factory=factory,
            org_id=_ORG_ID,
            run_id="run-1",
            node_id="node-1",
            attempt_key="run:run-1:node:node-1:4",
            node_def={"template_id": "custom", "agent_commands": ["python3 main.py"]},
            sandbox_mode="llm",
        )
    assert exc_info.value.error_code == "config.error"
    assert "cannot be traced" in str(exc_info.value)


async def test_resolve_agent_trace_payload_wraps_missing_vault_ref() -> None:
    from farna.core.opencode_trace_config import AgentTraceUnavailableError
    from farna.core.pipeline_engine.node_sandbox_commands import _resolve_agent_trace_payload
    from farna.core.secrets_backend import CredentialReferenceError

    factory = _fake_trace_session_factory()
    with (
        patch("farna.db.crud.observability.get_otel_config", new=AsyncMock(return_value=_LANGFUSE_TRACE_CONFIG)),
        patch("farna.db.rls.set_rls_org", new=AsyncMock()),
        patch("farna.core.secrets_backend.create_secrets_backend", new=MagicMock(return_value=MagicMock())),
        patch(
            "farna.core.secrets_backend.resolve_credential",
            new=AsyncMock(side_effect=CredentialReferenceError("langfuse-public", "vault key not found in this organisation")),
        ),
        patch("farna.settings.get_settings", new=MagicMock(return_value=MagicMock(fernet_key="a" * 32))),
        pytest.raises(AgentTraceUnavailableError) as exc_info,
    ):
        await _resolve_agent_trace_payload(
            session_factory=factory,
            org_id=_ORG_ID,
            run_id="run-1",
            node_id="node-1",
            attempt_key="run:run-1:node:node-1:4",
            node_def={"template_id": "opencode"},
            sandbox_mode="llm",
        )
    assert "langfuse-public" in str(exc_info.value)


def test_build_sandbox_envs_omits_trace_env_when_not_enabled() -> None:
    import json

    from farna.core.pipeline_engine.node_sandbox_commands import _build_sandbox_envs

    envs = _build_sandbox_envs(
        run_id="run-1",
        pipeline_id="pipe-1",
        org_id=_ORG_ID,
        input_json="{}",
        sandbox_mode="llm",
        env_vars_extra={},
        runner_bindings={"OPENCODE_API_KEY": "provider-secret"},
        provider_type="e2b",
    )
    assert "LANGFUSE_PUBLIC_KEY" not in envs
    assert "LANGFUSE_SECRET_KEY" not in envs
    assert "LANGFUSE_BASE_URL" not in envs
    parsed = json.loads(envs["OPENCODE_CONFIG_CONTENT"])
    assert "plugin" not in parsed


def test_build_sandbox_envs_injects_trace_env_and_merges_plugin(caplog: pytest.LogCaptureFixture) -> None:
    import json

    from farna.core.egress_broker import EGRESS_BROKER_TOKEN_ENV
    from farna.core.pipeline_engine.node_sandbox_commands import _build_sandbox_envs

    payload = _trace_payload()
    with caplog.at_level(logging.DEBUG):
        envs = _build_sandbox_envs(
            run_id="run-1",
            pipeline_id="pipe-1",
            org_id=_ORG_ID,
            input_json="{}",
            sandbox_mode="llm",
            env_vars_extra={},
            runner_bindings={"OPENCODE_API_KEY": "provider-secret"},
            provider_type="e2b",
            agent_trace=payload,
        )
    assert envs["LANGFUSE_PUBLIC_KEY"] == "pk-lf-test-value"
    assert envs["LANGFUSE_SECRET_KEY"] == "sk-lf-test-value"
    assert envs["LANGFUSE_BASE_URL"] == "https://langfuse.example.com"
    parsed = json.loads(envs["OPENCODE_CONFIG_CONTENT"])
    assert parsed["plugin"] == [
        [
            "@langfuse/opencode-observability-plugin",
            {"tags": ["farna:run_id=run-1", "farna:node_id=node-1", "farna:attempt=4"]},
        ]
    ]
    # The egress broker config that was already composed must survive the merge.
    assert parsed["provider"]["opencode"]["options"]["apiKey"] == envs[EGRESS_BROKER_TOKEN_ENV]
    assert "sk-lf-test-value" not in caplog.text
    assert "pk-lf-test-value" not in caplog.text


async def test_resolve_agent_trace_payload_rejects_missing_setting() -> None:
    from farna.core.opencode_trace_config import AgentTraceUnavailableError
    from farna.core.pipeline_engine.node_sandbox_commands import _resolve_agent_trace_payload

    config = {"agent_trace": {**_LANGFUSE_TRACE_CONFIG["agent_trace"], "project_id": ""}}
    factory = _fake_trace_session_factory()
    with (
        patch("farna.db.crud.observability.get_otel_config", new=AsyncMock(return_value=config)),
        patch("farna.db.rls.set_rls_org", new=AsyncMock()),
        pytest.raises(AgentTraceUnavailableError) as exc_info,
    ):
        await _resolve_agent_trace_payload(
            session_factory=factory,
            org_id=_ORG_ID,
            run_id="run-1",
            node_id="node-1",
            attempt_key="run:run-1:node:node-1:4",
            node_def={"template_id": "opencode"},
            sandbox_mode="llm",
        )
    assert "project_id" in str(exc_info.value)


async def test_resolve_agent_trace_payload_rejects_unsupported_provider() -> None:
    from farna.core.opencode_trace_config import AgentTraceUnavailableError
    from farna.core.pipeline_engine.node_sandbox_commands import _resolve_agent_trace_payload

    config = {"agent_trace": {**_LANGFUSE_TRACE_CONFIG["agent_trace"], "provider": "jaeger"}}
    factory = _fake_trace_session_factory()
    with (
        patch("farna.db.crud.observability.get_otel_config", new=AsyncMock(return_value=config)),
        patch("farna.db.rls.set_rls_org", new=AsyncMock()),
        pytest.raises(AgentTraceUnavailableError) as exc_info,
    ):
        await _resolve_agent_trace_payload(
            session_factory=factory,
            org_id=_ORG_ID,
            run_id="run-1",
            node_id="node-1",
            attempt_key="run:run-1:node:node-1:4",
            node_def={"template_id": "opencode"},
            sandbox_mode="llm",
        )
    assert "not supported" in str(exc_info.value)


async def test_resolve_agent_trace_payload_returns_none_for_invalid_org_id(caplog: pytest.LogCaptureFixture) -> None:
    from farna.core.pipeline_engine.node_sandbox_commands import _resolve_agent_trace_payload

    factory = _fake_trace_session_factory()
    with caplog.at_level(logging.WARNING):
        payload = await _resolve_agent_trace_payload(
            session_factory=factory,
            org_id="not-a-uuid",
            run_id="run-1",
            node_id="node-1",
            attempt_key="run:run-1:node:node-1:4",
            node_def={"template_id": "opencode"},
            sandbox_mode="llm",
        )
    assert payload is None
    assert "sandbox_agent.agent_trace.invalid_org_context" in caplog.text


async def test_resolve_agent_trace_payload_rejects_literal_ref() -> None:
    from farna.core.opencode_trace_config import AgentTraceUnavailableError
    from farna.core.pipeline_engine.node_sandbox_commands import _resolve_agent_trace_payload

    config = {"agent_trace": {**_LANGFUSE_TRACE_CONFIG["agent_trace"], "public_key_ref": "pk-lf-literal"}}
    factory = _fake_trace_session_factory()
    with (
        patch("farna.db.crud.observability.get_otel_config", new=AsyncMock(return_value=config)),
        patch("farna.db.rls.set_rls_org", new=AsyncMock()),
        pytest.raises(AgentTraceUnavailableError) as exc_info,
    ):
        await _resolve_agent_trace_payload(
            session_factory=factory,
            org_id=_ORG_ID,
            run_id="run-1",
            node_id="node-1",
            attempt_key="run:run-1:node:node-1:4",
            node_def={"template_id": "opencode"},
            sandbox_mode="llm",
        )
    assert "secretref://" in str(exc_info.value)


async def test_resolve_agent_trace_payload_reraises_cancelled_settings_read() -> None:
    from farna.core.pipeline_engine.node_sandbox_commands import _resolve_agent_trace_payload

    factory = _fake_trace_session_factory()
    with (
        patch("farna.db.crud.observability.get_otel_config", new=AsyncMock(side_effect=asyncio.CancelledError())),
        patch("farna.db.rls.set_rls_org", new=AsyncMock()),
        pytest.raises(asyncio.CancelledError),
    ):
        await _resolve_agent_trace_payload(
            session_factory=factory,
            org_id=_ORG_ID,
            run_id="run-1",
            node_id="node-1",
            attempt_key="run:run-1:node:node-1:4",
            node_def={"template_id": "opencode"},
            sandbox_mode="llm",
        )


async def test_resolve_agent_trace_payload_reraises_cancelled_credential_resolution() -> None:
    from farna.core.pipeline_engine.node_sandbox_commands import _resolve_agent_trace_payload

    factory = _fake_trace_session_factory()
    with (
        patch("farna.db.crud.observability.get_otel_config", new=AsyncMock(return_value=_LANGFUSE_TRACE_CONFIG)),
        patch("farna.db.rls.set_rls_org", new=AsyncMock()),
        patch("farna.core.secrets_backend.create_secrets_backend", new=MagicMock(return_value=MagicMock())),
        patch("farna.core.secrets_backend.resolve_credential", new=AsyncMock(side_effect=asyncio.CancelledError())),
        patch("farna.settings.get_settings", new=MagicMock(return_value=MagicMock(fernet_key="a" * 32))),
        pytest.raises(asyncio.CancelledError),
    ):
        await _resolve_agent_trace_payload(
            session_factory=factory,
            org_id=_ORG_ID,
            run_id="run-1",
            node_id="node-1",
            attempt_key="run:run-1:node:node-1:4",
            node_def={"template_id": "opencode"},
            sandbox_mode="llm",
        )


async def test_resolve_agent_trace_payload_wraps_unexpected_credential_error() -> None:
    from farna.core.opencode_trace_config import AgentTraceUnavailableError
    from farna.core.pipeline_engine.node_sandbox_commands import _resolve_agent_trace_payload

    factory = _fake_trace_session_factory()
    with (
        patch("farna.db.crud.observability.get_otel_config", new=AsyncMock(return_value=_LANGFUSE_TRACE_CONFIG)),
        patch("farna.db.rls.set_rls_org", new=AsyncMock()),
        patch("farna.core.secrets_backend.create_secrets_backend", new=MagicMock(side_effect=RuntimeError("vault down"))),
        patch("farna.settings.get_settings", new=MagicMock(return_value=MagicMock(fernet_key="a" * 32))),
        pytest.raises(AgentTraceUnavailableError) as exc_info,
    ):
        await _resolve_agent_trace_payload(
            session_factory=factory,
            org_id=_ORG_ID,
            run_id="run-1",
            node_id="node-1",
            attempt_key="run:run-1:node:node-1:4",
            node_def={"template_id": "opencode"},
            sandbox_mode="llm",
        )
    assert "RuntimeError" in str(exc_info.value)


def test_build_sandbox_envs_creates_trace_config_without_existing_content() -> None:
    import json

    from farna.core.pipeline_engine.node_sandbox_commands import _build_sandbox_envs

    envs = _build_sandbox_envs(
        run_id="run-1",
        pipeline_id="pipe-1",
        org_id=_ORG_ID,
        input_json="{}",
        sandbox_mode="llm",
        env_vars_extra={},
        agent_trace=_trace_payload(),
    )
    parsed = json.loads(envs["OPENCODE_CONFIG_CONTENT"])
    assert parsed["plugin"] == [
        [
            "@langfuse/opencode-observability-plugin",
            {"tags": ["farna:run_id=run-1", "farna:node_id=node-1", "farna:attempt=4"]},
        ]
    ]


def test_build_sandbox_envs_fails_loud_when_existing_opencode_config_is_invalid() -> None:
    from farna.core.opencode_trace_config import AgentTraceUnavailableError
    from farna.core.pipeline_engine.node_sandbox_commands import _build_sandbox_envs

    with pytest.raises(AgentTraceUnavailableError):
        _build_sandbox_envs(
            run_id="run-1",
            pipeline_id="pipe-1",
            org_id=_ORG_ID,
            input_json="{}",
            sandbox_mode="llm",
            env_vars_extra={"OPENCODE_CONFIG_CONTENT": "not-json"},
            agent_trace=_trace_payload(),
        )
