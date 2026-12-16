#!/usr/bin/env python3
"""Stage a verified pinned MXC executor artefact into a native bundle (FAR-3318).

The native bundle builds (Linux tarball, macOS app, Windows payload) all consume
the ONE pinned MXC build: each calls ``.github/workflows/mxc-build.yml`` for its
platform, downloads the attested ``mxc-<platform>`` artefact, and then hands it
to this helper. The helper re-verifies the downloaded bytes against
``deploy/mxc/PIN.json`` through the same ``mxc_gates.verify_platform_directory``
checks the build's own ``verify-artefacts`` job runs (manifest identity, asset
sizes and digests, provider_def, MIT licence, endpoint scan and component-name
scan), copies the complete artefact tree into the bundle's ``mxc/`` directory,
and applies the POSIX executable bits the artifact download cannot preserve.

No gate logic or asset list lives here: the platform entry, executor name,
asset list and licence requirements are read from the pin by ``mxc_gates``. A
missing executor, a tampered digest, an unexpected symlink or a malformed
artefact fails this helper with a non-zero exit.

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
import hashlib
import json
import os
import shutil
import sys
from pathlib import Path
from typing import Any

import mxc_gates

EXIT_OK = 0
EXIT_FAILED = 1
EXIT_CANNOT_RUN = 2

_BUILD_INFO_NAME = "build-info.json"


class StageError(Exception):
    """The artefact could not be staged (a verification failure, exit 1)."""


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _emit_failures(failures: list[str], context: str) -> None:
    for failure in failures:
        print(f"::error::{context}: {failure}", file=sys.stderr)


def _required_names(pin: dict[str, Any], platform: dict[str, Any]) -> set[str]:
    names = set(platform["assets"])
    names.update({"LICENSE", "SHA256SUMS", "build-info.json"})
    names.update(Path(notice).name for notice in pin["notice_files"])
    return names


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


def _verify_staged_tree(pin: dict[str, Any], platform: dict[str, Any], directory: Path) -> list[str]:
    """Light integrity check of the copied destination tree.

    The downloaded artefact already passed the full content gates in
    ``verify_platform_directory``; this proves the copy is complete and
    byte-identical by checking every manifest/SHA256SUMS record and requiring
    each pin asset plus the licence to be present and non-empty.
    """
    failures: list[str] = []
    manifest_path = directory / _BUILD_INFO_NAME
    if not manifest_path.is_file():
        return [f"{directory}: {_BUILD_INFO_NAME} is missing after staging"]
    try:
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as error:
        return [f"{manifest_path}: unreadable manifest after staging ({error})"]

    recorded = {record.get("name"): record for record in manifest.get("assets") or [] if isinstance(record, dict)}
    for asset in platform["assets"]:
        path = directory / asset
        if not path.is_file():
            failures.append(f"{directory}: expected asset {asset!r} is missing after staging")
            continue
        if path.stat().st_size == 0:
            failures.append(f"{path}: expected asset is empty (0 bytes) after staging")
        actual = _sha256(path)
        record = recorded.get(asset) or {}
        if record.get("sha256") != actual:
            failures.append(f"{path}: sha256 {actual} does not match the manifest {record.get('sha256')!r} after staging")

    licence = directory / "LICENSE"
    licence_record = manifest.get("licence") or {}
    if not licence.is_file():
        failures.append(f"{directory}: LICENSE is missing after staging")
    else:
        if licence.stat().st_size == 0:
            failures.append(f"{licence}: LICENSE is empty after staging")
        text = licence.read_bytes().decode("utf-8", errors="replace")
        failures.extend(mxc_gates.check_licence_text(pin, text))
        if isinstance(licence_record, dict) and licence_record.get("sha256") != _sha256(licence):
            failures.append(f"{licence}: sha256 does not match the manifest after staging")

    sums_path = directory / "SHA256SUMS"
    if not sums_path.is_file():
        failures.append(f"{directory}: SHA256SUMS is missing after staging")
    else:
        for line in sums_path.read_text(encoding="utf-8").splitlines():
            if not line.strip():
                continue
            parts = line.split("  ", 1)
            if len(parts) != 2:
                failures.append(f"{sums_path}: unparsable line {line!r} after staging")
                continue
            digest, relative = parts
            target = directory / relative
            if not target.is_file():
                failures.append(f"{sums_path}: names a missing file {relative!r} after staging")
            elif _sha256(target) != digest:
                failures.append(f"{sums_path}: digest for {relative!r} does not match after staging")

    missing_required = sorted(name for name in _required_names(pin, platform) if not (directory / name).is_file())
    for name in missing_required:
        if not any(name in failure for failure in failures):
            failures.append(f"{directory}: required MXC file {name!r} is missing after staging")
    return failures


def verify_artifact(pin: dict[str, Any], platform: dict[str, Any], directory: Path) -> list[str]:
    """Run the full mxc_gates download verification on an artefact directory."""
    return mxc_gates.verify_platform_directory(pin, platform, directory)


def stage(pin_path: Path, platform_id: str, artifact_dir: Path, destination: Path) -> int:
    pin = mxc_gates.load_pin(pin_path)
    platform = mxc_gates.platform_by_id(pin, platform_id)
    if not artifact_dir.is_dir():
        raise mxc_gates.PinError(f"MXC artefact directory {artifact_dir} does not exist")
    if artifact_dir.is_symlink():
        raise mxc_gates.PinError(f"refusing a symlinked MXC artefact directory: {artifact_dir}")

    failures = verify_artifact(pin, platform, artifact_dir)
    if failures:
        _emit_failures(failures, f"mxc bundle stage {platform_id}")
        return EXIT_FAILED

    symlinks = [path for path in artifact_dir.rglob("*") if path.is_symlink()]
    if symlinks:
        _emit_failures([f"symlink inside the downloaded MXC artefact is not allowed: {path}" for path in sorted(symlinks)], f"mxc bundle stage {platform_id}")
        return EXIT_FAILED

    if destination.is_symlink():
        raise mxc_gates.PinError(f"refusing to replace a symlinked destination: {destination}")
    if destination.exists():
        if not destination.is_dir():
            raise mxc_gates.PinError(f"destination exists and is not a directory: {destination}")
        shutil.rmtree(destination)
    destination.parent.mkdir(parents=True, exist_ok=True)
    shutil.copytree(artifact_dir, destination)

    try:
        _set_modes(destination, platform_id, set(platform["assets"]))
    except StageError as error:
        _emit_failures([str(error)], f"mxc bundle stage {platform_id}")
        return EXIT_FAILED

    staged_failures = _verify_staged_tree(pin, platform, destination)
    if staged_failures:
        _emit_failures(staged_failures, f"mxc bundle stage {platform_id}")
        return EXIT_FAILED

    executor = destination / platform["executor"]
    if not executor.is_file():
        _emit_failures([f"executor {executor} is missing after staging"], f"mxc bundle stage {platform_id}")
        return EXIT_FAILED
    if platform_id.startswith(("linux-", "macos-")) and not os.access(executor, os.X_OK):
        _emit_failures([f"executor {executor} is not executable after staging"], f"mxc bundle stage {platform_id}")
        return EXIT_FAILED

    print(f"staged MXC {platform_id} ({len(platform['assets'])} assets, executor {platform['executor']}) from {artifact_dir} into {destination}")
    return EXIT_OK


def verify_directory(pin_path: Path, platform_id: str, directory: Path) -> int:
    pin = mxc_gates.load_pin(pin_path)
    platform = mxc_gates.platform_by_id(pin, platform_id)
    if not directory.is_dir():
        raise mxc_gates.PinError(f"MXC directory {directory} does not exist")
    failures = _verify_staged_tree(pin, platform, directory)
    if failures:
        _emit_failures(failures, f"mxc bundle verify {platform_id}")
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
