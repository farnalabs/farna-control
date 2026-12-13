"""The standalone, dependency-light verifier for Farna Control evidence packs.

This package ships the canonical ``scripts/verify_evidence_pack.py`` verbatim as
:mod:`farna_verifier._verify`; it never imports ``farna`` or any other part of
the platform. Its only runtime dependency is ``cryptography``.
"""

from __future__ import annotations

#: Mirrors the product release version (backend/pyproject.toml). Kept in step by
#: backend/tests/unit/scripts/test_farna_verifier_package_parity.py.
__version__ = "0.4.10"

__all__ = ["__version__"]
