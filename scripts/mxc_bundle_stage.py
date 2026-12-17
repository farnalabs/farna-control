#!/usr/bin/env python3
"""Stage a verified pinned MXC executor artefact into a native bundle (FAR-3318).

The native bundle builds (Linux tarball, macOS app, Windows payload) all consume
the ONE pinned MXC build: each calls ``.github/workflows/mxc-build.yml`` for its
platform, downloads the attested ``mxc-<platform>`` artefact, and then hands it
to this helper. The helper re-verifies the downloaded bytes against
``deploy/mxc/PIN.json`` through the ONE verifier
``mxc_gates.verify_platform_directory`` (also used by the build's own
``verify-artefacts`` job and the Windows payload check: manifest identity,
asset sizes and digests, provider_def, MIT licence, endpoint scan,
component-name scan, safe SHA256SUMS paths, no symlinks and no unlisted files),
copies the complete artefact tree into the bundle's ``mxc/`` directory, re-runs
the same verifier on the copy, and applies the POSIX executable bits the
artifact download cannot preserve.

No gate logic or asset list lives here: the platform entry, executor name,
asset list and licence requirements are read from the pin by ``mxc_gates``. A
missing executor, a tampered digest, an unexpected symlink, an unlisted file or
a malformed artefact fails this helper with a non-zero exit.

Usage:
    python3 scripts/mxc_bundle_stage.py stage --pin deploy/mxc/PIN.json \\
        --platform linux-x64 --artifact-dir DOWNLOADED --destination BUNDLE/mxc
    python3 scripts/mxc_bundle_stage.py verify --pin deploy/mxc/PIN.json \\
        --platform linux-x64 --directory BUNDLE/mxc

Exit codes: 0 pass, 1 verification failed, 2 could not run (bad arguments,
unreadable pin or missing directory).
"""

from __future__ import annotations

import argparse
import os
import shutil
import sys
from pathlib import Path
from typing import Any

import mxc_gates

EXIT_OK = 0
EXIT_FAILED = 1
EXIT_CANNOT_RUN = 2


class StageError(Exception):
    """The artefact could not be staged (a verification failure, exit 1)."""


def _emit_failures(failures: list[str], context: str) -> None:
    for failure in failures:
        print(f"::error::{context}: {failure}", file=sys.stderr)


def _posix_mode_for(platform_id: str, relative: str, assets: set[str]) -> int | None:
    """The explicit file mode for a POSIX bundle file, or None to leave it.

    The upload/download transport does not preserve the executable bit (see
    deploy/mxc/README.md), so the bundle staging sets it: executables are 0755,
    shared libraries 0644, and the provenance/manifest files 0644. Windows
    leaves the modes to the filesystem.
    """
    if not platform_id.startswith(("linux-", "macos-")):
        return None
    if relative in assets:
        if relative.endswith((".so", ".dylib")):
            return 0o644
        return 0o755
    return 0o644


def _set_modes(destination: Path, platform_id: str, assets: set[str]) -> None:
    for path in sorted(destination.rglob("*")):
        if path.is_symlink():
            raise StageError(f"symlink inside the staged MXC tree is not allowed: {path}")
        if not path.is_file():
            continue
        relative = path.relative_to(destination).as_posix()
        mode = _posix_mode_for(platform_id, relative, assets)
        if mode is not None:
            path.chmod(mode)


def _executor_problems(platform_id: str, platform: dict[str, Any], directory: Path) -> list[str]:
    executor = directory / platform["executor"]
    if not executor.is_file():
        return [f"executor {executor} is missing"]
    if platform_id.startswith(("linux-", "macos-")) and not os.access(executor, os.X_OK):
        return [f"executor {executor} is not executable"]
    return []


def verify_artifact(pin: dict[str, Any], platform: dict[str, Any], directory: Path) -> list[str]:
    """Run the ONE mxc_gates verifier on an artefact / staged directory."""
    return mxc_gates.verify_platform_directory(pin, platform, directory)


def _expected_staged_names(directory: Path) -> tuple[list[str], list[str]]:
    """The exact staged file set: every SHA256SUMS entry + the two manifests."""
    failures: list[str] = []
    names: list[str] = []
    sums_path = directory / "SHA256SUMS"
    if not sums_path.is_file():
        return [], [f"{directory}: SHA256SUMS is missing"]
    for line in sums_path.read_text(encoding="utf-8").splitlines():
        if not line.strip():
            continue
        parts = line.split("  ", 1)
        if len(parts) != 2:
            failures.append(f"{sums_path}: unparsable line {line!r}")
            continue
        _digest, name = parts
        problem = mxc_gates.safe_relative_path_problem(name)
        if problem is not None:
            failures.append(f"{sums_path}: unsafe path {name!r} ({problem})")
            continue
        names.append(name)
    names.extend(["SHA256SUMS", "build-info.json"])
    return names, failures


def _verify_exact_file_set(directory: Path) -> list[str]:
    """The staged bundle mxc/ tree must hold exactly the verified file set.

    The downloaded artefact also carries build logs and evidence records; they
    are NOT copied into the bundle. Anything in the staged tree that SHA256SUMS
    does not name (other than SHA256SUMS/build-info.json itself) is rejected.
    """
    expected_names, failures = _expected_staged_names(directory)
    if failures:
        return failures
    expected = set(expected_names)
    actual = {path.relative_to(directory).as_posix() for path in directory.rglob("*") if path.is_file() or path.is_symlink()}
    failures.extend(f"{directory}: unexpected file {name!r} is not covered by SHA256SUMS" for name in sorted(actual - expected))
    failures.extend(f"{directory}: expected file {name!r} is missing" for name in sorted(expected - actual))
    return failures


def _copy_staged_files(artifact_dir: Path, destination: Path) -> None:
    """Copy ONLY the verified staged file set into *destination*."""
    expected_names, failures = _expected_staged_names(artifact_dir)
    if failures:
        raise StageError("; ".join(failures))
    destination.mkdir(parents=True, exist_ok=True)
    for name in sorted(set(expected_names)):
        source = artifact_dir / name
        if source.is_symlink() or not source.is_file():
            raise StageError(f"verified artefact file {name!r} is missing or a symlink: {source}")
        target = destination / name
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(source, target)


def _verify_and_report(
    pin: dict[str, Any],
    platform: dict[str, Any],
    directory: Path,
    context: str,
    *,
    check_executor_bits: bool,
    require_exact_file_set: bool,
) -> bool:
    failures = verify_artifact(pin, platform, directory)
    if not failures and require_exact_file_set:
        failures = _verify_exact_file_set(directory)
    if not failures and check_executor_bits:
        failures = _executor_problems(platform["id"], platform, directory)
    if failures:
        _emit_failures(failures, context)
        return False
    return True


def stage(pin_path: Path, platform_id: str, artifact_dir: Path, destination: Path) -> int:
    pin = mxc_gates.load_pin(pin_path)
    platform = mxc_gates.platform_by_id(pin, platform_id)
    context = f"mxc bundle stage {platform_id}"
    if not artifact_dir.is_dir():
        raise mxc_gates.PinError(f"MXC artefact directory {artifact_dir} does not exist")
    if artifact_dir.is_symlink():
        raise mxc_gates.PinError(f"refusing a symlinked MXC artefact directory: {artifact_dir}")
    # The download transport does not preserve the POSIX executable bit, so the
    # artifact source is checked for content only; the executable bit is set on
    # the staged copy by _set_modes and then verified against the destination.
    # The source artefact may also carry build logs/evidence files - those are
    # NOT copied into the bundle (only the SHA256SUMS-covered set is).
    if not _verify_and_report(pin, platform, artifact_dir, context, check_executor_bits=False, require_exact_file_set=False):
        return EXIT_FAILED

    if destination.is_symlink():
        raise mxc_gates.PinError(f"refusing to replace a symlinked destination: {destination}")
    if destination.exists():
        if not destination.is_dir():
            raise mxc_gates.PinError(f"destination exists and is not a directory: {destination}")
        shutil.rmtree(destination)
    destination.parent.mkdir(parents=True, exist_ok=True)
    try:
        _copy_staged_files(artifact_dir, destination)
    except StageError as error:
        _emit_failures([str(error)], context)
        return EXIT_FAILED

    try:
        _set_modes(destination, platform_id, set(platform["assets"]))
    except StageError as error:
        _emit_failures([str(error)], context)
        return EXIT_FAILED

    if not _verify_and_report(pin, platform, destination, context, check_executor_bits=True, require_exact_file_set=True):
        return EXIT_FAILED

    print(f"staged MXC {platform_id} ({len(platform['assets'])} assets, executor {platform['executor']}) from {artifact_dir} into {destination}")
    return EXIT_OK


def verify_directory(pin_path: Path, platform_id: str, directory: Path) -> int:
    pin = mxc_gates.load_pin(pin_path)
    platform = mxc_gates.platform_by_id(pin, platform_id)
    if not directory.is_dir():
        raise mxc_gates.PinError(f"MXC directory {directory} does not exist")
    if not _verify_and_report(pin, platform, directory, f"mxc bundle verify {platform_id}", check_executor_bits=False, require_exact_file_set=True):
        return EXIT_FAILED
    print(f"verified staged MXC {platform_id} tree at {directory}")
    return EXIT_OK


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Stage or verify a pinned MXC executor artefact inside a native bundle. Exit 0 pass, 1 verification failed, 2 could not run.")
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument("--pin", default=str(mxc_gates.DEFAULT_PIN), help=f"path to the pin file (default: {mxc_gates.DEFAULT_PIN})")
    common.add_argument("--platform", required=True, help="pin platform id (e.g. linux-x64, macos-arm64, windows-x64)")
    subparsers = parser.add_subparsers(dest="command", required=True)

    stage_parser = subparsers.add_parser("stage", parents=[common], help="verify and stage one platform artefact into a bundle mxc directory")
    stage_parser.add_argument("--artifact-dir", required=True, type=Path, help="downloaded mxc-<platform> artefact directory")
    stage_parser.add_argument("--destination", required=True, type=Path, help="bundle mxc/ destination directory")
    stage_parser.set_defaults(func=lambda args: stage(Path(args.pin), args.platform, args.artifact_dir, args.destination))

    verify_parser = subparsers.add_parser("verify", parents=[common], help="verify an already staged bundle mxc directory")
    verify_parser.add_argument("--directory", required=True, type=Path, help="staged bundle mxc/ directory")
    verify_parser.set_defaults(func=lambda args: verify_directory(Path(args.pin), args.platform, args.directory))
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        return int(args.func(args))
    except mxc_gates.PinError as error:
        print(f"::error::mxc bundle staging could not run: {error}", file=sys.stderr)
        return EXIT_CANNOT_RUN
    except OSError as error:
        print(f"::error::mxc bundle staging filesystem error: {error}", file=sys.stderr)
        return EXIT_CANNOT_RUN


if __name__ == "__main__":
    raise SystemExit(main())
