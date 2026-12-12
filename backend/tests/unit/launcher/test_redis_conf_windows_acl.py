"""Windows DACL on the per-boot Redis config (FAR-3123).

The Redis config carries ``requirepass`` inside the file, so on Windows (where
0600 is a no-op) it must get the same owner-only, non-inherited DACL as the
other credential files. On POSIX the existing 0600 writer is unchanged.
"""

from __future__ import annotations

from pathlib import Path

import pytest

import farna.launcher.win_acl as win_acl
from farna.launcher import entry
from farna.launcher import platform as platform_module
from tests.unit.launcher.test_win_acl import install_fake_win_acl


def test_redis_conf_gets_an_owner_only_dacl_on_windows(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(platform_module, "is_windows", lambda: True)
    fake = install_fake_win_acl(monkeypatch)

    conf = entry._write_redis_conf(tmp_path, 16379, "secret-pass")

    assert (str(conf), fake.sid) in fake.set_calls
    assert conf.exists()


def test_redis_conf_dacl_failure_fails_the_boot(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from farna.launcher.supervisor import REDIS_CONF_PREFIX

    monkeypatch.setattr(platform_module, "is_windows", lambda: True)
    fake = install_fake_win_acl(monkeypatch)
    fake.set_raises = win_acl.WindowsAclError("denied")

    with pytest.raises(win_acl.WindowsAclError, match="denied"):
        entry._write_redis_conf(tmp_path, 16379, "secret-pass")

    assert not list(tmp_path.glob(f"{REDIS_CONF_PREFIX}*"))


def test_redis_conf_writes_no_windows_acl_on_posix(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(platform_module, "is_windows", lambda: False)
    fake = install_fake_win_acl(monkeypatch)

    entry._write_redis_conf(tmp_path, 16379, "secret-pass")

    assert not fake.set_calls
