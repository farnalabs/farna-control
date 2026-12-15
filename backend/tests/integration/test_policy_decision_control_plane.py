"""Integration test: the control plane records a policy decision with bundle version and digest (FLOOR-01)."""

from __future__ import annotations

import uuid
from pathlib import Path

import pytest
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker

from farna.core.policy_bundle import PolicyOutcome, PolicyRule, load_baked_bundle
from farna.core.policy_decision import (
    PolicyDecisionPoint,
    PolicyEvaluationRequest,
    author_policy_bundle,
    bake_policy_bundle,
    evaluate_and_record_policy_decision,
)
from farna.core.policy_enforcement import PolicyEnforcementPoint, enforce_policy_outcome
from farna.db.models.policy_decision import PolicyDecisionRecord

pytestmark = pytest.mark.integration


async def test_control_plane_records_policy_decision_with_bundle_version_and_digest(
    db_session: AsyncSession,
    db_engine: AsyncEngine,
    test_org: uuid.UUID,
    tmp_path: Path,
) -> None:
    factory = async_sessionmaker(db_engine, expire_on_commit=False)
    record_ids: list[uuid.UUID] = []
    try:
        bundle = author_policy_bundle(
            bundle_id="beta-floor",
            version="2026.12.1",
            rules=(PolicyRule(rule_id="allow-sandbox-dispatch", action="sandbox.dispatch", effect=PolicyOutcome.ALLOW),),
        )
        decision_point = PolicyDecisionPoint(bundle)
        request = PolicyEvaluationRequest(organisation_id=test_org, subject=f"run:{uuid.uuid4()}", action="sandbox.dispatch")
        record = await evaluate_and_record_policy_decision(db_session, decision_point, request)
        await db_session.commit()
        record_ids.append(record.id)

        async with factory() as reader:
            persisted = await reader.get(PolicyDecisionRecord, record.id)
        assert persisted is not None
        assert persisted.decision_point == "control_plane"
        assert persisted.outcome == "allow"
        assert persisted.action == "sandbox.dispatch"
        assert persisted.policy_bundle_id == "beta-floor"
        assert persisted.policy_bundle_version == "2026.12.1"
        assert persisted.policy_bundle_digest == bundle.digest
        assert len(persisted.policy_bundle_digest) == 64
        assert persisted.evidence_json == {
            "bundle_id": "beta-floor",
            "bundle_version": "2026.12.1",
            "bundle_digest": bundle.digest,
            "matched_action": "sandbox.dispatch",
            "matched_rule_ids": ["allow-sandbox-dispatch"],
            "subject": request.subject,
        }

        baked_path = tmp_path / "policy-bundle.json"
        baked_path.write_bytes(bake_policy_bundle(bundle))
        baked = load_baked_bundle(baked_path, expected_digest=bundle.digest)
        enforcement = PolicyEnforcementPoint(baked)
        result = enforce_policy_outcome(
            enforcement,
            action=persisted.action,
            outcome=PolicyOutcome(persisted.outcome),
            bundle_version=persisted.policy_bundle_version,
            bundle_digest=persisted.policy_bundle_digest,
        )
        assert result.outcome is PolicyOutcome.ALLOW
        assert result.bundle_version == "2026.12.1"
        assert result.bundle_digest == bundle.digest

        changed_bundle = author_policy_bundle(bundle_id="beta-floor", version="2026.12.2", rules=bundle.rules)
        changed_point = PolicyDecisionPoint(changed_bundle)
        changed_record = await evaluate_and_record_policy_decision(db_session, changed_point, request)
        await db_session.commit()
        record_ids.append(changed_record.id)
        assert changed_record.policy_bundle_digest != persisted.policy_bundle_digest
        async with factory() as reader:
            first_row = await reader.get(PolicyDecisionRecord, record.id)
            second_row = await reader.get(PolicyDecisionRecord, changed_record.id)
        assert first_row is not None
        assert second_row is not None
        assert first_row.policy_bundle_digest == bundle.digest
        assert first_row.policy_bundle_version == "2026.12.1"
        assert second_row.policy_bundle_digest == changed_bundle.digest
        assert second_row.policy_bundle_version == "2026.12.2"
    finally:
        async with factory() as cleanup:
            for record_id in record_ids:
                row = await cleanup.get(PolicyDecisionRecord, record_id)
                if row is not None:
                    await cleanup.delete(row)
            await cleanup.commit()
