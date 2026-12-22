#!/usr/bin/env python3
"""Entrypoint for the Helm two-runner replica rehearsal."""

from pathlib import Path
from runpy import run_path

if __name__ == "__main__":
    _SCRIPT = Path(__file__).resolve().parents[2] / "scripts" / "verify_helm_runner_replicas.py"
    run_path(str(_SCRIPT), run_name="__main__")
