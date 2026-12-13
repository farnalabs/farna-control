"""Self-check surface of the standalone evidence verifier (FAR-3267).

``scripts/verify_evidence_pack.py`` gained a ``--self-check`` surface that reports
its own version, the pack format versions it can verify, the path of the file it
is running from and that file's SHA-256, plus the exact by-hand command to
reproduce the digest. These tests pin the ratified constraints:

* the self-check prints facts and instructions only - never a verdict word (no
  ``OK``, no ``valid``) about its own integrity, because a replaced binary would
  print its own reassurance;
* ``--expect-digest`` is the only pass/fail path and exits ``5`` (never ``0``) on
  a mismatch, accepting an optional ``sha256:`` prefix case-insensitively;
* a corrupted copy fails ``--expect-digest`` against the intact digest;
* ``--checksums`` compares the same digest against a supplied checksum file;
* the existing pack invocation keeps working and the new surface is mutually
  exclusive with it.

The digest the tool prints is checked against an independent computation of the
file's bytes, so a test cannot pass by trusting the tool's own arithmetic.
"""

from __future__ import annotations

import hashlib
import re
import subprocess
import sys
from pathlib import Path

#: The repository-root script under test.
SCRIPT = Path(__file__).resolve().parents[4] / "scripts" / "verify_evidence_pack.py"

#: Words that would read as a verdict about the tool's own integrity.
FORBIDDEN_VERDICT_WORDS = ("ok", "valid", "verified", "authentic", "trusted")


def _run(*args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(  # noqa: S603 - fixed argv, no shell, trusted inputs
        [sys.executable, str(SCRIPT), *args],
        capture_output=True,
        text=True,
        timeout=120,
        check=False,
    )


def _run_file(script: Path, *args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(  # noqa: S603 - fixed argv, no shell, trusted inputs
        [sys.executable, str(script), *args],
        capture_output=True,
        text=True,
        timeout=120,
        check=False,
    )


def _printed_digest(stdout: str) -> str:
    for line in stdout.splitlines():
        if line.startswith("sha256:"):
            return line.split()[-1].strip()
    msg = f"no 'sha256:' line in output:\n{stdout}"
    raise AssertionError(msg)


def _printed_file(stdout: str) -> str:
    for line in stdout.splitlines():
        if line.startswith("file:"):
            return line.split(":", 1)[1].strip()
    msg = f"no 'file:' line in output:\n{stdout}"
    raise AssertionError(msg)


# ---------------------------------------------------------------------------
# Facts and the by-hand reproduction command
# ---------------------------------------------------------------------------


def test_self_check_reports_version_pack_versions_path_and_digest() -> None:
    completed = _run("--self-check")

    assert completed.returncode == 0
    assert "tool version:" in completed.stdout
    assert "pack format versions:" in completed.stdout
    assert "file:" in completed.stdout
    assert "sha256:" in completed.stdout
    printed = _printed_digest(completed.stdout)
    expected = hashlib.sha256(SCRIPT.read_bytes()).hexdigest()
    assert printed == expected


def test_self_check_prints_the_by_hand_reproduction_command_for_the_actual_path() -> None:
    completed = _run("--self-check")

    assert completed.returncode == 0
    path = _printed_file(completed.stdout)
    assert f"sha256sum {path}" in completed.stdout
    assert f"shasum -a 256 {path}" in completed.stdout
    assert f"Get-FileHash -Algorithm SHA256 {path}" in completed.stdout
    assert f"certutil -hashfile {path} SHA256" in completed.stdout


def test_self_check_states_the_limit_and_the_stronger_anchors() -> None:
    completed = _run("--self-check")

    assert completed.returncode == 0
    assert "does NOT prove an" in completed.stdout
    assert "uncompromised build" in completed.stdout
    assert "signed release manifest" in completed.stdout
    assert "build provenance" in completed.stdout


def test_self_check_prints_no_verdict_word_about_its_own_integrity() -> None:
    completed = _run("--self-check")

    assert completed.returncode == 0
    lowered = completed.stdout.lower()
    offenders = [word for word in FORBIDDEN_VERDICT_WORDS if re.search(rf"\b{re.escape(word)}\b", lowered)]
    assert not offenders, f"self-check printed a verdict word: {offenders}"


# ---------------------------------------------------------------------------
# --expect-digest is the one pass/fail path
# ---------------------------------------------------------------------------


def test_expect_digest_match_accepts_prefix_and_uppercase() -> None:
    expected = hashlib.sha256(SCRIPT.read_bytes()).hexdigest()
    completed = _run("--self-check", "--expect-digest", f"SHA256:{expected.upper()}")

    assert completed.returncode == 0


def test_expect_digest_mismatch_exits_five_and_never_zero() -> None:
    completed = _run("--self-check", "--expect-digest", "0" * 64)

    assert completed.returncode == 5
    assert completed.returncode != 0


def test_corrupted_copy_fails_expect_digest_against_the_intact_digest(tmp_path: Path) -> None:
    intact_digest = hashlib.sha256(SCRIPT.read_bytes()).hexdigest()
    corrupted = tmp_path / SCRIPT.name
    corrupted.write_bytes(SCRIPT.read_bytes() + b"\n# corrupted\n")

    completed = _run_file(corrupted, "--self-check", "--expect-digest", intact_digest)

    assert completed.returncode == 5
    assert intact_digest in completed.stdout
    assert "does NOT equal the expected digest" in completed.stdout


def test_corrupted_copy_reports_its_own_changed_digest(tmp_path: Path) -> None:
    intact_digest = hashlib.sha256(SCRIPT.read_bytes()).hexdigest()
    corrupted = tmp_path / SCRIPT.name
    corrupted.write_bytes(SCRIPT.read_bytes() + b"\n# corrupted\n")

    completed = _run_file(corrupted, "--self-check")

    assert completed.returncode == 0
    printed = _printed_digest(completed.stdout)
    assert printed != intact_digest
    assert printed == hashlib.sha256(corrupted.read_bytes()).hexdigest()


# ---------------------------------------------------------------------------
# --checksums against a supplied checksum file
# ---------------------------------------------------------------------------


def _checksum_file(tmp_path: Path, *entries: str) -> Path:
    path = tmp_path / "SHA256SUMS"
    path.write_text("\n".join(entries) + "\n", encoding="utf-8")
    return path


def test_checksums_match_exits_zero(tmp_path: Path) -> None:
    digest = hashlib.sha256(SCRIPT.read_bytes()).hexdigest()
    checksums = _checksum_file(tmp_path, f"{digest}  {SCRIPT.name}")

    completed = _run("--self-check", "--checksums", str(checksums))

    assert completed.returncode == 0
    assert "equals the listed digest" in completed.stdout


def test_checksums_mismatch_exits_five(tmp_path: Path) -> None:
    checksums = _checksum_file(tmp_path, f"{'0' * 64}  {SCRIPT.name}")

    completed = _run("--self-check", "--checksums", str(checksums))

    assert completed.returncode == 5
    assert "does NOT equal the listed digest" in completed.stdout


def test_checksums_without_an_entry_for_this_file_exits_five(tmp_path: Path) -> None:
    digest = hashlib.sha256(SCRIPT.read_bytes()).hexdigest()
    checksums = _checksum_file(tmp_path, f"{digest}  something_else.py")

    completed = _run("--self-check", "--checksums", str(checksums))

    assert completed.returncode == 5
    assert "no entry names" in completed.stdout


# ---------------------------------------------------------------------------
# The new surface is mutually exclusive with the pack invocation
# ---------------------------------------------------------------------------


def test_self_check_rejects_a_pack_argument() -> None:
    completed = _run("--self-check", "pack.json")

    assert completed.returncode == 2


def test_self_check_rejects_public_key_and_json() -> None:
    with_key = _run("--self-check", "--public-key", "key.pem")
    assert with_key.returncode == 2
    with_json = _run("--self-check", "--json")
    assert with_json.returncode == 2


def test_pack_mode_rejects_self_check_only_flags() -> None:
    completed = _run("pack.json", "--public-key", "key.pem", "--expect-digest", "0" * 64)

    assert completed.returncode == 2


# ---------------------------------------------------------------------------
# The documented surface (help)
# ---------------------------------------------------------------------------


def test_help_documents_by_hand_commands_and_the_limit() -> None:
    completed = _run("--help")

    assert completed.returncode == 0
    assert "sha256sum" in completed.stdout
    assert "shasum -a 256" in completed.stdout
    assert "Get-FileHash -Algorithm SHA256" in completed.stdout
    assert "certutil -hashfile" in completed.stdout
    assert "does NOT prove an uncompromised build" in completed.stdout
    assert "signed release manifest" in completed.stdout
    assert "independently" in completed.stdout
    assert "5 self-check mismatch" in completed.stdout
