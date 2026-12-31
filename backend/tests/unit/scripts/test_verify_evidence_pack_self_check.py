"""Self-check surface of the standalone evidence verifier (FAR-3267).

``scripts/verify_evidence_pack.py`` gained a ``--self-check`` surface that reports
its own version, the pack formats this build enforces, the path of the file it is
running from and that file's SHA-256, plus the exact by-hand command to reproduce
the digest. These tests pin the ratified constraints:

* the self-check prints facts and instructions only - never a verdict word (no
  ``OK``, no ``valid``, no ``pass``) about its own integrity, because a replaced
  binary would print its own reassurance;
* a supplied digest comparison (``--expect-digest`` or ``--checksums``) is the
  only pass/fail path: exit ``0`` only on a match, ``5`` on a mismatch, an
  unreadable checksum file, a checksum file with no entry for this file, or the
  verifier's own file being unreadable (so no digest could be computed);
* a bare ``--self-check`` compares nothing and exits ``6`` (never ``0``, and
  never ``1``, which means a tampered pack), so "facts printed" cannot be read as
  "verified";
* a corrupted copy fails ``--expect-digest`` against the intact digest;
* ``--checksums`` compares the same digest against a supplied checksum file, and
  a UTF-8 BOM on that file does not defeat the comparison;
* the printed ``file:`` path and by-hand commands are exact for a directory whose
  name contains a non-ASCII character, because the self-check writes the exact
  UTF-8 bytes straight to the output stream's buffer, bypassing the console codec;
  the child is forced onto a cp1252 stdout, so the exact-path assertion can only
  pass when the buffer path is used (the text path raises on the unrepresentable
  character and exits 7, never 6);
* the printed by-hand commands single-quote the path, so a legal path containing
  shell metacharacters (``[x[``, ``$var``, an embedded single quote) is passed
  through literally and the printed Windows command reproduces the digest when run;
  the per-shell single-quote escaping is pinned both directly and end to end;
* an unexpected error during the self-check (for example a broken output pipe on
  BOTH stdout and stderr) exits ``7`` - "could not complete" - never ``1``, and
  never the interpreter's ``120`` that a failed shutdown flush would produce; the
  writer never substitutes a character on a stream whose own codec cannot represent
  the text;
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
import json
import os
import re
import shutil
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

#: The single-quoted placeholder path the --help by-hand commands print.
_QUOTED_FILE_PLACEHOLDER = "'<file>'"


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


def _printed_windows_command(stdout: str) -> str:
    for line in stdout.splitlines():
        stripped = line.strip()
        if stripped.startswith("Windows:"):
            return stripped[len("Windows:") :].strip()
    msg = f"no Windows by-hand command in output:\n{stdout}"
    raise AssertionError(msg)


def _powershell_exe() -> str | None:
    return shutil.which("pwsh") or shutil.which("powershell")


def _digest_from_windows_output(stdout: str) -> str | None:
    """Return the SHA-256 a ``Get-FileHash`` run printed, or ``None`` if absent.

    ``Get-FileHash``'s default (table) formatting wraps the ``Hash`` column across
    lines when the terminal is narrow; the Linux CI runner's ``pwsh`` does this, so
    a contiguous 64-hex search over the raw output finds nothing. Only the
    whitespace-separated tokens that are entirely hexadecimal are kept - the
    ``Algorithm`` column (``SHA256``) and the ``Path`` column never are - and they
    are rejoined before the 64-hex search, so a wrapped digest is reassembled and a
    neighbouring label cannot merge into it. The result is lowercased so it
    compares directly to ``hashlib`` output.
    """
    fragments = [token for token in re.split(r"\s+", stdout.strip()) if re.fullmatch(r"[0-9A-Fa-f]+", token)]
    match = re.search(r"[0-9A-Fa-f]{64}", "".join(fragments))
    return match.group(0).lower() if match is not None else None


# ---------------------------------------------------------------------------
# Facts and the by-hand reproduction command
# ---------------------------------------------------------------------------


def test_self_check_reports_version_pack_format_path_and_digest() -> None:
    completed = _run("--self-check")
    module = _load_script_module()

    assert completed.returncode == 6
    assert "tool version:" in completed.stdout
    # FAR-3277: the format line names the ENFORCED set (the sorted supported
    # versions), not merely the advertised PACK_FORMAT constant, now that the
    # verifiers actually compare a pack's version against the set.
    enforced_set = ", ".join(sorted(module.SUPPORTED_PACK_VERSIONS))
    assert f"pack format:           {enforced_set} (enforced)" in completed.stdout
    assert "not enforced" not in completed.stdout
    assert "file:" in completed.stdout
    assert "sha256:" in completed.stdout
    assert "reading this script itself" in completed.stdout
    printed = _printed_digest(completed.stdout)
    expected = hashlib.sha256(SCRIPT.read_bytes()).hexdigest()
    assert printed == expected


def test_self_check_pack_format_line_renders_the_enforced_set(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    # Pin the derivation, not only today's single-version output: with more than
    # one supported version the line must list them all, sorted, rather than
    # printing PACK_FORMAT alone. Patching the set on the loaded module proves
    # self_check_facts reads SUPPORTED_PACK_VERSIONS.
    module = _load_script_module()
    monkeypatch.setattr(module, "SUPPORTED_PACK_VERSIONS", frozenset({"2", "1"}))

    facts = module.self_check_facts(tmp_path / "verify_evidence_pack.py", "0" * 64)

    assert "pack format:           1, 2 (enforced)" in facts
    assert f"pack format:           {module.PACK_FORMAT} (enforced)" not in facts


def test_tool_version_is_its_own_semver_and_printed_by_the_self_check() -> None:
    # The verifier's version is its own semantic version, independent of the
    # product release: ``scripts/bump-version.py`` never rewrites this script, so a
    # product version bump must never turn this test red and block a release. It
    # only has to be a valid MAJOR.MINOR.PATCH string, and it must be the value the
    # self-check prints.
    module = _load_script_module()

    assert re.fullmatch(r"\d+\.\d+\.\d+", module.TOOL_VERSION)

    completed = _run("--self-check")

    assert completed.returncode == 6
    assert f"tool version:          {module.TOOL_VERSION}" in completed.stdout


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
    assert f"sha256sum '{path}'" in completed.stdout
    assert f"shasum -a 256 '{path}'" in completed.stdout
    assert f"Get-FileHash -LiteralPath '{path}' -Algorithm SHA256" in completed.stdout
    assert "certutil" not in completed.stdout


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
    # U+03BB (GREEK SMALL LETTER LAMDA) is not representable in cp1252. The child
    # is forced onto a cp1252 stdout (PYTHONIOENCODING overrides UTF-8 mode), so the
    # exact-path assertion can only pass when the self-check writes the exact UTF-8
    # bytes straight to the stream's buffer rather than through the cp1252 text
    # codec: without the buffer path the write raises and the run exits 7, never 6.
    # A plain UTF-8 runner would mask a missing buffer path, so the child's
    # PYTHONIOENCODING is what makes this test discriminating.
    directory = tmp_path / "\u03bb-verifier"
    directory.mkdir()
    copied = directory / SCRIPT.name
    copied.write_bytes(SCRIPT.read_bytes())
    expected_path = str(copied.resolve())

    completed = _run_file(copied, "--self-check", env={"PYTHONIOENCODING": "cp1252"})

    assert completed.returncode == 6
    assert completed.returncode != 1
    assert _printed_file(completed.stdout) == expected_path
    assert f"sha256sum '{expected_path}'" in completed.stdout
    assert f"Get-FileHash -LiteralPath '{expected_path}' -Algorithm SHA256" in completed.stdout
    assert "Traceback" not in completed.stderr


#: A fixed SHA-256 used only to build synthetic ``Get-FileHash`` samples.
_SAMPLE_DIGEST = "e3b0c44298fc1c149afbf4c8996fb92427ae41e4649b934ca495991b7852b855"


def test_digest_from_windows_output_rejoins_a_wrapped_hash_column() -> None:
    # The Linux CI runner's pwsh wraps the Hash column across two lines; the pieces
    # must be rejoined before the 64-hex search, or the digest is missed entirely.
    wrapped = (
        "Algorithm       Hash                                                             Path\n"
        "---------       ----                                                             ----\n"
        f"SHA256          {_SAMPLE_DIGEST[:32]}\n"
        f"                {_SAMPLE_DIGEST[32:]}                                          C:\\x\\file.py\n"
    )

    assert _digest_from_windows_output(wrapped) == _SAMPLE_DIGEST


def test_digest_from_windows_output_reads_a_two_column_sample() -> None:
    two_column = f"SHA256  {_SAMPLE_DIGEST.upper()}\n"

    assert _digest_from_windows_output(two_column) == _SAMPLE_DIGEST


def test_digest_from_windows_output_is_none_when_there_is_no_hash() -> None:
    assert _digest_from_windows_output("Get-FileHash : Cannot find path\n") is None


def test_printed_windows_command_reproduces_the_digest_for_a_metacharacter_path(tmp_path: Path) -> None:
    # A legal path may contain characters a shell would otherwise expand: ``[`` is
    # a wildcard to ``Get-FileHash`` (unless ``-LiteralPath`` is used), ``$`` is a
    # PowerShell expansion inside double quotes, and ``%...%`` is a cmd expansion.
    # The printed command must single-quote the path (``$`` literal, ``[`` literal
    # via ``-LiteralPath``) so it names the real file. Running the printed command
    # and matching its digest to an independent hash proves it is runnable.
    powershell = _powershell_exe()
    if powershell is None:
        pytest.skip("PowerShell is not available to run the printed Windows command")

    directory = tmp_path / "[x[ $var"
    directory.mkdir()
    copied = directory / SCRIPT.name
    copied.write_bytes(SCRIPT.read_bytes())
    expected_digest = hashlib.sha256(copied.read_bytes()).hexdigest()

    completed = _run_file(copied, "--self-check")
    assert completed.returncode == 6

    command = _printed_windows_command(completed.stdout)
    assert "[x[" in command
    assert "$var" in command

    result = subprocess.run(  # noqa: S603 - fixed argv, no shell, trusted inputs
        [powershell, "-NoProfile", "-Command", command],
        capture_output=True,
        text=True,
        timeout=120,
        check=False,
    )

    digest = _digest_from_windows_output(result.stdout)
    assert digest is not None, result.stdout + result.stderr
    assert digest == expected_digest


def test_posix_single_quote_escapes_an_embedded_single_quote() -> None:
    # A single quote is the one character a POSIX single-quoted string cannot hold;
    # the standard ``'\''`` sequence must be used, or the printed command is broken.
    module = _load_script_module()

    assert module._posix_single_quote("a'b") == "'a'\\''b'"
    assert module._posix_single_quote("plain path") == "'plain path'"


def test_powershell_single_quote_doubles_an_embedded_single_quote() -> None:
    # PowerShell's only escape inside a single-quoted string is a doubled quote.
    module = _load_script_module()

    assert module._powershell_single_quote("a'b") == "'a''b'"
    assert module._powershell_single_quote("plain path") == "'plain path'"


def test_printed_windows_command_reproduces_the_digest_for_a_quote_bracket_space_path(tmp_path: Path) -> None:
    # A directory name with a single quote, a bracket and a space exercises every
    # part of the escaping at once: the quote is doubled inside the PowerShell
    # single-quoted string, the bracket stays literal under -LiteralPath, and the
    # space needs the surrounding quotes. Running the printed command and matching
    # its digest to an independent hash proves the escaping is runnable.
    powershell = _powershell_exe()
    if powershell is None:
        pytest.skip("PowerShell is not available to run the printed Windows command")

    directory = tmp_path / "it's [x] dir"
    directory.mkdir()
    copied = directory / SCRIPT.name
    copied.write_bytes(SCRIPT.read_bytes())
    expected_digest = hashlib.sha256(copied.read_bytes()).hexdigest()

    completed = _run_file(copied, "--self-check")
    assert completed.returncode == 6

    command = _printed_windows_command(completed.stdout)
    assert "it''s [x] dir" in command

    result = subprocess.run(  # noqa: S603 - fixed argv, no shell, trusted inputs
        [powershell, "-NoProfile", "-Command", command],
        capture_output=True,
        text=True,
        timeout=120,
        check=False,
    )

    digest = _digest_from_windows_output(result.stdout)
    assert digest is not None, result.stdout + result.stderr
    assert digest == expected_digest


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


class _RecordingStream:
    """An in-memory stdout/stderr stand-in that records writes (no real fd)."""

    def __init__(self) -> None:
        self.chunks: list[str] = []

    def write(self, text: str) -> int:
        self.chunks.append(text)
        return len(text)

    def flush(self) -> None:
        return None

    @property
    def text(self) -> str:
        return "".join(self.chunks)


class _BrokenWriteStream:
    """A stdout stand-in whose every write fails as a closed pipe does."""

    def write(self, _text: str) -> int:
        raise BrokenPipeError("broken pipe")

    def flush(self) -> None:
        return None


def test_self_check_write_failure_exits_seven_not_one(monkeypatch: pytest.MonkeyPatch) -> None:
    module = _load_script_module()
    stderr = _RecordingStream()
    monkeypatch.setattr(module.sys, "stdout", _BrokenWriteStream())
    monkeypatch.setattr(module.sys, "stderr", stderr)

    code = module.main(["--self-check"])

    assert code == 7
    assert code != 1
    assert "self-check could not complete" in stderr.text


class _UnstringifiableError(Exception):
    """An exception whose ``__str__`` raises, as a defensive-report path check."""

    def __str__(self) -> str:
        raise RuntimeError("boom in __str__")


def test_self_check_failure_report_survives_an_exception_that_cannot_be_stringified(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    module = _load_script_module()
    stdout = _RecordingStream()
    stderr = _RecordingStream()
    monkeypatch.setattr(module.sys, "stdout", stdout)
    monkeypatch.setattr(module.sys, "stderr", stderr)

    def _raise(**_kwargs: object) -> int:
        raise _UnstringifiableError

    monkeypatch.setattr(module, "run_self_check", _raise)

    code = module.main(["--self-check"])

    assert code == 7
    assert code != 1
    assert "self-check could not complete" in stderr.text


def test_broken_output_pipe_exits_seven_not_120() -> None:
    # A broken stdout pipe must surface as exit 7 ("could not complete"), never as
    # the interpreter's 120, which it emits when the shutdown flush fails outside
    # the guard. The read end is closed BEFORE the child starts, so its very first
    # write fails deterministically rather than racing a buffered success.
    read_fd, write_fd = os.pipe()
    os.close(read_fd)
    try:
        completed = subprocess.run(  # noqa: S603 - fixed argv, no shell
            [sys.executable, str(SCRIPT), "--self-check"],
            stdout=write_fd,
            stderr=subprocess.PIPE,
            timeout=120,
            check=False,
        )
    finally:
        os.close(write_fd)

    assert completed.returncode == 7
    assert completed.returncode != 120


def test_both_output_pipes_closed_exits_seven_not_120() -> None:
    # Both stdout AND stderr are connected to pipes whose read ends are closed
    # before the child starts. Only neutralising fd 1 is not enough: the shutdown
    # flush of the still-broken stderr would replace exit 7 with the interpreter's
    # 120. BOTH descriptors must be redirected to the null device.
    out_read, out_write = os.pipe()
    err_read, err_write = os.pipe()
    os.close(out_read)
    os.close(err_read)
    try:
        completed = subprocess.run(  # noqa: S603 - fixed argv, no shell
            [sys.executable, str(SCRIPT), "--self-check"],
            stdout=out_write,
            stderr=err_write,
            timeout=120,
            check=False,
        )
    finally:
        os.close(out_write)
        os.close(err_write)

    assert completed.returncode == 7
    assert completed.returncode != 120


class _BufferedStream:
    """A text stream whose codec is lossy but which exposes an exact byte buffer."""

    def __init__(self) -> None:
        self.encoding = "cp1252"
        self.errors = "replace"
        self.buffer = self
        self.written_bytes: list[bytes] = []

    def write(self, data: bytes) -> int:
        # ``_write_out`` must reach this only through the exact-UTF-8 buffer path.
        assert isinstance(data, bytes), "text was written to a stream that must use its buffer"
        self.written_bytes.append(data)
        return len(data)


def test_write_out_writes_exact_utf8_bytes_to_the_buffer() -> None:
    # A stream whose own codec (cp1252, errors="replace") would silently substitute
    # the non-ASCII character must be written through its ``buffer`` as the exact
    # UTF-8 bytes, never through the lossy text codec.
    module = _load_script_module()
    stream = _BufferedStream()

    module._write_out(stream, "path: \u03bb\n")

    assert stream.written_bytes == ["path: \u03bb\n".encode()]


class _NoBufferLossyStream:
    """A text stream with no buffer and a codec that cannot represent the text."""

    encoding = "cp1252"

    def write(self, _text: str) -> int:
        raise AssertionError("must not write text through a substituting codec")


def test_write_out_never_substitutes_when_there_is_no_buffer() -> None:
    # With no buffer, a character the stream's codec cannot represent must raise
    # (so the boundary maps it to exit 7), never be written through a lossy handler.
    module = _load_script_module()
    stream = _NoBufferLossyStream()

    with pytest.raises(UnicodeEncodeError):
        module._write_out(stream, "\u03bb")


def test_unreadable_verifier_file_exits_five_not_seven(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    # The verifier's own file being unreadable is a reachable exit-5 cause ("could
    # not compute a digest"), distinct from a boundary failure (7) and from a
    # tampered pack (1). The running-file lookup is pointed at a path that does not
    # exist, so ``sha256_file`` raises ``FileNotFoundError`` and the self-check
    # returns 5.
    module = _load_script_module()
    stdout = _RecordingStream()
    stderr = _RecordingStream()
    monkeypatch.setattr(module.sys, "stdout", stdout)
    monkeypatch.setattr(module.sys, "stderr", stderr)
    missing = tmp_path / "deleted-verifier.py"
    monkeypatch.setattr(module, "running_file_path", lambda: missing)

    code = module.main(["--self-check"])

    assert code == 5
    assert code != 7
    assert code != 1
    assert "could not read the verifier file" in stdout.text
    assert "Traceback" not in stderr.text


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


def _build_minimal_pack(tmp_path: Path) -> tuple[Path, Path]:
    """Write a real, valid single-event org-scope evidence pack and its public key.

    Built with the platform's own ``build_evidence_pack`` and a fresh Ed25519
    keypair, so a pack-mode run genuinely verifies (exit 0). ``farna`` is imported
    lazily inside the function so this module's top-level import block stays
    stdlib + pytest (ruff classifies ``farna`` differently by invocation directory).
    """
    from farna.core.crypto import generate_keypair
    from farna.core.evidence_pack import build_evidence_pack

    organisation_id = "00000000-0000-0000-0000-0000000000aa"
    private_pem, public_pem = generate_keypair()
    event = {
        "id": "00000000-0000-0000-0000-000000000001",
        "event_type": "event.0",
        "actor_user_id": None,
        "resource_type": "run",
        "resource_id": None,
        "payload_json": {"n": 0},
        "request_id": None,
        "previous_hash": None,
        "created_at": "2026-01-01T00:00:00+00:00",
    }
    pack = build_evidence_pack(
        organisation_id=organisation_id,
        events=[event],
        run_ids=["run-1"],
        exporter_identity="test-suite",
        created_at="2026-12-12T12:00:00+00:00",
        private_key_pem=private_pem,
        scope="org",
    )
    pack_path = tmp_path / "pack.json"
    key_path = tmp_path / "key.pem"
    pack_path.write_text(json.dumps(pack), encoding="utf-8")
    key_path.write_text(public_pem, encoding="utf-8")
    return pack_path, key_path


def test_pack_mode_rejects_self_check_only_flags(tmp_path: Path) -> None:
    # The same real pack and key verify (exit 0) without the flag, and the flag is
    # rejected (exit 2) with it. A missing pack would also exit 2, so the accepted
    # run is what proves the rejection is the flag check and not a read failure.
    pack_path, key_path = _build_minimal_pack(tmp_path)

    accepted = _run(str(pack_path), "--public-key", str(key_path))
    rejected = _run(str(pack_path), "--public-key", str(key_path), "--expect-digest", "0" * 64)

    assert accepted.returncode == 0
    assert rejected.returncode == 2


# ---------------------------------------------------------------------------
# The documented surface (help)
# ---------------------------------------------------------------------------


def test_help_documents_by_hand_commands_and_the_limit() -> None:
    completed = _run("--help")

    assert completed.returncode == 0
    assert "sha256sum" in completed.stdout
    assert "shasum -a 256" in completed.stdout
    assert "Get-FileHash -LiteralPath" in completed.stdout
    assert f"(Get-FileHash -LiteralPath {_QUOTED_FILE_PLACEHOLDER} -Algorithm SHA256).Hash" in completed.stdout
    assert f"sha256sum {_QUOTED_FILE_PLACEHOLDER} or shasum -a 256 {_QUOTED_FILE_PLACEHOLDER}" in completed.stdout
    assert "\\x27" not in completed.stdout
    assert "certutil" not in completed.stdout
    assert "does NOT prove an uncompromised build" in completed.stdout
    assert "signed release manifest" in completed.stdout
    assert "build provenance" in completed.stdout
    assert "reading this script itself" in completed.stdout
    assert "independently" in completed.stdout
    assert "5 self-check failed" in completed.stdout
    assert "6 self-check reported facts and compared nothing" in completed.stdout
    assert "7 self-check could not complete" in completed.stdout
    assert "format version" in completed.stdout
    assert "pack_version" in completed.stdout
    assert "unsupported or non-string" in completed.stdout
    assert "unchecked (exit 2)" in completed.stdout
