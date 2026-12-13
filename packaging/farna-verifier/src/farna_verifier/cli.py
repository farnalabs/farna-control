"""Console entry point for the ``farna-verifier`` distribution.

The argument parsing, the verification itself and the outcome/exit-code
contract all live in the shipped canonical module
(:mod:`farna_verifier._verify`, a byte-for-byte copy of
``scripts/verify_evidence_pack.py``). This module only delegates, so the
installed command and the standalone script cannot diverge.
"""

from __future__ import annotations

from collections.abc import Sequence

from farna_verifier._verify import main as _verify_main


def main(argv: Sequence[str] | None = None) -> int:
    """Run the verifier and return its outcome exit code verbatim."""
    return _verify_main(argv)


__all__ = ["main"]
