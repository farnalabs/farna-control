"""FAR-2911: container installs mint the evidence signing key on first boot.

Compose and Helm do not run the native launcher, so before this change they
started with no signing key unless the operator set one by hand - which
reproduced the FAR-2903 defect (a fresh Community install could not produce a
signed evidence pack) on the most common evaluation path.

The fix reuses :func:`farna.launcher.evidence_key.load_or_create_evidence_signing_key`
unchanged, so the properties that matter are inherited: mint once, never
regenerate, adopt-on-race, fail closed on a write error, and never log key
material. These tests pin the container-facing wrapper (mint/reuse/skip) and the
CLI contract the entrypoints call, without a container (no Docker on this host;
the container build and boot are deferred to CI).
"""

from __future__ import annotations

import logging
from pathlib import Path

import pytest

from farna.launcher import evidence_key
from farna.launcher.evidence_key import (
    EVIDENCE_SIGNING_KEY_FILE_ENV,
    EVIDENCE_SIGNING_KEY_FILENAME,
    EVIDENCE_SIGNING_KEY_INLINE_ENV,
    EvidenceKeyError,
    main,
    mint_for_container,
)

_OPERATOR_FILE = "/etc/farna/operator-evidence-key.pem"


@pytest.fixture(autouse=True)
def _clear_evidence_key_env(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv(EVIDENCE_SIGNING_KEY_INLINE_ENV, raising=False)
    monkeypatch.delenv(EVIDENCE_SIGNING_KEY_FILE_ENV, raising=False)


class TestMintForContainer:
    def test_first_boot_mints_and_a_restart_reuses_the_same_key(self, tmp_path: Path) -> None:
        key_dir = tmp_path / "evidence"

        first = mint_for_container(key_dir)
        assert first is not None
        assert first == key_dir / EVIDENCE_SIGNING_KEY_FILENAME
        assert first.is_file()
        first_pem = first.read_text(encoding="utf-8")
        assert "BEGIN PRIVATE KEY" in first_pem

        # A restart re-enters the same call: it must reuse, never regenerate
        # (regenerating would invalidate every pack already published).
        second = mint_for_container(key_dir)
        assert second == first
        assert second is not None
        assert second.read_text(encoding="utf-8") == first_pem

    def test_no_key_dir_and_no_operator_key_returns_none(self) -> None:
        assert mint_for_container(None) is None

    def test_operator_inline_key_skips_minting(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv(EVIDENCE_SIGNING_KEY_INLINE_ENV, "-----BEGIN PRIVATE KEY-----\nplaceholder\n-----END PRIVATE KEY-----\n")
        key_dir = tmp_path / "evidence"

        assert mint_for_container(key_dir) is None
        assert not (key_dir / EVIDENCE_SIGNING_KEY_FILENAME).exists()

    def test_operator_key_file_is_returned_unchanged_and_nothing_is_minted(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv(EVIDENCE_SIGNING_KEY_FILE_ENV, _OPERATOR_FILE)
        key_dir = tmp_path / "evidence"

        assert mint_for_container(key_dir) == Path(_OPERATOR_FILE)
        assert not (key_dir / EVIDENCE_SIGNING_KEY_FILENAME).exists()

    def test_inline_key_wins_over_an_operator_file(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv(EVIDENCE_SIGNING_KEY_INLINE_ENV, "inline")
        monkeypatch.setenv(EVIDENCE_SIGNING_KEY_FILE_ENV, _OPERATOR_FILE)

        assert mint_for_container(tmp_path) is None


class TestFailClosed:
    def test_a_mint_that_cannot_write_raises_rather_than_returning_no_key(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        def _raise() -> tuple[str, str]:
            raise OSError("read-only filesystem")

        monkeypatch.setattr(evidence_key, "generate_keypair", _raise)

        with pytest.raises(OSError, match="read-only filesystem"):
            mint_for_container(tmp_path / "evidence")

    def test_the_cli_exits_non_zero_when_the_mint_cannot_write(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
        def _raise() -> tuple[str, str]:
            raise OSError("read-only filesystem")

        monkeypatch.setattr(evidence_key, "generate_keypair", _raise)

        assert main(["--key-dir", str(tmp_path / "evidence")]) == 1
        captured = capsys.readouterr()
        assert "FATAL" in captured.err
        assert "BEGIN PRIVATE KEY" not in captured.out
        assert "BEGIN PRIVATE KEY" not in captured.err

    def test_optional_never_tolerates_a_mint_write_failure(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
        # ``main``'s contract: --optional tolerates ABSENCE of a key, never a
        # mint that cannot write. Pinned because the inline-key fix added an
        # early success return; a reordering that routed write failures through
        # the tolerant arm would boot a container unable to sign.

        def _raise() -> tuple[str, str]:
            raise OSError("read-only filesystem")

        monkeypatch.setattr(evidence_key, "generate_keypair", _raise)

        assert main(["--key-dir", str(tmp_path / "evidence"), "--optional"]) == 1
        captured = capsys.readouterr()
        assert "FATAL" in captured.err
        assert "WARNING" not in captured.err
        assert not captured.out

    def test_a_write_failure_after_the_file_is_created_cleans_up_the_partial_key(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        # os.open creates the key file EXCLUSIVELY; if the write after that fails
        # (a full/read-only disk mid-write) the half-written file must not be
        # left behind for the next boot to adopt as a valid key. _write_new_key
        # unlinks it and re-raises so the boot fails closed with nothing orphaned.
        key_dir = tmp_path / "evidence"

        def _raise_fsync(_fd: int) -> None:
            raise OSError("disk full")

        monkeypatch.setattr(evidence_key.os, "fsync", _raise_fsync)

        key_path = key_dir / EVIDENCE_SIGNING_KEY_FILENAME
        with pytest.raises(OSError, match="disk full"):
            mint_for_container(key_dir)
        assert not key_path.exists()


class TestCliContract:
    def test_the_cli_prints_only_the_key_path_and_never_key_material(self, tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
        key_dir = tmp_path / "evidence"

        assert main(["--key-dir", str(key_dir)]) == 0
        captured = capsys.readouterr()
        expected = key_dir / EVIDENCE_SIGNING_KEY_FILENAME
        assert captured.out.strip() == str(expected)
        assert "BEGIN PRIVATE KEY" not in captured.out
        assert "BEGIN PRIVATE KEY" not in captured.err

    def test_the_cli_reuses_the_key_across_invocations(self, tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
        key_dir = tmp_path / "evidence"

        assert main(["--key-dir", str(key_dir)]) == 0
        first_out = capsys.readouterr().out
        key_path = key_dir / EVIDENCE_SIGNING_KEY_FILENAME
        first_pem = key_path.read_text(encoding="utf-8")

        assert main(["--key-dir", str(key_dir)]) == 0
        second_out = capsys.readouterr().out
        assert second_out == first_out
        assert key_path.read_text(encoding="utf-8") == first_pem

    def test_without_a_key_dir_and_not_optional_the_cli_refuses_to_start(self, capsys: pytest.CaptureFixture[str]) -> None:
        assert main(["--key-dir", ""]) == 2
        captured = capsys.readouterr()
        assert "FATAL" in captured.err
        assert not captured.out

    def test_optional_tolerates_a_missing_key_with_a_loud_warning(self, capsys: pytest.CaptureFixture[str]) -> None:
        assert main(["--key-dir", "", "--optional"]) == 0
        captured = capsys.readouterr()
        assert "WARNING" in captured.err
        assert not captured.out

    def test_the_cli_succeeds_with_an_inline_key_and_no_key_dir(self, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
        # The boot entrypoints call the CLI WITHOUT --optional. An inline key is
        # configured and signing therefore already works, so a missing --key-dir
        # must NOT be treated as a missing key: boot proceeds, nothing is exported.
        monkeypatch.setenv(EVIDENCE_SIGNING_KEY_INLINE_ENV, "-----BEGIN PRIVATE KEY-----\nplaceholder\n-----END PRIVATE KEY-----\n")

        assert main(["--key-dir", ""]) == 0
        captured = capsys.readouterr()
        assert not captured.out
        assert "FATAL" not in captured.err

    def test_the_optional_path_does_not_warn_when_an_inline_key_is_configured(self, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
        # The Fly entrypoint passes --optional. With an inline key configured,
        # signing works, so the "no key is configured ... 503" warning is false
        # and must not be emitted.
        monkeypatch.setenv(EVIDENCE_SIGNING_KEY_INLINE_ENV, "-----BEGIN PRIVATE KEY-----\nplaceholder\n-----END PRIVATE KEY-----\n")

        assert main(["--key-dir", "", "--optional"]) == 0
        captured = capsys.readouterr()
        assert not captured.out
        assert "WARNING" not in captured.err
        assert "FATAL" not in captured.err

    def test_the_cli_with_an_inline_key_does_not_mint_into_a_key_dir(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
        # An inline key wins over the minted file, so the CLI must export no path
        # and leave the persistent key directory untouched.
        monkeypatch.setenv(EVIDENCE_SIGNING_KEY_INLINE_ENV, "-----BEGIN PRIVATE KEY-----\nplaceholder\n-----END PRIVATE KEY-----\n")
        key_dir = tmp_path / "evidence"

        assert main(["--key-dir", str(key_dir)]) == 0
        captured = capsys.readouterr()
        assert not captured.out
        assert not (key_dir / EVIDENCE_SIGNING_KEY_FILENAME).exists()

    def test_an_inline_key_succeeds_even_when_the_key_dir_cannot_be_minted(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
        # Precedence, pinned against a reordering: the inline check runs BEFORE
        # any write attempt, so an inline-key operator whose persistent volume is
        # read-only still boots (nothing needs minting), where a mint failure on
        # the real path would correctly stop the container.
        monkeypatch.setenv(EVIDENCE_SIGNING_KEY_INLINE_ENV, "-----BEGIN PRIVATE KEY-----\nplaceholder\n-----END PRIVATE KEY-----\n")

        def _raise() -> tuple[str, str]:
            raise OSError("read-only filesystem")

        monkeypatch.setattr(evidence_key, "generate_keypair", _raise)

        assert main(["--key-dir", str(tmp_path / "evidence")]) == 0
        captured = capsys.readouterr()
        assert not captured.out
        assert "FATAL" not in captured.err

    def test_the_private_key_is_never_written_to_a_log(self, tmp_path: Path, caplog: pytest.LogCaptureFixture) -> None:
        caplog.set_level(logging.DEBUG, logger="farna.launcher.evidence_key")
        key_dir = tmp_path / "evidence"

        mint_for_container(key_dir)
        private_pem = (key_dir / EVIDENCE_SIGNING_KEY_FILENAME).read_text(encoding="utf-8")

        assert "BEGIN PRIVATE KEY" not in caplog.text
        assert private_pem.strip() not in caplog.text


def test_a_non_ed25519_existing_key_is_refused_not_overwritten(tmp_path: Path) -> None:
    key_dir = tmp_path / "evidence"
    key_dir.mkdir()
    key_path = key_dir / EVIDENCE_SIGNING_KEY_FILENAME
    key_path.write_text("not a pem key", encoding="utf-8")

    with pytest.raises(EvidenceKeyError, match="not a usable Ed25519 private key"):
        mint_for_container(key_dir)
    assert key_path.read_text(encoding="utf-8") == "not a pem key"
