"""Unit tests for control-plane policy bundle authoring and run-mint recording."""

from __future__ import annotations

import uuid

from farna.core.policy_bundle import (
    BAKED_CONTROL_PLANE_POLICY_BUNDLE,
    CONTROL_PLANE_DISPATCH_ACTION,
    CONTROL_PLANE_POLICY_BUNDLE_ID,
    CONTROL_PLANE_POLICY_BUNDLE_VERSION,
    PolicyOutcome,
    control_plane_policy_bundle_pin,
    parse_baked_bundle,
)
from farna.core.policy_decision import (
    baked_control_plane_policy_bundle,
    control_plane_policy_bundle,
    record_run_dispatch_policy_decision,
)


class _RecordingSession:
    def __init__(self) -> None:
        self.added: list[object] = []
        self.flush_count = 0

    def add(self, row: object) -> None:
        self.added.append(row)

    async def flush(self) -> None:
        self.flush_count += 1


def test_control_plane_authored_bundle_matches_the_baked_read_only_artefact() -> None:
    authored = control_plane_policy_bundle()
    baked_bytes = baked_control_plane_policy_bundle()
    assert authored.bundle_id == CONTROL_PLANE_POLICY_BUNDLE_ID
    assert authored.version == CONTROL_PLANE_POLICY_BUNDLE_VERSION
    assert baked_bytes == BAKED_CONTROL_PLANE_POLICY_BUNDLE
    baked = parse_baked_bundle(baked_bytes, expected_digest=authored.digest)
    assert baked.bundle_id == authored.bundle_id
    assert baked.version == authored.version
    assert baked.digest == authored.digest
    assert baked.rules == authored.rules


def test_control_plane_authored_bundle_allows_sandbox_dispatch() -> None:
    authored = control_plane_policy_bundle()
    assert len(authored.rules) == 1
    rule = authored.rules[0]
    assert rule.action == CONTROL_PLANE_DISPATCH_ACTION
    assert rule.effect is PolicyOutcome.ALLOW


async def test_record_run_dispatch_policy_decision_records_bundle_identity_and_digest() -> None:
    run_id = uuid.uuid4()
    organisation_id = uuid.uuid4()
    session = _RecordingSession()
    row = await record_run_dispatch_policy_decision(
        session,  # type: ignore[arg-type]
        organisation_id=organisation_id,
        run_id=run_id,
    )
    asserted = control_plane_policy_bundle()
    assert session.added == [row]
    assert session.flush_count == 1
    assert row.organisation_id == organisation_id
    assert row.decision_point == "control_plane"
    assert row.subject == f"run:{run_id}"
    assert row.action == CONTROL_PLANE_DISPATCH_ACTION
    assert row.outcome == "allow"
    assert row.policy_bundle_id == CONTROL_PLANE_POLICY_BUNDLE_ID
    assert row.policy_bundle_version == CONTROL_PLANE_POLICY_BUNDLE_VERSION
    assert row.policy_bundle_digest == asserted.digest
    evidence = dict(row.evidence_json)
    assert evidence["bundle_digest"] == asserted.digest
    assert evidence["matched_action"] == CONTROL_PLANE_DISPATCH_ACTION


def test_control_plane_policy_pin_matches_authored_and_baked_bundle() -> None:
    authored = control_plane_policy_bundle()
    pin = control_plane_policy_bundle_pin()
    assert pin.bundle_id == authored.bundle_id
    assert pin.version == authored.version
    assert pin.digest == authored.digest
    assert pin.read_only is True
    assert pin.artefact == "baked"
    assert parse_baked_bundle(baked_control_plane_policy_bundle(), expected_digest=pin.digest).digest == pin.digest
