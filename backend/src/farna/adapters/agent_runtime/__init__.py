"""Local subprocess binding for the agent-runtime port contract."""

from __future__ import annotations

import hashlib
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

MAX_TASK_CHARS: Final[int] = 4096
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
    """Named fail-closed error for the local agent-runtime binding."""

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


def _subprocess_env() -> dict[str, str]:
    return {name: value for name, value in os.environ.items() if name in _ENV_ALLOWLIST}


class LocalProcessAgentRuntimeAdapter:
    """Agent-runtime binding executing each session task in a real local subprocess."""

    adapter_identity = LOCAL_AGENT_RUNTIME_BINDING

    def __init__(self) -> None:
        self._sessions: dict[str, _Session] = {}

    def manifest(self) -> CapabilityManifest:
        """Return the closed capability manifest for this binding."""
        return load_capability_manifest(named_binding_payload(Port.AGENT_RUNTIME, self.adapter_identity))

    def probe(self) -> CapabilityProbeResult:
        """Exercise the binding operations and return observed capabilities."""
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
            session.workspace = Path(tempfile.mkdtemp(prefix="farna-local-runtime-"))
        return session.workspace

    def create_session(self, workload_key: str) -> dict[str, Any]:
        """Create or reuse a session for a non-empty workload key."""
        if not isinstance(workload_key, str) or not workload_key.strip():
            raise AgentRuntimeError("runtime.invalid_input", "create_session requires a non-empty workload key")
        session_id = session_id_for(workload_key)
        session = self._sessions.get(session_id)
        if session is None or session.state == "torn_down":
            session = _Session(session_id=session_id)
            self._sessions[session_id] = session
        return {"session_id": session_id, "state": session.state}

    def execute(self, session_id: str, task: str, *, timeout_seconds: float = DEFAULT_TIMEOUT_SECONDS) -> dict[str, Any]:
        """Execute *task* in a real subprocess and record output, log and artifact."""
        session = self._session(session_id)
        if not isinstance(task, str) or not task.strip():
            raise AgentRuntimeError("runtime.invalid_input", "execute requires a non-empty task")
        if len(task) > MAX_TASK_CHARS:
            raise AgentRuntimeError("runtime.task_too_long", f"execute task exceeds {MAX_TASK_CHARS} characters")
        if timeout_seconds <= 0:
            raise AgentRuntimeError("runtime.timeout", "execute timeout_seconds must be positive")
        workspace = self._workspace(session)
        session.state = "running"
        try:
            completed = subprocess.run(  # noqa: S603 - fixed sys.executable argv, never shell
                [sys.executable, "-c", _TASK_PROGRAM, task],
                capture_output=True,
                text=True,
                timeout=timeout_seconds,
                cwd=workspace,
                env=_subprocess_env(),
                check=False,
            )
        except subprocess.TimeoutExpired as exc:
            session.state = "failed"
            raise AgentRuntimeError("runtime.timeout", f"execute timed out after {timeout_seconds}s") from exc
        except OSError as exc:
            session.state = "failed"
            raise AgentRuntimeError("runtime.unavailable", f"execute could not start a local process: {exc}") from exc
        output = completed.stdout
        artifact_file = workspace / ARTIFACT_PATH
        artifact_file.write_text(output, encoding="utf-8")
        session.output = output
        session.exit_code = completed.returncode
        session.logs.append(output + completed.stderr)
        session.artifacts[ARTIFACT_PATH] = output
        session.calls += 1
        session.state = "completed" if completed.returncode == 0 else "failed"
        return {"session_id": session_id, "exit": completed.returncode, "output": output}

    def stream(self, session_id: str) -> dict[str, Any]:
        """Return the recorded stdout stream chunks for the session."""
        session = self._session(session_id)
        chunks = [] if session.output is None else [{"seq": 0, "stream": "stdout", "data": session.output}]
        return {"session_id": session_id, "chunks": chunks}

    def cancel(self, session_id: str) -> dict[str, Any]:
        """Mark the session cancelled."""
        session = self._session(session_id)
        session.state = "cancelled"
        return {"session_id": session_id, "state": session.state}

    def teardown(self, session_id: str) -> dict[str, Any]:
        """Remove the session workspace and mark the session torn down."""
        session = self._sessions.get(session_id)
        if session is None:
            return {"session_id": session_id, "state": "torn_down"}
        if session.workspace is not None:
            shutil.rmtree(session.workspace, ignore_errors=True)
            session.workspace = None
        session.state = "torn_down"
        return {"session_id": session_id, "state": session.state}

    def tool_call(self, session_id: str, tool: str, arguments: Mapping[str, Any]) -> dict[str, Any]:
        """Dispatch one allowed local tool for the session."""
        self._session(session_id)
        if not isinstance(tool, str) or not tool.strip():
            raise AgentRuntimeError("runtime.invalid_input", "tool_call requires a non-empty tool name")
        if tool not in _ALLOWED_TOOLS:
            raise AgentRuntimeError("runtime.tool_denied", f"tool {tool!r} is not allowed")
        payload = dict(arguments) if isinstance(arguments, Mapping) else {}
        return {"session_id": session_id, "tool": tool, "result": {"echo": payload}}

    def artifact_read(self, session_id: str, path: str) -> dict[str, Any]:
        """Read an artifact file from the session workspace."""
        session = self._session(session_id)
        if session.workspace is None or not isinstance(path, str) or not path.strip():
            raise AgentRuntimeError("runtime.artifact_not_found", f"artifact {path!r} does not exist")
        relative = Path(path)
        if relative.is_absolute() or ".." in relative.parts:
            raise AgentRuntimeError("runtime.invalid_input", f"artifact path {path!r} must stay inside the workspace")
        target = (session.workspace / relative).resolve()
        try:
            target.relative_to(session.workspace.resolve())
        except ValueError as exc:
            raise AgentRuntimeError("runtime.invalid_input", f"artifact path {path!r} leaves the workspace") from exc
        if not target.is_file():
            raise AgentRuntimeError("runtime.artifact_not_found", f"artifact {path!r} does not exist")
        return {"session_id": session_id, "path": path, "content": target.read_text(encoding="utf-8")}

    def log_tail(self, session_id: str, *, max_bytes: int = 4096) -> dict[str, Any]:
        """Return the last *max_bytes* UTF-8 bytes of the session log."""
        session = self._session(session_id)
        if max_bytes <= 0:
            return {"session_id": session_id, "tail": ""}
        log = "".join(session.logs)
        tail = log.encode("utf-8")[-max_bytes:].decode("utf-8", errors="replace")
        return {"session_id": session_id, "tail": tail}

    def usage_report(self, session_id: str) -> dict[str, Any]:
        """Return the session call and token usage."""
        session = self._session(session_id)
        return {"session_id": session_id, "calls": session.calls, "tokens": 0}

    def exercise_capabilities(self) -> frozenset[str]:
        """Exercise every declared capability and return the observed set."""
        probe_session = str(self.create_session("capability-probe")["session_id"])
        try:
            self.execute(probe_session, "probe-task")
            self.stream(probe_session)
            self.tool_call(probe_session, "echo", {"value": "probe"})
            self.artifact_read(probe_session, ARTIFACT_PATH)
            self.log_tail(probe_session)
            self.usage_report(probe_session)
            self.cancel(probe_session)
        finally:
            self.teardown(probe_session)
        return frozenset(self.manifest().supported_capabilities)

    def replay_wire_fixture(self) -> WireReplayResult:
        """Execute one fixture session and return its request and response shapes."""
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
