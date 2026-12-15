#!/usr/bin/env python3
"""Copy the canonical evidence-pack verifier into this distribution, byte for byte.

``scripts/verify_evidence_pack.py`` is the one implementation of the offline
verifier. This package must never carry a hand-edited copy of it, so the shipped
module (``src/farna_verifier/_verify.py``) is produced only by this script.

Run it from anywhere::

    python packaging/farna-verifier/sync_verify_script.py

``backend/tests/unit/scripts/test_farna_verifier_package_parity.py`` compares the
two files byte for byte and fails when they drift.
"""

from __future__ import annotations

import hashlib
import sys
from pathlib import Path

PACKAGE_ROOT = Path(__file__).resolve().parent
REPO_ROOT = PACKAGE_ROOT.parents[1]
SOURCE = REPO_ROOT / "scripts" / "verify_evidence_pack.py"
DESTINATION = PACKAGE_ROOT / "src" / "farna_verifier" / "_verify.py"


def main() -> int:
    """Copy *SOURCE* over *DESTINATION* and report both digests."""
    data = SOURCE.read_bytes()
    DESTINATION.parent.mkdir(parents=True, exist_ok=True)
    DESTINATION.write_bytes(data)
    digest = hashlib.sha256(data).hexdigest()
    sys.stdout.write(f"copied {SOURCE.relative_to(REPO_ROOT)} -> {DESTINATION.relative_to(REPO_ROOT)}\n")
    sys.stdout.write(f"sha256 {digest} ({len(data)} bytes)\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
