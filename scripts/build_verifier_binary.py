#!/usr/bin/env python3
"""Build the one-file standalone evidence verifier executable (FAR-3262).

The single canonical source is ``scripts/verify_evidence_pack.py``. This script
runs PyInstaller against ``scripts/farna-verifier.spec`` to package that script
as a standalone one-file executable named ``farna-verifier`` (``farna-verifier.exe``
on Windows). The resulting binary carries its own Python interpreter and the
``cryptography`` package, so an auditor can run it with no Python installed and
no repository checkout present.

The build is per-OS and per-architecture: PyInstaller does not cross-compile, so
each target must be built on a runner of that platform.
"""

from __future__ import annotations

import argparse
import hashlib
import importlib.util
import subprocess
import sys
import tempfile
from collections.abc import Sequence
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
SPEC = REPO_ROOT / "scripts" / "farna-verifier.spec"
VERIFIER_SOURCE = REPO_ROOT / "scripts" / "verify_evidence_pack.py"
BINARY_STEM = "farna-verifier"


def binary_name(platform: str = sys.platform) -> str:
    """Return the executable filename PyInstaller emits for *platform*."""
    return f"{BINARY_STEM}.exe" if platform == "win32" else BINARY_STEM


def sha256_file(path: Path) -> str:
    """Return the lowercase hex SHA-256 of *path*'s bytes."""
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _require_module(module: str, install_hint: str) -> None:
    """Exit loudly when a build dependency is missing."""
    if importlib.util.find_spec(module) is None:
        raise SystemExit(f"required build dependency {module!r} is not installed; {install_hint}")


def _run_pyinstaller(output_dir: Path, work_dir: Path) -> Path:
    """Run PyInstaller against the spec and return the built executable path."""
    output_dir.mkdir(parents=True, exist_ok=True)
    work_dir.mkdir(parents=True, exist_ok=True)
    command = [
        sys.executable,
        "-m",
        "PyInstaller",
        "--noconfirm",
        "--clean",
        "--distpath",
        str(output_dir),
        "--workpath",
        str(work_dir),
        str(SPEC),
    ]
    completed = subprocess.run(command, cwd=REPO_ROOT, check=False)
    if completed.returncode != 0:
        raise SystemExit(completed.returncode)
    binary = output_dir / binary_name()
    if not binary.is_file():
        raise SystemExit(f"PyInstaller completed but {binary} was not produced")
    checksum_path = binary.with_name(f"{binary.name}.sha256")
    checksum_path.write_text(f"{sha256_file(binary)}  {binary.name}\n", encoding="utf-8")
    return binary


def build(output_dir: Path, work_dir: Path | None = None) -> Path:
    """Build the one-file executable into *output_dir* and write its checksum."""
    if not VERIFIER_SOURCE.is_file():
        raise SystemExit(f"canonical verifier source is missing: {VERIFIER_SOURCE}")
    if not SPEC.is_file():
        raise SystemExit(f"PyInstaller spec is missing: {SPEC}")
    _require_module("PyInstaller", "install the pinned PyInstaller version")
    _require_module("cryptography", "install the pinned cryptography version")
    if work_dir is None:
        with tempfile.TemporaryDirectory(prefix="farna-verifier-build-") as temp_work:
            return _run_pyinstaller(output_dir, Path(temp_work))
    return _run_pyinstaller(output_dir, work_dir)


def main(argv: Sequence[str] | None = None) -> int:
    """Build the executable and report its path, size and SHA-256."""
    parser = argparse.ArgumentParser(description="Build the standalone farna-verifier executable from scripts/verify_evidence_pack.py.")
    parser.add_argument(
        "--output-dir",
        type=Path,
        default=REPO_ROOT / "dist" / "verifier-binaries",
        help="Directory that receives the built executable and its .sha256 file.",
    )
    parser.add_argument(
        "--work-dir",
        type=Path,
        default=None,
        help="PyInstaller work directory (a temporary directory is used when omitted).",
    )
    args = parser.parse_args(argv)
    output_dir = args.output_dir.resolve()
    work_dir = args.work_dir.resolve() if args.work_dir is not None else None
    binary = build(output_dir, work_dir)
    digest = sha256_file(binary)
    print(f"built: {binary}")
    print(f"size: {binary.stat().st_size} bytes")
    print(f"sha256: {digest}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
