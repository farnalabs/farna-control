"""Windows DACL on the launcher ``config.env`` (FAR-3123).

``config.env`` embeds the bundled Postgres/Redis credentials in its URLs, so on
Windows (where 0600 is a no-op) it must get the same owner-only, non-inherited
DACL as ``secrets.json``. On POSIX the existing 0600 writer is unchanged.
"""

from __future__ import annotations

from pathlib import Path

import pytest

import farna.launcher.win_acl as win_acl
from farna.launcher import config_source
from farna.launcher.config_source import write_pinned_env_file
from farna.launcher.secrets_file import LauncherSecrets
from farna.launcher.state import LauncherState
from tests.unit.launcher.test_win_acl import install_fake_win_acl


def _state() -> LauncherState:
    return LauncherState(postgres_port=15432, redis_port=16379, api_port=18000)


def _secrets() -> LauncherSecrets:
    return LauncherSecrets(postgres_password="pg", redis_password="redis", state_hmac_key=bytes(range(32)))


def test_config_env_gets_an_owner_only_dacl_on_windows(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(config_source, "is_windows", lambda: True)
    fake = install_fake_win_acl(monkeypatch)

    path = write_pinned_env_file(tmp_path, _state(), _secrets())

    assert (str(path), fake.sid) in fake.set_calls


def test_config_env_dacl_failure_is_fatal(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from farna.launcher.config_source import CONFIG_ENV_FILENAME, LauncherConfigError

    monkeypatch.setattr(config_source, "is_windows", lambda: True)
    fake = install_fake_win_acl(monkeypatch)
    fake.set_raises = win_acl.WindowsAclError("denied")

    with pytest.raises(LauncherConfigError, match="owner-only Windows ACL"):
        write_pinned_env_file(tmp_path, _state(), _secrets())

    assert not (tmp_path / CONFIG_ENV_FILENAME).exists()


def test_posix_writes_no_windows_acl(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(config_source, "is_windows", lambda: False)
    fake = install_fake_win_acl(monkeypatch)

    write_pinned_env_file(tmp_path, _state(), _secrets())

    assert not fake.set_calls
