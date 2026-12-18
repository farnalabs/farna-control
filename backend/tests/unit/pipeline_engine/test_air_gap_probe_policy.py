"""Air-gap probe policy (FAR-2977).

FAR-1784 enforces the air-gap substrate boundary at dispatch: an E2B sandbox
cannot be CREATED while the mode is on. This module pins the follow-up policy
for a RETAINED E2B sandbox that already exists (created before the mode was
enabled, or by a run in flight when the toggle flipped). The five DIRECT probe
seams that would contact the vendor — log tail, file read, file write, file
stat, file listing — are REFUSED with the typed ``AirGapProbeRefusedError``
BEFORE a provider is built or contacted. The DIAGNOSTIC/terminal paths that
compose those probes (the stall-evidence path, the invalid-output and
schema-failure arms, and the generic-exception trace) call a wrapper that
catches the refusal and degrades to ``""`` — so no vendor contact escapes, but
they keep their own terminal error class instead of surfacing the refusal.

The policy chosen is option A: refuse, and document that retained E2B sandboxes
are not observable while the mode is on. OFF mode keeps the pre-FAR-2977
behaviour byte-for-byte, and a non-E2B (in-perimeter) provider is unaffected.

All tests are mocked — no E2B, no network.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable, Generator
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

import farna.core.pipeline_engine.node_runner as nr
from farna.core.air_gap import AIR_GAP_MODE_KEY
from farna.core.pipeline_engine import node_provider_seams
from farna.core.pipeline_engine.error_codes import (
    ERROR_CODE_REGISTRY,
    LEGACY_ALIASES,
    error_code_map_conflicts,
    map_legacy_code,
)
from farna.core.pipeline_engine.sandbox_agent import execution as sandbox_execution
from farna.core.pipeline_engine.sandbox_agent import interpretation as sandbox_interpretation
from farna.core.runtime_config.store import RuntimeConfigStore, get_runtime_config_store
from farna.core.runtime_provider import RuntimeProviderError

_ORG_ID = "11111111-2222-3333-4444-555555555555"
_RUN_ID = "run-far-2977"
_SANDBOX_REF = "sbx-retained"
_E2B_KEY = "test-e2b-key"


@pytest.fixture
def enable_air_gap() -> Generator[None, None, None]:
    """Turn the FAR-1784 air-gap toggle ON for one test, then restore OFF."""
    RuntimeConfigStore.reset()
    get_runtime_config_store().set_override(AIR_GAP_MODE_KEY, "true")
    yield
    RuntimeConfigStore.reset()


@pytest.fixture
def disable_air_gap() -> Generator[None, None, None]:
    """Guarantee the air-gap toggle is OFF for one test (the default)."""
    RuntimeConfigStore.reset()
    yield
    RuntimeConfigStore.reset()


class _RecordingProvider:
    """In-memory probe provider that records every call the guard must prevent."""

    provider_id = "e2b"

    def __init__(self) -> None:
        self.log_calls: list[tuple[str, int]] = []
        self.read_calls: list[tuple[str, str]] = []
        self.write_calls: list[tuple[str, str, bytes]] = []
        self.info_calls: list[tuple[str, str]] = []
        self.list_calls: list[tuple[str, str]] = []

    async def read_log_tail(self, provider_ref: str, *, max_bytes: int) -> bytes:
        self.log_calls.append((provider_ref, max_bytes))
        return b"log tail"

    async def read_file(self, provider_ref: str, path: str) -> bytes:
        self.read_calls.append((provider_ref, path))
        return b"file contents"

    async def write_file(self, provider_ref: str, path: str, data: bytes) -> None:
        self.write_calls.append((provider_ref, path, bytes(data)))

    async def get_info(self, provider_ref: str, path: str) -> Any:
        self.info_calls.append((provider_ref, path))
        return SimpleNamespace(size=1)

    async def list_files(self, provider_ref: str, path: str) -> list[str]:
        self.list_calls.append((provider_ref, path))
        return ["/home/user/artifact.txt"]

    def assert_untouched(self) -> None:
        assert not self.log_calls
        assert not self.read_calls
        assert not self.write_calls
        assert not self.info_calls
        assert not self.list_calls


def _e2b_key_env(monkeypatch: pytest.MonkeyPatch) -> None:
    """Provide an E2B key so an UNGUARDED probe would really build a provider."""
    monkeypatch.setenv("FARNA_CONTROL_E2B_API_KEY", _E2B_KEY)
    monkeypatch.setenv("E2B_API_KEY", _E2B_KEY)


# ---------------------------------------------------------------------------
# The four probe entrypoints, invoked the same way their production callers do.
# ---------------------------------------------------------------------------


async def _probe_log_tail() -> str:
    return await nr._read_log_tail_via_provider(_SANDBOX_REF, provider_type=None)


async def _probe_read_file() -> str:
    return await nr._read_file_via_provider(_SANDBOX_REF, "/home/user/output.json", provider_type=None)


async def _probe_write_file() -> None:
    await nr._write_file_via_provider(_SANDBOX_REF, "/home/user/prompt.md", "hello", provider_type=None)


async def _probe_file_stat() -> Any:
    return await nr._get_info_via_provider(_SANDBOX_REF, "/home/user/artifact.txt", provider_type=None)


async def _probe_file_listing() -> Any:
    return await nr._list_fs_entries_via_provider(
        _SANDBOX_REF,
        "/home/user",
        watch_log_path=None,
        watch_globs=["*"],
        provider_type=None,
    )


def _evidence_state(*, dispatch_provider: Any = None) -> nr._SandboxDispatchState:
    ctx = nr._SandboxExecContext(
        session_factory=None,
        org_id=_ORG_ID,
        run_id=_RUN_ID,
        node_id="n1",
        claim_lease=None,
        sandbox_timeout=60,
        provider="e2b",
    )
    state = nr._SandboxDispatchState(exec_ctx=ctx)
    state.sandbox = MagicMock(kill=AsyncMock())
    state.sandbox_id = _SANDBOX_REF
    state.dispatch_provider = dispatch_provider
    return state


async def _probe_evidence_grounding(*, provider_type: str = "e2b", provider: Any = None) -> tuple[str, str]:
    """Drive the evidence-retention probe (a RETAINED sandbox's evidence read)."""
    state = _evidence_state(dispatch_provider=provider)
    return await nr._sandbox_retain_stall_evidence(
        state,
        cmd_result=None,
        node_id="n1",
        run_id=_RUN_ID,
        org_id=_ORG_ID,
        session_factory=None,
        sandbox_timeout=60,
        delivery_sentinel=None,
        stdout_cap=100_000,
        _resolved_provider=provider_type,
    )


#: The five DIRECT probe seams that raise under air-gap. ``evidence-grounding``
#: is deliberately NOT here: it drives ``_sandbox_retain_stall_evidence``, a
#: DIAGNOSTIC/terminal path that must degrade an air-gap refusal (kill + retain
#: + keep its terminal classification), covered separately below.
_PROBES: dict[str, Callable[[], Awaitable[Any]]] = {
    "log-tail": _probe_log_tail,
    "read-file": _probe_read_file,
    "write-file": _probe_write_file,
    "file-stat": _probe_file_stat,
    "file-listing": _probe_file_listing,
}


# ---------------------------------------------------------------------------
# Air-gap ON: every E2B probe is refused BEFORE any provider call.
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("probe", list(_PROBES), ids=list(_PROBES))
async def test_air_gap_on_refuses_e2b_probe_before_any_provider_call(
    probe: str,
    enable_air_gap: None,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Air-gap ON refuses each probe with the typed error, contacting nothing."""
    _e2b_key_env(monkeypatch)
    provider = _RecordingProvider()
    build_log = MagicMock(return_value=provider)
    build_file = MagicMock(return_value=provider)
    monkeypatch.setattr(node_provider_seams, "_build_log_tail_provider", build_log)
    monkeypatch.setattr(node_provider_seams, "_build_file_io_provider", build_file)

    with pytest.raises(nr.AirGapProbeRefusedError) as excinfo:
        await _PROBES[probe]()

    error = excinfo.value
    assert isinstance(error, RuntimeProviderError)
    # The error names the retained sandbox ref and the operation.
    assert _SANDBOX_REF in str(error)
    assert error.sandbox_ref == _SANDBOX_REF
    # No provider was built or contacted on refusal.
    build_log.assert_not_called()
    build_file.assert_not_called()
    provider.assert_untouched()


@pytest.mark.parametrize(
    ("provider_type", "expected_operation"),
    [("e2b", "read file"), (None, "log tail")],
    ids=["e2b-profile-read-file", "legacy-log-tail"],
)
async def test_refusal_message_names_the_operation(
    provider_type: str | None,
    expected_operation: str,
    enable_air_gap: None,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The typed error names the specific operation attempted."""
    monkeypatch.setattr(node_provider_seams, "_build_log_tail_provider", MagicMock())
    monkeypatch.setattr(node_provider_seams, "_build_file_io_provider", MagicMock())
    probe = nr._read_file_via_provider(_SANDBOX_REF, "/home/user/output.json", provider_type=provider_type) if expected_operation == "read file" else nr._read_log_tail_via_provider(_SANDBOX_REF, provider_type=provider_type)
    with pytest.raises(nr.AirGapProbeRefusedError) as excinfo:
        await probe
    assert excinfo.value.operation == expected_operation
    assert expected_operation in str(excinfo.value)
    assert "air-gap mode" in str(excinfo.value)
    assert "Destroy the retained sandbox" in str(excinfo.value)


# ---------------------------------------------------------------------------
# Air-gap OFF: the pre-FAR-2977 behaviour is unchanged.
# ---------------------------------------------------------------------------


async def test_air_gap_off_log_tail_still_probes(disable_air_gap: None, monkeypatch: pytest.MonkeyPatch) -> None:
    """OFF mode: the log-tail probe reaches the provider and returns its tail."""
    _e2b_key_env(monkeypatch)
    provider = _RecordingProvider()
    monkeypatch.setattr(node_provider_seams, "_build_log_tail_provider", MagicMock(return_value=provider))

    assert await nr._read_log_tail_via_provider(_SANDBOX_REF, provider_type=None) == "log tail"
    assert provider.log_calls == [(_SANDBOX_REF, 6000)]


async def test_air_gap_off_read_file_still_probes(disable_air_gap: None, monkeypatch: pytest.MonkeyPatch) -> None:
    """OFF mode: the file read reaches the provider and returns its content."""
    _e2b_key_env(monkeypatch)
    provider = _RecordingProvider()
    monkeypatch.setattr(node_provider_seams, "_build_file_io_provider", MagicMock(return_value=provider))

    content = await nr._read_file_via_provider(_SANDBOX_REF, "/home/user/output.json", provider_type=None)
    assert content == "file contents"
    assert provider.read_calls == [(_SANDBOX_REF, "/home/user/output.json")]


async def test_air_gap_off_write_file_still_probes(disable_air_gap: None, monkeypatch: pytest.MonkeyPatch) -> None:
    """OFF mode: the file write reaches the provider with the UTF-8 payload."""
    _e2b_key_env(monkeypatch)
    provider = _RecordingProvider()
    monkeypatch.setattr(node_provider_seams, "_build_file_io_provider", MagicMock(return_value=provider))

    await nr._write_file_via_provider(_SANDBOX_REF, "/home/user/prompt.md", "hello", provider_type=None)
    assert provider.write_calls == [(_SANDBOX_REF, "/home/user/prompt.md", b"hello")]


async def test_air_gap_off_evidence_grounding_still_probes(disable_air_gap: None, monkeypatch: pytest.MonkeyPatch) -> None:
    """OFF mode: the evidence-retention probe still reads the sandbox log/files."""
    _e2b_key_env(monkeypatch)
    provider = _RecordingProvider()
    monkeypatch.setattr(node_provider_seams, "_build_log_tail_provider", MagicMock(return_value=provider))
    monkeypatch.setattr(node_provider_seams, "_build_file_io_provider", MagicMock(return_value=provider))
    marker = AsyncMock(return_value=None)
    with patch.object(sandbox_execution, "_retain_raw_output_marker", new=marker):
        await _probe_evidence_grounding()

    # Both the pre-kill log tail and the fresh log-file read reached the provider.
    assert provider.log_calls == [(_SANDBOX_REF, 6000)]
    assert provider.read_calls == [(_SANDBOX_REF, nr._SANDBOX_LOG_PATH)]


# ---------------------------------------------------------------------------
# A non-E2B (in-perimeter) provider still probes even with air-gap ON.
# ---------------------------------------------------------------------------


async def test_air_gap_on_non_e2b_provider_still_probes(enable_air_gap: None) -> None:
    """Air-gap ON must not block a kubernetes/docker-borrowed provider probe."""
    provider = _RecordingProvider()
    content = await nr._read_file_via_provider(
        _SANDBOX_REF,
        "/home/user/output.json",
        provider_type="kubernetes",
        borrowed_provider=provider,
    )
    assert content == "file contents"
    assert provider.read_calls == [(_SANDBOX_REF, "/home/user/output.json")]


async def test_air_gap_on_non_e2b_evidence_grounding_still_probes(enable_air_gap: None) -> None:
    """Air-gap ON: an evidence probe on a kubernetes-borrowed provider still reads."""
    provider = _RecordingProvider()
    marker = AsyncMock(return_value=None)
    with patch.object(sandbox_execution, "_retain_raw_output_marker", new=marker):
        await _probe_evidence_grounding(provider_type="kubernetes", provider=provider)

    assert provider.log_calls == [(_SANDBOX_REF, 6000)]
    assert provider.read_calls == [(_SANDBOX_REF, nr._SANDBOX_LOG_PATH)]


# ---------------------------------------------------------------------------
# FAR-2977: a DIAGNOSTIC log-tail fetch degrades an air-gap refusal to "".
#
# ``_read_log_tail_via_provider`` is the ENFORCEMENT seam and still refuses the
# E2B route (above). Its diagnostic/terminal callers must not let that refusal
# mask their own terminal classification — a stall/timeout must stay the
# retryable ``SandboxNodeFailedError``, the invalid-output and schema-failure
# arms must keep their own error class, and the generic-exception arm must not
# replace the original dispatch failure. These tests drive each terminal helper
# directly with air-gap ON (a retained sandbox that outlived the toggle) and
# assert the classification the operator sees, plus that the stall path still
# kills the sandbox and retains its evidence.
# ---------------------------------------------------------------------------


async def _run_stall_evidence(enable_air_gap: None, monkeypatch: pytest.MonkeyPatch) -> tuple[nr._SandboxDispatchState, AsyncMock, MagicMock]:
    """Drive ``_sandbox_retain_stall_evidence`` under air-gap, returning state, marker and provider builder."""
    build_log = MagicMock()
    monkeypatch.setattr(node_provider_seams, "_build_log_tail_provider", build_log)
    monkeypatch.setattr(node_provider_seams, "_build_file_io_provider", MagicMock())
    state = _evidence_state()
    state.stall_reason = "stalled"
    marker = AsyncMock(return_value=None)
    with patch.object(sandbox_execution, "_retain_raw_output_marker", new=marker):
        command_error, _source = await nr._sandbox_retain_stall_evidence(
            state,
            cmd_result=None,
            node_id="n1",
            run_id=_RUN_ID,
            org_id=_ORG_ID,
            session_factory=None,
            sandbox_timeout=60,
            delivery_sentinel=None,
            stdout_cap=100_000,
            _resolved_provider="e2b",
        )
    assert command_error == "stalled"
    return state, marker, build_log


async def test_air_gap_on_evidence_grounding_still_kills_and_retains(enable_air_gap: None, monkeypatch: pytest.MonkeyPatch) -> None:
    """The stall-evidence path degrades the refusal but still kills + retains."""
    state, marker, build_log = await _run_stall_evidence(enable_air_gap, monkeypatch)

    # The log-tail probe was refused (no vendor provider built) and degraded.
    build_log.assert_not_called()
    # The sandbox was still killed and the raw evidence still retained.
    state.sandbox.kill.assert_awaited()
    marker.assert_awaited_once()


async def test_air_gap_on_stall_path_keeps_retryable_terminal_class(enable_air_gap: None, monkeypatch: pytest.MonkeyPatch) -> None:
    """An air-gap refusal must NOT replace the retryable stall/timeout error."""
    monkeypatch.setattr(node_provider_seams, "_build_log_tail_provider", MagicMock())
    monkeypatch.setattr(node_provider_seams, "_build_file_io_provider", MagicMock())
    state = _evidence_state()
    state.stall_reason = "stalled"
    marker = AsyncMock(return_value=None)
    with patch.object(sandbox_execution, "_retain_raw_output_marker", new=marker), pytest.raises(nr.SandboxNodeFailedError) as excinfo:
        await nr._sandbox_derive_command_error(
            state,
            cmd_result=None,
            watchdog=SimpleNamespace(budget_killed=False),
            node_id="n1",
            run_id=_RUN_ID,
            org_id=_ORG_ID,
            session_factory=None,
            sandbox_mode="llm",
            sandbox_timeout=60,
            delivery_sentinel=None,
            stdout_cap=100_000,
            _resolved_provider="e2b",
        )

    assert not isinstance(excinfo.value, nr.AirGapProbeRefusedError)
    assert "stalled" in str(excinfo.value)
    state.sandbox.kill.assert_awaited()
    marker.assert_awaited_once()


async def test_air_gap_on_invalid_output_path_keeps_its_terminal_class(enable_air_gap: None, monkeypatch: pytest.MonkeyPatch) -> None:
    """The invalid-output arm keeps its ``SandboxNodeFailedError`` classification."""
    monkeypatch.setattr(node_provider_seams, "_build_log_tail_provider", MagicMock())
    monkeypatch.setattr(node_provider_seams, "_build_file_io_provider", MagicMock())
    state = _evidence_state()
    state.output_json = None
    marker = AsyncMock(return_value=None)
    with patch.object(sandbox_execution, "_retain_raw_output_marker", new=marker), pytest.raises(nr.SandboxNodeFailedError) as excinfo:
        await nr._sandbox_reject_unusable_output(
            state,
            raw_output="not json",
            output_read_error="ValueError: bad json",
            watchdog=SimpleNamespace(budget_killed=False),
            node_id="n1",
            run_id=_RUN_ID,
            org_id=_ORG_ID,
            session_factory=None,
            sandbox_mode="llm",
            delivery_sentinel=None,
            stdout_cap=100_000,
            _resolved_provider="e2b",
            sandbox_timeout=60,
        )

    assert not isinstance(excinfo.value, nr.AirGapProbeRefusedError)
    assert "no parseable output.json" in str(excinfo.value)
    marker.assert_awaited_once()


async def test_air_gap_on_schema_failure_path_keeps_its_terminal_class(enable_air_gap: None, monkeypatch: pytest.MonkeyPatch) -> None:
    """The schema-failure arm keeps its ``SandboxNodeFailedError`` classification."""
    monkeypatch.setattr(node_provider_seams, "_build_log_tail_provider", MagicMock())
    state = _evidence_state()
    state.output_json = {"summary": "done"}
    request = nr._SandboxSchemaFailureRequest(
        output_json={"summary": "done"},
        node_id="n1",
        run_id=_RUN_ID,
        org_id=_ORG_ID,
        session_factory=None,
        sandbox_mode="llm",
        start_time=0.0,
        delivery_sentinel=None,
        stdout_cap=100_000,
        raw_output='{"summary": "done"}',
        _resolved_provider="e2b",
        _sandbox_repair_info={},
        _node_schema_profile=None,
    )
    marker = AsyncMock(return_value=None)
    with (
        patch.object(sandbox_interpretation, "_persist_enforcement_record_best_effort", new=AsyncMock(return_value=None)),
        patch.object(sandbox_interpretation, "_finalize_artifact_writer", new=AsyncMock(return_value=None)),
        patch.object(sandbox_interpretation, "_retain_raw_output_marker", new=marker),
        pytest.raises(nr.SandboxNodeFailedError) as excinfo,
    ):
        await nr._sandbox_fail_schema_validation(state, ValueError("missing 'status'"), request)

    assert not isinstance(excinfo.value, nr.AirGapProbeRefusedError)
    assert "schema validation" in str(excinfo.value)
    marker.assert_awaited_once()


# ---------------------------------------------------------------------------
# Error-code taxonomy reconciliation.
# ---------------------------------------------------------------------------


def test_probe_refused_error_maps_to_stable_registered_code() -> None:
    """The typed error publishes a class name that resolves to its own code."""
    raw_name = "AirGapProbeRefusedError"
    assert nr.AirGapProbeRefusedError.__name__ == raw_name
    assert raw_name in LEGACY_ALIASES
    assert LEGACY_ALIASES[raw_name] == "sandbox.probe_refused"
    assert map_legacy_code(raw_name) == "sandbox.probe_refused"
    assert map_legacy_code(raw_name) != "harness.unknown"
    spec = ERROR_CODE_REGISTRY["sandbox.probe_refused"]
    assert spec.error_class == "config"
    assert spec.retryable is False
    assert not error_code_map_conflicts()


# ---------------------------------------------------------------------------
# FAR-2977: the shared refusal helper + typed error (one home for node_runner
# and evidence, with no import cycle).
# ---------------------------------------------------------------------------


def test_shared_error_is_one_class_across_seams() -> None:
    """node_runner and evidence raise the SAME typed error defined in air_gap."""
    import farna.core.air_gap as air_gap
    import farna.core.pipeline_engine.evidence as evidence

    assert nr.AirGapProbeRefusedError is air_gap.AirGapProbeRefusedError
    assert issubclass(air_gap.AirGapProbeRefusedError, RuntimeProviderError)
    # The evidence seam imports the shared helper, not a private copy.
    assert evidence.refuse_e2b_probe_when_air_gapped is air_gap.refuse_e2b_probe_when_air_gapped


def test_shared_helper_refuses_e2b_under_air_gap(enable_air_gap: None) -> None:
    """The shared helper raises for the E2B route, naming operation and sandbox."""
    import farna.core.air_gap as air_gap

    with pytest.raises(air_gap.AirGapProbeRefusedError) as excinfo:
        air_gap.refuse_e2b_probe_when_air_gapped("evidence run-command", _SANDBOX_REF, "e2b")

    error = excinfo.value
    assert error.operation == "evidence run-command"
    assert error.sandbox_ref == _SANDBOX_REF
    assert _SANDBOX_REF in str(error)
    assert "Destroy the retained sandbox" in str(error)


def test_shared_helper_noops_when_air_gap_off(disable_air_gap: None) -> None:
    """OFF mode: the shared helper returns without raising."""
    import farna.core.air_gap as air_gap

    assert air_gap.refuse_e2b_probe_when_air_gapped("evidence run-command", _SANDBOX_REF, "e2b") is None


def test_shared_helper_noops_for_non_e2b_route_even_when_air_gap_on(enable_air_gap: None) -> None:
    """A kubernetes/docker route never contacts the vendor, so it is not refused."""
    import farna.core.air_gap as air_gap

    assert air_gap.refuse_e2b_probe_when_air_gapped("read file", _SANDBOX_REF, "kubernetes") is None
    assert air_gap.refuse_e2b_probe_when_air_gapped("read file", _SANDBOX_REF, "runner_docker") is None


def test_node_runner_helper_delegates_to_shared_helper(monkeypatch: pytest.MonkeyPatch) -> None:
    """node_runner's private helper is a thin delegate to the shared one."""
    calls: list[tuple[str, str | None, str | None]] = []

    def _record(operation: str, sandbox_ref: str | None, provider_type: str | None) -> None:
        calls.append((operation, sandbox_ref, provider_type))

    monkeypatch.setattr(nr.air_gap, "refuse_e2b_probe_when_air_gapped", _record)

    nr._refuse_e2b_probe_when_air_gapped("log tail", _SANDBOX_REF, None)

    assert calls == [("log tail", _SANDBOX_REF, None)]
