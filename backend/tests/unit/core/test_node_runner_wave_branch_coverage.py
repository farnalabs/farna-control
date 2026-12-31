"""Focused changed-lines branch coverage for the wave-1 sandbox decomposition.

The FAR-310 hardening waves extracted ``_sandbox_agent_impl`` into phase
helpers. The wider suite only ever enters one arm of several guard branches on
these helpers, which leaves the changed-lines branch gate short. These tests
drive the extracted helpers directly to exercise the other arm: missing SDK
stdout, over-cap stderr on the stall/finalise paths, no bridge definitions, an
attempt-keyed streaming writer, and the artifact-writer short-circuit.

No DB, no Docker, no network.
"""

from __future__ import annotations

import asyncio
from types import SimpleNamespace
from typing import Any, Self
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

import farna.core.pipeline_engine.node_runner as nr
from farna.core.pipeline_engine import node_provider_seams
from farna.core.pipeline_engine.sandbox_agent import execution as sandbox_execution
from farna.core.pipeline_engine.sandbox_agent import interpretation as sandbox_interpretation

_ORG_ID = "11111111-2222-3333-4444-555555555555"
_RUN_ID = "run-1"


def _state(**overrides: Any) -> nr._SandboxDispatchState:
    state = nr._SandboxDispatchState(
        exec_ctx=nr._SandboxExecContext(
            session_factory=None,
            org_id=_ORG_ID,
            run_id=_RUN_ID,
            node_id="n1",
            claim_lease=None,
            sandbox_timeout=60,
            provider="e2b",
        )
    )
    for key, value in overrides.items():
        setattr(state, key, value)
    return state


def test_init_exec_artifact_writer_skips_broker_and_writer_without_run_id() -> None:
    """No run id short-circuits both the broker lookup and the writer build."""
    writer, broker = nr._sandbox_init_exec_artifact_writer(run_id="", org_id=_ORG_ID, node_id="n1", attempt_key=None)
    assert writer is None
    assert broker is None


async def test_retain_stall_evidence_prefers_longer_sdk_stdout_and_over_cap_stderr() -> None:
    """An SDK cmd_result with longer stdout wins, cleans a live writer, and
    persists over-cap stderr (the non-None cmd_result arm)."""
    cleanup = MagicMock()
    writer = SimpleNamespace(finalized=False, cleanup=cleanup)
    sandbox = MagicMock()
    sandbox.kill = AsyncMock()
    state = _state(
        sandbox=sandbox,
        sandbox_id="sb-1",
        dispatch_provider=None,
        attempt_key="ak-1",
        streaming_writer_instance=writer,
        exit_code=1,
        stdout_len=10,
        stderr_len=999,
        stdout_truncated=True,
        agent_stdout_raw="short",
        agent_stderr_raw="e" * 999,
        stall_reason="stalled",
    )
    cmd_result = SimpleNamespace(stdout="a much longer sdk stdout payload")
    persist_out = MagicMock(return_value={"stream": "stdout"})
    persist_err = MagicMock(return_value={"stream": "stderr"})
    with (
        patch.object(node_provider_seams, "_read_log_tail_via_provider", new=AsyncMock(return_value="")),
        patch.object(sandbox_execution, "_persist_full_stdout_artifact", new=persist_out),
        patch.object(sandbox_execution, "_persist_full_stderr_artifact", new=persist_err),
        patch.object(sandbox_execution, "_retain_raw_output_marker", new=AsyncMock(return_value=None)),
    ):
        _command_error, source = await nr._sandbox_retain_stall_evidence(
            state,
            cmd_result=cmd_result,
            node_id="n1",
            run_id=_RUN_ID,
            org_id=_ORG_ID,
            session_factory=None,
            sandbox_timeout=60,
            delivery_sentinel=None,
            stdout_cap=4,
            _resolved_provider="e2b",
        )
    assert source == cmd_result.stdout
    cleanup.assert_called_once()
    persist_out.assert_called_once()
    persist_err.assert_called_once()


async def test_retain_stall_evidence_keeps_raw_stdout_when_sdk_stdout_is_shorter() -> None:
    """A shorter SDK stdout never replaces the captured raw stdout."""
    sandbox = MagicMock()
    sandbox.kill = AsyncMock()
    state = _state(
        sandbox=sandbox,
        sandbox_id="sb-1",
        attempt_key="ak-1",
        exit_code=0,
        agent_stdout_raw="a longer raw stdout",
        agent_stderr_raw="",
        stdout_truncated=False,
        stderr_len=0,
    )
    with (
        patch.object(node_provider_seams, "_read_log_tail_via_provider", new=AsyncMock(return_value="")),
        patch.object(sandbox_execution, "_retain_raw_output_marker", new=AsyncMock(return_value=None)),
    ):
        _command_error, source = await nr._sandbox_retain_stall_evidence(
            state,
            cmd_result=SimpleNamespace(stdout="x"),
            node_id="n1",
            run_id=_RUN_ID,
            org_id=_ORG_ID,
            session_factory=None,
            sandbox_timeout=60,
            delivery_sentinel=None,
            stdout_cap=4,
            _resolved_provider="e2b",
        )
    assert source == "a longer raw stdout"


async def test_wrap_command_with_bridge_without_definitions_keeps_command() -> None:
    """An enabled config with zero bound guardrails is inert: no env wiring."""
    envs: dict[str, str] = {}
    with patch(
        "farna.core.guardrails.loop_intercept.load_loop_intercept_guardrails",
        new=AsyncMock(return_value=[]),
    ):
        result = await nr._sandbox_wrap_command_with_bridge(
            _state(),
            node_id="n1",
            run_id=_RUN_ID,
            org_id=_ORG_ID,
            session_factory=None,
            state={},
            rendered_agent_command="python3 /home/user/main.py",
            loop_intercept_config=SimpleNamespace(enabled=True),
            sandbox_envs=envs,
            _resolved_provider="e2b",
        )
    assert result == "python3 /home/user/main.py"
    assert envs == {}


async def test_finalise_envelope_persists_over_cap_stderr() -> None:
    """Over-cap stderr is persisted to the artifact store on the success path."""
    state = _state(
        attempt_key="ak-1",
        agent_stdout_raw="out",
        agent_stderr_raw="e" * 30,
        agent_stdout="out",
        agent_stderr="e" * 30,
        output_json={"status": "completed"},
        pr_url="",
        exit_code=0,
        elapsed=1.0,
        cost_estimate_usd=0.0,
        stdout_len=3,
        stderr_len=30,
        stdout_truncated=False,
        drift_results=[],
        stall_reason=None,
        artifact_writer=None,
        streaming_writer_instance=None,
    )
    interpreted = nr._SandboxInterpretation(
        status="completed",
        result_summary="ok",
        changed_files=[],
        agent_status=None,
        agent_outcome=None,
        sandbox_session_lost=False,
    )
    persist_err = MagicMock(return_value={"stream": "stderr"})
    envelope = {"telemetry": {"status": "completed"}}
    with (
        patch.object(sandbox_interpretation, "_finalize_artifact_writer", new=AsyncMock(return_value=None)),
        patch.object(sandbox_interpretation, "_persist_full_stderr_artifact", new=persist_err),
        patch.object(sandbox_interpretation, "_build_sandbox_node_envelope", new=MagicMock(return_value=envelope)),
    ):
        result = await nr._sandbox_finalise_envelope(
            state,
            interpreted,
            node_id="n1",
            run_id=_RUN_ID,
            org_id=_ORG_ID,
            session_factory=None,
            sandbox_mode="script",
            delivery_sentinel=None,
            stdout_cap=4,
            _resolved_provider="e2b",
        )
    assert result is envelope
    persist_err.assert_called_once()


def _build_exec_runtime(state: nr._SandboxDispatchState) -> nr._SandboxExecRuntime:
    return nr._sandbox_build_exec_runtime(
        state,
        nr._SandboxBuildExecRuntimeRequest(
            node_id="n1",
            run_id=_RUN_ID,
            org_id=_ORG_ID,
            sandbox_mode="script",
            stdout_retention_mode="tail",
            resource_limits=None,
            enable_heartbeat=False,
            watch_log_path=None,
            stdout_percentage_delta=None,
            watch_globs=[],
            wallclock_budget_seconds=None,
            stall_timeout_override=None,
            start_time=0.0,
            stdout_cap=1024,
            drained_chunks=[],
            _resolved_provider="e2b",
        ),
    )


def test_build_exec_runtime_initialises_streaming_writer_for_attempt_key() -> None:
    """A set attempt key builds the uncapped streaming stdout writer."""
    state = _state(attempt_key="ak-1", sandbox=MagicMock())
    with (
        patch.object(sandbox_execution, "_sandbox_resolve_stall_window", return_value=(SimpleNamespace(), 10)),
        patch.object(sandbox_execution, "_SandboxWatchdog", return_value=MagicMock()),
        patch("farna.core.artifacts.store.get_store", return_value=MagicMock()),
        patch("farna.core.artifacts.streaming.StreamingArtifactWriter", return_value=MagicMock()),
    ):
        runtime = _build_exec_runtime(state)
    assert state.streaming_writer_instance is not None
    assert runtime.watchdog is not None


def test_build_exec_runtime_skips_streaming_writer_without_attempt_key() -> None:
    """No attempt key leaves the streaming writer unbound."""
    state = _state(attempt_key=None, sandbox=MagicMock())
    with (
        patch.object(sandbox_execution, "_sandbox_resolve_stall_window", return_value=(SimpleNamespace(), 10)),
        patch.object(sandbox_execution, "_SandboxWatchdog", return_value=MagicMock()),
    ):
        runtime = _build_exec_runtime(state)
    assert state.streaming_writer_instance is None
    assert runtime.watchdog is not None


def _watchdog() -> Any:
    return sandbox_execution._SandboxWatchdog(
        sandbox=MagicMock(),
        stall=MagicMock(),
        node_id="n1",
        run_id=_RUN_ID,
        watch=sandbox_execution._WatchdogWatchConfig(log_path=None, globs=[], percentage_delta=None),
        resource_limits=None,
        sandbox_mode="script",
        stream_broker=None,
        drained_chunks=[],
        wall_clock=sandbox_execution._WatchdogWallClock(None, 0.0),
    )


def test_on_stderr_without_artifact_writer_skips_append() -> None:
    """on_stderr with no side-car writer still touches heartbeat and never appends."""
    watchdog = _watchdog()
    watchdog.on_stderr("stderr-chunk")
    watchdog._stall.touch.assert_any_call("heartbeat")
    assert watchdog._artifact_writer is None


async def test_probe_filesystem_invalid_list_is_ignored() -> None:
    """A non-iterable provider ``files`` value is logged and ignored, not raised."""
    watchdog = _watchdog()
    watchdog._fs_last_stat = 0.0
    with patch.object(
        sandbox_execution._provider_seams,
        "_list_fs_entries_via_provider",
        new=AsyncMock(return_value=SimpleNamespace(files=5)),
    ):
        await watchdog.probe_filesystem()
    assert not watchdog._fs_state
    watchdog._stall.touch.assert_not_called()


async def test_exec_phase_missing_watchdog_without_cause_raises_runtime_error() -> None:
    """A runtime that yields no watchdog and no exception raises the synthetic RuntimeError."""
    state = _state(sandbox=MagicMock())
    request = nr._SandboxApplyPolicyExecRequest(
        node_id="n1",
        run_id=_RUN_ID,
        org_id=_ORG_ID,
        pipeline_id="pipe-1",
        session_factory=None,
        state={},
        node_def={"id": "n1"},
        sandbox_mode="script",
        rendered_agent_command="python3 /home/user/main.py",
        sandbox_timeout=60,
        start_time=0.0,
        stdout_cap=1024,
        stdout_retention_mode="tail",
        resource_limits=None,
        read_only=False,
        git_credentials=None,
        single_pr_per_run=False,
        delivery_sentinel=None,
        enable_heartbeat=False,
        watch_log_path=None,
        stdout_percentage_delta=None,
        watch_globs=[],
        wallclock_budget_seconds=None,
        stall_timeout_override=None,
        loop_intercept_config=None,
        drained_chunks=[],
        _resolved_provider="e2b",
    )
    with (
        patch.object(sandbox_execution, "_sandbox_apply_runtime_policy", new=AsyncMock(return_value=None)),
        patch.object(sandbox_execution, "_sandbox_build_exec_runtime", new=MagicMock(return_value=SimpleNamespace(watchdog=None))),
        patch.object(
            sandbox_execution,
            "_sandbox_prepare_command",
            new=AsyncMock(return_value=SimpleNamespace(sandbox_envs={}, wrapped_command="true")),
        ),
        patch.object(sandbox_execution, "_sandbox_exec_command", new=AsyncMock(return_value=(None, None))),
        pytest.raises(RuntimeError, match="watchdog was not constructed"),
    ):
        await sandbox_execution._sandbox_apply_policy_and_exec(
            state,
            nr._SandboxMaterialisation(schema_dir={}, input_json="{}", env_vars_extra={}),
            request,
        )


async def test_retain_stall_evidence_fresh_log_read_cancellation_propagates() -> None:
    """A CancelledError from the fresh stall-log read propagates unchanged."""
    state = _state(
        sandbox=MagicMock(),
        sandbox_id="sb-1",
        dispatch_provider=None,
        attempt_key=None,
        streaming_writer_instance=None,
        exit_code=-1,
        stdout_len=0,
        stderr_len=0,
        stdout_truncated=False,
        agent_stdout_raw="",
        agent_stderr_raw="",
        stall_reason="stalled",
    )
    state.sandbox.kill = AsyncMock()
    with (
        patch.object(node_provider_seams, "_read_diagnostic_log_tail_via_provider", new=AsyncMock(return_value=None)),
        patch.object(node_provider_seams, "_read_file_via_provider", new=AsyncMock(side_effect=asyncio.CancelledError)),
        pytest.raises(asyncio.CancelledError),
    ):
        await sandbox_execution._sandbox_retain_stall_evidence(
            state,
            cmd_result=None,
            node_id="n1",
            run_id=_RUN_ID,
            org_id=_ORG_ID,
            session_factory=None,
            sandbox_timeout=60,
            delivery_sentinel=None,
            stdout_cap=100,
            _resolved_provider="e2b",
        )


async def test_retain_stall_evidence_skips_streaming_cleanup_without_writer() -> None:
    """No streaming writer to clean up still persists the over-cap stdout artifact."""
    sandbox = MagicMock()
    sandbox.kill = AsyncMock()
    state = _state(
        sandbox=sandbox,
        sandbox_id="sb-1",
        dispatch_provider=None,
        attempt_key=None,
        streaming_writer_instance=None,
        exit_code=1,
        stdout_len=200,
        stderr_len=0,
        stdout_truncated=True,
        agent_stdout_raw="a" * 200,
        agent_stderr_raw="",
        stall_reason="stalled",
    )
    persist_out = MagicMock(return_value={"stream": "stdout"})
    with (
        patch.object(node_provider_seams, "_read_diagnostic_log_tail_via_provider", new=AsyncMock(return_value=None)),
        patch.object(sandbox_execution, "_persist_full_stdout_artifact", new=persist_out),
        patch.object(sandbox_execution, "_retain_raw_output_marker", new=AsyncMock(return_value=None)),
    ):
        await sandbox_execution._sandbox_retain_stall_evidence(
            state,
            cmd_result=SimpleNamespace(stdout="", stderr=""),
            node_id="n1",
            run_id=_RUN_ID,
            org_id=_ORG_ID,
            session_factory=None,
            sandbox_timeout=60,
            delivery_sentinel=None,
            stdout_cap=100,
            _resolved_provider="e2b",
        )
    persist_out.assert_called_once()


async def test_read_output_json_without_cmd_result_leaves_output_untouched() -> None:
    """No command result skips the output.json read and preserves the state value."""
    state = _state(sandbox_id="sb-1", dispatch_provider=None, exit_code=-1, stdout_len=0, stderr_len=0, output_json={"keep": True})
    raw_output, output_read_error = await sandbox_execution._sandbox_read_output_json(
        state,
        cmd_result=None,
        node_id="n1",
        command_error="",
        sandbox_timeout=60,
        start_time=0.0,
        _resolved_provider="e2b",
    )
    assert raw_output == ""
    assert output_read_error == ""
    assert state.output_json == {"keep": True}


async def test_final_drain_and_drift_cancelled_detection_propagates() -> None:
    """A CancelledError from drift detection is re-raised, not swallowed."""
    state = _state(resolved_workspace_inputs=[SimpleNamespace(dest="/home/user/repo")], drift_results=[])
    watchdog = SimpleNamespace(drain_sandbox_log=AsyncMock())
    with (
        patch(
            "farna.core.pipeline_engine.workspace_input_orchestration.detect_workspace_input_drift",
            new=AsyncMock(side_effect=asyncio.CancelledError),
        ),
        pytest.raises(asyncio.CancelledError),
    ):
        await sandbox_execution._sandbox_final_drain_and_drift(
            state,
            node_id="n1",
            run_id=_RUN_ID,
            org_id=_ORG_ID,
            session_factory=None,
            watchdog=watchdog,
        )
    assert not state.drift_results


async def test_final_drain_and_drift_audit_failure_is_swallowed() -> None:
    """A drift audit write failure is logged and swallowed; drift results still publish."""

    class _Begin:
        async def __aenter__(self) -> None:
            return None

        async def __aexit__(self, *exc: object) -> bool:
            return False

    class _Session:
        def begin(self) -> _Begin:
            return _Begin()

        async def __aenter__(self) -> Self:
            return self

        async def __aexit__(self, *exc: object) -> bool:
            return False

    drift = SimpleNamespace(dest="/home/user/repo", final_sha="a" * 40)
    state = _state(resolved_workspace_inputs=[SimpleNamespace(dest="/home/user/repo")], drift_results=[])
    watchdog = SimpleNamespace(drain_sandbox_log=AsyncMock())
    with (
        patch(
            "farna.core.pipeline_engine.workspace_input_orchestration.detect_workspace_input_drift",
            new=AsyncMock(return_value=[drift]),
        ),
        patch.object(sandbox_execution, "set_rls_org", new=AsyncMock(side_effect=RuntimeError("audit boom"))),
    ):
        await sandbox_execution._sandbox_final_drain_and_drift(
            state,
            node_id="n1",
            run_id="aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee",
            org_id=_ORG_ID,
            session_factory=_Session,
            watchdog=watchdog,
        )
    assert state.drift_results == [drift]


async def test_finalize_artifact_writer_cancellation_propagates() -> None:
    """A CancelledError from writer.finalize re-raises; best-effort never swallows it."""
    writer = SimpleNamespace(enabled=True, finalize=MagicMock(side_effect=asyncio.CancelledError))
    with pytest.raises(asyncio.CancelledError):
        await sandbox_interpretation._finalize_artifact_writer(
            writer,
            session_factory=None,
            run_id=_RUN_ID,
            org_id=_ORG_ID,
            node_id="n1",
            attempt_key="ak-1",
        )


async def test_derive_status_maps_agent_outcome_and_session_lost() -> None:
    """_sandbox_derive_status surfaces the raw outcome and fails a lost session."""
    state = _state(exit_code=0, elapsed=1.0, cost_estimate_usd=0.0, pr_url="")
    watchdog = SimpleNamespace(budget_killed=False)
    with patch.object(sandbox_interpretation, "_is_sandbox_session_lost_echo", lambda _out: False):
        outcome = await sandbox_interpretation._sandbox_derive_status(
            state,
            output_json={"summary": "ok", "status": "completed", "outcome": "error"},
            command_error="",
            watchdog=watchdog,
            sandbox_mode="llm",
            node_id="n1",
        )
    assert outcome.agent_outcome == "error"
    assert outcome.status == "completed"

    lost_state = _state(exit_code=0, elapsed=1.0, cost_estimate_usd=0.0, pr_url="")
    with patch.object(sandbox_interpretation, "_is_sandbox_session_lost_echo", lambda _out: True):
        lost = await sandbox_interpretation._sandbox_derive_status(
            lost_state,
            output_json={"summary": "ok", "status": "completed", "outcome": "error"},
            command_error="",
            watchdog=watchdog,
            sandbox_mode="llm",
            node_id="n1",
        )
    assert lost.status == "failed"
    assert lost.sandbox_session_lost
    assert lost.agent_status is None
    assert lost.agent_outcome is None


async def test_exec_phase_propagates_agent_bundle_grant_error() -> None:
    """FAR-3522: an AgentBundleGrantError inside the command try propagates."""
    from farna.core.agent_bundle_grants import AgentBundleGrantError

    state = _state(sandbox=MagicMock())
    request = nr._SandboxApplyPolicyExecRequest(
        node_id="n1",
        run_id=_RUN_ID,
        org_id=_ORG_ID,
        pipeline_id="pipe-1",
        session_factory=None,
        state={},
        node_def={"id": "n1"},
        sandbox_mode="script",
        rendered_agent_command="python3 /home/user/main.py",
        sandbox_timeout=60,
        start_time=0.0,
        stdout_cap=1024,
        stdout_retention_mode="tail",
        resource_limits=None,
        read_only=False,
        git_credentials=None,
        single_pr_per_run=False,
        delivery_sentinel=None,
        enable_heartbeat=False,
        watch_log_path=None,
        stdout_percentage_delta=None,
        watch_globs=[],
        wallclock_budget_seconds=None,
        stall_timeout_override=None,
        loop_intercept_config=None,
        drained_chunks=[],
        _resolved_provider="e2b",
    )
    with (
        patch.object(sandbox_execution, "_sandbox_apply_runtime_policy", new=AsyncMock(return_value=None)),
        patch.object(
            sandbox_execution,
            "_sandbox_build_exec_runtime",
            new=MagicMock(return_value=SimpleNamespace(watchdog=MagicMock())),
        ),
        patch.object(
            sandbox_execution,
            "_sandbox_prepare_command",
            new=AsyncMock(side_effect=AgentBundleGrantError("bootstrap.runtime_missing", "missing")),
        ),
        pytest.raises(AgentBundleGrantError, match=r"bootstrap\.runtime_missing"),
    ):
        await sandbox_execution._sandbox_apply_policy_and_exec(
            state,
            nr._SandboxMaterialisation(schema_dir={}, input_json="{}", env_vars_extra={}),
            request,
        )
