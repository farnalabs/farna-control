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
import re
import subprocess
import sys
import tempfile
from collections.abc import Sequence
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
SPEC = REPO_ROOT / "scripts" / "farna-verifier.spec"
VERIFIER_SOURCE = REPO_ROOT / "scripts" / "verify_evidence_pack.py"
BINARY_STEM = "farna-verifier"
TOOL_VERSION_PATTERN = re.compile(r'^TOOL_VERSION = "([^"]+)"', re.MULTILINE)
#: The tag prefix of the verifier's OWN release: the verifier binaries are
#: versioned by TOOL_VERSION, not by the product version, so they ship on a
#: `verifier-v<TOOL_VERSION>` release rather than in the product release.
RELEASE_TAG_PREFIX = "verifier-v"
#: The five supported release targets, as (os, arch) pairs. The build matrix in
#: .github/workflows/verifier-binaries.yml must match this list; the verifier
#: release workflow derives its expected asset names from it.
SUPPORTED_TARGETS: tuple[tuple[str, str], ...] = (
    ("linux", "x86_64"),
    ("linux", "arm64"),
    ("macos", "arm64"),
    ("macos", "x64"),
    ("windows", "x64"),
)


def binary_name(platform: str = sys.platform) -> str:
    """Return the executable filename PyInstaller emits for *platform*."""
    return f"{BINARY_STEM}.exe" if platform == "win32" else BINARY_STEM


def executable_name(os_name: str) -> str:
    """Return the executable filename for a release target OS name.

    The release build workflow derives the built executable's name from this
    helper instead of re-implementing the ``.exe`` suffix rule in shell.
    """
    if os_name == "windows":
        return f"{BINARY_STEM}.exe"
    if os_name in {"linux", "macos"}:
        return BINARY_STEM
    raise SystemExit(f"unsupported target OS {os_name!r}; expected one of: linux, macos, windows")


def parse_tool_version(text: str, source: str = "<text>") -> str:
    """Return TOOL_VERSION parsed from verifier-source *text* as plain text.

    The constant is matched with a regular expression and the text is never
    executed. The release workflow uses this to read the version out of a tag
    commit's ``scripts/verify_evidence_pack.py`` blob (via ``git show``) before
    that commit has been proved reachable from ``origin/main`` or checked out.
    """
    match = TOOL_VERSION_PATTERN.search(text)
    if match is None:
        raise SystemExit(f"TOOL_VERSION not found in {source}")
    return match.group(1)


def read_tool_version(source: Path = VERIFIER_SOURCE) -> str:
    """Return the verifier's own TOOL_VERSION from the canonical source."""
    return parse_tool_version(source.read_text(encoding="utf-8"), str(source))


def normalize_release_version(value: str) -> str:
    """Strip an optional ``refs/tags/`` or ``verifier-v`` prefix from *value*."""
    text = value.strip()
    text = text.removeprefix("refs/tags/")
    text = text.removeprefix(RELEASE_TAG_PREFIX)
    if not text:
        raise SystemExit("release version must not be empty")
    return text


def check_release_version(requested: str, source: Path = VERIFIER_SOURCE) -> str:
    """Assert the requested release version/tag equals the verifier TOOL_VERSION.

    A verifier release is keyed by the verifier's own version, so a tag (or
    dispatch input) that disagrees with ``TOOL_VERSION`` would publish binaries
    under a name that lies about which verifier they contain. Refuse loudly.
    """
    actual = read_tool_version(source)
    normalized = normalize_release_version(requested)
    if normalized != actual:
        raise SystemExit(f"release version {normalized!r} (from {requested!r}) does not match TOOL_VERSION {actual!r} in {source.name}; refusing to publish a verifier release whose tag disagrees with the verifier it ships")
    return actual


def release_asset_name(version: str, os_name: str, arch: str) -> str:
    """Return the deterministic platform-identifying release asset name."""
    if not version:
        raise SystemExit("verifier version must not be empty")
    suffix = ".exe" if os_name == "windows" else ""
    return f"{BINARY_STEM}-{version}-{os_name}-{arch}{suffix}"


def expected_release_assets(version: str) -> list[str]:
    """Return the release asset names for every supported target, in matrix order."""
    return [release_asset_name(version, os_name, arch) for os_name, arch in SUPPORTED_TARGETS]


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
    parser.add_argument(
        "--verifier-source",
        type=Path,
        default=VERIFIER_SOURCE,
        help="Path to the verifier source whose TOOL_VERSION is checked by --check-release-version (default: scripts/verify_evidence_pack.py).",
    )
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument(
        "--print-version",
        action="store_true",
        help="Print the canonical verifier TOOL_VERSION and exit without building (no build dependencies required).",
    )
    mode.add_argument(
        "--print-version-from-stdin",
        action="store_true",
        help=("Read verifier-source TEXT from stdin, parse its TOOL_VERSION constant as plain text (the text is never executed) and print the version. Used to read a tag commit's scripts/verify_evidence_pack.py via `git show` without running any code from the tag."),
    )
    mode.add_argument(
        "--print-release-assets",
        action="store_true",
        help="Print the expected release asset name for every supported target and exit without building.",
    )
    mode.add_argument(
        "--check-release-version",
        metavar="VERSION_OR_TAG",
        default=None,
        help=("Assert VERSION_OR_TAG (a bare version, a verifier-v<version> tag or a full tag ref) equals TOOL_VERSION, print the matched version and exit 0; exit non-zero on a mismatch."),
    )
    mode.add_argument(
        "--print-binary-name",
        metavar="OS",
        default=None,
        help="Print the built executable's filename for target OS (linux, macos or windows) and exit without building.",
    )
    mode.add_argument(
        "--print-asset-name",
        metavar=("OS", "ARCH"),
        nargs=2,
        default=None,
        help="Print the release asset name for one supported target OS and architecture and exit without building.",
    )
    args = parser.parse_args(argv)
    if args.print_version:
        print(read_tool_version())
        return 0
    if args.print_version_from_stdin:
        print(parse_tool_version(sys.stdin.read(), "<stdin>"))
        return 0
    if args.print_release_assets:
        for asset in expected_release_assets(read_tool_version()):
            print(asset)
        return 0
    if args.check_release_version is not None:
        print(check_release_version(args.check_release_version, args.verifier_source))
        return 0
    if args.print_binary_name is not None:
        print(executable_name(args.print_binary_name))
        return 0
    if args.print_asset_name is not None:
        os_name, arch = args.print_asset_name
        if (os_name, arch) not in SUPPORTED_TARGETS:
            raise SystemExit(f"unsupported release target ({os_name!r}, {arch!r}); supported targets: {SUPPORTED_TARGETS}")
        print(release_asset_name(read_tool_version(), os_name, arch))
        return 0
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
