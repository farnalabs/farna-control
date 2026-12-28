"""FAR-3121: the native Windows install is per-user, not machine-wide.

ADR 031 Decision 9 requires a per-user Windows install: ``postgres.exe`` refuses
to run elevated, and a ``ProgramData`` root inherits read for every local user
(POSIX 0600 bits are a no-op on Windows), so a machine-wide shape would expose
the runtime credentials to every account on the box.

These checks pin the two halves of that decision so the admin/ProgramData layout
cannot creep back:

* The Windows installer script must request ``lowest`` privileges, install into
  ``%LOCALAPPDATA%`` and use only per-user folders (no ``commonappdata`` /
  ``autopf`` / ``commondesktop``).
* ``farna.launcher.platform.default_data_dir`` on Windows must resolve under
  ``%LOCALAPPDATA%`` and fail closed when it is absent.
"""

from __future__ import annotations

import re
from pathlib import Path

import pytest

import farna.launcher.platform as platform_module
from farna.launcher.state import DEFAULT_API_PORT

_REPO_ROOT = Path(__file__).resolve().parents[4]
_INSTALLER = _REPO_ROOT / "deploy" / "windows" / "modulo.iss"
_INSTALLER_INFO = _REPO_ROOT / "deploy" / "windows" / "INSTALLER-INFO.txt"

#: Inno Setup constants that make an install machine-wide (all users).
_MACHINE_WIDE_TOKENS = ("commonappdata", "autopf", "commondesktop")


def _kv_section_entries(source: str, section: str) -> list[dict[str, str]]:
    """Return the ``Key: Value; Key: Value`` entries declared in ``[section]``.

    Comment lines (leading ``;``) and blank lines are skipped, so a
    comment-only section parses as an empty list.
    This is distinct from the raw-line ``_section_entries`` helper in
    ``test_windows_installer_service.py``: it folds each ``Key: Value;`` entry
    into a dict keyed by the lowercased key.
    """
    entries: list[dict[str, str]] = []
    in_section = False
    for raw in source.splitlines():
        line = raw.strip()
        if line.startswith("["):
            in_section = line == f"[{section}]"
            continue
        if not in_section:
            continue
        if not line or line.startswith(";"):
            continue
        fields: dict[str, str] = {}
        for part in line.split(";"):
            key, sep, value = part.partition(":")
            if not sep:
                continue
            fields[key.strip().lower()] = value.strip().strip('"')
        if fields:
            entries.append(fields)
    return entries


@pytest.fixture(scope="module")
def installer_source() -> str:
    assert _INSTALLER.is_file(), f"installer script not found at {_INSTALLER}"
    return _INSTALLER.read_text(encoding="utf-8")


def test_installer_requires_lowest_privileges(installer_source: str) -> None:
    # Anchor to the directive line, not a substring: the explanatory comment in
    # [Setup] above the directive mentions ``PrivilegesRequired=lowest`` too, so a
    # plain ``in`` check would still pass after the directive regressed to
    # ``admin``. Mirrors scripts/test-windows-installer.ps1 (the compile proof).
    assert re.search(r"(?m)^PrivilegesRequired=lowest[ \t]*$", installer_source), "the Windows installer source must set the [Setup] directive PrivilegesRequired=lowest on its own line (the inline comment containing the same text does not count)"


def test_installer_cannot_be_overridden_to_all_users(installer_source: str) -> None:
    # An explicit, EMPTY override list keeps the dialog per-user: Inno Setup then
    # offers no way to switch the install to an all-users scope. Assert the value
    # is empty - a prefix-only check would still pass for a value such as
    # ``commandline dialog``, which re-enables all-users escalation.
    assert re.search(r"(?m)^PrivilegesRequiredOverridesAllowed=[ \t]*$", installer_source), "the Windows installer source must leave PrivilegesRequiredOverridesAllowed empty (a non-empty value such as 'commandline dialog' allows all-users escalation)"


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


def test_uninstall_has_no_recursive_delete_of_the_install_root(installer_source: str) -> None:
    # FAR-3121 / ADR 031 Decision 6: uninstall PRESERVES the runtime data
    # directory. Data lives at {app}\data (a child of {app}), so a broad
    # filesandordirs entry on {app} would wipe the database and config.
    entries = _kv_section_entries(installer_source, "UninstallDelete")
    forbidden_names = {"{app}", "{app}\\data"}
    for entry in entries:
        if entry.get("type", "").lower() != "filesandordirs":
            continue
        name = entry.get("name", "").rstrip("\\")
        assert name not in forbidden_names, f"a filesandordirs [UninstallDelete] entry recursively deletes {name!r}, which contains the runtime data directory (ADR 031 Decision 6)"


def test_uninstall_never_names_the_data_directory(installer_source: str) -> None:
    # Even a narrower (files / dirs) delete of the data path would remove the
    # runtime database or config, so no [UninstallDelete] entry may name it.
    entries = _kv_section_entries(installer_source, "UninstallDelete")
    data_path = "{app}\\data"
    for entry in entries:
        name = entry.get("name", "").rstrip("\\")
        assert name != data_path, f"an [UninstallDelete] entry names the runtime data directory {data_path}"
        assert not name.startswith(data_path + "\\"), f"an [UninstallDelete] entry deletes inside the runtime data directory {data_path}: {name}"


def test_uninstall_removes_generated_program_trees_and_lock_file(installer_source: str) -> None:
    # FAR-3452: the runtime generates untracked files inside the installed
    # program trees (.pyc bytecode caches under backend\ and runtime\, plus the
    # launcher's data.lock at the app root), so Inno Setup's normal uninstall
    # leaves the directories non-empty (error 145) unless [UninstallDelete]
    # removes those children explicitly. The data directory under {app}\data is
    # a sibling child of {app} and is never named, so it survives.
    entries = _kv_section_entries(installer_source, "UninstallDelete")
    by_type: dict[str, set[str]] = {}
    for entry in entries:
        entry_type = entry.get("type", "").lower()
        by_type.setdefault(entry_type, set()).add(entry.get("name", ""))

    expected_trees = {
        "{app}\\backend",
        "{app}\\runtime",
        "{app}\\frontend-dist",
        "{app}\\lib",
        "{app}\\share",
        "{app}\\bin",
    }
    assert by_type.get("filesandordirs", set()) == expected_trees
    assert by_type.get("files", set()) == {"{app}\\data.lock"}
    for name in by_type.get("filesandordirs", set()):
        assert name != "{app}"
        assert name != "{app}\\data"


def test_installer_shortcuts_start_the_launcher(installer_source: str) -> None:
    # Clicking the shortcut must pass the `start` argument; with no arguments
    # the CLI prints help and exits, so the installed app never starts.
    entries = {entry.get("name"): entry for entry in _kv_section_entries(installer_source, "Icons")}
    start_menu = entries.get("{group}\\Farna Control")
    desktop = entries.get("{userdesktop}\\Farna Control")
    assert start_menu is not None
    assert desktop is not None
    assert start_menu.get("parameters") == "start"
    assert desktop.get("parameters") == "start"


def test_installer_default_url_matches_the_launcher_api_port(installer_source: str) -> None:
    # The finished page and the post-install entry point must use the port the
    # launcher actually serves on. This couples the installer's compile-time
    # default to DEFAULT_API_PORT so changing one without the other fails.
    expected_url = f"http://127.0.0.1:{DEFAULT_API_PORT}"
    define = f'#define FARNA_CONTROL_URL "{expected_url}"'
    assert define in installer_source
    match = re.search(r'(?m)^\s*#define FARNA_CONTROL_URL "([^"]+)"\s*$', installer_source)
    assert match is not None
    assert match.group(1) == expected_url
    assert "127.0.0.1:8000" not in installer_source


def test_post_install_entry_starts_the_launcher_not_the_url(installer_source: str) -> None:
    # On a fresh install the app is not running yet, so the post-install action
    # must start the launcher rather than opening a dead URL in the browser.
    runs = _kv_section_entries(installer_source, "Run")
    post_install = [entry for entry in runs if "postinstall" in entry.get("flags", "").split()]
    assert len(post_install) == 1
    entry = post_install[0]
    assert entry.get("filename") == "{app}\\bin\\modulo.exe"
    assert entry.get("parameters") == "start"
    for run in runs:
        assert "FARNA_CONTROL_URL" not in run.get("filename", "")


def test_info_file_default_url_matches_the_launcher_api_port() -> None:
    assert _INSTALLER_INFO.is_file()
    info = _INSTALLER_INFO.read_text(encoding="utf-8")
    assert "127.0.0.1:18000" in info
    assert f"127.0.0.1:{DEFAULT_API_PORT}" in info
    assert "127.0.0.1:8000" not in info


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
