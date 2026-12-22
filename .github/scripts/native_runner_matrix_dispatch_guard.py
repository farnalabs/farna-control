#!/usr/bin/env python3
"""Reject a native-runner-matrix workflow_dispatch from a non-main ref (FAR-3494).

``native-runner-matrix.yml`` builds the bundle it proves through a reusable
workflow that receives ``BUNDLE_MANIFEST_SIGNING_KEY`` and the callee's write
and attestation permissions. The ``bundle`` job is therefore deliberately gated
to ``refs/heads/main``. A manual ``workflow_dispatch`` from any other ref skips
the ``bundle`` job and the ``native-runner-matrix`` job that needs it, so the
run would conclude SUCCESS having proved nothing - the FAR-2152 class of a
green run that did no work.

The workflow runs this guard as a standalone first job on a manual dispatch. It
exits 1 with an ``::error::`` naming the required ref when the dispatch ref is
not ``refs/heads/main`` (the dispatch then concludes failed, not green) and
exits 0 on a main dispatch. Push and schedule runs are untouched.

The ref is read from the environment (``DISPATCH_REF``) so the workflow step
maps ``github.ref`` without interpolating it into a shell command.

Unit test: backend/tests/unit/scripts/test_native_runner_matrix_dispatch_guard.py.
"""

from __future__ import annotations

import os
import sys

#: The only ref the signing-key-bearing bundle job may run from.
MAIN_REF = "refs/heads/main"


def dispatch_error(dispatch_ref: str | None) -> str | None:
    """Return the rejection message for a non-main dispatch ref, else ``None``."""
    if (dispatch_ref or "").strip() == MAIN_REF:
        return None
    return f"a manual dispatch must run from {MAIN_REF} (got {dispatch_ref or '<unset>'!r}). The bundle job receives the manifest signing key and is gated to main, so a dispatch from another ref would skip the bundle and matrix jobs and report success having proved nothing."


def main() -> int:
    dispatch_ref = os.environ.get("DISPATCH_REF")
    error = dispatch_error(dispatch_ref)
    if error is not None:
        print(f"::error::{error}")
        return 1
    print(f"dispatch ref accepted: {dispatch_ref}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
