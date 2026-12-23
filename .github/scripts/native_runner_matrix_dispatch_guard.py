#!/usr/bin/env python3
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
