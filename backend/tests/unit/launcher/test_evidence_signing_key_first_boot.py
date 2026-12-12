"""FAR-2903: a default install mints its evidence signing key on first boot.

The regression this file exists for: a fresh Community install (NO licence, NO
manual key handling) must be able to produce one run's signed evidence pack and
verify it offline with the published public key. Before FAR-2903 the signing key
was empty by default (signing failed closed for everyone) and the pack endpoint
required the ``audit_evidence`` entitlement, so the two defects together made the
pack unreachable.

The test drives the REAL launcher first-boot mint, then builds and verifies a pack
with the minted key, then runs the real offline CLI. It also pins the fail-closed
edge (a mint that cannot write must fail the boot loudly, never silently boot
unsigned) and that the private key is never logged.
"""

from __future__ import annotations

import json
import os
import stat
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from click.testing import CliRunner

from farna.cli.evidence import evidence as evidence_cli
from farna.core.crypto import generate_keypair
from farna.core.evidence_pack import (
    EvidenceSigningError,
    build_evidence_pack,
    configured_public_key_pem,
    public_key_pem_from_private,
    verify_evidence_pack,
)
from farna.launcher.config_source import write_pinned_env_file
from farna.launcher.evidence_key import (
    EVIDENCE_SIGNING_KEY_FILE_ENV,
    EVIDENCE_SIGNING_KEY_FILENAME,
    load_or_create_evidence_signing_key,
)
from farna.launcher.secrets_file import LauncherSecrets
from farna.launcher.state import LauncherState
from tests.unit.launcher.test_launcher_shared import bypass_platform_seams, launcher_state_reset

_ORG = "00000000-0000-0000-0000-0000000000c1"


@pytest.fixture(autouse=True)
def _reset_launcher_state() -> Any:
    yield from launcher_state_reset()


@pytest.fixture(autouse=True)
def _bypass_platform_guard(monkeypatch: pytest.MonkeyPatch) -> None:
    bypass_platform_seams(monkeypatch, "farna.launcher.secrets_file")


@pytest.fixture(autouse=True)
def _clear_evidence_key_env(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("FARNA_CONTROL_EVIDENCE_SIGNING_KEY", raising=False)
    monkeypatch.delenv(EVIDENCE_SIGNING_KEY_FILE_ENV, raising=False)


def _secrets() -> LauncherSecrets:
    return LauncherSecrets(postgres_password="pg-pw", redis_password="redis-pw", state_hmac_key=bytes(range(32)))


def _state() -> LauncherState:
    return LauncherState(postgres_port=15432, redis_port=16379, api_port=18000)


def _config_env_values(path: Path) -> dict[str, str]:
    values: dict[str, str] = {}
    for raw_line in path.read_text(encoding="utf-8").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, value = line.partition("=")
        values[key.strip()] = value.strip().strip("'\"")
    return values


def _events() -> list[dict[str, Any]]:
    """One correctly-linked audit event (the export dict shape)."""
    event_id = "00000000-0000-0000-0000-000000000001"
    created_at = "2026-01-01T00:00:00+00:00"
    payload: dict[str, Any] = {"key": "value"}
    return [
        {
            "id": event_id,
            "event_type": "event.a",
            "actor_user_id": None,
            "resource_type": None,
            "resource_id": None,
            "payload_json": payload,
            "request_id": None,
            "previous_hash": None,
            "created_at": created_at,
        }
    ]


class TestFirstBootMintsAndSigns:
    def test_first_boot_mints_persists_and_the_pack_verifies_offline(self, tmp_path: Path, caplog: pytest.LogCaptureFixture, monkeypatch: pytest.MonkeyPatch) -> None:
        caplog.set_level("INFO")
        data_dir = tmp_path / "data"

        # First boot: no env key, no licence, no manual key. The launcher config
        # resolver mints the key and points config.env at it.
        config_path = write_pinned_env_file(data_dir, _state(), _secrets())

        key_path = Path(_config_env_values(config_path)[EVIDENCE_SIGNING_KEY_FILE_ENV])
        assert key_path == data_dir / EVIDENCE_SIGNING_KEY_FILENAME
        assert key_path.is_file()
        private_pem = key_path.read_text(encoding="utf-8")
        assert "BEGIN PRIVATE KEY" in private_pem
        if os.name != "nt":
            assert stat.S_IMODE(key_path.stat().st_mode) == 0o600

        # Second boot must reuse the same key (never regenerate it).
        write_pinned_env_file(data_dir, _state(), _secrets())
        assert key_path.read_text(encoding="utf-8") == private_pem

        # The app resolves the key from its file via Settings (the launcher points
        # FARNA_CONTROL_EVIDENCE_SIGNING_KEY_FILE at it) — no inline key.
        settings = SimpleNamespace(evidence_signing_key="", evidence_signing_key_file=str(key_path))
        public_pem = public_key_pem_from_private(private_pem)
        import farna.core.evidence_pack.signing as signing_module

        monkeypatch.setattr(signing_module, "get_settings", lambda: settings)
        assert configured_public_key_pem() == public_pem
        pack = build_evidence_pack(organisation_id=_ORG, events=_events(), run_ids=["run-1"])

        assert verify_evidence_pack(pack, public_key_pem=public_pem).valid is True

        # The real offline CLI verifies the artefact with only the pack + key.
        pack_path = tmp_path / "pack.json"
        key_out = tmp_path / "verification-key.pem"
        pack_path.write_text(json.dumps(pack), encoding="utf-8")
        key_out.write_text(public_pem, encoding="utf-8")
        result = CliRunner().invoke(evidence_cli, ["verify", str(pack_path), "--public-key", str(key_out)])
        assert result.exit_code == 0
        assert "VALID" in result.output

        # The private key never reached a log record.
        assert "BEGIN PRIVATE KEY" not in caplog.text
        assert private_pem.strip() not in caplog.text

    def test_config_env_points_real_settings_at_the_minted_key(self, tmp_path: Path) -> None:
        """The launcher's config.env must actually wire Settings to the key file."""
        import farna.core.evidence_pack.signing as signing_module
        import farna.settings as settings_module

        data_dir = tmp_path / "data"
        config_path = write_pinned_env_file(data_dir, _state(), _secrets())
        key_path = data_dir / EVIDENCE_SIGNING_KEY_FILENAME
        expected_private_pem = key_path.read_text(encoding="utf-8")

        settings_module.get_settings.cache_clear()
        settings_module.pin_env_file(str(config_path))
        try:
            settings = settings_module.get_settings()
            assert settings.evidence_signing_key_file == str(key_path)
            assert signing_module.resolve_signing_key_pem() == expected_private_pem
        finally:
            settings_module._pinned_env_file = None
            settings_module.get_settings.cache_clear()

    def test_public_key_command_reads_the_minted_key_from_the_data_dir(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        data_dir = tmp_path / "data"
        write_pinned_env_file(data_dir, _state(), _secrets())
        key_path = data_dir / EVIDENCE_SIGNING_KEY_FILENAME
        expected_public = public_key_pem_from_private(key_path.read_text(encoding="utf-8"))

        # Simulate a standalone CLI process with no configured key: resolution
        # falls through to the data dir's config.env (the native operator path).
        def _no_configured_key() -> str:
            raise EvidenceSigningError("No evidence signing key configured")

        monkeypatch.setattr("farna.core.evidence_pack.configured_public_key_pem", _no_configured_key)

        result = CliRunner().invoke(evidence_cli, ["public-key", "--data-dir", str(data_dir)])

        assert result.exit_code == 0
        assert expected_public.strip() in result.output
        assert "BEGIN PRIVATE KEY" not in result.output


class TestContainerKeyDirDiscovery:
    """FAR-2911: a `docker compose exec` shell discovers the minted key.

    The image exports the key-file PATH into PID 1's environment, which an exec
    shell does not inherit. The image sets FARNA_CONTROL_EVIDENCE_CLI_KEY_DIR so
    the read-only command can find the key in the mounted evidence directory.
    """

    @staticmethod
    def _configured_key_raises(monkeypatch: pytest.MonkeyPatch) -> None:
        def _no_configured_key() -> str:
            raise EvidenceSigningError("No evidence signing key configured")

        monkeypatch.setattr("farna.core.evidence_pack.configured_public_key_pem", _no_configured_key)

    @staticmethod
    def _clear_key_dir_env(monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.delenv("FARNA_CONTROL_EVIDENCE_KEY_DIR", raising=False)
        monkeypatch.delenv("FARNA_CONTROL_EVIDENCE_CLI_KEY_DIR", raising=False)

    def test_public_key_reads_the_minted_key_from_the_container_key_dir(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        from farna.cli import evidence as evidence_module

        key_dir = tmp_path / "evidence"
        key_dir.mkdir()
        private_pem, _ = generate_keypair()
        (key_dir / EVIDENCE_SIGNING_KEY_FILENAME).write_text(private_pem, encoding="utf-8")
        expected_public = public_key_pem_from_private(private_pem)

        # A container image has no launcher data dir.
        monkeypatch.setattr(evidence_module, "_default_data_dir", lambda: None)
        self._configured_key_raises(monkeypatch)
        self._clear_key_dir_env(monkeypatch)
        monkeypatch.setenv("FARNA_CONTROL_EVIDENCE_CLI_KEY_DIR", str(key_dir))

        result = CliRunner().invoke(evidence_cli, ["public-key"])

        assert result.exit_code == 0
        assert expected_public.strip() in result.output
        assert "BEGIN PRIVATE KEY" not in result.output

    def test_explicit_data_dir_wins_over_the_container_key_dir(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        dir_a = tmp_path / "container-key-dir"
        dir_a.mkdir()
        private_a, _ = generate_keypair()
        (dir_a / EVIDENCE_SIGNING_KEY_FILENAME).write_text(private_a, encoding="utf-8")

        dir_b = tmp_path / "data"
        write_pinned_env_file(dir_b, _state(), _secrets())
        key_b = dir_b / EVIDENCE_SIGNING_KEY_FILENAME
        expected_public_b = public_key_pem_from_private(key_b.read_text(encoding="utf-8"))
        public_a = public_key_pem_from_private(private_a)
        assert public_a != expected_public_b

        self._configured_key_raises(monkeypatch)
        self._clear_key_dir_env(monkeypatch)
        monkeypatch.setenv("FARNA_CONTROL_EVIDENCE_CLI_KEY_DIR", str(dir_a))

        result = CliRunner().invoke(evidence_cli, ["public-key", "--data-dir", str(dir_b)])

        assert result.exit_code == 0
        assert expected_public_b.strip() in result.output
        assert public_a.strip() not in result.output

    def test_container_key_dir_without_a_minted_key_still_fails_closed(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        from farna.cli import evidence as evidence_module

        empty_dir = tmp_path / "empty-evidence"
        empty_dir.mkdir()

        monkeypatch.setattr(evidence_module, "_default_data_dir", lambda: None)
        self._configured_key_raises(monkeypatch)
        self._clear_key_dir_env(monkeypatch)
        monkeypatch.setenv("FARNA_CONTROL_EVIDENCE_CLI_KEY_DIR", str(empty_dir))

        result = CliRunner().invoke(evidence_cli, ["public-key"])

        assert result.exit_code != 0
        assert "No evidence signing key configured" in result.output
        assert "BEGIN PUBLIC KEY" not in result.output


class TestAdoptRace:
    """A concurrent first boot may be mid-write when the loser tries to adopt."""

    def test_write_new_key_adopts_the_winners_key_on_file_exists(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        from farna.launcher import evidence_key

        key_path = tmp_path / EVIDENCE_SIGNING_KEY_FILENAME
        winner_pem, _ = generate_keypair()
        key_path.write_text(winner_pem, encoding="utf-8")

        def _raise_file_exists(*_args: object, **_kwargs: object) -> int:
            raise FileExistsError

        monkeypatch.setattr(evidence_key.os, "open", _raise_file_exists)

        evidence_key._write_new_key(key_path, b"loser-own-key")

        assert key_path.read_text(encoding="utf-8") == winner_pem

    def test_adopt_retries_a_partial_write_before_succeeding(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        from farna.launcher import evidence_key

        key_path = tmp_path / EVIDENCE_SIGNING_KEY_FILENAME
        valid_pem, _ = generate_keypair()
        key_path.write_text(valid_pem, encoding="utf-8")
        real_validate = evidence_key._validate_existing
        calls = {"n": 0}

        def _fails_twice_then_valid(path: Path) -> None:
            calls["n"] += 1
            if calls["n"] <= 2:
                raise evidence_key.EvidenceKeyError("partial write")
            real_validate(path)

        monkeypatch.setattr(evidence_key, "_validate_existing", _fails_twice_then_valid)
        monkeypatch.setattr(evidence_key, "_ADOPT_RETRY_DELAY_SECONDS", 0.0)

        evidence_key._adopt_existing(key_path)

        assert calls["n"] == 3

    def test_adopt_gives_up_after_the_bounded_attempts(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        from farna.launcher import evidence_key

        key_path = tmp_path / EVIDENCE_SIGNING_KEY_FILENAME
        key_path.write_text("never valid", encoding="utf-8")
        monkeypatch.setattr(evidence_key, "_ADOPT_RETRY_DELAY_SECONDS", 0.0)

        with pytest.raises(evidence_key.EvidenceKeyError, match="could not adopt existing evidence signing key after 20 attempts"):
            evidence_key._adopt_existing(key_path)


class TestFailClosed:
    def test_mint_failure_is_not_swallowed(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        from farna.launcher import evidence_key

        def _raise() -> tuple[str, str]:
            raise OSError("read-only filesystem")

        monkeypatch.setattr(evidence_key, "generate_keypair", _raise)

        with pytest.raises(OSError, match="read-only filesystem"):
            load_or_create_evidence_signing_key(tmp_path)

    def test_unreadable_key_file_fails_signing_closed(self, monkeypatch: pytest.MonkeyPatch) -> None:
        import farna.core.evidence_pack.signing as signing_module

        settings = SimpleNamespace(evidence_signing_key="", evidence_signing_key_file="/definitely/not/a/key.pem")
        monkeypatch.setattr(signing_module, "get_settings", lambda: settings)

        with pytest.raises(EvidenceSigningError, match="could not read the evidence signing key file"):
            build_evidence_pack(organisation_id=_ORG, events=[])

    def test_existing_non_ed25519_key_is_refused_without_overwriting(self, tmp_path: Path) -> None:
        from farna.launcher.evidence_key import EvidenceKeyError

        key_path = tmp_path / EVIDENCE_SIGNING_KEY_FILENAME
        key_path.write_text("not a pem key", encoding="utf-8")

        with pytest.raises(EvidenceKeyError, match="not a usable Ed25519 private key"):
            load_or_create_evidence_signing_key(tmp_path)
        assert key_path.read_text(encoding="utf-8") == "not a pem key"


class TestWindowsAcl:
    """Windows: 0600 is a no-op, so the key must get an owner-only DACL (FAR-3123)."""

    @staticmethod
    def _simulate_windows(monkeypatch: pytest.MonkeyPatch) -> None:
        from farna.launcher import evidence_key

        monkeypatch.setattr(evidence_key, "is_windows", lambda: True)
        monkeypatch.setattr(evidence_key, "supports_posix_security_bits", lambda: False)

    def test_first_boot_applies_an_owner_only_dacl(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        from tests.unit.launcher.test_win_acl import install_fake_win_acl

        self._simulate_windows(monkeypatch)
        fake = install_fake_win_acl(monkeypatch)

        path = load_or_create_evidence_signing_key(tmp_path)

        assert fake.set_calls == [(str(path), fake.sid)]
        assert path.exists()

    def test_existing_key_with_a_widened_dacl_is_refused(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        from farna.launcher.evidence_key import EvidenceKeyError
        from farna.launcher.win_acl import ACCESS_ALLOWED_ACE_TYPE, DaclEntry, SecurityInfo
        from tests.unit.launcher.test_win_acl import install_fake_win_acl

        # Mint a real key first, so the file is a valid Ed25519 private key.
        path = load_or_create_evidence_signing_key(tmp_path)
        self._simulate_windows(monkeypatch)
        fake = install_fake_win_acl(monkeypatch)
        fake.seed(
            path,
            SecurityInfo(
                owner_sid=fake.sid,
                dacl_protected=True,
                dacl=(
                    DaclEntry(sid=fake.sid, access_mask=0x1F01FF, ace_type=ACCESS_ALLOWED_ACE_TYPE),
                    DaclEntry(sid="S-1-1-0", access_mask=0x1F01FF, ace_type=ACCESS_ALLOWED_ACE_TYPE),
                ),
            ),
        )

        with pytest.raises(EvidenceKeyError, match="unsafe Windows ACL"):
            load_or_create_evidence_signing_key(tmp_path)

    def test_first_boot_acl_failure_fails_closed_and_removes_the_key(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        from farna.launcher import evidence_key as evidence_key_module
        from farna.launcher.win_acl import WindowsAclError
        from tests.unit.launcher.test_win_acl import install_fake_win_acl

        self._simulate_windows(monkeypatch)
        fake = install_fake_win_acl(monkeypatch)
        fake.set_raises = WindowsAclError("denied")

        with pytest.raises(evidence_key_module.EvidenceKeyError, match="could not enforce an owner-only Windows ACL"):
            load_or_create_evidence_signing_key(tmp_path)
        assert not (tmp_path / EVIDENCE_SIGNING_KEY_FILENAME).exists()
