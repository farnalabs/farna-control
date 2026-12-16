"""Supervised entry point for the SAQ ``runs`` worker (FAR-3115).

The runs worker is launched as ``python -m saq <settings>`` (see the module
docstring in :mod:`farna.core.saq_worker`), so it cannot arm the kernel backstop
at its own entry: SAQ owns ``__main__``. Only the SAQ system worker
(``python -m farna.core.saq_worker``) arms itself today. This module gives the
runs worker the same kernel backstop by running BEFORE SAQ:

* when a parent is DECLARED — the launcher's child shim wrote
  ``FARNA_CONTROL_SUPERVISED_PARENT`` into this process's environment — it calls
  :func:`farna.launcher.parent_liveness.arm_parent_death_signal_or_exit` and then
  replaces its own image with SAQ via ``os.execve``, so the ``PR_SET_PDEATHSIG``
  guard arms on the process that BECOMES the worker (the kernel preserves the
  parent-death signal across a normal ``execve``);
* with no declared parent — a direct launch — it arms nothing and simply execs
  SAQ, so the process is byte-for-byte what it is today.

The exec target is the exact SAQ CLI argv the launcher's child shim passes:
``python -B -m saq <settings>``. The interpreter flags are preserved (``-B``
stops bytecode writes, so the re-exec behaves exactly like the launcher's own
launch and writes nothing to disk). A bare invocation (no arguments) falls back
to :data:`RUNS_SETTINGS_MODULE`, the same settings module the shim passes, so
the two entry paths can never disagree. The launcher builds its shim argv from
that constant (:func:`farna.launcher.entry._add_saq_children`).

Both the launcher child, and every plain container/Fly entry that runs
``python -m saq ...`` directly, keep their current behaviour; only the native
launcher's shim routes the runs worker through here.

Windows has no ``execv*`` image replacement: CPython's ``os.execvpe`` path
crashes with an access violation (``0xC0000005``), so on Windows the wrapper
runs the exact same SAQ argv as a child process via ``subprocess.call`` and
exits with the child's return code. The launcher spawns Windows children
unwrapped (no child shim; see
:func:`farna.launcher.supervisor.child_shim_argv`), and no SAQ worker calls
:func:`farna.launcher.parent_liveness.watch_parent`. Teardown of the process
tree on Windows is owned by the launcher's kill-on-close Job Object; the
wrapper stays alive as the child's parent and forwards its exit code.
"""

from __future__ import annotations

import os
import subprocess
import sys

from farna.launcher import parent_liveness
from farna.launcher.platform import is_windows

__all__ = ["RUNS_SETTINGS_MODULE", "main", "saq_argv"]

#: The SAQ settings module the runs worker runs. The launcher's child shim
#: passes this same value in its argv, so the wrapper's no-argument default
#: mirrors the shim rather than inventing a second source of truth.
RUNS_SETTINGS_MODULE = "farna.core.saq_worker.runs_settings"


def saq_argv(args: list[str], *, executable: str) -> list[str]:
    """Return the ``python -B -m saq ...`` argv this wrapper execs for *args*.

    The interpreter flags are carried through byte-for-byte: ``-B`` (no
    bytecode) matches the argv the launcher launched this wrapper with, so the
    exec'd SAQ process writes nothing to disk. A bare invocation (no arguments)
    falls back to :data:`RUNS_SETTINGS_MODULE` — the exact settings module the
    launcher's shim passes — so the two entry paths cannot drift.
    """
    return [executable, "-B", "-m", "saq", *(args or [RUNS_SETTINGS_MODULE])]


def main(argv: list[str] | None = None) -> None:
    """Arm the declared parent-death signal (if any), then run SAQ unchanged.

    Reads ``FARNA_CONTROL_SUPERVISED_PARENT`` through
    :func:`farna.launcher.parent_liveness.supervised_parent_from_env`, which is
    the one canonical reader of that name. A declared parent arms the kernel
    guard; a direct launch arms nothing and is unchanged.

    On POSIX the wrapper replaces its image with SAQ via ``os.execvpe``. On
    Windows it runs the same argv as a child process and exits with the child's
    return code, because ``os.execv*`` is POSIX-only and CPython's Windows
    ``_execvpe`` crashes with an access violation.
    """
    args = list(sys.argv[1:] if argv is None else argv)
    expected_parent = parent_liveness.supervised_parent_from_env()
    if expected_parent is not None:
        parent_liveness.arm_parent_death_signal_or_exit(expected_parent)
    saq_command = saq_argv(args, executable=sys.executable)
    if is_windows():
        # Windows has no execv*: stay alive as the parent and forward the exit
        # code. Windows children are spawned unwrapped (no child shim), and no
        # SAQ worker calls watch_parent: teardown of the process tree is owned
        # by the launcher's kill-on-close Job Object. Fixed argv, never through
        # a shell.
        rc = subprocess.call(saq_command, env=dict(os.environ))  # noqa: S603
        raise SystemExit(rc)
    # argv is built here and never passed through a shell.
    os.execvpe(sys.executable, saq_command, os.environ)  # noqa: S606


if __name__ == "__main__":
    main()
