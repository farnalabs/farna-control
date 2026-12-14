#!/usr/bin/env python3
"""Single producer for the MXC one-shot request contract (FAR-3318).

MXC's executors (``wxc-exec.exe``, ``lxc-exec``, ``mxc-exec-mac``) take one JSON
request per invocation, at schema version ``1.0.0``, through
``--config <path> --log-file <path>``.  The product adapter
(``backend/src/farna/core/runtime_provider/process_sandbox.py``, FAR-3279)
authors that request in production; the build workflow must smoke-test the
exact same contract, or the build proves a request shape the product never
sends.

This module is that one builder.  The workflow builds every smoke request with
it, and ``backend/tests/unit/scripts/test_mxc_request.py`` asserts its output
against the adapter's ``build_sandbox_request`` shape whenever the adapter is
present in the checkout.

The shape mirrors the adapter field for field: ``version``, ``containerId``,
``containment``, ``process`` (``commandLine``, ``cwd``, ``timeout`` in
milliseconds, an explicit scrubbed ``env`` allowlist and
``inheritDefaultEnv: false``), ``filesystem`` (``readwritePaths`` and
``readonlyPaths``), ``fallback.allowDaclMutation`` and either
``processContainer.capabilities`` (Windows) or directional ``network`` rules
(Linux/macOS).

Stdlib only.  Exit codes: 0 built, 1 invalid arguments, 2 could not run (an
unreadable pin or an unknown platform).

Usage:
    python3 scripts/mxc_request.py build --platform linux-x64 --workspace DIR \
        --command-line "./MXC_SMOKE_OK.sh" --container-id ID --out REQUEST.json \
        [--readonly-path PATH ...] [--timeout-seconds 300] [--allow-network]
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import tempfile
from pathlib import Path
from typing import Any

# Importing the sibling gate module keeps the pin reader single-sourced: the
# smoke tests and the gates validate the same PIN.json through the same code.
import mxc_gates

EXIT_OK = 0
EXIT_INVALID = 1
EXIT_CANNOT_RUN = 2

#: The exact MXC request schema the FAR-3279 adapter authors.
MXC_SCHEMA_VERSION = "1.0.0"

#: The containment values the product adapter authors.  The per-platform
#: selection lives in ``deploy/mxc/PIN.json`` so the workflow and the builder
#: cannot disagree with the pin.
SUPPORTED_CONTAINMENTS = ("processcontainer", "bubblewrap", "seatbelt")

#: Executor environment variables passed through to the *executor* process
#: itself, matching the adapter's launcher allowlist.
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

#: The sandboxed child's whole environment allowlist (the adapter's scrub list).
#: Anything not named here is dropped, so owner secrets never cross into the
#: sandbox.
CHILD_ENV_ALLOWLIST: tuple[str, ...] = (
    "PATH",
    "HOME",
    "USERPROFILE",
    "TMPDIR",
    "TEMP",
    "TMP",
    "LANG",
    "LC_ALL",
    "SYSTEMROOT",
    "SystemRoot",
    "LOCALAPPDATA",
    "WINDIR",
    "PATHEXT",
    "COMSPEC",
)


def join_command(command: list[str]) -> str:
    """Join an argv list into a single ``process.commandLine`` string.

    Mirrors the adapter's quoting: an empty token becomes ``""`` and a token
    containing whitespace or a quote is double-quoted with embedded quotes
    backslash-escaped.
    """
    if len(command) == 1:
        return command[0]
    parts: list[str] = []
    for token in command:
        if not token:
            parts.append('""')
        elif any(ch.isspace() or ch == '"' for ch in token):
            parts.append('"' + token.replace('"', '\\"') + '"')
        else:
            parts.append(token)
    return " ".join(parts)


def build_environment(extra_env: tuple[tuple[str, str], ...] = ()) -> list[str]:
    """Build the child ``process.env`` as ``KEY=VALUE`` entries.

    Only names in :data:`CHILD_ENV_ALLOWLIST` present in this process, plus the
    caller's explicit ``extra_env``, are included.  On Windows the
    process-container backend requires ``SYSTEMROOT`` and ``LOCALAPPDATA``
    present (presence-only), so they are added when the host omits them.
    """
    env: dict[str, str] = {}
    for name in CHILD_ENV_ALLOWLIST:
        value = os.environ.get(name)
        if value is not None:
            env[name] = value
    if sys.platform == "win32":
        env.setdefault("SYSTEMROOT", os.environ.get("SYSTEMROOT") or "C:\\Windows")
        env.setdefault("LOCALAPPDATA", os.environ.get("LOCALAPPDATA") or tempfile.gettempdir())
    env.update(dict(extra_env))
    return [f"{key}={value}" for key, value in env.items()]


def build_request(
    *,
    containment: str,
    workspace_dir: str,
    command: list[str] | str,
    container_id: str,
    timeout_seconds: float = 300,
    allow_network: bool = False,
    readonly_paths: tuple[str, ...] = (),
    temp_dir: str | None = None,
    extra_env: tuple[tuple[str, str], ...] = (),
) -> dict[str, Any]:
    """Build the MXC ``1.0.0`` one-shot request for one command.

    Network is denied by default: an empty ``processContainer.capabilities``
    list on Windows, directional ``deny`` rules on Linux and macOS.  The result
    is identical in shape to the product adapter's ``build_sandbox_request``.
    """
    if containment not in SUPPORTED_CONTAINMENTS:
        raise ValueError(f"unsupported containment {containment!r}; expected one of {', '.join(SUPPORTED_CONTAINMENTS)}")
    if isinstance(command, str):
        command_line = command
    elif command:
        command_line = join_command(list(command))
    else:
        raise ValueError("build_request requires a non-empty command")
    if not command_line.strip():
        raise ValueError("build_request requires a non-empty command")

    timeout_ms = max(0, int(timeout_seconds * 1000))
    workspace_abs = str(Path(workspace_dir).resolve())
    readwrite = [workspace_abs]
    abs_temp = str(Path(temp_dir or workspace_dir).resolve())
    if abs_temp not in readwrite:
        readwrite.append(abs_temp)
    readonly = [str(Path(path).resolve()) for path in readonly_paths]

    request: dict[str, Any] = {
        "version": MXC_SCHEMA_VERSION,
        "containerId": container_id,
        "containment": containment,
        "process": {
            "commandLine": command_line,
            "cwd": workspace_abs,
            "timeout": timeout_ms,
            "env": build_environment(extra_env),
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
        # Linux/macOS: the same posture expressed directionally.  Deny is the
        # default; an explicit opt-in allows egress.
        request["network"] = {
            "egress": {"default": "allow" if allow_network else "deny"},
            "ingress": {"default": "deny", "hostLoopback": "deny"},
        }
    return request


def build_for_platform(
    pin: dict[str, Any],
    platform_id: str,
    *,
    workspace_dir: str,
    command_line: str,
    container_id: str,
    timeout_seconds: float = 300,
    allow_network: bool = False,
    readonly_paths: tuple[str, ...] = (),
) -> dict[str, Any]:
    """Build the request for a platform declared in the pin."""
    platform = mxc_gates.platform_by_id(pin, platform_id)
    containment = mxc_gates.platform_containment(platform)
    return build_request(
        containment=containment,
        workspace_dir=workspace_dir,
        command=command_line,
        container_id=container_id,
        timeout_seconds=timeout_seconds,
        allow_network=allow_network,
        readonly_paths=readonly_paths,
    )


def _write_request(path: Path, request: dict[str, Any]) -> None:
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(request, indent=2) + "\n", encoding="utf-8", newline="\n")
    except OSError as error:
        raise mxc_gates.PinError(f"cannot write request file {path}: {error}") from error


def cmd_build(args: argparse.Namespace) -> int:
    try:
        pin = mxc_gates.load_pin(Path(args.pin))
        platform = mxc_gates.platform_by_id(pin, args.platform)
        request = build_for_platform(
            pin,
            args.platform,
            workspace_dir=args.workspace,
            command_line=args.command_line,
            container_id=args.container_id,
            timeout_seconds=args.timeout_seconds,
            allow_network=args.allow_network,
            readonly_paths=tuple(args.readonly_path),
        )
        _write_request(Path(args.out), request)
    except ValueError as error:
        print(f"::error::mxc request rejected: {error}", file=sys.stderr)
        return EXIT_INVALID
    print(f"built {platform['id']} request (schema {request['version']}, containment {request['containment']}, {len(request['filesystem']['readwritePaths'])} readwrite path(s), {len(request['filesystem']['readonlyPaths'])} readonly path(s)) -> {args.out}")
    return EXIT_OK


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Build an MXC 1.0.0 request JSON for the pinned executor smoke tests. Exit 0 built, 1 invalid, 2 could not run.")
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument("--pin", default=str(mxc_gates.DEFAULT_PIN), help=f"path to the pin file (default: {mxc_gates.DEFAULT_PIN})")
    subparsers = parser.add_subparsers(dest="command", required=True)

    build = subparsers.add_parser("build", parents=[common], help="write one MXC request JSON file")
    build.add_argument("--platform", required=True, help="platform id from the pin")
    build.add_argument("--workspace", required=True, help="directory granted read-write (also process.cwd)")
    build.add_argument("--command-line", required=True, help="process.commandLine verbatim")
    build.add_argument("--container-id", required=True, help="containerId carried by the request")
    build.add_argument("--out", required=True, help="path to write the request JSON to")
    build.add_argument("--timeout-seconds", type=float, default=300, help="process.timeout in seconds (written as milliseconds)")
    build.add_argument("--readonly-path", action="append", default=[], help="additional directory granted read-only (repeatable)")
    build.add_argument("--allow-network", action="store_true", help="opt in to network access (smoke tests never pass this)")
    build.set_defaults(func=cmd_build)
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    try:
        return int(args.func(args))
    except mxc_gates.PinError as error:
        print(f"::error::mxc request could not run: {error}", file=sys.stderr)
        return EXIT_CANNOT_RUN


if __name__ == "__main__":
    raise SystemExit(main())
