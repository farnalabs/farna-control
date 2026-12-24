#!/usr/bin/env python3
"""Build-time contract gate for a staged Windows bundle's runtime payload.

The Windows launcher resolves its bundled executables out of ONE directory
(``<bundle>\\bin`` - the value it exports as
``farna.launcher.entry.BUNDLED_BIN_DIR_ENV``), and PostgreSQL derives the
location of ``share`` and ``lib`` from the directory its own executable lives in:
``initdb`` trims the executable name and the ``bin`` component from its own path,
then appends ``share`` / ``lib``. With the payload flattened into
``<bundle>\\bin`` that makes them ``<bundle>\\share`` and ``<bundle>\\lib``.

A bundle that stages only the executables therefore looks complete to a
file-existence checklist and then fails on the operator's first boot: ``initdb``
cannot read ``share\\postgres.bki`` and, one step later, the server cannot load
its modules from ``lib``. This gate checks the produced tree against the
resolver's own requirement tuple, so the staging layout and the resolver cannot
drift apart silently.

It runs in ``windows-artifacts.yml`` against the real staged bundle, using the
bundle's OWN interpreter and source tree, so the tuple being checked is the one
that will run on the operator's host:

    PYTHONPATH=<bundle>/backend/src <bundle>/runtime/bin/python3.exe \\
        -B scripts/windows/check_windows_bundle_payload.py --bundle <bundle>

Exit 0 means the produced tree satisfies the resolver; exit 1 names every unmet
item. There is no skip mode: the caller decides whether this gate applies, and a
gate that cannot run is a failure, not a pass.
"""

from __future__ import annotations

import argparse
import sys
from collections.abc import Sequence
from pathlib import Path

from farna.launcher.entry import WINDOWS_REQUIRED_BUNDLED_BINARIES

_SCRIPTS_DIR = Path(__file__).resolve().parents[1]
if str(_SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(_SCRIPTS_DIR))
import mxc_gates

#: The pin the MXC tree is verified against: the repo checkout's PIN.json.
DEFAULT_PIN_PATH = Path(__file__).resolve().parents[2] / "deploy" / "mxc" / "PIN.json"

# The Windows bundle always stages Windows executables, so the suffix is ``.exe``
# regardless of the host running this gate. ``farna.launcher.platform.binary_name``
# appends exactly this suffix when the launcher boots on Windows; a unit test
# pins the two against each other so the literal here cannot drift.
WINDOWS_EXE_SUFFIX = ".exe"

# PostgreSQL resolves these relative to (its own bin directory)/.. - see the
# module docstring. ``postgres.bki`` is the system catalogue initdb must read,
# ``postgresql.conf.sample`` is what initdb seeds the cluster's configuration
# from, and initdb's ``CREATE EXTENSION plpgsql`` needs the extension control
# file. ``share/timezone`` carries the zone rules the server needs at runtime
# (a Windows build has no system tzdata to fall back on).
REQUIRED_SHARE_FILES: tuple[str, ...] = (
    "postgres.bki",
    "postgresql.conf.sample",
    "extension/plpgsql.control",
)
REQUIRED_SHARE_DIRS: tuple[str, ...] = ("timezone",)
# Server-side modules (plpgsql and friends) are loaded from here, and initdb's
# CREATE EXTENSION plpgsql fails without it. The directory must exist and carry
# at least one DLL; naming individual modules would pin a PostgreSQL build
# detail this gate has no business freezing.
REQUIRED_LIB_DIR = "lib"
REQUIRED_LIB_GLOB = "*.dll"


def required_executables() -> tuple[str, ...]:
    """Return the staged executable filenames the Windows launcher resolves at boot.

    Uses the Windows tuple explicitly (PostgreSQL + GarnetServer) rather than
    the platform-resolved ``REQUIRED_BUNDLED_BINARIES`` so the gate asserts the
    same layout on every host (FAR-2323).
    """
    return tuple(f"{name}{WINDOWS_EXE_SUFFIX}" for name in WINDOWS_REQUIRED_BUNDLED_BINARIES)


def _check_mxc(bundle: Path, pin_path: Path | None = None) -> list[str]:
    """The bundled MXC executor tree the Windows launcher's install root resolves.

    FAR-3318: the launcher exports the bundle root as FARNA_CONTROL_INSTALL_ROOT,
    so the product resolver reads ``<bundle>/mxc/<executor>``. Delegates to the
    ONE verifier - ``mxc_gates.verify_platform_directory`` against the repo pin
    and the pin's windows-x64 asset list - so the executor name, companion
    assets, licence, SHA256SUMS paths/digests, symlink rejection and the
    unlisted-file rule are never restated here.
    """
    mxc = bundle / "mxc"
    if not mxc.is_dir():
        return ["mxc/ is missing - the pinned MXC executor tree must sit at <bundle>/mxc/ (resolver path <install_root>/mxc/<executor>)"]
    try:
        pin = mxc_gates.load_pin(pin_path if pin_path is not None else DEFAULT_PIN_PATH)
        platform = mxc_gates.platform_by_id(pin, "windows-x64")
    except mxc_gates.PinError as error:
        return [f"cannot verify mxc/ against the pin: {error}"]
    return mxc_gates.verify_platform_directory(pin, platform, mxc, exact_file_set=True)


def check_bundle(bundle: Path, pin_path: Path | None = None) -> list[str]:
    """Return one human-readable problem per unmet contract item (empty when valid)."""
    bin_dir = bundle / "bin"
    problems: list[str] = [f"bin/{executable} is missing - every bundled executable must sit in <bundle>/bin, the one directory the launcher resolves" for executable in required_executables() if not (bin_dir / executable).is_file()]
    problems.extend(_check_mxc(bundle, pin_path))
    problems.extend(f"share/{relative} is missing - PostgreSQL reads share/ relative to its own bin directory, so with the payload in <bundle>/bin it must be <bundle>/share/{relative}" for relative in REQUIRED_SHARE_FILES if not (bundle / "share" / relative).is_file())
    problems.extend(f"share/{relative}/ is missing - the server needs the zone rules it ships in share/timezone" for relative in REQUIRED_SHARE_DIRS if not (bundle / "share" / relative).is_dir())
    lib_dir = bundle / REQUIRED_LIB_DIR
    if not lib_dir.is_dir():
        problems.append(f"{REQUIRED_LIB_DIR}/ is missing - PostgreSQL loads its server-side modules (plpgsql) from <bundle>/lib")
    elif not any(lib_dir.glob(REQUIRED_LIB_GLOB)):
        problems.append(f"{REQUIRED_LIB_DIR}/ holds no {REQUIRED_LIB_GLOB} - an empty module directory cannot load plpgsql")
    return problems


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Assert a staged Windows bundle satisfies the launcher's payload contract.")
    parser.add_argument("--bundle", required=True, type=Path, help="staged bundle root (the directory holding bin/, runtime/, backend/)")
    parser.add_argument("--pin", type=Path, default=DEFAULT_PIN_PATH, help=f"deploy/mxc/PIN.json path (default: {DEFAULT_PIN_PATH})")
    arguments = parser.parse_args(argv)
    bundle = arguments.bundle.resolve()
    if not bundle.is_dir():
        print(f"FAILED: bundle root is not a directory: {bundle}", file=sys.stderr)
        return 1
    problems = check_bundle(bundle, arguments.pin)
    if problems:
        print(f"FAILED: {bundle} does not satisfy the launcher payload contract:", file=sys.stderr)
        for problem in problems:
            print(f"  - {problem}", file=sys.stderr)
        print("Stage the whole PostgreSQL install prefix (bin, share, lib) and the Garnet publish output (GarnetServer.exe plus its runtime) into <bundle>/bin, and the verified MXC payload (with LICENSE and SHA256SUMS) into <bundle>/mxc.", file=sys.stderr)
        return 1
    print(f"PASS: {bundle} satisfies the launcher payload contract ({len(required_executables())} bundled executables, PostgreSQL share/lib present).")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
