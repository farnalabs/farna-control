"""Control-plane policy authoring for the policy decision point.

The policy decision point owns policy authoring as well as decisions and
evidence. Authoring produces an immutable policy bundle whose canonical digest
is computed over the bundle body and baked into the artefact the thin policy
enforcement point consumes read-only.
"""

from __future__ import annotations

import json
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Any

from farna.core.policy_bundle import POLICY_BUNDLE_SCHEMA, PolicyRule, compute_policy_bundle_digest


class PolicyBundleAuthoringError(ValueError):
    """Raised when a policy bundle being authored is not valid."""


@dataclass(frozen=True, slots=True)
class PolicyBundle:
    """An authored, immutable policy bundle owned by the control plane."""

    bundle_id: str
    version: str
    rules: tuple[PolicyRule, ...]

    def __post_init__(self) -> None:
        if not isinstance(self.bundle_id, str) or not self.bundle_id.strip():
            raise PolicyBundleAuthoringError("policy bundle bundle_id must not be empty")
        if not isinstance(self.version, str) or not self.version.strip():
            raise PolicyBundleAuthoringError("policy bundle version must not be empty")
        if not isinstance(self.rules, tuple):
            raise PolicyBundleAuthoringError("policy bundle rules must be a tuple of PolicyRule instances")
        seen_ids: set[str] = set()
        for rule in self.rules:
            if not isinstance(rule, PolicyRule):
                raise PolicyBundleAuthoringError("policy bundle rules must be PolicyRule instances")
            if rule.rule_id in seen_ids:
                raise PolicyBundleAuthoringError(f"duplicate policy rule id {rule.rule_id!r} in bundle {self.bundle_id!r}")
            seen_ids.add(rule.rule_id)

    @property
    def digest(self) -> str:
        """Return the canonical SHA-256 digest of this authored bundle."""
        return compute_policy_bundle_digest(bundle_id=self.bundle_id, version=self.version, rules=self.rules)

    def to_baked_bytes(self) -> bytes:
        """Serialise this bundle into a self-verifying baked artefact."""
        payload: dict[str, Any] = {
            "bundle_id": self.bundle_id,
            "digest": self.digest,
            "rules": [rule.canonical_dict() for rule in self.rules],
            "schema": POLICY_BUNDLE_SCHEMA,
            "version": self.version,
        }
        return json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=True).encode("utf-8")


def author_policy_bundle(*, bundle_id: str, version: str, rules: Sequence[PolicyRule]) -> PolicyBundle:
    """Author an immutable policy bundle in the control plane."""
    normalised_rules = tuple(rules)
    for rule in normalised_rules:
        if not isinstance(rule, PolicyRule):
            raise PolicyBundleAuthoringError("policy bundle rules must be PolicyRule instances")
    return PolicyBundle(bundle_id=bundle_id, version=version, rules=normalised_rules)


def bake_policy_bundle(bundle: PolicyBundle) -> bytes:
    """Serialise an authored policy bundle into its read-only baked artefact."""
    return bundle.to_baked_bytes()


__all__ = ["PolicyBundle", "PolicyBundleAuthoringError", "author_policy_bundle", "bake_policy_bundle"]
