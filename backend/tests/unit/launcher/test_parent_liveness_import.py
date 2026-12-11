"""Cross-platform import smoke for the launcher / worker entry modules (FAR-3156).

FAR-3115 evaluated ``signal.SIGKILL`` inside default-argument expressions in
:mod:`farna.launcher.parent_liveness`, which Python evaluates at import. Windows
has no ``signal.SIGKILL``, so the module — and every module that imports it
(``farna.launcher.supervisor``, ``farna.core.saq_worker`` and, through them,
``farna.api.main``) — failed to import on Windows. That meant a Windows
deployment could not start the API app or the SAQ worker, and no Windows agent
could even collect the unit suite.

This module guards the class at two levels, and states plainly what each covers:

* :func:`test_entry_module_imports_without_raising` imports each entry module
  in this process and asserts it does not raise. It is a fast smoke that catches
  an unconditionally broken import (a syntax error, a missing symbol) on ANY
  runner — including a POSIX-only CI runner — but it cannot see a
  Windows-only class, because on POSIX ``signal.SIGKILL`` exists.
* :func:`test_entry_modules_import_when_sigkill_is_absent` DELETES
  ``signal.SIGKILL`` from a fresh interpreter before importing, reproducing the
  Windows condition on Linux and macOS (on Windows the attribute is already
  absent). This is the layer that actually reproduces the FAR-3156 defect on a
  POSIX-only runner, so a regression to import-time ``signal.SIGKILL``
  evaluation fails the build wherever the suite runs.

What these tests do NOT do: they do not exercise the parent-death mechanics
(``prctl``, ``killpg``, ``os.getsid``). Those are POSIX-runtime behaviours
covered by ``test_parent_liveness.py``; this module is only about importability.
"""

from __future__ import annotations

import importlib
import os
import subprocess
import sys
from pathlib import Path

import pytest

#: The entry modules a Windows deployment must be able to import to start: the
#: API app, the SAQ worker, the launcher supervisor and the module FAR-3115 broke.
_ENTRY_MODULES = (
    "farna.launcher.parent_liveness",
    "farna.launcher.supervisor",
    "farna.core.saq_worker",
    "farna.api.main",
)

#: Import the entry modules in a fresh interpreter that has no ``signal.SIGKILL``.
#: Windows never defines it; on POSIX deleting it reproduces the Windows
#: interpreter so the regression is caught on a Linux/macOS runner too.
_IMPORT_WITHOUT_SIGKILL = """
import signal

if hasattr(signal, "SIGKILL"):
    del signal.SIGKILL

import farna.launcher.parent_liveness
import farna.launcher.supervisor
import farna.core.saq_worker
import farna.api.main

print("IMPORTS_OK")
"""


@pytest.mark.parametrize("module_name", _ENTRY_MODULES)
def test_entry_module_imports_without_raising(module_name: str) -> None:
    """Each entry module imports cleanly on THIS platform (unconditional-break smoke)."""
    module = importlib.import_module(module_name)
    assert module is not None


def _source_root() -> Path:
    # backend/tests/unit/launcher/test_parent_liveness_import.py -> backend/src
    return Path(__file__).resolve().parents[3] / "src"


def test_entry_modules_import_when_sigkill_is_absent() -> None:
    """All four entry modules import with ``signal.SIGKILL`` removed (the Windows shape).

    This is the real guard against FAR-3156 recurring: it does not depend on the
    runner lacking ``SIGKILL`` (only Windows does), so a POSIX-only CI runner
    still fails if importing any of these modules evaluates ``signal.SIGKILL`` at
    import time. The child interpreter inherits this process's settings env
    (``DATABASE_URL``/``SECRET_KEY``/``FERNET_KEY`` from the unit conftest) so
    ``farna.api.main`` imports exactly as it does in the suite.
    """
    env = dict(os.environ)
    src = str(_source_root())
    existing = env.get("PYTHONPATH")
    env["PYTHONPATH"] = f"{src}{os.pathsep}{existing}" if existing else src
    result = subprocess.run(  # noqa: S603 — fixed argv, test driver
        [sys.executable, "-c", _IMPORT_WITHOUT_SIGKILL],
        capture_output=True,
        text=True,
        timeout=300,
        check=False,
        env=env,
    )
    assert result.returncode == 0, result.stderr
    assert "IMPORTS_OK" in result.stdout
