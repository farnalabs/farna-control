"""FAR-3121: the native Windows install is per-user, not machine-wide.

ADR 031 Decision 9 requires a per-user Windows install: ``postgres.exe`` refuses
to run elevated, and a ``ProgramData`` root inherits read for every local user
(POSIX 0600 bits are a no-op on Windows), so a machine-wide shape would expose
the runtime credentials to every account on the box.

These checks pin the two halves of that decision so the admin/ProgramData layout
cannot creep back:

* ``deploy/windows/modulo.iss`` must request ``lowest`` privileges, install into
  ``%LOCALAPPDATA%`` and use only per-user folders (no ``commonappdata`` /
  ``autopf`` / ``commondesktop``).
* ``farna.launcher.platform.default_data_dir`` on Windows must resolve under
  ``%LOCALAPPDATA%`` and fail closed when it is absent.
"""

from __future__ import annotations

from pathlib import Path

import pytest

import farna.launcher.platform as platform_module

_REPO_ROOT = Path(__file__).resolve().parents[4]
_INSTALLER = _REPO_ROOT / "deploy" / "windows" / "modulo.iss"

#: Inno Setup constants that make an install machine-wide (all users).
_MACHINE_WIDE_TOKENS = ("commonappdata", "autopf", "commondesktop")


@pytest.fixture(scope="module")
def installer_source() -> str:
    assert _INSTALLER.is_file(), f"installer script not found at {_INSTALLER}"
    return _INSTALLER.read_text(encoding="utf-8")


def test_installer_requires_lowest_privileges(installer_source: str) -> None:
    assert "PrivilegesRequired=lowest" in installer_source


def test_installer_cannot_be_overridden_to_all_users(installer_source: str) -> None:
    # An explicit, empty override list keeps the dialog per-user: Inno Setup then
    # offers no way to switch the install to an all-users scope.
    assert "PrivilegesRequiredOverridesAllowed=" in installer_source


def test_installer_installs_into_localappdata(installer_source: str) -> None:
    assert "DefaultDirName={localappdata}\\Farna Control" in installer_source


@pytest.mark.parametrize("forbidden", _MACHINE_WIDE_TOKENS)
def test_installer_uses_no_machine_wide_folder(installer_source: str, forbidden: str) -> None:
    assert forbidden not in installer_source


def test_installer_uses_the_per_user_desktop(installer_source: str) -> None:
    assert "{userdesktop}" in installer_source


def test_analytics_config_is_written_under_localappdata(installer_source: str) -> None:
    # The launcher reads config.env from <data dir>, and the data dir is
    # %LOCALAPPDATA%\Farna Control\data on Windows (FAR-3121). The installer's
    # analytics opt-in must write to that same per-user path.
    config_fragment = "ExpandConstant('{localappdata}') + '\\' + DATA_DIR_NAME + ANALYTICS_DATA_SUBDIR"
    assert config_fragment in installer_source


def test_windows_data_dir_is_under_localappdata(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setattr(platform_module.sys, "platform", "win32")
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path / "localappdata"))
    # PROGRAMDATA must not be consulted any more; delete it to prove the per-user
    # branch never reaches for it.
    monkeypatch.delenv("PROGRAMDATA", raising=False)

    resolved = platform_module.default_data_dir()

    assert resolved == tmp_path / "localappdata" / "Farna Control" / "data"


def test_windows_data_dir_fails_closed_without_localappdata(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(platform_module.sys, "platform", "win32")
    monkeypatch.delenv("LOCALAPPDATA", raising=False)
    monkeypatch.delenv("PROGRAMDATA", raising=False)

    with pytest.raises(platform_module.LauncherPlatformError, match="LOCALAPPDATA"):
        platform_module.default_data_dir()
