"""Platform-seam tests for the launcher secrets file (FAR-671 / FAR-3123).

POSIX enforces 0600 mode bits; Windows (where 0600 is a no-op) must instead
get a real owner-only, inheritance-disabled DACL on create and a verification
on every load, failing closed when it has been widened.

The Windows path is driven through the module's own platform seams and the
:mod:`farna.launcher.win_acl` OS-call seam rather than a ``sys.platform``
skip, so the enforcement body executes on EVERY host (CI runs Linux). The real
Win32 calls are exercised by ``skipif not is_windows()`` tests in
``test_win_acl.py``.
"""

import json
from pathlib import Path

import pytest

import farna.launcher.secrets_file as secrets_file_module
import farna.launcher.win_acl as win_acl
from farna.launcher.secrets_file import SecretsFileError, load_or_create
from farna.launcher.win_acl import DaclEntry, SecurityInfo
from tests.unit.launcher.test_win_acl import install_fake_win_acl


def _simulate_windows(monkeypatch: pytest.MonkeyPatch) -> None:
    """Make the module take its Windows branch on a POSIX CI host."""
    monkeypatch.setattr(secrets_file_module, "is_windows", lambda: True)
    monkeypatch.setattr(secrets_file_module, "supports_posix_security_bits", lambda: False)


def _valid_payload() -> str:
    return json.dumps(
        {
            "postgres_password": "pg",
            "redis_password": "redis",
            "state_hmac_key": bytes(range(32)).hex(),
        }
    )


def test_assert_supported_platform_binds_the_windows_acl_seam(monkeypatch: pytest.MonkeyPatch) -> None:
    _simulate_windows(monkeypatch)
    install_fake_win_acl(monkeypatch)

    assert secrets_file_module.assert_supported_platform() is None


def test_assert_supported_platform_refuses_when_the_acl_seam_is_unavailable(monkeypatch: pytest.MonkeyPatch) -> None:
    _simulate_windows(monkeypatch)

    def _unavailable() -> object:
        raise win_acl.WindowsAclError("WinDLL unavailable")

    monkeypatch.setattr(win_acl, "default_api", _unavailable)

    with pytest.raises(SecretsFileError, match="cannot enforce an owner-only DACL"):
        secrets_file_module.assert_supported_platform()


def test_load_or_create_applies_the_owner_only_acl_on_create(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _simulate_windows(monkeypatch)
    fake = install_fake_win_acl(monkeypatch)
    path = tmp_path / "secrets.json"

    secrets = load_or_create(path)

    assert secrets.postgres_password
    assert fake.set_calls == [(str(path), fake.sid)]
    assert path.exists()


def test_load_or_create_refuses_a_widened_acl_on_an_existing_file(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    path = tmp_path / "secrets.json"
    path.write_text(_valid_payload(), encoding="utf-8")
    _simulate_windows(monkeypatch)
    fake = install_fake_win_acl(monkeypatch)
    fake.seed(
        path,
        SecurityInfo(
            owner_sid=fake.sid,
            dacl_protected=True,
            dacl=(
                DaclEntry(sid=fake.sid, access_mask=win_acl._FILE_ALL_ACCESS, ace_type=win_acl.ACCESS_ALLOWED_ACE_TYPE),
                DaclEntry(sid="S-1-1-0", access_mask=win_acl._FILE_ALL_ACCESS, ace_type=win_acl.ACCESS_ALLOWED_ACE_TYPE),
            ),
        ),
    )

    with pytest.raises(SecretsFileError, match="unsafe Windows ACL"):
        load_or_create(path)


def test_load_or_create_refuses_windows_before_writing_when_the_acl_is_unavailable(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """The refusal must happen BEFORE a credential file is created or opened."""
    _simulate_windows(monkeypatch)

    def _unavailable() -> object:
        raise win_acl.WindowsAclError("WinDLL unavailable")

    monkeypatch.setattr(win_acl, "default_api", _unavailable)
    path = tmp_path / "secrets.json"

    with pytest.raises(SecretsFileError, match="cannot enforce an owner-only DACL"):
        load_or_create(path)
    assert not path.exists()


def test_load_or_create_fails_closed_when_the_acl_cannot_be_applied(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """An ACL that cannot be applied must remove the half-created credential file."""
    _simulate_windows(monkeypatch)
    fake = install_fake_win_acl(monkeypatch)
    fake.set_raises = win_acl.WindowsAclError("denied")
    path = tmp_path / "secrets.json"

    with pytest.raises(SecretsFileError, match="could not enforce an owner-only Windows ACL"):
        load_or_create(path)
    assert not path.exists()


def test_assert_supported_platform_allows_posix(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(secrets_file_module, "is_windows", lambda: False)

    assert secrets_file_module.assert_supported_platform() is None
