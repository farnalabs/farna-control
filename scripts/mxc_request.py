#!/usr/bin/env python3
"""CI CLI over the ONE shared MXC request and probe contract (FAR-3318).

MXC's executors (``wxc-exec.exe``, ``lxc-exec``, ``mxc-exec-mac``) take one
JSON request per invocation, at schema version ``1.0.0``, through
``--config <path> --log-file <path>``. The product adapter
(``backend/src/farna/core/runtime_provider/process_sandbox.py``, FAR-3279)
authors that request in production; the build smoke tests must exercise the
exact same request and probe contract or the build proves a shape the product
never sends.

There is exactly ONE implementation of the request builder, command quoting,
environment scrub and per-platform probe argv/parse: the stdlib-only product
module ``backend/src/farna/core/runtime_provider/mxc_request.py``. This script
loads that module by path (so a bare CI runner Python needs no project
install) and adds only pin lookup, file writing and subprocess execution.

Usage:
    python3 scripts/mxc_request.py build --platform linux-x64 --workspace DIR \
        --command-line "./MXC_SMOKE_OK.sh" --container-id ID --out REQUEST.json \
        [--readonly-path PATH ...] [--timeout-seconds 300] [--allow-network]

    python3 scripts/mxc_request.py probe --platform linux-x64 \
        --executor path/to/lxc-exec --out probe.json

Exit codes: 0 ok, 1 invalid arguments or a failed probe contract (a non-zero
executor exit, unparsable output or a missing execution-probe marker), 2 could
not run (an unreadable pin, an unknown platform or a missing executor).
"""

from __future__ import annotations

import argparse
import importlib.util
import json
import os
import subprocess
import sys
import tempfile
import uuid
from pathlib import Path
from typing import Any

# Importing the sibling gate module keeps the pin reader single-sourced: the
# smoke tests and the gates validate the same PIN.json through the same code.
import mxc_gates

EXIT_OK = 0
EXIT_INVALID = 1
EXIT_CANNOT_RUN = 2

#: The ONE shared stdlib-only contract module (product source).
_SHARED_MXC_REQUEST_PATH = Path(__file__).resolve().parents[1] / "backend" / "src" / "farna" / "core" / "runtime_provider" / "mxc_request.py"
_PROBE_TIMEOUT_SECONDS = 60


def _load_shared() -> Any:
    """Load the shared contract module by path (no project install required)."""
    spec = importlib.util.spec_from_file_location("farna_mxc_request_shared", _SHARED_MXC_REQUEST_PATH)
    if spec is None or spec.loader is None:
        raise RuntimeError(f"cannot load the shared MXC request module at {_SHARED_MXC_REQUEST_PATH}")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


shared = _load_shared()

# Re-export the ONE shared contract for tests and callers of this script.
MXC_SCHEMA_VERSION = shared.MXC_SCHEMA_VERSION
SUPPORTED_CONTAINMENTS = shared.SUPPORTED_CONTAINMENTS
EXECUTOR_ENV_ALLOWLIST = shared.EXECUTOR_ENV_ALLOWLIST
CHILD_ENV_ALLOWLIST = shared.CHILD_ENV_ALLOWLIST
join_command = shared.join_command
build_environment = shared.build_environment
build_request = shared.build_request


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
    """Build the request for a platform declared in the pin via the shared builder."""
    platform = mxc_gates.platform_by_id(pin, platform_id)
    containment = mxc_gates.platform_containment(platform)
    return shared.build_request(
        containment=containment,
        platform=shared.SYS_PLATFORM_BY_CONTAINMENT[containment],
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


def _executor_env() -> dict[str, str]:
    """The minimal scrubbed environment the adapter passes to the executor."""
    return {name: os.environ[name] for name in shared.EXECUTOR_ENV_ALLOWLIST if name in os.environ}


def _run_executor(executor: str, args: list[str]) -> subprocess.CompletedProcess[bytes]:
    try:
        return subprocess.run(
            [executor, *args],
            capture_output=True,
            check=False,
            timeout=_PROBE_TIMEOUT_SECONDS,
            env=_executor_env(),
        )
    except (OSError, subprocess.TimeoutExpired) as error:
        raise shared.ProbeError(f"the OS-sandbox executor '{executor}' could not be run for the probe: {error}") from error


def _run_execution_probe(executor: str, *, containment: str, sys_platform: str) -> subprocess.CompletedProcess[bytes]:
    """Run the adapter's trivial ``--config`` execution probe through the shared builder."""
    platform_label = shared.execution_probe_label(sys_platform)
    with tempfile.TemporaryDirectory(prefix="farna-control-mxc-probe-") as probe_dir:
        request = shared.build_request(
            containment=containment,
            platform=sys_platform,
            workspace_dir=probe_dir,
            command=shared.execution_probe_command(),
            container_id=f"farna-control-mxc-probe-{uuid.uuid4().hex[:8]}",
            timeout_seconds=_PROBE_TIMEOUT_SECONDS,
        )
        config_path = Path(probe_dir) / "probe-request.json"
        config_path.write_text(json.dumps(request), encoding="utf-8")
        probe = _run_executor(executor, ["--config", str(config_path)])
    shared.validate_execution_probe(executor, platform_label, probe.returncode, probe.stdout, probe.stderr)
    return probe


def run_probe_for_platform(pin: dict[str, Any], platform_id: str, executor: str, out_path: Path) -> dict[str, Any]:
    """Run the shared per-platform probe contract against *executor*.

    Windows: ``wxc-exec --probe`` JSON object. Linux: ``lxc-exec
    --available-backends`` (must report bubblewrap) plus a trivial ``--config``
    execution probe. macOS: a trivial ``--config`` execution probe only, whose
    pass proves the ``seatbelt`` tier (matching the product adapter's
    ``_probe_macos``). The raw probe output is written to *out_path*; any
    non-zero executor exit, invalid output or missing marker raises
    :class:`shared.ProbeError`. Every platform's summary carries the proven
    ``tier``.
    """
    platform = mxc_gates.platform_by_id(pin, platform_id)
    containment = mxc_gates.platform_containment(platform)
    sys_platform = shared.SYS_PLATFORM_BY_CONTAINMENT[containment]
    executor_path = Path(executor)
    if not executor_path.is_file():
        raise mxc_gates.PinError(f"OS-sandbox executor {executor!r} does not exist")

    summary: dict[str, Any] = {
        "platform": platform["id"],
        "containment": containment,
        "capability_argv": shared.capability_probe_argv(sys_platform),
    }
    raw_output = b""
    capability_argv = summary["capability_argv"]
    if capability_argv:
        capability = _run_executor(executor, list(capability_argv))
        summary["capability_exit"] = capability.returncode
        raw_output = capability.stdout
        if sys_platform == "win32":
            parsed = shared.parse_windows_probe(executor, capability.returncode, capability.stdout, capability.stderr)
            summary["tier"] = parsed.get("tier")
        else:
            backends, bubblewrap = shared.parse_linux_backends(executor, capability.returncode, capability.stdout, capability.stderr)
            summary["backends"] = len(backends)
            summary["tier"] = bubblewrap.get("tier") or bubblewrap.get("backend") or "bubblewrap"

    if shared.requires_execution_probe(sys_platform):
        execution = _run_execution_probe(executor, containment=containment, sys_platform=sys_platform)
        summary["execution_exit"] = execution.returncode
        if not capability_argv:
            raw_output = execution.stdout
            summary["tier"] = containment

    try:
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_bytes(raw_output)
    except OSError as error:
        raise mxc_gates.PinError(f"cannot write probe output file {out_path}: {error}") from error
    return summary


def cmd_probe(args: argparse.Namespace) -> int:
    try:
        pin = mxc_gates.load_pin(Path(args.pin))
        summary = run_probe_for_platform(pin, args.platform, args.executor, Path(args.out))
    except mxc_gates.PinError as error:
        print(f"::error::mxc probe could not run: {error}", file=sys.stderr)
        return EXIT_CANNOT_RUN
    except ValueError as error:
        print(f"::error::mxc probe failed: {error}", file=sys.stderr)
        return EXIT_INVALID
    detail = " ".join(f"{key}={summary[key]}" for key in sorted(summary) if key != "capability_argv")
    print(f"probe ok: {detail} capability_argv={' '.join(summary['capability_argv']) or '(none)'}")
    return EXIT_OK


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Build an MXC 1.0.0 request JSON or run the shared executor probe contract. Exit 0 ok, 1 invalid/failed, 2 could not run.")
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

    probe = subparsers.add_parser("probe", parents=[common], help="run the shared per-platform executor probe contract")
    probe.add_argument("--platform", required=True, help="platform id from the pin")
    probe.add_argument("--executor", required=True, help="path to the built executor binary")
    probe.add_argument("--out", required=True, help="path to write the raw probe output to")
    probe.set_defaults(func=cmd_probe)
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
