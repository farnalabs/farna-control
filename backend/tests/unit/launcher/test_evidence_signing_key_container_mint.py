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

import base64
import errno
import logging
import os
from pathlib import Path
from types import SimpleNamespace

import pytest
from cryptography.hazmat.primitives import serialization

from farna.core.evidence_pack.signing import public_key_pem_from_private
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


class TestOwnerOnlyModeArms:
    """The POSIX owner-only-mode arms of the mint.

    These pin the exact branches the changed-lines gate measures: a platform
    with no POSIX security bits must still mint and validate a key (skipping the
    chmod pin), an unreadable existing key must fail closed with a readable
    error, and a file whose mode cannot actually be pinned must be removed so
    the next boot cannot adopt a key with the wrong permissions.
    """

    def test_a_fresh_mint_on_a_platform_without_posix_bits_still_writes_the_key(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        # O_NOFOLLOW and the post-write chmod pin only make sense where owner-only
        # bits are meaningful. Without them the key must still be created and
        # written; skipping the chmod must not skip the write.
        monkeypatch.setattr(evidence_key, "supports_posix_security_bits", lambda: False)

        def _must_not_chmod(_self: Path, _mode: int) -> None:
            raise AssertionError("chmod must not run when POSIX security bits are unsupported")

        monkeypatch.setattr(Path, "chmod", _must_not_chmod)
        key_path = tmp_path / EVIDENCE_SIGNING_KEY_FILENAME

        evidence_key._write_new_key(key_path, b"private-pem")

        assert key_path.read_text(encoding="utf-8") == "private-pem"

    def test_an_existing_key_is_validated_without_a_mode_check_when_posix_bits_are_unsupported(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        key_path = tmp_path / EVIDENCE_SIGNING_KEY_FILENAME
        private_pem, _ = evidence_key.generate_keypair()
        key_path.write_text(private_pem, encoding="utf-8")
        monkeypatch.setattr(evidence_key, "supports_posix_security_bits", lambda: False)
        # The POSIX mode-check arm is what this pins; force the non-Windows
        # branch so the test exercises it on every OS (CI is Linux).
        monkeypatch.setattr(evidence_key, "is_windows", lambda: False)

        def _must_not_stat(_self: Path) -> object:
            raise AssertionError("the mode check must not run when POSIX security bits are unsupported")

        monkeypatch.setattr(Path, "stat", _must_not_stat)

        assert evidence_key._validate_existing(key_path) is None

    def test_an_existing_key_that_cannot_be_read_fails_closed(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        key_path = tmp_path / EVIDENCE_SIGNING_KEY_FILENAME
        key_path.write_text("anything", encoding="utf-8")

        def _raise_read(_self: Path, *_args: object, **_kwargs: object) -> str:
            raise OSError("permission denied")

        monkeypatch.setattr(Path, "read_text", _raise_read)

        with pytest.raises(EvidenceKeyError, match="could not read the evidence signing key"):
            evidence_key._validate_existing(key_path)

    def test_a_key_whose_mode_cannot_be_pinned_is_unlinked_and_the_mint_refused(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        # chmod "succeeds" but the filesystem ignores it (the stat still reports a
        # group/other-readable mode). The partially written key must be removed so
        # the next boot cannot adopt it with the wrong permissions.
        monkeypatch.setattr(evidence_key, "supports_posix_security_bits", lambda: True)

        real_stat = Path.stat

        def _unstampable_mode(_self: Path) -> SimpleNamespace:
            return SimpleNamespace(st_mode=0o100644)

        monkeypatch.setattr(Path, "stat", _unstampable_mode)
        key_path = tmp_path / EVIDENCE_SIGNING_KEY_FILENAME

        with pytest.raises(EvidenceKeyError, match="mode could not be pinned to 0600"):
            evidence_key._write_new_key(key_path, b"private-pem")

        # Restore the real stat so the existence check sees the filesystem, not
        # the fake 0644 mode above; the partially written key must be gone.
        monkeypatch.setattr(Path, "stat", real_stat)
        assert not key_path.exists()


class TestReadOnlySecretMount:
    """FAR-3133: a Secret-mounted evidence key is mounted read-only.

    The Helm chart delivers the key as a Kubernetes Secret volume, which is
    read-only, so ``_tighten_mode`` cannot chmod it. A mode that already denies
    'other' access must be accepted (and logged, never silently changed); a
    world-readable key on a mount that cannot be tightened must still fail
    closed. A writable key is still tightened to 0600 as before.
    """

    @staticmethod
    def _mint_file(tmp_path: Path) -> Path:
        key_path = tmp_path / EVIDENCE_SIGNING_KEY_FILENAME
        private_pem, _ = evidence_key.generate_keypair()
        key_path.write_text(private_pem, encoding="utf-8")
        return key_path

    @staticmethod
    def _simulate_read_only(monkeypatch: pytest.MonkeyPatch, mode: int) -> None:
        # Simulate a read-only mount without a POSIX-only real chmod: fake the
        # stat mode and make chmod raise EROFS. Runs on every OS (CI is Linux).
        monkeypatch.setattr(evidence_key, "supports_posix_security_bits", lambda: True)
        monkeypatch.setattr(evidence_key, "is_windows", lambda: False)
        monkeypatch.setattr(Path, "stat", lambda _self: SimpleNamespace(st_mode=0o100000 | mode))

        def _read_only_chmod(_self: Path, _mode: int, *_args: object, **_kwargs: object) -> None:
            raise OSError(errno.EROFS, "Read-only file system")

        monkeypatch.setattr(Path, "chmod", _read_only_chmod)

    def test_a_read_only_key_without_world_access_is_accepted(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture) -> None:
        caplog.set_level(logging.WARNING, logger="farna.launcher.evidence_key")
        key_path = self._mint_file(tmp_path)
        self._simulate_read_only(monkeypatch, 0o440)

        # A read-only 0440 Secret mount must validate, not fail, and say so.
        assert evidence_key._validate_existing(key_path) is None
        assert "evidence_signing_key_mode_read_only" in caplog.text

    def test_a_read_only_world_readable_key_is_refused(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        key_path = self._mint_file(tmp_path)
        self._simulate_read_only(monkeypatch, 0o644)

        with pytest.raises(EvidenceKeyError, match="accessible to other users"):
            evidence_key._validate_existing(key_path)

    @pytest.mark.parametrize("mode", [0o660, 0o770])
    def test_a_read_only_group_writable_or_executable_key_is_refused(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, mode: int) -> None:
        key_path = self._mint_file(tmp_path)
        self._simulate_read_only(monkeypatch, mode)

        with pytest.raises(EvidenceKeyError, match="group-writable/executable"):
            evidence_key._validate_existing(key_path)

    def test_a_read_only_group_readable_key_is_accepted(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture) -> None:
        caplog.set_level(logging.WARNING, logger="farna.launcher.evidence_key")
        key_path = self._mint_file(tmp_path)
        self._simulate_read_only(monkeypatch, 0o640)

        assert evidence_key._validate_existing(key_path) is None
        assert "evidence_signing_key_mode_read_only" in caplog.text

    @pytest.mark.skipif(os.name != "posix", reason="POSIX mode semantics are POSIX-only")
    def test_a_writable_group_readable_key_is_tightened_to_0600(self, tmp_path: Path, caplog: pytest.LogCaptureFixture) -> None:
        caplog.set_level(logging.WARNING, logger="farna.launcher.evidence_key")
        key_path = self._mint_file(tmp_path)
        key_path.chmod(0o640)

        assert evidence_key._validate_existing(key_path) is None
        assert key_path.stat().st_mode & 0o777 == 0o600
        assert "evidence_signing_key_mode_tightened" in caplog.text


def test_a_signature_made_before_the_secret_migration_still_verifies() -> None:
    """FAR-3133: a Kubernetes Secret stores the PEM base64-encoded.

    A pack signed with the PVC-resident key must still verify after the same key
    bytes are carried through a Secret's base64 field: encoding and decoding the
    private key does not change a byte, so the derived public key (and therefore
    the signature) is unchanged.
    """
    private_pem, public_pem = evidence_key.generate_keypair()
    stored_in_secret = base64.b64encode(private_pem.encode("utf-8")).decode("ascii")
    restored_pem = base64.b64decode(stored_in_secret).decode("utf-8")
    assert restored_pem == private_pem
    assert public_key_pem_from_private(restored_pem) == public_pem

    message = b"evidence-manifest-signed-before-the-change"
    private_key = serialization.load_pem_private_key(private_pem.encode("utf-8"), password=None)
    signature = private_key.sign(message)
    restored_public = serialization.load_pem_private_key(restored_pem.encode("utf-8"), password=None).public_key()
    restored_public.verify(signature, message)  # raises InvalidSignature if the key changed
