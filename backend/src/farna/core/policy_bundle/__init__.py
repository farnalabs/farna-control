"""Read-only policy bundle contract shared by the policy decision point and enforcement point.

The policy decision point in the control plane authors policy bundles, owns
policy decisions and records their evidence. The thin policy enforcement point
in the runtime or runner consumes a read-only or baked bundle produced by the
control plane and may only read its identity, version, digest and rules.
"""

from __future__ import annotations

import hashlib
import hmac
import json
from dataclasses import dataclass
from enum import StrEnum
from pathlib import Path
from typing import Any, Final

from farna.policy_bundle_pin import (
    BAKED_CONTROL_PLANE_POLICY_BUNDLE,
    CONTROL_PLANE_POLICY_BUNDLE_DIGEST,
    CONTROL_PLANE_POLICY_BUNDLE_ID,
    CONTROL_PLANE_POLICY_BUNDLE_VERSION,
    POLICY_BUNDLE_PIN_SCHEMA,
    POLICY_BUNDLE_READ_ONLY_ARTEFACTS,
    PolicyBundleNotReadOnlyError,
    PolicyBundlePin,
    PolicyBundlePinError,
    PolicyBundlePinFormatError,
    control_plane_policy_bundle_pin,
)

POLICY_BUNDLE_SCHEMA: Final[str] = "farna.policy_bundle.v1"

#: The control-plane floor policy bundle identity, version, dispatch action and
#: read-only baked artefact shared by the policy decision point and the runner
#: enforcement point. The control plane authors the bundle through
#: ``farna.core.policy_decision.control_plane.control_plane_policy_bundle`` and a
#: unit test pins its baked bytes to ``BAKED_CONTROL_PLANE_POLICY_BUNDLE`` so
#: the shipped read-only artefact can never drift from the authored rules.
CONTROL_PLANE_DISPATCH_ACTION: Final[str] = "sandbox.dispatch"
CONTROL_PLANE_POLICY_RULE_ID: Final[str] = "allow-sandbox-dispatch"
CONTROL_PLANE_POLICY_RULE_DESCRIPTION: Final[str] = "Allow a governed run to dispatch sandbox work under the control-plane floor policy."


def policy_subject_for_run(run_id: object) -> str:
    """Return the stable policy-decision subject for a run."""
    return f"run:{run_id}"


class PolicyBundleError(ValueError):
    """Base error for a policy bundle that cannot be trusted or read."""


class PolicyBundleFormatError(PolicyBundleError):
    """Raised when a policy bundle document does not match the bundle schema."""


class PolicyBundleDigestMismatchError(PolicyBundleError):
    """Raised when a policy bundle's canonical digest does not match its pin."""


class PolicyOutcome(StrEnum):
    """The outcome vocabulary a policy decision resolves to."""

    ALLOW = "allow"
    DENY = "deny"


@dataclass(frozen=True, slots=True)
class PolicyRule:
    """One deterministic rule carried by a policy bundle."""

    rule_id: str
    action: str
    effect: PolicyOutcome
    description: str = ""

    def __post_init__(self) -> None:
        _require_non_empty(self.rule_id, "rule_id")
        _require_non_empty(self.action, "action")
        if not isinstance(self.effect, PolicyOutcome):
            raise PolicyBundleFormatError(f"policy rule {self.rule_id!r} effect must be a PolicyOutcome")

    def canonical_dict(self) -> dict[str, str]:
        """Return the canonical JSON-ready shape of this rule."""
        return {
            "action": self.action,
            "description": self.description,
            "effect": self.effect.value,
            "rule_id": self.rule_id,
        }


@dataclass(frozen=True, slots=True)
class BakedPolicyBundle:
    """An immutable, self-verifying policy bundle loaded from a baked artefact."""

    bundle_id: str
    version: str
    digest: str
    rules: tuple[PolicyRule, ...]

    def __post_init__(self) -> None:
        _require_non_empty(self.bundle_id, "bundle_id")
        _require_non_empty(self.version, "version")
        _require_non_empty(self.digest, "digest")
        if not isinstance(self.rules, tuple):
            raise PolicyBundleFormatError("baked policy bundle rules must be a tuple")
        seen_ids: set[str] = set()
        for rule in self.rules:
            if not isinstance(rule, PolicyRule):
                raise PolicyBundleFormatError("baked policy bundle rules must be PolicyRule instances")
            if rule.rule_id in seen_ids:
                raise PolicyBundleFormatError(f"duplicate policy rule id {rule.rule_id!r} in policy bundle")
            seen_ids.add(rule.rule_id)
        computed = compute_policy_bundle_digest(bundle_id=self.bundle_id, version=self.version, rules=self.rules)
        if not hmac.compare_digest(self.digest, computed):
            raise PolicyBundleDigestMismatchError(f"baked policy bundle digest {self.digest!r} does not match computed digest {computed!r}")


def compute_policy_bundle_digest(
    *,
    bundle_id: str,
    version: str,
    rules: tuple[PolicyRule, ...],
) -> str:
    """Return the canonical SHA-256 digest of a policy bundle body."""
    body = {
        "bundle_id": bundle_id,
        "rules": [rule.canonical_dict() for rule in rules],
        "schema": POLICY_BUNDLE_SCHEMA,
        "version": version,
    }
    canonical = json.dumps(body, sort_keys=True, separators=(",", ":"), ensure_ascii=True).encode("utf-8")
    return hashlib.sha256(canonical).hexdigest()


def load_baked_bundle(path: str | Path, *, expected_digest: str | None = None) -> BakedPolicyBundle:
    """Read a baked policy bundle from disk and verify its canonical digest."""
    bundle_path = Path(path)
    try:
        raw = bundle_path.read_bytes()
    except OSError as exc:
        raise PolicyBundleFormatError(f"cannot read baked policy bundle at {bundle_path}: {exc}") from exc
    return parse_baked_bundle(raw, expected_digest=expected_digest)


def parse_baked_bundle(raw: bytes, *, expected_digest: str | None = None) -> BakedPolicyBundle:
    """Parse baked policy bundle bytes, failing closed on schema or digest mismatch."""
    try:
        document = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise PolicyBundleFormatError(f"baked policy bundle is not valid UTF-8 JSON: {exc}") from exc
    if not isinstance(document, dict):
        raise PolicyBundleFormatError("baked policy bundle must be a JSON object")
    schema = document.get("schema")
    if schema != POLICY_BUNDLE_SCHEMA:
        raise PolicyBundleFormatError(f"unsupported policy bundle schema {schema!r}; expected {POLICY_BUNDLE_SCHEMA!r}")
    bundle_id = _required_string(document, "bundle_id")
    version = _required_string(document, "version")
    declared_digest = _required_string(document, "digest")
    rules = _parse_rules(document.get("rules"))
    computed = compute_policy_bundle_digest(bundle_id=bundle_id, version=version, rules=rules)
    if not hmac.compare_digest(declared_digest, computed):
        raise PolicyBundleDigestMismatchError(f"baked policy bundle declared digest {declared_digest!r} does not match computed digest {computed!r}")
    if expected_digest is not None and not hmac.compare_digest(expected_digest, computed):
        raise PolicyBundleDigestMismatchError(f"baked policy bundle digest {computed!r} does not match expected digest {expected_digest!r}")
    return BakedPolicyBundle(bundle_id=bundle_id, version=version, digest=computed, rules=rules)


def _require_non_empty(value: object, field_name: str) -> None:
    if not isinstance(value, str) or not value.strip():
        raise PolicyBundleFormatError(f"policy bundle {field_name} must be a non-empty string")


def _required_string(document: dict[str, Any], key: str) -> str:
    value = document.get(key)
    if not isinstance(value, str) or not value.strip():
        raise PolicyBundleFormatError(f"policy bundle field {key!r} must be a non-empty string")
    return value


def _parse_rules(raw_rules: object) -> tuple[PolicyRule, ...]:
    if not isinstance(raw_rules, list):
        raise PolicyBundleFormatError("policy bundle field 'rules' must be a list")
    rules: list[PolicyRule] = []
    seen_ids: set[str] = set()
    for index, raw_rule in enumerate(raw_rules):
        if not isinstance(raw_rule, dict):
            raise PolicyBundleFormatError(f"policy bundle rule at index {index} must be an object")
        rule_id = _required_string(raw_rule, "rule_id")
        if rule_id in seen_ids:
            raise PolicyBundleFormatError(f"duplicate policy rule id {rule_id!r} in policy bundle")
        seen_ids.add(rule_id)
        action = _required_string(raw_rule, "action")
        effect_raw = _required_string(raw_rule, "effect")
        try:
            effect = PolicyOutcome(effect_raw)
        except ValueError as exc:
            raise PolicyBundleFormatError(f"policy rule {rule_id!r} has unsupported effect {effect_raw!r}") from exc
        description = raw_rule.get("description", "")
        if not isinstance(description, str):
            raise PolicyBundleFormatError(f"policy rule {rule_id!r} description must be a string")
        rules.append(PolicyRule(rule_id=rule_id, action=action, effect=effect, description=description))
    return tuple(rules)


__all__ = [
    "BAKED_CONTROL_PLANE_POLICY_BUNDLE",
    "CONTROL_PLANE_DISPATCH_ACTION",
    "CONTROL_PLANE_POLICY_BUNDLE_DIGEST",
    "CONTROL_PLANE_POLICY_BUNDLE_ID",
    "CONTROL_PLANE_POLICY_BUNDLE_VERSION",
    "CONTROL_PLANE_POLICY_RULE_DESCRIPTION",
    "CONTROL_PLANE_POLICY_RULE_ID",
    "POLICY_BUNDLE_PIN_SCHEMA",
    "POLICY_BUNDLE_READ_ONLY_ARTEFACTS",
    "POLICY_BUNDLE_SCHEMA",
    "BakedPolicyBundle",
    "PolicyBundleDigestMismatchError",
    "PolicyBundleError",
    "PolicyBundleFormatError",
    "PolicyBundleNotReadOnlyError",
    "PolicyBundlePin",
    "PolicyBundlePinError",
    "PolicyBundlePinFormatError",
    "PolicyOutcome",
    "PolicyRule",
    "compute_policy_bundle_digest",
    "control_plane_policy_bundle_pin",
    "load_baked_bundle",
    "parse_baked_bundle",
    "policy_subject_for_run",
]
