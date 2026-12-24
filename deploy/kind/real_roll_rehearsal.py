#!/usr/bin/env python3
"""Entrypoint for the real-image Helm rolling-roll rehearsal (FAR-3339).

The harness implementation lives in ``scripts/real_roll_rehearsal.py``; this
module keeps ``deploy/kind/real_roll_rehearsal.py`` as the documented and
CI-invoked entrypoint.
"""

# Keep the guarded delegation on one line; the harness lives in scripts/.
# fmt: off
if __name__ == "__main__": __import__("runpy").run_path(str(__import__("pathlib").Path(__file__).resolve().parents[2] / "scripts" / "real_roll_rehearsal.py"), run_name="__main__")  # noqa: E701
# fmt: on
