"""Unit tests for the thin policy enforcement point."""

from __future__ import annotations

import pytest

from farna.core.policy_bundle import PolicyOutcome, PolicyRule, parse_baked_bundle
from farna.core.policy_decision.authoring import author_policy_bundle
from farna.core.policy_enforcement import PolicyEnforcementError, PolicyEnforcementPoint, enforce_policy_outcome


def _baked_bundle(effect: PolicyOutcome = PolicyOutcome.DENY, *, action: str = "sandbox.dispatch"):
    authored = author_policy_bundle(
        bundle_id="floor-bundle",
        version="2026.12.1",
        rules=(PolicyRule(rule_id="rule-dispatch", action=action, effect=effect),),
    )
    return authored, parse_baked_bundle(authored.to_baked_bytes(), expected_digest=authored.digest)


def test_enforcement_point_exposes_baked_bundle_identity() -> None:
    authored, baked = _baked_bundle()
    enforcement = PolicyEnforcementPoint(baked)
    assert enforcement.bundle_version == authored.version
    assert enforcement.bundle_digest == authored.digest


def test_enforcement_point_applies_matching_control_plane_outcome() -> None:
    authored, baked = _baked_bundle(PolicyOutcome.ALLOW)
    enforcement = PolicyEnforcementPoint(baked)
    result = enforcement.enforce(
        action="sandbox.dispatch",
        outcome=PolicyOutcome.ALLOW,
        bundle_version=authored.version,
        bundle_digest=authored.digest,
    )
    assert result.outcome is PolicyOutcome.ALLOW
    assert result.action == "sandbox.dispatch"
    assert result.bundle_version == authored.version
    assert result.bundle_digest == authored.digest


def test_enforcement_point_fails_closed_when_outcome_disagrees_with_bundle() -> None:
    authored, baked = _baked_bundle(PolicyOutcome.DENY)
    enforcement = PolicyEnforcementPoint(baked)
    with pytest.raises(PolicyEnforcementError) as exc_info:
        enforcement.enforce(
            action="sandbox.dispatch",
            outcome=PolicyOutcome.ALLOW,
            bundle_version=authored.version,
            bundle_digest=authored.digest,
        )
    assert exc_info.value.reason == "outcome_disagrees_with_bundle"


def test_enforcement_point_fails_closed_on_unlisted_action_allow() -> None:
    authored, baked = _baked_bundle(PolicyOutcome.ALLOW)
    enforcement = PolicyEnforcementPoint(baked)
    with pytest.raises(PolicyEnforcementError) as exc_info:
        enforcement.enforce(
            action="unlisted.action",
            outcome=PolicyOutcome.ALLOW,
            bundle_version=authored.version,
            bundle_digest=authored.digest,
        )
    assert exc_info.value.reason == "outcome_disagrees_with_bundle"


def test_enforcement_point_fails_closed_on_outcome_bundle_mismatch() -> None:
    authored, baked = _baked_bundle(PolicyOutcome.ALLOW)
    enforcement = PolicyEnforcementPoint(baked)
    with pytest.raises(PolicyEnforcementError) as version_error:
        enforcement.enforce(
            action="sandbox.dispatch",
            outcome=PolicyOutcome.ALLOW,
            bundle_version="other-version",
            bundle_digest=authored.digest,
        )
    assert version_error.value.reason == "outcome_bundle_mismatch"
    with pytest.raises(PolicyEnforcementError) as digest_error:
        enforcement.enforce(
            action="sandbox.dispatch",
            outcome=PolicyOutcome.ALLOW,
            bundle_version=authored.version,
            bundle_digest="0" * 64,
        )
    assert digest_error.value.reason == "outcome_bundle_mismatch"


def test_enforcement_point_uses_first_matching_rule_precedence() -> None:
    authored = author_policy_bundle(
        bundle_id="floor-bundle",
        version="2026.12.1",
        rules=(
            PolicyRule(rule_id="first-deny", action="sandbox.dispatch", effect=PolicyOutcome.DENY),
            PolicyRule(rule_id="second-allow", action="sandbox.dispatch", effect=PolicyOutcome.ALLOW),
        ),
    )
    baked = parse_baked_bundle(authored.to_baked_bytes(), expected_digest=authored.digest)
    enforcement = PolicyEnforcementPoint(baked)
    accepted = enforcement.enforce(
        action="sandbox.dispatch",
        outcome=PolicyOutcome.DENY,
        bundle_version=authored.version,
        bundle_digest=authored.digest,
    )
    assert accepted.outcome is PolicyOutcome.DENY
    with pytest.raises(PolicyEnforcementError):
        enforcement.enforce(
            action="sandbox.dispatch",
            outcome=PolicyOutcome.ALLOW,
            bundle_version=authored.version,
            bundle_digest=authored.digest,
        )


def test_enforce_policy_outcome_helper_applies_control_plane_outcome() -> None:
    authored, baked = _baked_bundle(PolicyOutcome.ALLOW)
    enforcement = PolicyEnforcementPoint(baked)
    result = enforce_policy_outcome(
        enforcement,
        action="sandbox.dispatch",
        outcome=PolicyOutcome.ALLOW,
        bundle_version=authored.version,
        bundle_digest=authored.digest,
    )
    assert result.outcome is PolicyOutcome.ALLOW
    assert result.bundle_digest == authored.digest


def test_enforcement_point_rejects_invalid_outcome_and_non_baked_bundle() -> None:
    _authored, baked = _baked_bundle()
    enforcement = PolicyEnforcementPoint(baked)
    with pytest.raises(PolicyEnforcementError) as exc_info:
        enforcement.enforce(
            action="sandbox.dispatch",
            outcome="allow",  # type: ignore[arg-type]
            bundle_version=baked.version,
            bundle_digest=baked.digest,
        )
    assert exc_info.value.reason == "invalid_outcome"
    with pytest.raises(TypeError):
        PolicyEnforcementPoint(object())  # type: ignore[arg-type]
    authored = author_policy_bundle(
        bundle_id="floor-bundle",
        version="2026.12.1",
        rules=(PolicyRule(rule_id="rule-dispatch", action="sandbox.dispatch", effect=PolicyOutcome.ALLOW),),
    )
    with pytest.raises(TypeError):
        PolicyEnforcementPoint(authored)  # type: ignore[arg-type]
