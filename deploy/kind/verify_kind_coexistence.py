#!/usr/bin/env python3
"""Entrypoint for the kind coexistence rehearsal (FAR-3150).

The harness implementation lives in ``scripts/verify_kind_coexistence.py``
beside the shared coexistence assertions; this module keeps
``deploy/kind/verify_kind_coexistence.py`` as the documented and CI-invoked
entrypoint.
"""

from pathlib import Path
from runpy import run_path

if __name__ == "__main__":
    _SCRIPT = Path(__file__).resolve().parents[2] / "scripts" / "verify_kind_coexistence.py"
    run_path(str(_SCRIPT), run_name="__main__")
