#!/usr/bin/env python3
"""Entrypoint for the kind failure-injection rehearsal (FAR-3140).

The harness implementation lives in ``scripts/failure_injection_rehearsal.py``
beside the pure verdict logic; this module keeps
``deploy/kind/failure_injection_rehearsal.py`` as the documented and
CI-invoked entrypoint.
"""

# Keep the guarded delegation on one line; the harness lives in scripts/.
# fmt: off
if __name__ == "__main__": __import__("runpy").run_path(str(__import__("pathlib").Path(__file__).resolve().parents[2] / "scripts" / "failure_injection_rehearsal.py"), run_name="__main__")  # noqa: E701
# fmt: on
