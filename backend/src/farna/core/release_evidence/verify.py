"""Offline verification of a release-evidence manifest (FAR-2936).

The verifier is given ONLY (a) the exported manifest envelope and (b) the
pre-published Ed25519 public key. With no Farna Control service, no login, no
database and no network it re-serialises the canonical manifest and checks the
signature against the supplied key. A tampered manifest — any field changed
after signing — fails.

It never raises on malformed input: a hostile artefact is ``valid=False`` with
the reason in ``errors``, not a crash.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any

from farna.core.crypto import verify as _ed25519_verify
from farna.core.evidence_pack.canonical import canonical_json_bytes
from farna.core.evidence_pack.signing import key_fingerprint
from farna.core.release_evidence.model import RELEASE_MANIFEST_KIND, RELEASE_MANIFEST_VERSION

__all__ = ["ReleaseManifestVerification", "verify_release_manifest"]

_REQUIRED_FIELDS = (
    "manifest_version",
    "kind",
    "organisation_id",
    "exporter_identity",
    "created_at",
    "release",
    "runs",
    "negative_evidence",
    "signoff",
)


@dataclass(frozen=True)
class ReleaseManifestVerification:
    """The outcome of an offline release-manifest verification."""

    valid: bool
    structure_ok: bool
    authorship_ok: bool
    errors: tuple[str, ...]

    def to_dict(self) -> dict[str, Any]:
        return {
            "valid": self.valid,
            "structure_ok": self.structure_ok,
            "authorship_ok": self.authorship_ok,
            "errors": list(self.errors),
        }


def _structure_errors(manifest: Mapping[str, Any]) -> list[str]:
    errors = [f"manifest is missing required field {field!r}" for field in _REQUIRED_FIELDS if field not in manifest]
    if manifest.get("kind") != RELEASE_MANIFEST_KIND:
        errors.append(f"manifest 'kind' must be {RELEASE_MANIFEST_KIND!r}")
    if manifest.get("manifest_version") != RELEASE_MANIFEST_VERSION:
        errors.append(f"manifest 'manifest_version' must be {RELEASE_MANIFEST_VERSION!r}")
    if not isinstance(manifest.get("release"), Mapping):
        errors.append("manifest 'release' must be an object")
    if not isinstance(manifest.get("runs"), list):
        errors.append("manifest 'runs' must be a list")
    if not isinstance(manifest.get("negative_evidence"), Mapping):
        errors.append("manifest 'negative_evidence' must be an object")
    if not isinstance(manifest.get("signoff"), Mapping):
        errors.append("manifest 'signoff' must be an object")
    return errors


def _check_authorship(manifest: Mapping[str, Any], signature: Mapping[str, Any], public_key_pem: str, errors: list[str]) -> bool:
    if signature.get("algorithm") != "ed25519":
        errors.append("signature block does not declare the ed25519 algorithm")
        return False
    value = signature.get("value")
    if not isinstance(value, str) or not value:
        errors.append("signature block carries no signature value")
        return False
    try:
        payload = canonical_json_bytes(manifest)
    except (TypeError, ValueError) as exc:
        errors.append(f"manifest cannot be canonicalised for verification: {exc}")
        return False
    if not _ed25519_verify(public_key_pem, payload, value):
        errors.append("manifest signature did not verify under the supplied public key")
        return False
    return True


def _check_embedded_key(envelope: Mapping[str, Any], public_key_pem: str, errors: list[str]) -> None:
    embedded = envelope.get("verification_key")
    if not isinstance(embedded, Mapping):
        return
    embedded_pem = embedded.get("public_key_pem")
    if not isinstance(embedded_pem, str) or not embedded_pem:
        return
    try:
        same = key_fingerprint(embedded_pem) == key_fingerprint(public_key_pem)
    except (TypeError, ValueError) as exc:
        errors.append(f"embedded verification key is not a usable PEM public key: {exc}")
        return
    if not same:
        errors.append("the artefact's embedded verification key is not the key supplied for verification")


def verify_release_manifest(envelope: Mapping[str, Any], *, public_key_pem: str) -> ReleaseManifestVerification:
    """Verify a release-evidence envelope against a pre-published public key.

    *envelope* is the exported object (``manifest`` + ``signature`` +
    ``verification_key``). Never raises.
    """
    errors: list[str] = []
    manifest = envelope.get("manifest")
    signature = envelope.get("signature")
    if not isinstance(manifest, Mapping) or not isinstance(signature, Mapping):
        return ReleaseManifestVerification(
            valid=False,
            structure_ok=False,
            authorship_ok=False,
            errors=("manifest envelope is missing a manifest or signature section",),
        )

    structure_errors = _structure_errors(manifest)
    errors.extend(structure_errors)
    structure_ok = not structure_errors
    authorship_ok = _check_authorship(manifest, signature, public_key_pem, errors)
    _check_embedded_key(envelope, public_key_pem, errors)

    valid = structure_ok and authorship_ok and not errors
    return ReleaseManifestVerification(
        valid=valid,
        structure_ok=structure_ok,
        authorship_ok=authorship_ok,
        errors=tuple(errors),
    )
