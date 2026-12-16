#!/usr/bin/env python3
"""Smoke a bundled MXC executor: resolve it and run the shared probe contract (FAR-3318).

This is the bundle-level companion to the pinned build's own smoke. It runs
against an unpacked native bundle (or the staged app/payload/install root) and
proves:

1. the product adapter's own resolver finds the BUNDLED executor at
   ``<install_root>/mxc/<executor>`` with no ``FARNA_CONTROL_MXC_EXECUTOR``
   override - a resolver fallback to PATH or a missing file FAILS;
2. the bundled ``LICENSE`` is present;
3. the executor answers the shared per-platform probe contract
   (``scripts/mxc_request.py`` / the product ``mxc_request`` module):
   Windows ``--probe`` JSON, Linux ``--available-backends`` plus the trivial
   ``--config`` execution probe, macOS the trivial ``--config`` execution probe.

Where a runner genuinely cannot host the containment backend (for example a
Linux runner without usable unprivileged user namespaces or bubblewrap), the
run can be asked (``--allow-unsupported``) to classify that as an EXPLICIT
``mxc_bundle_smoke=unsupported`` result (exit 3) instead of a silent pass. A
missing/tampered/unresolvable bundled executor is always a failure (exit 1) and
never classifies as unsupported. Without ``--allow-unsupported`` every probe
failure is exit 1.

Usage:
    python3 scripts/mxc_bundle_smoke.py --platform linux-x64 \\
        --install-root ~/.local/opt/farna-control --out probe.out \\
        [--pin deploy/mxc/PIN.json] [--allow-unsupported]

Exit codes: 0 pass, 1 failure (missing/misresolved executor or failed probe),
2 could not run, 3 explicitly unsupported host backend (only with
``--allow-unsupported``).
"""

from __future__ import annotations

import argparse
import os
import sys
import tempfile
from pathlib import Path
from typing import Any

_SCRIPT_DIR = Path(__file__).resolve().parent
_REPO_ROOT = _SCRIPT_DIR.parent
_BACKEND_SRC = _REPO_ROOT / "backend" / "src"
if str(_SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(_SCRIPT_DIR))
if str(_BACKEND_SRC) not in sys.path:
    sys.path.insert(0, str(_BACKEND_SRC))

import mxc_gates
import mxc_request
from farna.core.runtime_provider import process_sandbox

EXIT_OK = 0
EXIT_FAILED = 1
EXIT_CANNOT_RUN = 2
EXIT_UNSUPPORTED = 3

_SYS_PLATFORM_BY_CONTAINMENT = {
    "processcontainer": "win32",
    "bubblewrap": "linux",
    "seatbelt": "darwin",
}

# Known "this host cannot host the backend" probe signatures. These classify
# ONLY host/backend unavailability; a missing/misresolved executor never gets
# here, and a generic executor crash does not match.
_UNSUPPORTED_PATTERNS: dict[str, tuple[str, ...]] = {
    "bubblewrap": (
        "no usable bubblewrap",
        "bwrap:",
        "bubblewrap:",
        "user namespace",
        "unprivileged user namespaces",
        "apparmor",
    ),
    "processcontainer": (
        "processcontainer",
        "windows 11",
        "24h2",
        "26100",
        "not supported on this",
    ),
    "seatbelt": (),
}


def _looks_like_unsupported_backend(containment: str, message: str) -> bool:
    lowered = message.lower()
    patterns = _UNSUPPORTED_PATTERNS.get(containment, ())
    return any(pattern in lowered for pattern in patterns)


def resolve_bundled_executor(pin: dict[str, Any], platform: dict[str, Any], install_root: Path) -> str:
    """Resolve the executor through the product resolver, pinned to the bundle."""
    containment = mxc_gates.platform_containment(platform)
    sys_platform = _SYS_PLATFORM_BY_CONTAINMENT[containment]
    # The smoke exists to prove the BUNDLED layout, so an inherited explicit
    # override must not let a different binary satisfy it.
    os.environ.pop(process_sandbox.MXC_EXECUTOR_ENV, None)
    resolved = process_sandbox.resolve_mxc_executor(install_root=str(install_root), platform=sys_platform)
    expected = install_root / "mxc" / platform["executor"]
    if resolved is None:
        raise process_sandbox.SandboxExecutorUnavailableError(f"the product resolver found no MXC executor for platform {sys_platform} under {install_root} (expected {expected}); the bundle does not carry a resolvable executor")
    if Path(resolved).resolve() != expected.resolve():
        raise process_sandbox.SandboxExecutorUnavailableError(f"the product resolver returned {resolved}, not the bundled path {expected}; the bundle layout does not match <install_root>/mxc/<executor>")
    return resolved


def run_smoke(
    *,
    pin_path: Path,
    platform_id: str,
    install_root: Path,
    out_path: Path | None,
    allow_unsupported: bool,
) -> int:
    pin = mxc_gates.load_pin(pin_path)
    platform = mxc_gates.platform_by_id(pin, platform_id)
    containment = mxc_gates.platform_containment(platform)
    if not install_root.is_dir():
        raise mxc_gates.PinError(f"bundle install root {install_root} is not a directory")
    licence = install_root / "mxc" / "LICENSE"
    if not licence.is_file() or licence.stat().st_size == 0:
        print(f"::error::bundled MXC licence is missing or empty: {licence}", file=sys.stderr)
        return EXIT_FAILED

    try:
        resolved = resolve_bundled_executor(pin, platform, install_root)
    except process_sandbox.SandboxExecutorUnavailableError as error:
        print(f"::error::bundled MXC executor resolution failed: {error}", file=sys.stderr)
        return EXIT_FAILED

    print(f"platform={platform_id} containment={containment} install_root={install_root} resolved_executor={resolved}")

    temporary_output: tempfile.TemporaryDirectory[str] | None = None
    try:
        if out_path is None:
            temporary_output = tempfile.TemporaryDirectory(prefix="farna-control-mxc-bundle-smoke-")
            probe_out = Path(temporary_output.name) / "probe.out"
        else:
            probe_out = out_path
            probe_out.parent.mkdir(parents=True, exist_ok=True)
        summary = mxc_request.run_probe_for_platform(pin, platform_id, resolved, probe_out)
    except mxc_gates.PinError as error:
        print(f"::error::bundled MXC smoke could not run: {error}", file=sys.stderr)
        return EXIT_CANNOT_RUN
    except ValueError as error:
        message = str(error)
        if allow_unsupported and _looks_like_unsupported_backend(containment, message):
            reason = " ".join(message.split())[:500]
            print(f"mxc_bundle_smoke=unsupported platform={platform_id} containment={containment} reason={reason}")
            print(f"::warning::mxc_bundle_smoke=unsupported platform={platform_id}: this runner cannot host the {containment} backend: {reason}", file=sys.stderr)
            return EXIT_UNSUPPORTED
        print(f"::error::bundled MXC probe failed for {resolved}: {message}", file=sys.stderr)
        return EXIT_FAILED
    finally:
        if temporary_output is not None:
            temporary_output.cleanup()

    tier = summary.get("tier", "unknown")
    detail = " ".join(f"{key}={value}" for key, value in sorted(summary.items()) if key != "capability_argv")
    print(f"mxc_bundle_smoke=pass platform={platform_id} containment={containment} tier={tier} ({detail})")
    return EXIT_OK


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Smoke a bundled MXC executor through the product resolver and shared probe contract. Exit 0 pass, 1 failure, 2 could not run, 3 explicit unsupported backend.")
    parser.add_argument("--pin", default=str(mxc_gates.DEFAULT_PIN), help=f"path to the pin file (default: {mxc_gates.DEFAULT_PIN})")
    parser.add_argument("--platform", required=True, help="pin platform id (e.g. linux-x64, macos-arm64, windows-x64)")
    parser.add_argument("--install-root", required=True, type=Path, help="bundle install root holding mxc/<executor>")
    parser.add_argument("--out", type=Path, default=None, help="optional path to write the raw probe output to")
    parser.add_argument(
        "--allow-unsupported",
        action="store_true",
        help="classify a host that genuinely cannot host the containment backend as an explicit unsupported result (exit 3) instead of a failure",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        return run_smoke(
            pin_path=Path(args.pin),
            platform_id=args.platform,
            install_root=args.install_root,
            out_path=args.out,
            allow_unsupported=args.allow_unsupported,
        )
    except mxc_gates.PinError as error:
        print(f"::error::mxc bundle smoke could not run: {error}", file=sys.stderr)
        return EXIT_CANNOT_RUN


if __name__ == "__main__":
    raise SystemExit(main())
