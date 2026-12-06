"""Signing for the release-evidence manifest (FAR-2936).

Reuses the established Ed25519 machinery the run packs already use
(:func:`farna.core.evidence_pack.signing.sign_manifest` over the shared
:func:`farna.core.evidence_pack.canonical.canonical_json_bytes`). No second
signing scheme: a release manifest and a run pack verify with the same
published key and the same primitives.
"""

from __future__ import annotations

from typing import Any

from farna.core.evidence_pack.signing import public_key_pem_from_private, sign_manifest

__all__ = ["sign_release_manifest"]


def sign_release_manifest(manifest: dict[str, object], private_key_pem: str) -> dict[str, Any]:
    """Sign *manifest* and return the self-describing envelope to export.

    The envelope mirrors a run pack: ``manifest`` + ``signature`` +
    ``verification_key``. An auditor handles both the same way.
    """
    signature = sign_manifest(manifest, private_key_pem)
    return {
        "manifest": manifest,
        "signature": signature,
        "verification_key": {
            "algorithm": "ed25519",
            "public_key_pem": public_key_pem_from_private(private_key_pem),
        },
    }
