"""Execute ``scripts/verify_release_checksums.sh`` for real (FAR-3268).

The by-hand verification an auditor runs on a release is the shipped shell
script ``scripts/verify_release_checksums.sh``: it verifies the detached
``SHA256SUMS.minisig`` under the published ``minisign.pub`` FIRST and only then
runs ``sha256sum --check`` over the release ``SHA256SUMS``. This module RUNS that
shipped script under a real POSIX shell, so a regression in the script - a
dropped check, a reordered trust decision, an unquoted path, a wrong exit code -
fails here instead of on an auditor's machine. Asserting the script's text would
catch none of those (the same reasoning as ``test_compose_rollback_sh.py``).

Three things are deliberately NOT mocked:

* the script itself, invoked as documented (``bash scripts/... <release-dir>``),
  never as ``sh`` - ``sh`` is dash on Debian/Ubuntu, which rejects the script's
  ``set -o pipefail``, and that is a property of the invocation, not the script;
* a **committed fixture** (``backend/tests/fixtures/release_checksums``) signed
  once by a throwaway **minisign2** key whose public key is committed beside it.
  A keypair minted at test time by whatever minisign happens to be installed
  would never exercise the minisign2 signature format the real release uses;
* the real ``minisign`` binary, because the exit-code contract (0 verified, 1
  tampered, 2 missing input, 3 tool missing or too old) is only meaningful
  against it.

The fixture's key is a throwaway, never the release key; see the fixture's
README. No test here reads or needs the release private key.

Every case is chosen so deleting the corresponding check in the script fails it:
a valid pair must exit 0, a corrupted artefact must exit 1, an edited
``SHA256SUMS`` whose listed checksums still match must still exit 1 (the
signature is the only thing that can catch it), a missing signature must exit 2,
a minisign older than 2.0.0 must exit 3 rather than misreport a good release as
tampered, a directory whose name contains a space must still verify, and a case
where both checks would fail must report the SIGNATURE - proving the trust order.

A missing ``minisign`` FAILS the module when ``CI`` is set. A skip there would
leave the shipped auditor script unproven in the only place it is guaranteed to
run, so CI installs the pinned binary (``.github/actions/sign-release-checksums``)
instead.
"""

from __future__ import annotations

import functools
import hashlib
import os
import re
import shutil
import subprocess
from pathlib import Path

import pytest

_KEY_ID_RE = re.compile(r"^untrusted comment:.* ([0-9A-Fa-f]{16})\s*$", re.MULTILINE)
_MINISIGN_MAJOR_RE = re.compile(r"^minisign (\d+)\.")


def _repo_root() -> Path:
    for parent in Path(__file__).resolve().parents:
        if (parent / "scripts" / "verify_release_checksums.sh").is_file():
            return parent
    raise RuntimeError("Could not find repo root (scripts/verify_release_checksums.sh)")


REPO_ROOT = _repo_root()
HELPER = REPO_ROOT / "scripts" / "verify_release_checksums.sh"
FIXTURE = REPO_ROOT / "backend" / "tests" / "fixtures" / "release_checksums"
DOCS = REPO_ROOT / "docs" / "offline-verifiable-evidence.md"
RELEASE_PUB = REPO_ROOT / "release" / "minisign.pub"

#: Bash is a real dependency of this module, so it is resolved once per session.
_BASH_CANDIDATES = (
    r"C:\Program Files\Git\bin\bash.exe",
    r"C:\Program Files\Git\usr\bin\bash.exe",
    "/bin/bash",
    "/usr/bin/bash",
)


def _in_ci() -> bool:
    return bool(os.environ.get("CI"))


def _posix(path: Path) -> str:
    """A path the shell can use: forward slashes on every platform."""
    return path.as_posix()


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


def _probe(candidate: str) -> bool:
    """True when ``candidate`` is a working POSIX shell.

    A Windows ``bash.exe`` on PATH is often the WSL launcher, which fails on a
    machine with no distribution installed, so an interpreter is only accepted
    once it has actually run something.
    """
    if not candidate:
        return False
    resolved = shutil.which(candidate)
    if resolved is None and not Path(candidate).is_file():
        return False
    try:
        proc = _run([resolved or candidate, "-c", "printf ok"])
    except OSError:
        return False
    return proc.returncode == 0 and proc.stdout == "ok"


@functools.lru_cache(maxsize=1)
def _bash() -> str:
    """The first usable POSIX shell, or an empty string when there is none."""
    override = os.environ.get("RELEASE_VERIFY_BASH", "")
    for candidate in (override, "bash", *_BASH_CANDIDATES):
        if _probe(candidate):
            return shutil.which(candidate) or candidate
    return ""


def _require_bash() -> str:
    bash = _bash()
    if bash:
        return bash
    if _in_ci():
        pytest.fail("no usable POSIX bash found (RELEASE_VERIFY_BASH, bash on PATH, or Git Bash). CI must provide one: the release checksum verifier is a bash script and running it under anything else would not test the shipped invocation.")
    pytest.skip("no usable POSIX bash found (set RELEASE_VERIFY_BASH or install Git Bash); the release checksum verifier cannot run without one")


def _minisign_version(bash: str) -> str:
    """The version minisign reports inside the shell that will run the script."""
    proc = _run([bash, "-c", "command -v minisign >/dev/null 2>&1 && minisign -v"])
    if proc.returncode != 0:
        return ""
    first_line = proc.stdout.strip().splitlines()[0] if proc.stdout.strip() else ""
    return first_line.strip()


def _require_minisign(bash: str) -> None:
    """Require a minisign 2.x the script can actually use.

    Skipping on a developer machine is honest (the verification genuinely cannot
    run without the tool). Skipping in CI is not: it would leave the auditor
    script unproven everywhere, which is the defect this module exists to catch.
    """
    version = _minisign_version(bash)
    if not version:
        if _in_ci():
            pytest.fail("minisign is not on PATH. CI installs the pinned binary via .github/actions/sign-release-checksums before running the backend unit suite; a skip here would leave scripts/verify_release_checksums.sh unproven.")
        pytest.skip("minisign is not on PATH; the release-signature verification cannot run without it (deliberate skip, never a silent pass)")
    major_match = _MINISIGN_MAJOR_RE.match(version)
    if major_match is not None and int(major_match.group(1)) < 2:
        message = f"{version} is too old: the release key is a minisign2 key, so the script exits 3 for every case. Install minisign 2.0.0 or later."
        if _in_ci():
            pytest.fail(message)
        pytest.skip(message)


def _key_id(pub: Path) -> str:
    match = _KEY_ID_RE.search(pub.read_text(encoding="utf-8"))
    assert match is not None, f"no 16-hex-digit key id on the comment line of {pub}"
    return match.group(1)


def _sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


@pytest.fixture(scope="session")
def throwaway_keypair(tmp_path_factory: pytest.TempPathFactory) -> tuple[Path, Path]:
    """A disposable minisign2 keypair, minted once for the generated cases."""
    bash = _require_bash()
    _require_minisign(bash)
    directory = tmp_path_factory.mktemp("far-3268-minisign")
    public = directory / "minisign.pub"
    secret = directory / "minisign.key"
    keygen = _run(
        [
            "minisign",
            "-G",
            "-W",
            "-p",
            str(public),
            "-s",
            str(secret),
            "-c",
            "FAR-3268 test throwaway keypair - NOT the release key",
        ]
    )
    assert keygen.returncode == 0, keygen.stderr
    return public, secret


def _make_release(directory: Path, keypair: tuple[Path, Path]) -> Path:
    """A throwaway-signed release directory: artefact, SHA256SUMS, signature, key."""
    public, secret = keypair
    directory.mkdir(parents=True, exist_ok=True)
    artefact = directory / "artefact.bin"
    artefact.write_bytes(b"farna-control release artefact\n")
    # newline="\n": Path.write_text translates \n to the platform separator, and a
    # CRLF checksum list makes sha256sum look for "artefact.bin\r". The release
    # list is LF everywhere, so the fixture must be too.
    (directory / "SHA256SUMS").write_text(f"{_sha256(artefact)}  artefact.bin\n", encoding="utf-8", newline="\n")
    (directory / "minisign.pub").write_bytes(public.read_bytes())

    # minisign 2.x writes <file>.minisig2 by default; -x pins the name the release
    # publishes (SHA256SUMS.minisig) and that the verification step expects.
    sign = _run(
        [
            "minisign",
            "-S",
            "-s",
            str(secret),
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
    """Run the shipped script exactly as its documentation does."""
    bash = _require_bash()
    _require_minisign(bash)
    return _run([bash, _posix(HELPER), _posix(directory)])


def test_the_committed_fixture_verifies_through_the_script() -> None:
    """The frozen minisign2 fixture is the format the real release uses."""
    proc = _verify(FIXTURE)

    assert proc.returncode == 0, proc.stderr
    assert "OK: signature and checksums verified." in proc.stdout
    # The script prints the key id it verified under so an auditor has a value to
    # compare with the published one; the comment line itself proves nothing.
    assert f"key id: {_key_id(FIXTURE / 'minisign.pub')}" in proc.stdout


def test_a_valid_signature_and_matching_checksums_exit_zero(tmp_path: Path, throwaway_keypair: tuple[Path, Path]) -> None:
    release = _make_release(tmp_path / "release", throwaway_keypair)

    proc = _verify(release)

    assert proc.returncode == 0, proc.stderr
    assert "OK: signature and checksums verified." in proc.stdout


def test_a_corrupted_artefact_exits_one(tmp_path: Path, throwaway_keypair: tuple[Path, Path]) -> None:
    release = _make_release(tmp_path / "release", throwaway_keypair)
    # Change the artefact after it was checksummed: sha256sum --check must fail.
    with (release / "artefact.bin").open("ab") as handle:
        handle.write(b"tampered")

    proc = _verify(release)

    assert proc.returncode == 1
    assert "does not match its SHA256SUMS entry" in proc.stderr


def test_an_edited_checksum_file_exits_one(tmp_path: Path, throwaway_keypair: tuple[Path, Path]) -> None:
    """The listed checksums still match, so only the signature can catch the edit."""
    release = _make_release(tmp_path / "release", throwaway_keypair)
    second = release / "artefact2.bin"
    second.write_bytes(b"a second, legitimate release artefact\n")
    with (release / "SHA256SUMS").open("a", encoding="utf-8", newline="\n") as handle:
        handle.write(f"{_sha256(second)}  artefact2.bin\n")

    # Prove the checksums alone still pass, so the script's non-zero exit can only
    # come from the detached signature rejecting the edited checksum file.
    bash = _require_bash()
    checks = _run([bash, "-c", "sha256sum --check --strict SHA256SUMS"], cwd=release)
    assert checks.returncode == 0, checks.stderr

    proc = _verify(release)

    assert proc.returncode == 1
    assert "did not verify under" in proc.stderr


def test_a_missing_signature_exits_two(tmp_path: Path, throwaway_keypair: tuple[Path, Path]) -> None:
    release = _make_release(tmp_path / "release", throwaway_keypair)
    (release / "SHA256SUMS.minisig").unlink()

    proc = _verify(release)

    assert proc.returncode == 2
    assert "SHA256SUMS.minisig" in proc.stderr


def test_a_minisign_older_than_2_exits_three(tmp_path: Path, throwaway_keypair: tuple[Path, Path]) -> None:
    """0.11/0.12 reject a minisign2 signature, which would read as "tampered"."""
    release = _make_release(tmp_path / "release", throwaway_keypair)
    bash = _require_bash()
    _require_minisign(bash)

    # A stub that reports the version distros ship. The script must reject it
    # BEFORE any verification, so a good release is never reported as tampered.
    stub_dir = tmp_path / "old-minisign"
    stub_dir.mkdir()
    stub = stub_dir / "minisign"
    stub.write_text('#!/usr/bin/env bash\nprintf "minisign 0.12\\n"\nexit 0\n', encoding="utf-8", newline="\n")
    stub.chmod(0o755)

    proc = _run(
        [bash, "-c", 'PATH="$PWD:$PATH"; exec bash "$@"', "shim", _posix(HELPER), _posix(release)],
        cwd=stub_dir,
    )

    assert proc.returncode == 3
    assert "too old" in proc.stderr
    assert "2.0.0 or later" in proc.stderr


def test_a_release_directory_whose_name_has_a_space_exits_zero(tmp_path: Path, throwaway_keypair: tuple[Path, Path]) -> None:
    """Every path is quoted, so a space in the release directory is handled."""
    release = _make_release(tmp_path / "release dir with space", throwaway_keypair)

    proc = _verify(release)

    assert proc.returncode == 0, proc.stderr


def test_the_signature_is_verified_before_the_checksums(tmp_path: Path, throwaway_keypair: tuple[Path, Path]) -> None:
    """An untrusted checksum list must never be consumed before it is proven.

    Both checks fail in this case: the signature no longer covers SHA256SUMS, and
    the digest it records does not match the artefact. Whichever the script runs
    first is the failure it reports, so the reported failure pins the order.
    """
    release = _make_release(tmp_path / "release", throwaway_keypair)
    (release / "SHA256SUMS").write_text(f"{'0' * 64}  artefact.bin\n", encoding="utf-8", newline="\n")

    proc = _verify(release)

    assert proc.returncode == 1
    assert "did not verify under" in proc.stderr
    assert "does not match its SHA256SUMS entry" not in proc.stderr


def test_the_docs_publish_the_key_the_script_verifies_under() -> None:
    """The key id and the key itself must be comparable out of band.

    A reader cannot detect a swapped key by reading the key file they are
    validating, and the ``untrusted comment`` line is ignored by minisign, so the
    documentation is the anchor. If the release key is rotated, this fails until
    the docs carry the new one.
    """
    pub = RELEASE_PUB.read_text(encoding="utf-8")
    docs = DOCS.read_text(encoding="utf-8")
    key_line = next(line.strip() for line in pub.splitlines() if line and not line.startswith("untrusted"))

    assert _key_id(RELEASE_PUB) in docs
    assert key_line in docs


def test_the_docs_and_script_name_the_minisign2_floor() -> None:
    """A floor of "0.13 or later" names a version that does not exist."""
    docs = DOCS.read_text(encoding="utf-8")
    script = HELPER.read_text(encoding="utf-8")

    assert "0.13" not in docs
    assert "0.13" not in script
    assert "2.0.0" in docs
    assert "2.0.0" in script
