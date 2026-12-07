"""FAR-3046: the installer's legacy-aware data-dir fallback is exercised, not text-pinned.

``scripts/install.sh`` re-derives the launcher's Linux data dir in shell (it
mirrors ``farna.launcher.platform.default_data_dir``), so the two resolvers can
drift silently. The resolver runs at the top level of the script, before
argument parsing, which lets these tests execute the SHIPPED lines via
``bash -x install.sh --help`` (``--help`` exits before any install work) and
read the resulting ``DATA_DIR`` assignment out of the trace. A fake ``HOME``
seeds (or omits) a legacy ``modulo/data`` directory to pin each branch.
"""

from __future__ import annotations

import os
import platform
import re
import shutil
import subprocess
from pathlib import Path

import pytest

_REPO_ROOT = Path(__file__).resolve().parents[4]
_INSTALL_SH = _REPO_ROOT / "scripts" / "install.sh"

pytestmark = [
    pytest.mark.posix_only,
    pytest.mark.skipif(
        platform.system() != "Linux",
        reason="scripts/install.sh resolves the Linux data dir; on Darwin it refuses in preflight by design",
    ),
]

_DATA_DIR_LINE = re.compile(r"^\+ DATA_DIR=(?P<value>.+)$", re.MULTILINE)


def _bash() -> str:
    resolved = shutil.which("bash")
    assert resolved is not None, "the installer is a bash script; bash must be on PATH to test it"
    return resolved


def _resolved_data_dir(tmp_path: Path, *, legacy: bool, new_root: bool = False, xdg: bool = False) -> str:
    """Run the shipped installer's resolver via ``--help`` and return ``DATA_DIR``.

    *legacy* creates ``<root>/modulo/data``; *new_root* creates
    ``<root>/farna-control/data``; *xdg* puts the root under ``XDG_DATA_HOME``
    instead of the ``HOME`` default.
    """
    home = tmp_path / "home"
    home.mkdir()
    root = (tmp_path / "xdg-data") if xdg else (home / ".local" / "share")
    if legacy:
        (root / "modulo" / "data").mkdir(parents=True)
    if new_root:
        (root / "farna-control" / "data").mkdir(parents=True)

    env = {key: value for key, value in os.environ.items() if key not in {"FARNA_CONTROL_DATA_DIR", "XDG_DATA_HOME"}}
    env["HOME"] = str(home)
    if xdg:
        env["XDG_DATA_HOME"] = str(root)

    result = subprocess.run(  # noqa: S603 - resolved absolute bash and a repo-owned script
        [_bash(), "-x", str(_INSTALL_SH), "--help"],
        capture_output=True,
        text=True,
        env=env,
        timeout=60,
        check=False,
    )
    assert result.returncode == 0, f"install.sh --help exited {result.returncode}\n{result.stderr}"
    matches = _DATA_DIR_LINE.findall(result.stderr)
    assert matches, f"no DATA_DIR assignment in the --help trace\n{result.stderr}"
    return matches[-1].strip().strip('"')


def test_a_legacy_modulo_data_dir_is_kept(tmp_path: Path) -> None:
    """An existing pre-rename data dir keeps being used (nothing is moved)."""
    assert _resolved_data_dir(tmp_path, legacy=True) == str(tmp_path / "home" / ".local" / "share" / "modulo" / "data")


def test_a_fresh_install_uses_the_farna_control_root(tmp_path: Path) -> None:
    """With neither data dir present, a fresh install uses the new root."""
    assert _resolved_data_dir(tmp_path, legacy=False) == str(tmp_path / "home" / ".local" / "share" / "farna-control" / "data")


def test_the_new_root_wins_when_both_exist(tmp_path: Path) -> None:
    """A populated new root settles the cutover even if a legacy dir lingers."""
    assert _resolved_data_dir(tmp_path, legacy=True, new_root=True) == str(tmp_path / "home" / ".local" / "share" / "farna-control" / "data")


def test_the_resolver_honours_xdg_data_home(tmp_path: Path) -> None:
    """The fallback is rooted at XDG_DATA_HOME, not a hard-coded ~/.local/share."""
    assert _resolved_data_dir(tmp_path, legacy=True, xdg=True) == str(tmp_path / "xdg-data" / "modulo" / "data")
