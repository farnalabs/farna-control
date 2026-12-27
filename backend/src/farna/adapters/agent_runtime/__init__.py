"""Local-process agent-runtime adapter for the named local-process-runtime binding.

Creates isolated runtime sessions and executes each task in a local subprocess,
exposing stream, tool, artifact, log, usage, cancel and teardown operations
through the closed agent-runtime capability contract.
"""

from __future__ import annotations

import hashlib
import logging
import math
import os
import shutil
import subprocess
import sys
import tempfile
from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Final

from farna.core.capability_manifest import CapabilityManifest, load_capability_manifest
from farna.core.conformance_kit import WireReplayResult
from farna.port_contracts import Port
from farna.ports import CapabilityProbeResult
from farna.reference_bindings import LOCAL_AGENT_RUNTIME_BINDING, named_binding_payload

_log = logging.getLogger(__name__)
MAX_TASK_CHARS: Final[int] = 4096
# Repeated runtime error codes and validation detail (S1192).
_INVALID_INPUT_CODE: Final[str] = "runtime.invalid_input"
_UNAVAILABLE_CODE: Final[str] = "runtime.unavailable"
_TIMEOUT_INPUT_DETAIL: Final[str] = "execute timeout_seconds must be positive and finite"
DEFAULT_TIMEOUT_SECONDS: Final[float] = 10.0
ARTIFACT_PATH: Final[str] = "output.txt"
_SESSION_PREFIX: Final[str] = "local-session-"
_TASK_PROGRAM: Final[str] = "import sys; sys.stdout.write(sys.argv[1])"
_ALLOWED_TOOLS: Final[frozenset[str]] = frozenset({"echo"})
_ENV_ALLOWLIST: Final[tuple[str, ...]] = (
    "PATH",
    "SYSTEMROOT",
    "SystemRoot",
    "SYSTEMDRIVE",
    "SystemDrive",
    "TEMP",
    "TMP",
    "TMPDIR",
    "HOME",
    "LANG",
    "LC_ALL",
    "PYTHONIOENCODING",
)


class AgentRuntimeError(RuntimeError):
    """Named agent-runtime failure carrying an error_code."""

    def __init__(self, error_code: str, message: str) -> None:
        self.error_code = error_code
        super().__init__(f"{error_code}: {message}")


@dataclass
class _Session:
    session_id: str
    state: str = "created"
    workspace: Path | None = None
    output: str | None = None
    exit_code: int | None = None
    logs: list[str] = field(default_factory=list)
    artifacts: dict[str, str] = field(default_factory=dict)
    calls: int = 0


def session_id_for(workload_key: str) -> str:
    """Return the deterministic session id for *workload_key*."""
    return _SESSION_PREFIX + hashlib.sha256(workload_key.encode("utf-8")).hexdigest()[:12]


def _resolve_timeout(value: object) -> float:
    if isinstance(value, bool) or not isinstance(value, int | float):
        raise AgentRuntimeError(_INVALID_INPUT_CODE, _TIMEOUT_INPUT_DETAIL)
    try:
        numeric = float(value)
    except OverflowError as exc:
        raise AgentRuntimeError(_INVALID_INPUT_CODE, _TIMEOUT_INPUT_DETAIL) from exc
    if numeric <= 0 or not math.isfinite(numeric):
        raise AgentRuntimeError(_INVALID_INPUT_CODE, _TIMEOUT_INPUT_DETAIL)
    return numeric


def _subprocess_env() -> dict[str, str]:
    return {name: value for name, value in os.environ.items() if name in _ENV_ALLOWLIST}


class LocalProcessAgentRuntimeAdapter:
    """Agent-runtime adapter backed by one local subprocess per executed task."""

    adapter_identity = LOCAL_AGENT_RUNTIME_BINDING

    def __init__(self, *, executable: str | None = None) -> None:
        self._sessions: dict[str, _Session] = {}
        self._executable = executable if executable is not None else sys.executable

    def manifest(self) -> CapabilityManifest:
        """Return the closed capability manifest for the local-process runtime binding."""
        return load_capability_manifest(named_binding_payload(Port.AGENT_RUNTIME, self.adapter_identity))

    def probe(self) -> CapabilityProbeResult:
        """Exercise the runtime operations and report the observed capability probe."""
        manifest = self.manifest()
        try:
            observed = self.exercise_capabilities()
        except (AgentRuntimeError, OSError) as exc:
            return CapabilityProbeResult(
                port=Port.AGENT_RUNTIME.value,
                contract_version=manifest.contract_version,
                observed_capabilities=frozenset(),
                succeeded=False,
                detail=str(exc),
            )
        return CapabilityProbeResult(
            port=Port.AGENT_RUNTIME.value,
            contract_version=manifest.contract_version,
            observed_capabilities=observed,
            succeeded=True,
        )

    def _session(self, session_id: str) -> _Session:
        session = self._sessions.get(session_id)
        if session is None:
            raise AgentRuntimeError("runtime.session_not_found", f"runtime session {session_id!r} does not exist")
        if session.state == "torn_down":
            raise AgentRuntimeError("runtime.session_closed", f"runtime session {session_id!r} is torn down")
        return session

    def _workspace(self, session: _Session) -> Path:
        if session.workspace is None or not session.workspace.is_dir():
            try:
                session.workspace = Path(tempfile.mkdtemp(prefix="farna-local-runtime-"))
            except OSError as exc:
                raise AgentRuntimeError(_UNAVAILABLE_CODE, f"could not create a runtime workspace: {exc}") from exc
        return session.workspace

    def create_session(self, workload_key: str) -> dict[str, Any]:
        """Return the session id for a workload key, creating the session when absent."""
        if not isinstance(workload_key, str) or not workload_key.strip():
            raise AgentRuntimeError(_INVALID_INPUT_CODE, "create_session requires a non-empty workload key")
        session_id = session_id_for(workload_key)
        session = self._sessions.get(session_id)
        if session is None or session.state == "torn_down":
            session = _Session(session_id=session_id)
            self._sessions[session_id] = session
        return {"session_id": session_id, "state": session.state}

    def execute(self, session_id: str, task: str, *, timeout_seconds: float = DEFAULT_TIMEOUT_SECONDS) -> dict[str, Any]:
        """Execute a task in the session's local subprocess and return its exit status and output."""
        session = self._session(session_id)
        if not isinstance(task, str) or not task.strip() or "\x00" in task:
            raise AgentRuntimeError(_INVALID_INPUT_CODE, "execute requires a non-empty task without NUL bytes")
        if len(task) > MAX_TASK_CHARS:
            raise AgentRuntimeError("runtime.task_too_long", f"execute task exceeds {MAX_TASK_CHARS} characters")
        resolved_timeout = _resolve_timeout(timeout_seconds)
        session.output = None
        session.exit_code = None
        session.artifacts = {}
        session.logs = []
        try:
            workspace = self._workspace(session)
        except AgentRuntimeError:
            session.state = "failed"
            raise
        session.state = "running"
        artifact_file = workspace / ARTIFACT_PATH
        try:
            artifact_file.unlink(missing_ok=True)
        except OSError as exc:
            session.state = "failed"
            raise AgentRuntimeError(_UNAVAILABLE_CODE, f"could not clear the runtime artifact: {exc}") from exc
        # Fixed executable argv, never shell.
        try:
            completed = subprocess.run(  # noqa: S603
                [self._executable, "-c", _TASK_PROGRAM, task],
                capture_output=True,
                text=True,
                timeout=resolved_timeout,
                cwd=workspace,
                env=_subprocess_env(),
                check=False,
            )
        except subprocess.TimeoutExpired as exc:
            session.state = "failed"
            raise AgentRuntimeError("runtime.timeout", f"execute timed out after {timeout_seconds}s") from exc
        except (OSError, ValueError) as exc:
            session.state = "failed"
            raise AgentRuntimeError(_UNAVAILABLE_CODE, f"execute could not start a local process: {exc}") from exc
        output = completed.stdout
        try:
            artifact_file.write_text(output, encoding="utf-8")
        except (OSError, UnicodeError) as exc:
            session.state = "failed"
            raise AgentRuntimeError(_UNAVAILABLE_CODE, f"could not write the runtime artifact: {exc}") from exc
        session.output = output
        session.exit_code = completed.returncode
        session.logs.append(output + completed.stderr)
        session.artifacts[ARTIFACT_PATH] = output
        session.calls += 1
        session.state = "completed" if completed.returncode == 0 else "failed"
        return {"session_id": session_id, "exit": completed.returncode, "output": output}

    def stream(self, session_id: str) -> dict[str, Any]:
        """Return the recorded stdout chunks for a session."""
        session = self._session(session_id)
        chunks = [] if session.output is None else [{"seq": 0, "stream": "stdout", "data": session.output}]
        return {"session_id": session_id, "chunks": chunks}

    def cancel(self, session_id: str) -> dict[str, Any]:
        """Mark a session cancelled and return its state."""
        session = self._session(session_id)
        session.state = "cancelled"
        return {"session_id": session_id, "state": session.state}

    def teardown(self, session_id: str) -> dict[str, Any]:
        """Remove a session's workspace and mark it torn down."""
        session = self._sessions.get(session_id)
        if session is None:
            return {"session_id": session_id, "state": "torn_down"}
        if session.workspace is not None:
            try:
                shutil.rmtree(session.workspace)
            except OSError as exc:
                _log.warning("local runtime workspace cleanup failed for %s: %s", session.workspace, exc)
            session.workspace = None
        session.state = "torn_down"
        return {"session_id": session_id, "state": session.state}

    def tool_call(self, session_id: str, tool: str, arguments: Mapping[str, Any]) -> dict[str, Any]:
        """Invoke an allowed runtime tool for a session and return its result."""
        self._session(session_id)
        if not isinstance(tool, str) or not tool.strip():
            raise AgentRuntimeError(_INVALID_INPUT_CODE, "tool_call requires a non-empty tool name")
        if tool not in _ALLOWED_TOOLS:
            raise AgentRuntimeError("runtime.tool_denied", f"tool {tool!r} is not allowed")
        if not isinstance(arguments, Mapping):
            raise AgentRuntimeError(_INVALID_INPUT_CODE, "tool_call requires mapping arguments")
        return {"session_id": session_id, "tool": tool, "result": {"echo": dict(arguments)}}

    def artifact_read(self, session_id: str, path: str) -> dict[str, Any]:
        """Read a workspace-relative artifact from a session's workspace."""
        session = self._session(session_id)
        if session.workspace is None or not isinstance(path, str) or not path.strip() or "\x00" in path:
            raise AgentRuntimeError("runtime.artifact_not_found", f"artifact {path!r} does not exist")
        relative = Path(path)
        if relative.is_absolute() or ".." in relative.parts:
            raise AgentRuntimeError(_INVALID_INPUT_CODE, f"artifact path {path!r} must stay inside the workspace")
        try:
            target = (session.workspace / relative).resolve()
            target.relative_to(session.workspace.resolve())
        except (ValueError, OSError, RuntimeError) as exc:
            raise AgentRuntimeError(_INVALID_INPUT_CODE, f"artifact path {path!r} leaves the workspace") from exc
        if not target.is_file():
            raise AgentRuntimeError("runtime.artifact_not_found", f"artifact {path!r} does not exist")
        try:
            content = target.read_text(encoding="utf-8")
        except (OSError, UnicodeError) as exc:
            raise AgentRuntimeError(_UNAVAILABLE_CODE, f"could not read artifact {path!r}: {exc}") from exc
        return {"session_id": session_id, "path": path, "content": content}

    def log_tail(self, session_id: str, *, max_bytes: int = 4096) -> dict[str, Any]:
        """Return the final *max_bytes* of a session's log."""
        session = self._session(session_id)
        if max_bytes <= 0:
            return {"session_id": session_id, "tail": ""}
        log = "".join(session.logs)
        tail = log.encode("utf-8")[-max_bytes:].decode("utf-8", errors="replace")
        return {"session_id": session_id, "tail": tail}

    def usage_report(self, session_id: str) -> dict[str, Any]:
        """Return the session's cumulative call and token counts."""
        session = self._session(session_id)
        return {"session_id": session_id, "calls": session.calls, "tokens": 0}

    def exercise_capabilities(self) -> frozenset[str]:
        """Exercise runtime operations and return the capabilities actually observed."""
        observed: set[str] = set()
        probe_session = str(self.create_session("capability-probe")["session_id"])
        observed.add("session.create")
        try:
            self.execute(probe_session, "probe-task")
            observed.add("session.execute")
            self.stream(probe_session)
            observed.add("session.stream")
            self.tool_call(probe_session, "echo", {"value": "probe"})
            observed.add("tool.call")
            self.artifact_read(probe_session, ARTIFACT_PATH)
            observed.add("artifact.read")
            self.log_tail(probe_session)
            observed.add("log.tail")
            self.usage_report(probe_session)
            observed.add("usage.report")
            self.cancel(probe_session)
            observed.add("session.cancel")
        finally:
            self.teardown(probe_session)
        observed.add("session.teardown")
        return frozenset(observed)

    def replay_wire_fixture(self) -> WireReplayResult:
        """Execute the fixture session workload and return its wire fixture."""
        session_id = str(self.create_session("fixture-workload")["session_id"])
        try:
            executed = self.execute(session_id, "fixture-task")
        finally:
            self.teardown(session_id)
        return WireReplayResult(
            request={"operation": "session.execute", "workload_key": "fixture-workload", "task": "fixture-task"},
            response={"session_id": session_id, "exit": executed["exit"], "output": executed["output"]},
        )


__all__ = [
    "ARTIFACT_PATH",
    "DEFAULT_TIMEOUT_SECONDS",
    "MAX_TASK_CHARS",
    "AgentRuntimeError",
    "LocalProcessAgentRuntimeAdapter",
    "session_id_for",
]
