"""Execute ``scripts/verify_release_checksums.sh`` for real (FAR-3268).

The by-hand verification an auditor runs on a release is the shipped shell
script ``scripts/verify_release_checksums.sh``: it runs ``sha256sum --check``
over the release ``SHA256SUMS`` and verifies the detached ``SHA256SUMS.minisig``
under the published ``minisign.pub``. This module RUNS that shipped script under
a real POSIX shell, so a regression in the script - a dropped check, an unquoted
path, a wrong exit code - fails here instead of on an auditor's machine. Asserting
the script's text would not catch any of those (the same reasoning as
``test_compose_rollback_sh.py``).

A throwaway minisign keypair is generated in a temporary directory and never
touched again, so no real release key is involved.

The module is DELIBERATELY skipped when ``minisign`` is not on PATH: the
verification genuinely cannot run without it, and a test that silently passed
with the tool absent would be worse than an explicit skip. ``posix_only`` (the
same marker ``test_compose_rollback_sh.py`` uses) skips the module on Windows,
because it executes a POSIX shell script; Linux CI runs it for real when
``minisign`` is present.

Every case is chosen so deleting a check in the script fails it: a valid pair
must exit 0, a corrupted artefact must exit non-zero, an edited ``SHA256SUMS``
whose listed checksums still match must still exit non-zero (the signature is the
only thing that can catch it), a missing signature must exit non-zero, and a
directory whose name contains a space must still verify (every path is quoted).
"""

from __future__ import annotations

import hashlib
import shutil
import subprocess
from pathlib import Path

import pytest


def _repo_root() -> Path:
    for parent in Path(__file__).resolve().parents:
        if (parent / "scripts" / "verify_release_checksums.sh").is_file():
            return parent
    raise RuntimeError("Could not find repo root (scripts/verify_release_checksums.sh)")


REPO_ROOT = _repo_root()
HELPER = REPO_ROOT / "scripts" / "verify_release_checksums.sh"

#: Executes a POSIX shell script; the platform gate lives in
#: ``backend/tests/conftest.py`` and skips it on Windows.
pytestmark = pytest.mark.posix_only


def _require_minisign() -> None:
    """Skip with an explicit reason when the verifier binary is absent."""
    if shutil.which("minisign") is None:
        pytest.skip("minisign is not on PATH; the release-signature verification cannot run without it (deliberate skip, never a silent pass)")


def _run(argv: list[str], *, cwd: Path | None = None) -> subprocess.CompletedProcess[str]:
    return subprocess.run(  # noqa: S603 - fixed argv, tools under test
        argv,
        cwd=str(cwd) if cwd is not None else None,
        capture_output=True,
        text=True,
        timeout=120,
        check=False,
        stdin=subprocess.DEVNULL,
    )


def _sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _make_release(directory: Path) -> Path:
    """A throwaway-signed release directory: artefact, SHA256SUMS, signature, key."""
    _require_minisign()
    directory.mkdir(parents=True, exist_ok=True)
    artefact = directory / "artefact.bin"
    artefact.write_bytes(b"farna-control release artefact\n")

    keygen = _run(
        [
            "minisign",
            "-G",
            "-W",
            "-p",
            str(directory / "minisign.pub"),
            "-s",
            str(directory / "minisign.key"),
            "-c",
            "FAR-3268 throwaway keypair",
        ]
    )
    assert keygen.returncode == 0, keygen.stderr

    (directory / "SHA256SUMS").write_text(f"{_sha256(artefact)}  artefact.bin\n", encoding="utf-8")

    # minisign 2.x writes <file>.minisig2 by default; -x pins the name the release
    # publishes (SHA256SUMS.minisig) and that the verification step expects.
    sign = _run(
        [
            "minisign",
            "-S",
            "-s",
            str(directory / "minisign.key"),
            "-m",
            str(directory / "SHA256SUMS"),
            "-x",
            str(directory / "SHA256SUMS.minisig"),
        ]
    )
    assert sign.returncode == 0, sign.stderr
    assert (directory / "SHA256SUMS.minisig").is_file()
    return directory


def _verify(directory: Path) -> subprocess.CompletedProcess[str]:
    return _run(["sh", str(HELPER), str(directory)])


def test_a_valid_signature_and_matching_checksums_exit_zero(tmp_path: Path) -> None:
    release = _make_release(tmp_path / "release")

    proc = _verify(release)

    assert proc.returncode == 0, proc.stderr
    assert "OK: checksums and signature verified." in proc.stdout


def test_a_corrupted_artefact_exits_nonzero(tmp_path: Path) -> None:
    release = _make_release(tmp_path / "release")
    # Change the artefact after it was checksummed: sha256sum --check must fail.
    with (release / "artefact.bin").open("ab") as handle:
        handle.write(b"tampered")

    proc = _verify(release)

    assert proc.returncode != 0


def test_an_edited_checksum_file_exits_nonzero(tmp_path: Path) -> None:
    """The listed checksums still match, so only the signature can catch the edit."""
    release = _make_release(tmp_path / "release")
    second = release / "artefact2.bin"
    second.write_bytes(b"a second, legitimate release artefact\n")
    with (release / "SHA256SUMS").open("a", encoding="utf-8") as handle:
        handle.write(f"{_sha256(second)}  artefact2.bin\n")

    # Prove the checksums alone still pass, so the script's non-zero exit can only
    # come from the detached signature rejecting the edited checksum file.
    checks = _run(["sha256sum", "--check", "--strict", "SHA256SUMS"], cwd=release)
    assert checks.returncode == 0, checks.stderr

    proc = _verify(release)

    # sha256sum --check passes for both entries; the detached signature over the
    # original SHA256SUMS no longer matches, so the script must exit non-zero.
    assert proc.returncode != 0


def test_a_missing_signature_exits_nonzero(tmp_path: Path) -> None:
    release = _make_release(tmp_path / "release")
    (release / "SHA256SUMS.minisig").unlink()

    proc = _verify(release)

    assert proc.returncode != 0
    assert "SHA256SUMS.minisig" in proc.stderr


def test_verifies_inside_a_directory_whose_name_has_a_space(tmp_path: Path) -> None:
    """Every path is quoted, so a space in the release directory is handled."""
    release = _make_release(tmp_path / "release dir with space")

    proc = _verify(release)

    assert proc.returncode == 0, proc.stderr
