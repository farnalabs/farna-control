#!/usr/bin/env python3
"""Generate and drift-check the Components inventory from the version manifest.

The Components page inventory is not hand-maintained. It is rendered from the
pinned version manifest
(``backend/src/farna/version_manifest/manifest.yaml``) into
``backend/src/farna/components_inventory.json`` and served read-only at
``GET /api/v1/components``.

Usage::

    python scripts/generate_components_inventory.py            # drift check
    python scripts/generate_components_inventory.py --write    # regenerate

The check exits 0 only when the committed inventory artifact equals a fresh
render of the manifest. A hand-edited artifact, a missing artifact, a malformed
manifest or an invalid capability delta fails closed with exit 1.
"""

from __future__ import annotations

import argparse
import sys
from collections.abc import Sequence
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
BACKEND_SRC = REPO_ROOT / "backend" / "src"
if str(BACKEND_SRC) not in sys.path:
    sys.path.insert(0, str(BACKEND_SRC))

from farna.components_inventory import (
    ComponentsInventoryError,
    inventory_path,
    inventory_problems,
    write_components_inventory,
)
from farna.version_manifest import VersionManifest, VersionManifestError, load_manifest, load_manifest_file

DEFAULT_INVENTORY_PATH = inventory_path()


def _load_manifest(manifest_path: Path | None) -> VersionManifest:
    if manifest_path is None:
        return load_manifest()
    return load_manifest_file(manifest_path)


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Generate and drift-check the components inventory derived from the version manifest.")
    parser.add_argument("--write", action="store_true", help="Rewrite the committed components inventory artifact instead of checking it.")
    parser.add_argument("--manifest", type=Path, default=None, help="Manifest path; defaults to the packaged manifest.")
    parser.add_argument("--inventory", type=Path, default=DEFAULT_INVENTORY_PATH, help="Inventory artifact path to check or write.")
    args = parser.parse_args(argv)

    try:
        manifest = _load_manifest(args.manifest)
    except VersionManifestError as exc:
        print(f"FAILED: version manifest is invalid: {exc}", file=sys.stderr)
        return 1

    if args.write:
        try:
            write_components_inventory(args.inventory, manifest)
        except ComponentsInventoryError as exc:
            print(f"FAILED: {exc}", file=sys.stderr)
            return 1
        print(f"Regenerated components inventory in {args.inventory}", file=sys.stderr)
        return 0

    try:
        committed_text = args.inventory.read_text(encoding="utf-8")
    except OSError as exc:
        print(f"FAILED: cannot read components inventory {args.inventory}: {exc}", file=sys.stderr)
        return 1
    try:
        problems = inventory_problems(committed_text, manifest)
    except ComponentsInventoryError as exc:
        print(f"FAILED: {exc}", file=sys.stderr)
        return 1
    if problems:
        for problem in problems:
            print(f"FAILED: {problem}", file=sys.stderr)
        return 1
    print("Components inventory is current", file=sys.stderr)
    return 0


if __name__ == "__main__":
    sys.exit(main())
