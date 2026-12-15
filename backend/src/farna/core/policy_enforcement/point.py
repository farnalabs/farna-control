"""Thin policy enforcement point for the runtime or runner.

The enforcement point consumes a read-only or baked policy bundle produced by
the control plane. It applies only an outcome the control plane recorded for
that exact bundle version and digest: it performs no policy authoring and owns
no policy decision or evidence store.
"""

from __future__ import annotations

from dataclasses import dataclass

from farna.core.policy_bundle import BakedPolicyBundle, PolicyOutcome


class PolicyEnforcementError(ValueError):
    """Raised when the enforcement point refuses to apply a control-plane outcome."""

    def __init__(self, *, action: str, reason: str) -> None:
        self.action = action
        self.reason = reason
        super().__init__(f"policy enforcement refused for action {action!r}: {reason}")


@dataclass(frozen=True, slots=True)
class EnforcementResult:
    """The control-plane outcome the enforcement point applied."""

    action: str
    outcome: PolicyOutcome
    bundle_version: str
    bundle_digest: str


class PolicyEnforcementPoint:
    """Thin enforcement point bound to a read-only or baked policy bundle."""

    def __init__(self, bundle: BakedPolicyBundle) -> None:
        if not isinstance(bundle, BakedPolicyBundle):
            raise TypeError("PolicyEnforcementPoint requires a BakedPolicyBundle")
        self._bundle = bundle

    @property
    def bundle_version(self) -> str:
        """Return the version of the baked bundle this enforcement point loaded."""
        return self._bundle.version

    @property
    def bundle_digest(self) -> str:
        """Return the canonical digest of the baked bundle this enforcement point loaded."""
        return self._bundle.digest

    def enforce(self, *, action: str, outcome: PolicyOutcome, bundle_version: str, bundle_digest: str) -> EnforcementResult:
        """Apply a control-plane outcome only when it is bound to the baked bundle."""
        if not isinstance(outcome, PolicyOutcome):
            raise PolicyEnforcementError(action=action, reason="invalid_outcome")
        if bundle_version != self._bundle.version or bundle_digest != self._bundle.digest:
            raise PolicyEnforcementError(action=action, reason="outcome_bundle_mismatch")
        return EnforcementResult(
            action=action,
            outcome=outcome,
            bundle_version=self._bundle.version,
            bundle_digest=self._bundle.digest,
        )


def enforce_policy_outcome(
    point: PolicyEnforcementPoint,
    *,
    action: str,
    outcome: PolicyOutcome,
    bundle_version: str,
    bundle_digest: str,
) -> EnforcementResult:
    """Apply a control-plane outcome through the enforcement point."""
    return point.enforce(
        action=action,
        outcome=outcome,
        bundle_version=bundle_version,
        bundle_digest=bundle_digest,
    )


__all__ = ["EnforcementResult", "PolicyEnforcementError", "PolicyEnforcementPoint", "enforce_policy_outcome"]
