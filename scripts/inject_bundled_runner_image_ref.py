#!/usr/bin/env python3
"""Inject or verify the pinned Bundled Runner image reference (FAR-3045).

The native bundles are built from a Git tag/ref. That checkout does not carry
the ``release-unified.yml`` in-checkout rewrite of ``BUNDLED_RUNNER_IMAGE_REF``,
so the committed all-zero placeholder would otherwise ship inside the macOS app,
the Linux bundle and the Windows bundle (FAR-3047). This helper rewrites a COPY
of ``bundled_runner_template.py`` inside the bundle before packaging (or verifies
the packaged copy), reusing the release gate's validation so the injected value
and the gate can never diverge.

Usage:
    python3 scripts/inject_bundled_runner_image_ref.py --template <path> --image-ref <ref>
    python3 scripts/inject_bundled_runner_image_ref.py --template <path> --check

``--image-ref`` validates then rewrites the assignment. ``--check`` validates the
value already present (the fail-closed gate on a built artifact) and never
writes. The template path is resolved through the sibling gate's permitted-root
check before any read or write, so a traversal or symlink escape is rejected.
Both exits are non-zero on a malformed, placeholder or wrong-repository
reference, and the offending value is named in the failure message.
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

# The repository root must be on sys.path so both this script (run as a file)
# and a test that loads it by SourceFileLoader can import the release gate.
_REPO_ROOT = Path(__file__).resolve().parents[1]
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))

from scripts.check_released_runner_image_ref import (
    extract_image_ref,
    inject_image_ref,
    released_runner_image_ref_error,
    safe_input_path,
)


def check_bundled_template(template_path: Path) -> str:
    """Return the bundled template's reference, or raise ``ValueError``."""
    safe_path = safe_input_path(template_path)
    image_ref = extract_image_ref(safe_path.read_text(encoding="utf-8"))
    error = released_runner_image_ref_error(image_ref)
    if error is not None:
        raise ValueError(error)
    return image_ref


def inject_bundled_template(template_path: Path, image_ref: str) -> str:
    """Rewrite the bundled template's reference and return the value written."""
    safe_path = safe_input_path(template_path)
    source = safe_path.read_text(encoding="utf-8")
    safe_path.write_text(inject_image_ref(source, image_ref), encoding="utf-8")
    return image_ref


def _main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Inject or verify the Bundled Runner image pin in a native bundle.")
    parser.add_argument("--template", required=True, help="Path to the bundled bundled_runner_template.py")
    action = parser.add_mutually_exclusive_group(required=True)
    action.add_argument("--image-ref", help="Validated release pin to inject")
    action.add_argument("--check", action="store_true", help="Verify the template's existing reference; never writes")
    args = parser.parse_args(argv)

    template_path = Path(args.template)
    try:
        if args.check:
            image_ref = check_bundled_template(template_path)
            print(f"inject-bundled-runner-image-ref: OK - bundled reference is {image_ref}", file=sys.stderr)
        else:
            inject_bundled_template(template_path, args.image_ref)
            print(f"inject-bundled-runner-image-ref: injected {args.image_ref}", file=sys.stderr)
    except (OSError, ValueError) as exc:
        print(f"inject-bundled-runner-image-ref: FAILED - {template_path}: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(_main())
