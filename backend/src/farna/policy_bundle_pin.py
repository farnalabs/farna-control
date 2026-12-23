"""Neutral policy bundle pin contract shared by core and the run snapshot.

The control-plane floor policy bundle identity, version and canonical digest
are pinned as a small dependency-free leaf so the run binding snapshot builder
and the policy bundle contract can share one definition without the DB layer
importing ``farna.core``.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any, Final

POLICY_BUNDLE_PIN_SCHEMA: Final[str] = "farna.policy_bundle_pin.v1"
POLICY_BUNDLE_READ_ONLY_ARTEFACTS: Final[tuple[str, ...]] = ("baked", "read_only")

CONTROL_PLANE_POLICY_BUNDLE_ID: Final[str] = "farna-control-floor"
CONTROL_PLANE_POLICY_BUNDLE_VERSION: Final[str] = "2026.12.1"
CONTROL_PLANE_POLICY_BUNDLE_DIGEST: Final[str] = "dbde40bba3e263ea85db8f1590a44e88070372d2a4082522c8d001bedef97d84"
BAKED_CONTROL_PLANE_POLICY_BUNDLE: Final[bytes] = (
    b'{"bundle_id":"farna-control-floor","digest":"dbde40bba3e263ea85db8f1590a44e88070372d2a4082522c8d001bedef97d84",'
    b'"rules":[{"action":"sandbox.dispatch","description":"Allow a governed run to dispatch sandbox work under the control-plane floor policy.","effect":"allow","rule_id":"allow-sandbox-dispatch"}],'
    b'"schema":"farna.policy_bundle.v1","version":"2026.12.1"}'
)

_HEX_DIGITS: Final[str] = "0123456789abcdef"


class PolicyBundlePinError(ValueError):
    """Base error for an invalid or mutable policy bundle pin."""


class PolicyBundlePinFormatError(PolicyBundlePinError):
    """Raised when a recorded policy bundle pin is malformed."""


class PolicyBundleNotReadOnlyError(PolicyBundlePinError):
    """Raised when a policy bundle attempt names a mutable or unbaked artefact."""


@dataclass(frozen=True, slots=True)
class PolicyBundlePin:
    """The read-only pin of the policy bundle consumed by the enforcement point."""

    bundle_id: str
    version: str
    digest: str
    artefact: str = "baked"
    read_only: bool = True

    def __post_init__(self) -> None:
        if not isinstance(self.bundle_id, str) or not self.bundle_id.strip():
            raise PolicyBundlePinFormatError("policy bundle pin bundle_id must be a non-empty string")
        if not isinstance(self.version, str) or not self.version.strip():
            raise PolicyBundlePinFormatError("policy bundle pin version must be a non-empty string")
        if not isinstance(self.digest, str) or len(self.digest) != 64 or any(char not in _HEX_DIGITS for char in self.digest):
            raise PolicyBundlePinFormatError("policy bundle pin digest must be a lowercase SHA-256 hex digest")
        if self.artefact not in POLICY_BUNDLE_READ_ONLY_ARTEFACTS:
            raise PolicyBundleNotReadOnlyError(f"policy bundle artefact {self.artefact!r} is not a read-only or baked artefact")
        if self.read_only is not True:
            raise PolicyBundleNotReadOnlyError("policy bundle pin must declare a read-only or baked bundle")

    @property
    def adapter_digest(self) -> str:
        """Return the bundle digest in the snapshot adapter digest form."""
        return f"sha256:{self.digest}"

    def to_dict(self) -> dict[str, Any]:
        """Return the canonical JSON-ready pin recorded in the run snapshot."""
        return {
            "bundle_id": self.bundle_id,
            "version": self.version,
            "digest": self.digest,
            "artefact": self.artefact,
            "read_only": self.read_only,
        }

    @classmethod
    def from_dict(cls, payload: Mapping[str, Any]) -> PolicyBundlePin:
        """Parse a recorded snapshot pin, failing closed on a mutable or malformed pin."""
        if not isinstance(payload, Mapping):
            raise PolicyBundlePinFormatError("policy bundle pin must be a mapping")
        raw_bundle_id = payload.get("bundle_id")
        raw_version = payload.get("version")
        raw_digest = payload.get("digest")
        raw_artefact = payload.get("artefact", "baked")
        if not isinstance(raw_bundle_id, str) or not isinstance(raw_version, str) or not isinstance(raw_digest, str) or not isinstance(raw_artefact, str):
            raise PolicyBundlePinFormatError("policy bundle pin fields must be strings")
        return cls(
            bundle_id=raw_bundle_id,
            version=raw_version,
            digest=raw_digest,
            artefact=raw_artefact,
            read_only=payload.get("read_only") is True,
        )


def control_plane_policy_bundle_pin() -> PolicyBundlePin:
    """Return the read-only pin of the baked control-plane floor policy bundle."""
    return PolicyBundlePin(
        bundle_id=CONTROL_PLANE_POLICY_BUNDLE_ID,
        version=CONTROL_PLANE_POLICY_BUNDLE_VERSION,
        digest=CONTROL_PLANE_POLICY_BUNDLE_DIGEST,
    )


__all__ = [
    "BAKED_CONTROL_PLANE_POLICY_BUNDLE",
    "CONTROL_PLANE_POLICY_BUNDLE_DIGEST",
    "CONTROL_PLANE_POLICY_BUNDLE_ID",
    "CONTROL_PLANE_POLICY_BUNDLE_VERSION",
    "POLICY_BUNDLE_PIN_SCHEMA",
    "POLICY_BUNDLE_READ_ONLY_ARTEFACTS",
    "PolicyBundleNotReadOnlyError",
    "PolicyBundlePin",
    "PolicyBundlePinError",
    "PolicyBundlePinFormatError",
    "control_plane_policy_bundle_pin",
]
