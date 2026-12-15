"""The standalone, dependency-light verifier for Farna Control evidence packs.

This package ships the canonical ``scripts/verify_evidence_pack.py`` verbatim as
:mod:`farna_verifier._verify`; it never imports ``farna`` or any other part of
the platform. Its only runtime dependency is ``cryptography``.
"""

from __future__ import annotations

#: Mirrors the verifier's own TOOL_VERSION (scripts/verify_evidence_pack.py), not
#: the product release version. Kept in step by
#: backend/tests/unit/scripts/test_farna_verifier_package_parity.py.
__version__ = "1.1.1"

__all__ = ["__version__"]
