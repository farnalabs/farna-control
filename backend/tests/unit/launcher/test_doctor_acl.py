"""Doctor Windows ACL check (FAR-3123).

The check reads an owner-only DACL verdict per credential file. On POSIX the
probe returns ``None`` (not applicable) so the check is a transparent pass and
POSIX behaviour is unchanged; on Windows a widened/inherited DACL fails.
"""

from __future__ import annotations

from pathlib import Path

import pytest

import farna.launcher.doctor as doctor_module
import farna.launcher.win_acl as win_acl
from farna.launcher.doctor import check_acl_permissions
from farna.launcher.win_acl import ACCESS_ALLOWED_ACE_TYPE, DaclEntry, SecurityInfo
from tests.unit.launcher.test_launcher_shared import all_pass_probes
from tests.unit.launcher.test_win_acl import install_fake_win_acl


def _seed_files(root: Path) -> None:
    for name in ("secrets.json", "config.env", "evidence-signing-key.pem"):
        (root / name).write_text("x", encoding="utf-8")


def test_check_passes_when_every_file_is_owner_only(tmp_path: Path) -> None:
    _seed_files(tmp_path)
    probes = all_pass_probes(acl_owner_only=lambda _path: True)

    result = check_acl_permissions(tmp_path, None, probes)

    assert result.name == "acl-permissions"
    assert result.ok is True
    assert "owner-only" in result.detail


def test_check_fails_when_a_file_is_widened(tmp_path: Path) -> None:
    _seed_files(tmp_path)
    probes = all_pass_probes(acl_owner_only=lambda path: path.name != "config.env")

    result = check_acl_permissions(tmp_path, None, probes)

    assert result.ok is False
    assert "config.env" in result.detail
    assert "owner-only" in result.detail


def test_check_reports_not_applicable_on_posix(tmp_path: Path) -> None:
    _seed_files(tmp_path)
    probes = all_pass_probes(acl_owner_only=lambda _path: None)

    result = check_acl_permissions(tmp_path, None, probes)

    assert result.ok is True
    assert "not applicable" in result.detail


def test_check_passes_with_no_files(tmp_path: Path) -> None:
    probes = all_pass_probes(acl_owner_only=lambda _path: True)

    result = check_acl_permissions(tmp_path, None, probes)

    assert result.ok is True
    assert "no credential files" in result.detail


def test_check_fails_when_the_probe_raises(tmp_path: Path) -> None:
    _seed_files(tmp_path)
    probes = all_pass_probes(acl_owner_only=lambda _path: (_ for _ in ()).throw(RuntimeError("boom")))

    result = check_acl_permissions(tmp_path, None, probes)

    assert result.ok is False
    assert "boom" in result.detail


def test_check_is_registered() -> None:
    assert check_acl_permissions in doctor_module._CHECKS
    assert doctor_module._CRASH_NAMES["check_acl_permissions"] == "acl-permissions"


def test_probe_returns_none_off_windows(tmp_path: Path) -> None:
    (tmp_path / "secrets.json").write_text("x", encoding="utf-8")

    assert doctor_module._probe_acl_owner_only(tmp_path / "secrets.json") is None


def test_probe_returns_none_for_a_missing_file(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setattr(doctor_module.sys, "platform", "win32")

    assert doctor_module._probe_acl_owner_only(tmp_path / "absent") is None


def test_probe_reads_the_windows_dacl(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setattr(doctor_module.sys, "platform", "win32")
    fake = install_fake_win_acl(monkeypatch)
    good = tmp_path / "secrets.json"
    good.write_text("x", encoding="utf-8")
    fake.seed(
        good,
        SecurityInfo(
            owner_sid=fake.sid,
            dacl_protected=True,
            dacl=(DaclEntry(sid=fake.sid, access_mask=win_acl._FILE_ALL_ACCESS, ace_type=ACCESS_ALLOWED_ACE_TYPE),),
        ),
    )
    assert doctor_module._probe_acl_owner_only(good) is True

    widened = tmp_path / "config.env"
    widened.write_text("x", encoding="utf-8")
    fake.seed(widened, SecurityInfo(owner_sid=fake.sid, dacl_protected=False, dacl=None))
    assert doctor_module._probe_acl_owner_only(widened) is False
