"""Module entry point: ``python3 scripts/scim_conformance``."""

import sys
from pathlib import Path

# Running a package directory (``python3 scripts/scim_conformance``) executes
# this file as a top-level script without package context, so put ``scripts/``
# on the path and import the package by its absolute name. ``python3 -m
# scim_conformance`` from ``scripts/`` takes the same import path and works too.
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from scim_conformance.cli import main

if __name__ == "__main__":
    sys.exit(main())
