"""Unit tests for the runner-side enforcement of the control-plane policy decision."""

from __future__ import annotations

import uuid
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from farna.binding_snapshot import build_slot_snapshots
from farna.core.bundled_runner import policy_gate
from farna.core.bundled_runner.policy_gate import enforce_runner_dispatch_policy
from farna.core.policy_bundle import (
    CONTROL_PLANE_DISPATCH_ACTION,
    CONTROL_PLANE_POLICY_BUNDLE_ID,
    CONTROL_PLANE_POLICY_BUNDLE_VERSION,
    PolicyOutcome,
    PolicyRule,
    compute_policy_bundle_digest,
    control_plane_policy_bundle_pin,
)
from farna.core.policy_decision import author_policy_bundle, control_plane_policy_bundle
from farna.core.policy_enforcement import PolicyEnforcementError
from farna.policy_bundle_pin import PolicyBundlePin, PolicyBundlePinError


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


def _snapshot_rows(*, pin: PolicyBundlePin | None = None, mutate: dict[str, object] | None = None) -> list[SimpleNamespace]:
    rows: list[SimpleNamespace] = []
    for slot in build_slot_snapshots(policy_bundle_pin=pin):
        record = slot.to_record()
        if mutate and slot.slot == mutate.get("slot"):
            record["binding_config"] = dict(mutate.get("binding_config", record["binding_config"]))
        rows.append(SimpleNamespace(**record, run_id=uuid.uuid4(), created_at=None))
    return rows


def _session_factory_returning(record: object | None, *, snapshots: list[SimpleNamespace] | None = None) -> object:
    def _result_for(stmt: object, *_args: object, **_kwargs: object) -> SimpleNamespace:
        sql = " ".join(str(stmt).split())
        if "run_binding_snapshots" in sql:
            rows = _snapshot_rows() if snapshots is None else snapshots
            return SimpleNamespace(scalars=lambda: SimpleNamespace(all=lambda: rows))
        return SimpleNamespace(scalar_one_or_none=lambda: record)

    session = SimpleNamespace(
        execute=AsyncMock(side_effect=_result_for),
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
    run_id = str(uuid.uuid4())
    record = _decision(org_id, run_id)
    result = await enforce_runner_dispatch_policy(
        session_factory=_session_factory_returning(record),
        org_id=org_id,
        run_id=run_id,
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
            run_id=str(uuid.uuid4()),
        )
    assert exc_info.value.reason == "no_control_plane_decision"


async def test_runner_dispatch_fails_closed_without_control_plane_context() -> None:
    with pytest.raises(PolicyEnforcementError) as no_factory:
        await enforce_runner_dispatch_policy(session_factory=None, org_id=uuid.uuid4(), run_id=str(uuid.uuid4()))
    assert no_factory.value.reason == "missing_control_plane_context"
    with pytest.raises(PolicyEnforcementError) as no_org:
        await enforce_runner_dispatch_policy(session_factory=_session_factory_returning(None), org_id=None, run_id=str(uuid.uuid4()))
    assert no_org.value.reason == "missing_control_plane_context"


async def test_runner_dispatch_fails_closed_on_bundle_mismatch() -> None:
    org_id = uuid.uuid4()
    run_id = str(uuid.uuid4())
    record = _decision(org_id, run_id, digest="0" * 64)
    with pytest.raises(PolicyEnforcementError) as exc_info:
        await enforce_runner_dispatch_policy(
            session_factory=_session_factory_returning(record),
            org_id=org_id,
            run_id=run_id,
        )
    assert exc_info.value.reason == "outcome_bundle_mismatch"


async def test_runner_dispatch_refuses_control_plane_deny(monkeypatch: pytest.MonkeyPatch) -> None:
    org_id = uuid.uuid4()
    run_id = str(uuid.uuid4())
    rule = PolicyRule(rule_id="deny-dispatch", action=CONTROL_PLANE_DISPATCH_ACTION, effect=PolicyOutcome.DENY)
    deny_bundle = author_policy_bundle(
        bundle_id=CONTROL_PLANE_POLICY_BUNDLE_ID,
        version=CONTROL_PLANE_POLICY_BUNDLE_VERSION,
        rules=(rule,),
    )
    digest = compute_policy_bundle_digest(bundle_id=deny_bundle.bundle_id, version=deny_bundle.version, rules=deny_bundle.rules)
    deny_pin = PolicyBundlePin(bundle_id=deny_bundle.bundle_id, version=deny_bundle.version, digest=deny_bundle.digest)
    monkeypatch.setattr(policy_gate, "BAKED_CONTROL_PLANE_POLICY_BUNDLE", deny_bundle.to_baked_bytes())
    record = _decision(org_id, run_id, outcome="deny", digest=digest)
    with pytest.raises(PolicyEnforcementError) as exc_info:
        await enforce_runner_dispatch_policy(
            session_factory=_session_factory_returning(record, snapshots=_snapshot_rows(pin=deny_pin)),
            org_id=org_id,
            run_id=run_id,
        )
    assert exc_info.value.reason == "control_plane_denied"


async def test_runner_dispatch_fails_closed_when_snapshot_policy_pin_is_absent() -> None:
    org_id = uuid.uuid4()
    run_id = str(uuid.uuid4())
    record = _decision(org_id, run_id)
    with pytest.raises(PolicyEnforcementError) as exc_info:
        await enforce_runner_dispatch_policy(
            session_factory=_session_factory_returning(record, snapshots=[]),
            org_id=org_id,
            run_id=run_id,
        )
    assert exc_info.value.reason == "snapshot_policy_bundle_missing"


async def test_runner_dispatch_fails_closed_when_snapshot_policy_pin_is_mutable() -> None:
    org_id = uuid.uuid4()
    run_id = str(uuid.uuid4())
    pin = control_plane_policy_bundle_pin()
    rows = _snapshot_rows(pin=pin)
    enforcement = next(row for row in rows if row.slot == "policy_enforcement")
    mutable_config = dict(enforcement.binding_config)
    mutable_config["read_only"] = False
    enforcement.binding_config = mutable_config
    record = _decision(org_id, run_id)
    with pytest.raises(PolicyEnforcementError) as exc_info:
        await enforce_runner_dispatch_policy(
            session_factory=_session_factory_returning(record, snapshots=rows),
            org_id=org_id,
            run_id=run_id,
        )
    assert exc_info.value.reason == "snapshot_policy_bundle_not_read_only"


async def test_runner_dispatch_fails_closed_when_baked_bundle_changes_after_mint(monkeypatch: pytest.MonkeyPatch) -> None:
    org_id = uuid.uuid4()
    run_id = str(uuid.uuid4())
    rule = PolicyRule(rule_id="changed-dispatch", action=CONTROL_PLANE_DISPATCH_ACTION, effect=PolicyOutcome.DENY)
    changed = author_policy_bundle(bundle_id=CONTROL_PLANE_POLICY_BUNDLE_ID, version="2026.12.9", rules=(rule,))
    monkeypatch.setattr(policy_gate, "BAKED_CONTROL_PLANE_POLICY_BUNDLE", changed.to_baked_bytes())
    record = _decision(org_id, run_id)
    with pytest.raises(PolicyEnforcementError) as exc_info:
        await enforce_runner_dispatch_policy(
            session_factory=_session_factory_returning(record),
            org_id=org_id,
            run_id=run_id,
        )
    assert exc_info.value.reason == "policy_bundle_pin_mismatch"


async def test_runner_dispatch_fails_closed_when_decision_bundle_id_differs() -> None:
    org_id = uuid.uuid4()
    run_id = str(uuid.uuid4())
    record = _decision(org_id, run_id)
    record.policy_bundle_id = "another-bundle"
    with pytest.raises(PolicyEnforcementError) as exc_info:
        await enforce_runner_dispatch_policy(
            session_factory=_session_factory_returning(record),
            org_id=org_id,
            run_id=run_id,
        )
    assert exc_info.value.reason == "outcome_bundle_mismatch"


async def test_runner_dispatch_fails_closed_when_decision_slot_pin_differs() -> None:
    org_id = uuid.uuid4()
    run_id = str(uuid.uuid4())
    pin = control_plane_policy_bundle_pin()
    rows = _snapshot_rows(pin=pin)
    decision_slot = next(row for row in rows if row.slot == "policy_decision")
    changed_config = dict(decision_slot.binding_config)
    changed_config["policy_bundle"] = {**dict(changed_config["policy_bundle"]), "version": "2099.1.1"}
    decision_slot.binding_config = changed_config
    record = _decision(org_id, run_id)
    with pytest.raises(PolicyEnforcementError) as exc_info:
        await enforce_runner_dispatch_policy(
            session_factory=_session_factory_returning(record, snapshots=rows),
            org_id=org_id,
            run_id=run_id,
        )
    assert exc_info.value.reason == "snapshot_policy_bundle_invalid"


def test_policy_bundle_pin_from_dict_rejects_non_mapping_and_malformed_fields() -> None:
    with pytest.raises(PolicyBundlePinError):
        PolicyBundlePin.from_dict(object())  # type: ignore[arg-type]
    with pytest.raises(PolicyBundlePinError):
        PolicyBundlePin.from_dict({"bundle_id": "x", "version": "1", "digest": "0" * 63})


async def test_policy_gate_rejects_missing_enforcement_slot() -> None:
    org_id = uuid.uuid4()
    run_id = str(uuid.uuid4())
    rows = [row for row in _snapshot_rows() if row.slot != "policy_enforcement"]
    with pytest.raises(PolicyEnforcementError) as exc_info:
        await enforce_runner_dispatch_policy(
            session_factory=_session_factory_returning(_decision(org_id, run_id), snapshots=rows),
            org_id=org_id,
            run_id=run_id,
        )
    assert exc_info.value.reason == "snapshot_policy_bundle_invalid"


def test_policy_pin_helper_requires_enforcement_slot() -> None:
    from farna.core.bundled_runner.policy_gate import _policy_bundle_pin_from_snapshot

    trimmed = tuple(snapshot for snapshot in build_slot_snapshots() if snapshot.slot != "policy_enforcement")
    with pytest.raises(PolicyEnforcementError) as exc_info:
        _policy_bundle_pin_from_snapshot(trimmed, action=CONTROL_PLANE_DISPATCH_ACTION)
    assert exc_info.value.reason == "snapshot_policy_bundle_missing"


async def test_policy_gate_rejects_malformed_decision_slot_pin() -> None:
    org_id = uuid.uuid4()
    run_id = str(uuid.uuid4())
    rows = _snapshot_rows()
    decision = next(row for row in rows if row.slot == "policy_decision")
    decision.binding_config = {"policy_bundle": {"bundle_id": "bad"}, "read_only": True}
    with pytest.raises(PolicyEnforcementError) as exc_info:
        await enforce_runner_dispatch_policy(
            session_factory=_session_factory_returning(_decision(org_id, run_id), snapshots=rows),
            org_id=org_id,
            run_id=run_id,
        )
    assert exc_info.value.reason == "snapshot_policy_bundle_invalid"


async def test_policy_gate_rejects_invalid_run_id() -> None:
    with pytest.raises(PolicyEnforcementError) as exc_info:
        await enforce_runner_dispatch_policy(session_factory=object(), org_id=uuid.uuid4(), run_id="not-a-uuid")
    assert exc_info.value.reason == "invalid_run_id"


def test_policy_pin_helper_allows_absent_decision_slot() -> None:
    from farna.core.bundled_runner.policy_gate import _policy_bundle_pin_from_snapshot

    enforcement_only = tuple(snapshot for snapshot in build_slot_snapshots() if snapshot.slot in {"policy_enforcement", "policy_decision"})
    enforcement_only = tuple(snapshot for snapshot in enforcement_only if snapshot.slot == "policy_enforcement")
    pin = _policy_bundle_pin_from_snapshot(enforcement_only, action=CONTROL_PLANE_DISPATCH_ACTION)
    assert pin.bundle_id == CONTROL_PLANE_POLICY_BUNDLE_ID


async def test_policy_gate_rejects_pin_identity_disagreeing_with_baked_bundle() -> None:
    org_id = uuid.uuid4()
    run_id = str(uuid.uuid4())
    rows = _snapshot_rows()
    for slot_name in ("policy_decision", "policy_enforcement"):
        slot = next(row for row in rows if row.slot == slot_name)
        config = dict(slot.binding_config)
        config["policy_bundle"] = {**dict(config["policy_bundle"]), "bundle_id": "renamed-bundle", "version": "2099.1.1"}
        slot.binding_config = config
        slot.adapter_identifier = "renamed-bundle"
        slot.adapter_version = "2099.1.1"
    with pytest.raises(PolicyEnforcementError) as exc_info:
        await enforce_runner_dispatch_policy(
            session_factory=_session_factory_returning(_decision(org_id, run_id), snapshots=rows),
            org_id=org_id,
            run_id=run_id,
        )
    assert exc_info.value.reason == "policy_bundle_pin_mismatch"


async def test_policy_gate_rejects_malformed_enforcement_pin() -> None:
    org_id = uuid.uuid4()
    run_id = str(uuid.uuid4())
    rows = _snapshot_rows()
    enforcement = next(row for row in rows if row.slot == "policy_enforcement")
    enforcement.binding_config = {"policy_bundle": {"bundle_id": "bad"}, "read_only": True}
    with pytest.raises(PolicyEnforcementError) as exc_info:
        await enforce_runner_dispatch_policy(
            session_factory=_session_factory_returning(_decision(org_id, run_id), snapshots=rows),
            org_id=org_id,
            run_id=run_id,
        )
    assert exc_info.value.reason == "snapshot_policy_bundle_invalid"


async def test_policy_gate_rejects_mismatched_enforcement_adapter_identity() -> None:
    org_id = uuid.uuid4()
    run_id = str(uuid.uuid4())
    rows = _snapshot_rows()
    enforcement = next(row for row in rows if row.slot == "policy_enforcement")
    enforcement.adapter_identifier = "wrong"
    with pytest.raises(PolicyEnforcementError) as exc_info:
        await enforce_runner_dispatch_policy(
            session_factory=_session_factory_returning(_decision(org_id, run_id), snapshots=rows),
            org_id=org_id,
            run_id=run_id,
        )
    assert exc_info.value.reason == "snapshot_policy_bundle_invalid"
