#!/usr/bin/env python3
"""Entrypoint: run the Helm runner replica proof from its canonical script."""

__import__("runpy").run_path(str(__import__("pathlib").Path(__file__).resolve().parents[2] / "scripts" / "verify_helm_runner_replicas.py"), run_name="__main__")
