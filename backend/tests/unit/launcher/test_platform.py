"""Linux-testable contracts for the native launcher's platform seam."""

from __future__ import annotations

from pathlib import Path

import pytest

import farna.launcher.platform as platform_module


def _linux_data_root(monkeypatch: pytest.MonkeyPatch, root: Path) -> None:
    monkeypatch.setattr(platform_module.sys, "platform", "linux")
    monkeypatch.setenv("XDG_DATA_HOME", str(root))


def test_linux_data_dir_preserves_xdg_contract(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """FAR-3046: a fresh Linux install uses the farna-control root."""
    _linux_data_root(monkeypatch, tmp_path / "xdg")

    assert platform_module.default_data_dir() == tmp_path / "xdg" / "farna-control" / "data"


def test_linux_data_dir_falls_back_to_the_legacy_root_when_only_it_exists(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """FAR-3046: a pre-rename install keeps its data where it is (never moved)."""
    root = tmp_path / "xdg"
    (root / platform_module.LEGACY_LINUX_DATA_DIR_NAME / "data").mkdir(parents=True)
    _linux_data_root(monkeypatch, root)

    assert platform_module.default_data_dir() == root / platform_module.LEGACY_LINUX_DATA_DIR_NAME / "data"


def test_linux_data_dir_prefers_the_new_root_when_it_exists(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    root = tmp_path / "xdg"
    (root / platform_module.LEGACY_LINUX_DATA_DIR_NAME / "data").mkdir(parents=True)
    (root / "farna-control" / "data").mkdir(parents=True)
    _linux_data_root(monkeypatch, root)

    assert platform_module.default_data_dir() == root / "farna-control" / "data"


def test_macos_data_dir_uses_the_farna_control_root(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """FAR-3021: the user-visible macOS data dir is Application Support/Farna Control."""
    monkeypatch.setattr(platform_module.sys, "platform", "darwin")
    monkeypatch.delenv("XDG_DATA_HOME", raising=False)
    monkeypatch.setattr(platform_module.Path, "home", lambda: tmp_path)

    assert platform_module.default_data_dir() == tmp_path / "Library" / "Application Support" / "Farna Control" / "data"


def test_macos_data_dir_honours_xdg_with_the_farna_control_name(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """FAR-3021: the macOS XDG override uses the Farna Control name too."""
    monkeypatch.setattr(platform_module.sys, "platform", "darwin")
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path / "xdg"))

    assert platform_module.default_data_dir() == tmp_path / "xdg" / "farna-control" / "data"


def test_legacy_data_dir_is_under_application_support(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """FAR-3021: the migration source is the pre-rebrand Application Support root."""
    monkeypatch.setattr(platform_module.Path, "home", lambda: tmp_path)

    legacy = platform_module.legacy_data_dir()

    assert legacy.parent.parent == tmp_path / "Library" / "Application Support"
    assert legacy == legacy.parent / "data"


def test_windows_data_dir_is_per_user_under_localappdata(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """FAR-3121: the Windows data dir is per-user under LOCALAPPDATA (ADR 031 D9).

    ``postgres.exe`` refuses to run elevated and a machine-wide ``ProgramData``
    root inherits read for every local user, exposing the runtime credentials,
    so the install is per-user.
    """
    monkeypatch.setattr(platform_module.sys, "platform", "win32")
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path))
    # Prove the per-user branch never reaches for PROGRAMDATA.
    monkeypatch.delenv("PROGRAMDATA", raising=False)

    assert platform_module.default_data_dir() == tmp_path / "Farna Control" / "data"
    assert platform_module.binary_name("postgres") == "postgres.exe"
    assert platform_module.initdb_locale() == "C"
    assert platform_module.supports_posix_file_locking() is False
    assert platform_module.supports_posix_process_groups() is False
    assert platform_module.supports_posix_security_bits() is False


def test_windows_data_dir_fails_closed_when_localappdata_is_missing(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(platform_module.sys, "platform", "win32")
    monkeypatch.delenv("LOCALAPPDATA", raising=False)

    with pytest.raises(platform_module.LauncherPlatformError, match="LOCALAPPDATA"):
        platform_module.default_data_dir()


def test_posix_locale_and_binary_name_remain_unchanged(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(platform_module.sys, "platform", "linux")

    assert platform_module.binary_name("postgres") == "postgres"
    assert platform_module.initdb_locale() == "C.UTF-8"
    assert platform_module.supports_posix_process_groups() is True
    assert platform_module.supports_posix_file_locking() is True


def test_posix_security_bits_require_both_a_posix_os_and_a_non_windows_platform(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The chmod seam is only meaningful on a POSIX OS that is not Windows.

    Both operands are driven through the seam (never the host) so the pair is
    covered on Linux CI and on a Windows developer host alike.
    """
    monkeypatch.setattr(platform_module.os, "name", "posix")
    monkeypatch.setattr(platform_module.sys, "platform", "linux")
    assert platform_module.supports_posix_security_bits() is True

    monkeypatch.setattr(platform_module.sys, "platform", "win32")
    assert platform_module.supports_posix_security_bits() is False
