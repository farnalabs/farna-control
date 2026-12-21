#!/usr/bin/env python3
"""Entrypoint for the kind failure-injection rehearsal (FAR-3140).

The harness implementation lives in ``scripts/failure_injection_rehearsal.py``
beside the pure verdict logic; this module keeps
``deploy/kind/failure_injection_rehearsal.py`` as the documented and
CI-invoked entrypoint.
"""

from pathlib import Path
from runpy import run_path


def main() -> None:
    """Delegate execution to the harness under ``scripts/``."""
    harness = Path(__file__).resolve().parents[2] / "scripts" / "failure_injection_rehearsal.py"
    run_path(str(harness), run_name="__main__")


if __name__ == "__main__":
    main()
