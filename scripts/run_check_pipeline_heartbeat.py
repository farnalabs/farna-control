#!/usr/bin/env python3
"""Commit-time gate: a scheduled workflow must be declared in the heartbeat manifest.

Why this exists
---------------
``.github/pipeline-heartbeat.json`` is the declared cadence of every scheduled
workflow, and ``.github/scripts/check_pipeline_heartbeat.py`` fails a run when one
of those pipelines has been silent past its window. That monitor can only watch
what the manifest declares, so a new ``on.schedule:`` workflow that nobody adds
to the manifest is silently unwatched - exactly the blind spot the monitor
exists to close. The defect has already landed twice (``coexistence-rehearsal.yml``
and ``flake-report.yml``), and the only gate was a backend unit test that fires
in CI after the PR is raised.

This wrapper runs the same consistency check at commit time, so the failure is
local and immediate, and it prints the exact JSON entry to paste into the
manifest (window derived from the workflow's cron by the manifest's own
``_window_rule``). No network.

Exit 0 when the manifest matches the schedule tree, 1 when it does not (or when
either artefact cannot be read).
"""

from __future__ import annotations

import os
import sys
from importlib.machinery import SourceFileLoader
from importlib.util import module_from_spec, spec_from_loader
from pathlib import Path
from types import ModuleType

REPO_ROOT = Path(__file__).resolve().parent.parent
_CHECKER_PATH = REPO_ROOT / ".github" / "scripts" / "check_pipeline_heartbeat.py"
_MODULE_NAME = "check_pipeline_heartbeat"


def _load_checker() -> ModuleType:
    """Import ``.github/scripts/check_pipeline_heartbeat.py`` by path.

    Registered in ``sys.modules`` before execution because a ``@dataclass``
    whose annotations are strings resolves its defining module there.
    """
    loader = SourceFileLoader(_MODULE_NAME, str(_CHECKER_PATH))
    module = module_from_spec(spec_from_loader(_MODULE_NAME, loader))
    sys.modules[_MODULE_NAME] = module
    loader.exec_module(module)
    return module


def main() -> int:
    # Pre-commit runs from the repo root; chdir defensively so a manual run from
    # a subdirectory resolves the same tree.
    os.chdir(REPO_ROOT)
    checker = _load_checker()
    try:
        problems = checker.verify_manifest_against_tree(REPO_ROOT)
    except (checker.ManifestError, OSError) as exc:
        print(f"FAILED: pipeline heartbeat manifest could not be checked: {exc}", file=sys.stderr)
        return 1

    if not problems:
        print("Pipeline heartbeat manifest declares every scheduled workflow", file=sys.stderr)
        return 0

    print(
        "FAILED: .github/pipeline-heartbeat.json and the scheduled workflows disagree:",
        file=sys.stderr,
    )
    for problem in problems:
        print(f"\n- {problem}", file=sys.stderr)
    return 1


if __name__ == "__main__":
    sys.exit(main())
