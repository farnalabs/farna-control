"""The ONE stdlib-only MXC request and probe contract.

Both consumers import this exact module:

* the product OS-sandbox adapter
  (:mod:`farna.core.runtime_provider.process_sandbox`), which delegates its
  pure request construction, command quoting and probe argv/parse helpers
  here; and
* the pinned-source CI smoke tests, through ``scripts/mxc_request.py``, which
  loads this file by path so it runs on a bare runner Python with no project
  dependencies installed.

There must be no second implementation of the request shape, command-line
quoting or probe parsing anywhere else.

What lives here (pure, stdlib only):

* the MXC ``1.0.0`` one-shot request builder and the child/executor
  environment allowlists (a credential-scrubbing boundary);
* per-platform command-line quoting - Windows ``CommandLineToArgvW`` /
  ``cmd.exe`` raw script form vs POSIX ``/bin/sh -c``;
* the per-platform discovery-probe contract the pinned v1.0.0 executors
  implement: Windows ``wxc-exec --probe`` JSON object, Linux
  ``lxc-exec --available-backends`` (must report a usable ``bubblewrap``
  backend) plus a trivial ``--config`` execution probe, and macOS a trivial
  ``--config`` execution probe only (``mxc-exec-mac`` has no ``--probe``
  flag).
"""

from __future__ import annotations

import json
import os
import re
import sys
import tempfile
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any, cast

#: The exact MXC request schema this contract authors. ``1.0.0`` is the first
#: stable release; a spelling mismatch is rejected by the executor.
MXC_SCHEMA_VERSION = "1.0.0"

#: The containment type to the OS platform its probe contract uses.
SYS_PLATFORM_BY_CONTAINMENT: dict[str, str] = {
    "processcontainer": "win32",
    "bubblewrap": "linux",
    "seatbelt": "darwin",
}

#: The concrete containment backend per ``sys.platform`` value (derived from
#: the one containment/platform table above).
CONTAINMENT_BY_PLATFORM: dict[str, str] = {platform: containment for containment, platform in SYS_PLATFORM_BY_CONTAINMENT.items()}

#: The containment values the request schema accepts from this adapter.
SUPPORTED_CONTAINMENTS = ("processcontainer", "bubblewrap", "seatbelt")

#: The executor binary name per platform (packaging contract).
EXECUTOR_NAME_BY_PLATFORM: dict[str, str] = {
    "win32": "wxc-exec.exe",
    "linux": "lxc-exec",
    "darwin": "mxc-exec-mac",
}

#: Environment variables passed through to the *executor* process itself (its
#: own launcher environment - never the sandboxed child's). Kept minimal so the
#: executor cannot observe backend secrets either.
EXECUTOR_ENV_ALLOWLIST: tuple[str, ...] = (
    "PATH",
    "SYSTEMROOT",
    "SystemRoot",
    "WINDIR",
    "LOCALAPPDATA",
    "TEMP",
    "TMP",
    "HOME",
    "USERPROFILE",
    "LANG",
    "LC_ALL",
)

#: Environment variables the sandboxed *child* receives, when present in the
#: backend process. This is the whole scrub allowlist: anything not named here
#: is dropped, so ``FERNET_KEY`` / ``SECRET_KEY`` / ``DATABASE_URL`` and every
#: connector/model secret never cross into the agent.
CHILD_ENV_ALLOWLIST: tuple[str, ...] = (
    "PATH",
    "HOME",
    "USERPROFILE",
    "TMPDIR",
    "TEMP",
    "TMP",
    "LANG",
    "LC_ALL",
    # Windows process-container presence-only requirements.
    "SYSTEMROOT",
    "SystemRoot",
    "LOCALAPPDATA",
    "WINDIR",
    "PATHEXT",
    "COMSPEC",
)

#: Marker emitted by a trivial sandboxed execution probe.
EXECUTION_PROBE_MARKER = "MXC_PROBE_OK"

#: The trivial sandboxed command used by the execution probe (Linux after the
#: backend probe, macOS always).
EXECUTION_PROBE_SHELL_COMMAND = f"printf %s {EXECUTION_PROBE_MARKER}"

#: Platform label carried in the execution-probe failure message per platform.
_EXECUTION_PROBE_LABELS: dict[str, str] = {
    "linux": "linux",
    "darwin": "macos",
}

#: Standalone capability-probe argv per platform. macOS has no probe flag.
_CAPABILITY_PROBE_ARGV: dict[str, tuple[str, ...]] = {
    "win32": ("--probe",),
    "linux": ("--available-backends",),
    "darwin": (),
}

#: Characters safe unquoted in a POSIX shell word (same set the MXC SDK's
#: ``PosixShell`` serializer treats as safe).
_POSIX_SAFE_WORD_RE = re.compile(r"^[A-Za-z0-9_@%+=:,./-]+$")


class ProbeError(ValueError):
    """The executor's probe output did not match the platform probe contract.

    A plain ``ValueError`` subclass so the product adapter can wrap it in its
    typed :class:`SandboxExecutorUnavailableError` and the CI probe CLI can
    surface it as a failure, without this stdlib-only module importing product
    exception classes.
    """


class BackendUnsupportedError(ProbeError):
    """The executor answered a structured capability probe with no usable backend.

    Raised only when the structured probe response itself (the JSON
    ``--available-backends`` array) is well formed and reports no usable
    bubblewrap backend - a host-capability fact, never a substring guess over
    executor stderr. A crashed or malformed executor raises plain
    :class:`ProbeError` instead.
    """


def capability_probe_argv(platform: str | None = None) -> list[str]:
    """Return the standalone capability-probe argv for *platform*.

    ``win32``: ``["--probe"]``; ``linux``: ``["--available-backends"]``;
    ``darwin``: ``[]`` (no standalone flag - use the execution probe).
    Raises :class:`ValueError` for an unsupported platform.
    """
    target = sys.platform if platform is None else platform
    try:
        argv = _CAPABILITY_PROBE_ARGV[target]
    except KeyError:
        raise ValueError(f"MXC probe is not supported on platform {target!r}") from None
    return list(argv)


def requires_execution_probe(platform: str) -> bool:
    """Return True when *platform*'s probe contract includes the execution probe."""
    if platform == "win32":
        return False
    if platform in _EXECUTION_PROBE_LABELS:
        return True
    raise ValueError(f"MXC probe is not supported on platform {platform!r}")


def execution_probe_label(platform: str) -> str:
    """Return the platform label used in execution-probe failure messages."""
    if not requires_execution_probe(platform):
        raise ValueError(f"MXC execution probe is not supported on platform {platform!r}")
    return _EXECUTION_PROBE_LABELS[platform]


def execution_probe_command() -> list[str]:
    """Return the trivial sandboxed command argv for the execution probe."""
    return ["/bin/sh", "-c", EXECUTION_PROBE_SHELL_COMMAND]


def _decode_probe(data: bytes | str) -> str:
    """Decode probe output bytes as UTF-8 with replacement, or pass text through."""
    return data.decode("utf-8", errors="replace") if isinstance(data, bytes) else data


def parse_windows_probe(executor: str, returncode: int, stdout: bytes | str, stderr: bytes | str) -> dict[str, Any]:
    """Validate a ``wxc-exec.exe --probe`` result and return its JSON object.

    The JSON object must carry the probe contract's ``tier`` field as a
    non-empty string: an arbitrary JSON object is not a probe result, and a
    missing tier would let a broken executor look like a successful probe.
    """
    detail = _decode_probe(stderr).strip()[:300]
    if returncode != 0:
        raise ProbeError(f"The OS-sandbox executor '{executor} --probe' exited {returncode}" + (f": {detail}" if detail else "") + ". The executor is unusable on this host; the OS sandbox controls cannot be confirmed.")
    try:
        parsed: Any = json.loads(_decode_probe(stdout))
    except json.JSONDecodeError as exc:
        raise ProbeError(f"The OS-sandbox executor '{executor} --probe' did not emit valid JSON; the host cannot be inspected: {exc}") from exc
    if not isinstance(parsed, dict):
        raise ProbeError(f"The OS-sandbox executor '{executor} --probe' emitted an unexpected probe shape (not a JSON object).")
    tier = parsed.get("tier")
    if not isinstance(tier, str) or not tier.strip():
        raise ProbeError(f"The OS-sandbox executor '{executor} --probe' JSON is missing the required 'tier' field; the host cannot be inspected.")
    return cast("dict[str, Any]", parsed)


def parse_linux_backends(executor: str, returncode: int, stdout: bytes | str, stderr: bytes | str) -> tuple[list[Any], dict[str, Any]]:
    """Validate ``lxc-exec --available-backends`` and return ``(backends, bubblewrap)``.

    Requires a usable ``bubblewrap`` entry in the reported JSON array. The
    caller still runs the trivial execution probe to prove the backend can
    actually create a sandbox.
    """
    detail = _decode_probe(stderr).strip()[:300]
    if returncode != 0:
        raise ProbeError(f"The OS-sandbox executor '{executor} --available-backends' exited {returncode}" + (f": {detail}" if detail else "") + ". The executor is unusable on this host; the OS sandbox controls cannot be confirmed.")
    try:
        parsed: Any = json.loads(_decode_probe(stdout))
    except json.JSONDecodeError as exc:
        raise ProbeError(f"The OS-sandbox executor '{executor} --available-backends' did not emit valid JSON; the host cannot be inspected: {exc}") from exc
    if not isinstance(parsed, list):
        raise ProbeError(f"The OS-sandbox executor '{executor} --available-backends' emitted an unexpected probe shape (not a JSON array).")
    backends: list[Any] = parsed
    entries = [entry for entry in backends if isinstance(entry, dict)]
    bubblewrap = next((entry for entry in entries if str(entry.get("backend", "")).strip().lower() == "bubblewrap"), None)
    if bubblewrap is None:
        reported = [str(entry.get("backend")) for entry in entries]
        raise BackendUnsupportedError(f"The OS-sandbox executor '{executor}' reported no usable bubblewrap containment backend (available: {reported or 'none'}). The executor is unusable on this host.")
    return backends, cast("dict[str, Any]", bubblewrap)


def validate_execution_probe(executor: str, platform_label: str, returncode: int, stdout: bytes | str, stderr: bytes | str) -> None:
    """Require a trivial ``--config`` execution probe to exit 0 and print the marker."""
    stdout_text = _decode_probe(stdout)
    stderr_detail = _decode_probe(stderr).strip()[:300]
    if returncode != 0 or EXECUTION_PROBE_MARKER not in stdout_text:
        marker_state = "present" if EXECUTION_PROBE_MARKER in stdout_text else "absent"
        raise ProbeError(f"The OS-sandbox executor '{executor}' {platform_label} execution probe failed (exit {returncode}, marker {marker_state})" + (f": {stderr_detail}" if stderr_detail else "") + ". The executor is unusable on this host; sandbox enforcement cannot be confirmed.")


def quote_windows_arg(token: str) -> str:
    """Quote one token per ``CommandLineToArgvW`` (Windows CreateProcess) rules.

    Backslashes are doubled only before an embedded quote and at the end of a
    quoted token; an embedded quote is escaped with ``\\"``. Mirrors the MXC
    SDK's own ``WindowsCreateProcess`` serializer.
    """
    needs_quoting = not token or any(ch in token for ch in ' \t\n\x0b"')
    if not needs_quoting:
        return token
    parts: list[str] = ['"']
    backslashes = 0
    for ch in token:
        if ch == "\\":
            backslashes += 1
        elif ch == '"':
            parts.append("\\" * (backslashes * 2 + 1) + '"')
            backslashes = 0
        else:
            parts.append("\\" * backslashes + ch)
            backslashes = 0
    parts.append("\\" * (backslashes * 2) + '"')
    return "".join(parts)


def quote_posix_arg(token: str) -> str:
    """Quote one token for ``/bin/sh -c``: safe word verbatim, else single-quoted."""
    if token and _POSIX_SAFE_WORD_RE.fullmatch(token):
        return token
    return "'" + token.replace("'", "'\\''") + "'"


def is_windows_cmd_shell_script(command: Sequence[str]) -> bool:
    """True for ``[cmd.exe, /d, /s, /c, <script>]`` - a shell script token."""
    return len(command) == 5 and command[0].strip('"').lower() in {"cmd", "cmd.exe"} and [token.lower() for token in command[1:4]] == ["/d", "/s", "/c"]


def join_command_windows(command: Sequence[str]) -> str:
    """Join an argv list for the Windows ProcessContainer backend (CreateProcess).

    A ``cmd.exe /d /s /c <script>`` invocation is emitted in cmd's own raw
    syntax (the script token wrapped in one outer quote pair, inner quotes
    preserved verbatim) instead of CommandLineToArgvW escaping: cmd parses its
    raw command line itself, and escaping inner quotes with backslashes breaks
    it (observed: "The filename, directory name, or volume label syntax is
    incorrect"). Every other command keeps CommandLineToArgvW quoting.
    """
    if is_windows_cmd_shell_script(command):
        return " ".join(command[:4]) + ' "' + command[4] + '"'
    return " ".join(quote_windows_arg(token) for token in command)


def join_command_posix(command: Sequence[str]) -> str:
    """Join an argv list for the POSIX shell-backed backends (``/bin/sh -c``)."""
    return " ".join(quote_posix_arg(token) for token in command)


def join_command(command: Sequence[str], *, platform: str | None = None) -> str:
    """Join an argv list into a single ``process.commandLine`` for this platform.

    The MXC request schema accepts only a command-line string; the correct
    quoting depends on the process-creation context the backend feeds it into
    (Windows CreateProcess vs POSIX ``/bin/sh -c``). Delegates to the two
    platform serializers above so every token survives spaces, quotes, trailing
    backslashes and shell metacharacters.
    """
    target = sys.platform if platform is None else platform
    if target == "win32":
        return join_command_windows(command)
    return join_command_posix(command)


def build_environment(extra_env: Sequence[tuple[str, str]] = (), *, platform: str | None = None, environ: Mapping[str, str] | None = None) -> list[str]:
    """Build the child ``process.env`` as ``KEY=VALUE`` entries.

    Only names in :data:`CHILD_ENV_ALLOWLIST` (present in *environ*, or this
    process's environment when omitted) plus the explicit ``extra_env`` are
    included. On Windows the process-container backend requires ``SYSTEMROOT``
    and ``LOCALAPPDATA`` present (presence-only), so they are added when the
    host omits them.
    """
    target = sys.platform if platform is None else platform
    source = os.environ if environ is None else environ
    env: dict[str, str] = {}
    for name in CHILD_ENV_ALLOWLIST:
        value = source.get(name)
        if value is not None:
            env[name] = value
    if target == "win32":
        # Presence-only requirement: any value satisfies the OS launch check.
        env.setdefault("SYSTEMROOT", source.get("SYSTEMROOT") or "C:\\Windows")
        env.setdefault("LOCALAPPDATA", source.get("LOCALAPPDATA") or tempfile.gettempdir())
    env.update(dict(extra_env))
    return [f"{key}={value}" for key, value in env.items()]


def _resolve_command_line(command: Sequence[str] | str, target: str) -> str:
    if isinstance(command, str):
        if not command.strip():
            raise ValueError("build_request requires a non-empty command")
        return command
    tokens = list(command)
    if not tokens:
        raise ValueError("build_request requires a non-empty command")
    return join_command(tokens, platform=target)


def build_request(
    *,
    containment: str,
    workspace_dir: str,
    command: Sequence[str] | str,
    container_id: str,
    timeout_seconds: float = 300,
    allow_network: bool = False,
    readonly_paths: Sequence[str] = (),
    temp_dir: str | None = None,
    control_dir: str | None = None,
    extra_env: Sequence[tuple[str, str]] = (),
    child_env: Sequence[str] | None = None,
    platform: str | None = None,
) -> dict[str, Any]:
    """Build the MXC ``1.0.0`` one-shot request for one command.

    Network is denied by default: an empty ``processContainer.capabilities``
    list on Windows, directional ``deny`` rules on Linux and macOS.
    ``allow_network`` adds the ``internetClient`` capability on Windows and
    flips the directional egress default to ``allow`` on Linux/macOS.

    ``command`` may be a pre-joined command-line string (the CI smoke tests
    pass the exact string) or an argv list, which is joined with this
    platform's quoting rules. ``platform`` defaults to the platform its
    ``containment`` belongs to, so the same containment always yields the same
    quoting and environment defaults on any host. ``child_env`` lets a caller
    that already built the child environment through :func:`build_environment`
    (the product adapter's test seam) pass it in; when omitted the shared
    allowlist builder runs here.
    """
    if containment not in SUPPORTED_CONTAINMENTS:
        raise ValueError(f"unsupported containment {containment!r}; expected one of {', '.join(SUPPORTED_CONTAINMENTS)}")
    target = SYS_PLATFORM_BY_CONTAINMENT[containment] if platform is None else platform
    command_line = _resolve_command_line(command, target)

    timeout_ms = max(0, int(timeout_seconds * 1000))
    workspace_abs = str(Path(workspace_dir).resolve())
    readwrite = [workspace_abs]
    if control_dir is not None:
        abs_control = str(Path(control_dir).resolve())
        if abs_control not in readwrite:
            readwrite.append(abs_control)
    abs_temp = str(Path(temp_dir or workspace_dir).resolve())
    if abs_temp not in readwrite:
        readwrite.append(abs_temp)
    readonly = [str(Path(path).resolve()) for path in readonly_paths]
    env_entries = list(child_env) if child_env is not None else build_environment(extra_env, platform=target)

    request: dict[str, Any] = {
        "version": MXC_SCHEMA_VERSION,
        "containerId": container_id,
        "containment": containment,
        "process": {
            "commandLine": command_line,
            "cwd": workspace_abs,
            "timeout": timeout_ms,
            "env": env_entries,
            # Explicit allowlist only: never layer the backend's default env.
            "inheritDefaultEnv": False,
        },
        "filesystem": {
            "readwritePaths": readwrite,
            "readonlyPaths": readonly,
        },
        "fallback": {"allowDaclMutation": True},
    }
    if containment == "processcontainer":
        # Capability-based network control (works on every Windows release).
        request["processContainer"] = {
            "capabilities": ["internetClient"] if allow_network else [],
        }
    else:
        # Linux/macOS: express the same posture directionally. Deny is the
        # default; an explicit opt-in allows egress.
        request["network"] = {
            "egress": {"default": "allow" if allow_network else "deny"},
            "ingress": {"default": "deny", "hostLoopback": "deny"},
        }
    return request
