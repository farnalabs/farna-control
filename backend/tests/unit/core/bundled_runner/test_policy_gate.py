"""Unit tests for the runner-side enforcement of the control-plane policy decision."""

from __future__ import annotations

import uuid
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from farna.core.bundled_runner import policy_gate
from farna.core.bundled_runner.policy_gate import enforce_runner_dispatch_policy
from farna.core.policy_bundle import (
    CONTROL_PLANE_DISPATCH_ACTION,
    CONTROL_PLANE_POLICY_BUNDLE_ID,
    CONTROL_PLANE_POLICY_BUNDLE_VERSION,
    PolicyOutcome,
    PolicyRule,
    compute_policy_bundle_digest,
)
from farna.core.policy_decision import author_policy_bundle, control_plane_policy_bundle
from farna.core.policy_enforcement import PolicyEnforcementError


class _NullTransaction:
    async def __aenter__(self) -> None:
        return None

    async def __aexit__(self, *args: object) -> None:
        return None


def _decision(org_id: uuid.UUID, run_id: str, *, outcome: str = "allow", digest: str | None = None, version: str = CONTROL_PLANE_POLICY_BUNDLE_VERSION):
    bundle = control_plane_policy_bundle()
    return SimpleNamespace(
        organisation_id=org_id,
        subject=f"run:{run_id}",
        action=CONTROL_PLANE_DISPATCH_ACTION,
        outcome=outcome,
        policy_bundle_id=CONTROL_PLANE_POLICY_BUNDLE_ID,
        policy_bundle_version=version,
        policy_bundle_digest=digest if digest is not None else bundle.digest,
    )


def _session_factory_returning(record: object | None) -> object:
    session = SimpleNamespace(
        execute=AsyncMock(return_value=SimpleNamespace(scalar_one_or_none=lambda: record)),
        begin=lambda: _NullTransaction(),
        in_transaction=lambda: True,
        get_bind=lambda: SimpleNamespace(dialect=SimpleNamespace(name="sqlite")),
        info={},
    )

    class _CM:
        async def __aenter__(self) -> SimpleNamespace:
            return session

        async def __aexit__(self, *args: object) -> None:
            return None

    return lambda: _CM()


async def test_runner_dispatch_enforces_recorded_control_plane_allow_decision() -> None:
    org_id = uuid.uuid4()
    record = _decision(org_id, "run-1")
    result = await enforce_runner_dispatch_policy(
        session_factory=_session_factory_returning(record),
        org_id=org_id,
        run_id="run-1",
    )
    assert result.outcome is PolicyOutcome.ALLOW
    assert result.action == CONTROL_PLANE_DISPATCH_ACTION
    assert result.bundle_version == CONTROL_PLANE_POLICY_BUNDLE_VERSION
    assert result.bundle_digest == control_plane_policy_bundle().digest


async def test_runner_dispatch_fails_closed_without_a_control_plane_decision() -> None:
    org_id = uuid.uuid4()
    with pytest.raises(PolicyEnforcementError) as exc_info:
        await enforce_runner_dispatch_policy(
            session_factory=_session_factory_returning(None),
            org_id=org_id,
            run_id="run-1",
        )
    assert exc_info.value.reason == "no_control_plane_decision"


async def test_runner_dispatch_fails_closed_without_control_plane_context() -> None:
    with pytest.raises(PolicyEnforcementError) as no_factory:
        await enforce_runner_dispatch_policy(session_factory=None, org_id=uuid.uuid4(), run_id="run-1")
    assert no_factory.value.reason == "missing_control_plane_context"
    with pytest.raises(PolicyEnforcementError) as no_org:
        await enforce_runner_dispatch_policy(session_factory=_session_factory_returning(None), org_id=None, run_id="run-1")
    assert no_org.value.reason == "missing_control_plane_context"


async def test_runner_dispatch_fails_closed_on_bundle_mismatch() -> None:
    org_id = uuid.uuid4()
    record = _decision(org_id, "run-1", digest="0" * 64)
    with pytest.raises(PolicyEnforcementError) as exc_info:
        await enforce_runner_dispatch_policy(
            session_factory=_session_factory_returning(record),
            org_id=org_id,
            run_id="run-1",
        )
    assert exc_info.value.reason == "outcome_bundle_mismatch"


async def test_runner_dispatch_refuses_control_plane_deny(monkeypatch: pytest.MonkeyPatch) -> None:
    org_id = uuid.uuid4()
    rule = PolicyRule(rule_id="deny-dispatch", action=CONTROL_PLANE_DISPATCH_ACTION, effect=PolicyOutcome.DENY)
    deny_bundle = author_policy_bundle(
        bundle_id=CONTROL_PLANE_POLICY_BUNDLE_ID,
        version=CONTROL_PLANE_POLICY_BUNDLE_VERSION,
        rules=(rule,),
    )
    digest = compute_policy_bundle_digest(bundle_id=deny_bundle.bundle_id, version=deny_bundle.version, rules=deny_bundle.rules)
    monkeypatch.setattr(policy_gate, "BAKED_CONTROL_PLANE_POLICY_BUNDLE", deny_bundle.to_baked_bytes())
    record = _decision(org_id, "run-1", outcome="deny", digest=digest)
    with pytest.raises(PolicyEnforcementError) as exc_info:
        await enforce_runner_dispatch_policy(
            session_factory=_session_factory_returning(record),
            org_id=org_id,
            run_id="run-1",
        )
    assert exc_info.value.reason == "control_plane_denied"
