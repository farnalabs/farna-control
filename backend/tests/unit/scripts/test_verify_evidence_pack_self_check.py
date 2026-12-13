"""Self-check surface of the standalone evidence verifier (FAR-3267).

``scripts/verify_evidence_pack.py`` gained a ``--self-check`` surface that reports
its own version, the pack format this build is written against, the path of the
file it is running from and that file's SHA-256, plus the exact by-hand command to
reproduce the digest. These tests pin the ratified constraints:

* the self-check prints facts and instructions only - never a verdict word (no
  ``OK``, no ``valid``, no ``pass``) about its own integrity, because a replaced
  binary would print its own reassurance;
* a supplied digest comparison (``--expect-digest`` or ``--checksums``) is the
  only pass/fail path: exit ``0`` only on a match, ``5`` on a mismatch, an
  unreadable checksum file, or a checksum file with no entry for this file;
* a bare ``--self-check`` compares nothing and exits ``6`` (never ``0``, and
  never ``1``, which means a tampered pack), so "facts printed" cannot be read as
  "verified";
* a corrupted copy fails ``--expect-digest`` against the intact digest;
* ``--checksums`` compares the same digest against a supplied checksum file, and
  a UTF-8 BOM on that file does not defeat the comparison;
* the printed ``file:`` path and by-hand commands are exact for a directory whose
  name contains a non-ASCII character, because the output stream is reconfigured to
  UTF-8 (captured as UTF-8 and compared to the real absolute path);
* an unexpected error during the self-check (for example a broken output pipe)
  exits ``7`` - "could not complete" - never ``1``, and never escapes as a
  traceback;
* a checksum file larger than 4 MiB is refused with ``5`` rather than read into
  memory;
* the existing pack invocation keeps working and the new surface is mutually
  exclusive with it.

The digest the tool prints is checked against an independent computation of the
file's bytes, so a test cannot pass by trusting the tool's own arithmetic.
"""

from __future__ import annotations

import hashlib
import importlib.util
import os
import re
import subprocess
import sys
from collections.abc import Mapping
from pathlib import Path
from types import ModuleType

import pytest

#: The repository-root script under test.
SCRIPT = Path(__file__).resolve().parents[4] / "scripts" / "verify_evidence_pack.py"

#: Words that would read as a verdict about the tool's own integrity.
FORBIDDEN_VERDICT_WORDS = ("ok", "valid", "verified", "authentic", "trusted", "pass", "passed", "success")


def _run(*args: str) -> subprocess.CompletedProcess[str]:
    return _run_file(SCRIPT, *args)


def _run_file(
    script: Path,
    *args: str,
    env: Mapping[str, str] | None = None,
    encoding: str = "utf-8",
) -> subprocess.CompletedProcess[str]:
    return subprocess.run(  # noqa: S603 - fixed argv, no shell, trusted inputs
        [sys.executable, str(script), *args],
        capture_output=True,
        encoding=encoding,
        timeout=120,
        check=False,
        env={**os.environ, **env} if env is not None else None,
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


def _assert_no_verdict_word(stdout: str) -> None:
    lowered = stdout.lower()
    offenders = [word for word in FORBIDDEN_VERDICT_WORDS if re.search(rf"\b{re.escape(word)}\b", lowered)]
    assert not offenders, f"self-check printed a verdict word: {offenders}"


# ---------------------------------------------------------------------------
# Facts and the by-hand reproduction command
# ---------------------------------------------------------------------------


def test_self_check_reports_version_pack_format_path_and_digest() -> None:
    completed = _run("--self-check")

    assert completed.returncode == 6
    assert "tool version:" in completed.stdout
    assert "pack format:           1 (targeted, not enforced)" in completed.stdout
    assert "file:" in completed.stdout
    assert "sha256:" in completed.stdout
    assert "reading this script itself" in completed.stdout
    printed = _printed_digest(completed.stdout)
    expected = hashlib.sha256(SCRIPT.read_bytes()).hexdigest()
    assert printed == expected


def test_bare_self_check_exits_six_because_it_compares_nothing() -> None:
    completed = _run("--self-check")

    assert completed.returncode == 6
    assert completed.returncode != 0
    assert completed.returncode != 1
    assert "comparison:            none - supply --expect-digest or --checksums to compare" in completed.stdout


def test_self_check_prints_the_by_hand_reproduction_command_for_the_actual_path() -> None:
    completed = _run("--self-check")

    assert completed.returncode == 6
    path = _printed_file(completed.stdout)
    assert f'sha256sum "{path}"' in completed.stdout
    assert f'shasum -a 256 "{path}"' in completed.stdout
    assert f'Get-FileHash -Algorithm SHA256 "{path}"' in completed.stdout
    assert f'certutil -hashfile "{path}" SHA256' in completed.stdout


def test_self_check_states_the_limit_and_the_stronger_anchors() -> None:
    completed = _run("--self-check")

    assert completed.returncode == 6
    assert "does NOT prove an" in completed.stdout
    assert "uncompromised build" in completed.stdout
    assert "signed release manifest" in completed.stdout
    assert "build provenance" in completed.stdout
    assert "reading this script itself" in completed.stdout


def test_self_check_prints_no_verdict_word_about_its_own_integrity() -> None:
    completed = _run("--self-check")

    assert completed.returncode == 6
    _assert_no_verdict_word(completed.stdout)


# ---------------------------------------------------------------------------
# A supplied digest comparison is the one pass/fail path
# ---------------------------------------------------------------------------


def test_expect_digest_match_accepts_prefix_and_uppercase() -> None:
    expected = hashlib.sha256(SCRIPT.read_bytes()).hexdigest()
    completed = _run("--self-check", "--expect-digest", f"SHA256:{expected.upper()}")

    assert completed.returncode == 0
    assert "Traceback" not in completed.stderr
    _assert_no_verdict_word(completed.stdout)


def test_expect_digest_mismatch_exits_five_and_never_zero() -> None:
    completed = _run("--self-check", "--expect-digest", "0" * 64)

    assert completed.returncode == 5
    assert completed.returncode != 0
    assert "Traceback" not in completed.stderr
    _assert_no_verdict_word(completed.stdout)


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

    assert completed.returncode == 6
    assert completed.returncode != 0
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
    assert "Traceback" not in completed.stderr
    _assert_no_verdict_word(completed.stdout)


def test_checksums_file_with_a_utf8_bom_still_matches(tmp_path: Path) -> None:
    digest = hashlib.sha256(SCRIPT.read_bytes()).hexdigest()
    checksums = tmp_path / "SHA256SUMS"
    checksums.write_bytes(b"\xef\xbb\xbf" + f"{digest}  {SCRIPT.name}\n".encode())

    completed = _run("--self-check", "--checksums", str(checksums))

    assert completed.returncode == 0
    assert "equals the listed digest" in completed.stdout


def test_unreadable_checksum_file_exits_five(tmp_path: Path) -> None:
    missing = tmp_path / "absent" / "SHA256SUMS"

    completed = _run("--self-check", "--checksums", str(missing))

    assert completed.returncode == 5
    assert "could not read the checksum file" in completed.stdout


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
# A non-ASCII path must be printed exactly (captured as UTF-8), never mangled
# ---------------------------------------------------------------------------


def test_non_ascii_path_is_printed_exactly_when_captured_as_utf8(tmp_path: Path) -> None:
    # U+03BB (GREEK SMALL LETTER LAMDA) is not representable in cp1252. The
    # self-check reconfigures stdout to UTF-8, so the printed ``file:`` line and the
    # by-hand commands name the real path exactly - not a ``?``-substituted one that
    # would name a file that does not exist.
    directory = tmp_path / "\u03bb-verifier"
    directory.mkdir()
    copied = directory / SCRIPT.name
    copied.write_bytes(SCRIPT.read_bytes())
    expected_path = str(copied.resolve())

    completed = _run_file(copied, "--self-check")

    assert completed.returncode == 6
    assert completed.returncode != 1
    assert _printed_file(completed.stdout) == expected_path
    assert f'sha256sum "{expected_path}"' in completed.stdout
    assert f'Get-FileHash -Algorithm SHA256 "{expected_path}"' in completed.stdout
    assert "Traceback" not in completed.stderr


# ---------------------------------------------------------------------------
# An unexpected error during the self-check exits 7, never 1
# ---------------------------------------------------------------------------


def _load_script_module() -> ModuleType:
    spec = importlib.util.spec_from_file_location("_verify_evidence_pack_self_check_under_test", SCRIPT)
    assert spec is not None
    assert spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    # Register before exec: ``dataclasses`` resolves a class's module through
    # ``sys.modules`` and raises if the module is absent.
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


class _BrokenWriteStream:
    """A stdout stand-in whose every write fails as a closed pipe does."""

    def write(self, _text: str) -> int:
        raise BrokenPipeError("broken pipe")

    def flush(self) -> None:
        return None


def test_self_check_write_failure_exits_seven_not_one(monkeypatch: pytest.MonkeyPatch) -> None:
    module = _load_script_module()
    monkeypatch.setattr(module.sys, "stdout", _BrokenWriteStream())

    code = module.main(["--self-check"])

    assert code == 7
    assert code != 1


def test_oversized_checksum_file_is_refused_with_five(tmp_path: Path) -> None:
    checksums = tmp_path / "SHA256SUMS"
    with checksums.open("wb") as handle:
        handle.truncate(4 * 1024 * 1024 + 1)

    completed = _run("--self-check", "--checksums", str(checksums))

    assert completed.returncode == 5
    assert completed.returncode != 1
    assert "refusing to read it" in completed.stdout
    assert "Traceback" not in completed.stderr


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
    assert "build provenance" in completed.stdout
    assert "reading this script itself" in completed.stdout
    assert "independently" in completed.stdout
    assert "5 self-check failed" in completed.stdout
    assert "6 self-check reported facts and compared nothing" in completed.stdout
    assert "7 self-check could not complete" in completed.stdout
