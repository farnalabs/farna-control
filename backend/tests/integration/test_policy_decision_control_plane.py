"""Integration test: the control plane records a policy decision with bundle version and digest (FLOOR-01)."""

from __future__ import annotations

import uuid
from dataclasses import dataclass
from pathlib import Path

import pytest
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker

from farna.core.bundled_runner.policy_gate import enforce_runner_dispatch_policy
from farna.core.policy_bundle import (
    CONTROL_PLANE_DISPATCH_ACTION,
    CONTROL_PLANE_POLICY_BUNDLE_ID,
    CONTROL_PLANE_POLICY_BUNDLE_VERSION,
    CONTROL_PLANE_POLICY_RULE_DESCRIPTION,
    CONTROL_PLANE_POLICY_RULE_ID,
    PolicyOutcome,
    PolicyRule,
    load_baked_bundle,
)
from farna.core.policy_decision import (
    PolicyDecisionPoint,
    PolicyEvaluationRequest,
    author_policy_bundle,
    bake_policy_bundle,
    control_plane_policy_bundle,
    evaluate_and_record_policy_decision,
)
from farna.core.policy_enforcement import PolicyEnforcementError, PolicyEnforcementPoint, enforce_policy_outcome
from farna.db.crud.run import create_run
from farna.db.models.policy_decision import PolicyDecisionRecord
from farna.db.rls import set_rls_org

pytestmark = pytest.mark.integration


@dataclass(frozen=True)
class _PolicyTenant:
    """A dedicated organisation plus the pipeline/snapshot a run-mint needs."""

    org_id: uuid.UUID
    pipeline_id: uuid.UUID
    snapshot_id: uuid.UUID


async def _seed_tenant(
    db_engine: AsyncEngine,
    account_id: uuid.UUID,
    label: str,
    *,
    with_pipeline: bool = True,
) -> _PolicyTenant:
    tenant = _PolicyTenant(org_id=uuid.uuid4(), pipeline_id=uuid.uuid4(), snapshot_id=uuid.uuid4())
    async with db_engine.connect() as conn, conn.begin():
        await conn.execute(
            text("INSERT INTO organisations (id, name, slug, settings_json) VALUES (:id, :name, :slug, '{}'::json)"),
            {
                "id": str(tenant.org_id),
                "name": f"Policy Gate Tenant {label} {tenant.org_id.hex[:8]}",
                "slug": f"pol-{tenant.org_id.hex[:12]}",
            },
        )
        if with_pipeline:
            from tests.helpers.run_binding import insert_local_profile

            profile_id = await insert_local_profile(conn, org_id=tenant.org_id, account_id=account_id)
            await conn.execute(
                text(
                    "INSERT INTO pipelines (id, organisation_id, name, account_id, max_concurrent_runs, lock_wait_timeout_seconds, "
                    "node_timeout_seconds, run_context_defaults, graph_nodes_json, environment_profile_id, workspace_id) VALUES (:i"
                    "d, :oid, :name, :uid, 10, 30, 300, '{}'::json, '[]'::json, :profile, test_default_workspace(:oid))"
                ),
                {
                    "id": str(tenant.pipeline_id),
                    "oid": str(tenant.org_id),
                    "name": "Policy Gate Pipeline",
                    "uid": str(account_id),
                    "profile": str(profile_id),
                },
            )
            await conn.execute(
                text(
                    "INSERT INTO pipeline_snapshots (id, pipeline_id, organisation_id, "
                    "snapshot_version, graph_json, connector_bindings_json, "
                    "schema_pins_json, prompt_pins_json, model_backend_pins_json, "
                    "run_context_defaults, config_json, environment_profile_id) "
                    "VALUES (:id, :pid, :oid, 1, '{}'::json, '[]'::json, "
                    "'[]'::json, '[]'::json, '[]'::json, '{}'::json, '{}'::json, :profile)"
                ),
                {"id": str(tenant.snapshot_id), "pid": str(tenant.pipeline_id), "oid": str(tenant.org_id), "profile": str(profile_id)},
            )
    return tenant


async def _cleanup_orgs(db_engine: AsyncEngine, *org_ids: uuid.UUID) -> None:
    async with db_engine.connect() as conn, conn.begin():
        await conn.execute(text("DELETE FROM organisations WHERE id = ANY(:orgs)"), {"orgs": [str(org_id) for org_id in org_ids]})


async def _mint_run(db_engine: AsyncEngine, tenant: _PolicyTenant, account_id: uuid.UUID) -> uuid.UUID:
    factory = async_sessionmaker(db_engine, expire_on_commit=False)
    async with factory() as session, session.begin():
        await set_rls_org(session, tenant.org_id)
        run = await create_run(
            session,
            org_id=tenant.org_id,
            pipeline_id=tenant.pipeline_id,
            snapshot_id=tenant.snapshot_id,
            trigger_type="manual",
            input_payload={"probe": "policy-gate-integration"},
            account_id=account_id,
        )
        return run.id


async def _record_decision(
    db_engine: AsyncEngine,
    *,
    org_id: uuid.UUID,
    run_id: uuid.UUID,
    bundle_version: str,
    rule_description: str,
) -> None:
    bundle = author_policy_bundle(
        bundle_id=CONTROL_PLANE_POLICY_BUNDLE_ID,
        version=bundle_version,
        rules=(
            PolicyRule(
                rule_id=CONTROL_PLANE_POLICY_RULE_ID,
                action=CONTROL_PLANE_DISPATCH_ACTION,
                effect=PolicyOutcome.ALLOW,
                description=rule_description,
            ),
        ),
    )
    factory = async_sessionmaker(db_engine, expire_on_commit=False)
    async with factory() as session, session.begin():
        await set_rls_org(session, org_id)
        await evaluate_and_record_policy_decision(
            session,
            PolicyDecisionPoint(bundle),
            PolicyEvaluationRequest(
                organisation_id=org_id,
                subject=f"run:{run_id}",
                action=CONTROL_PLANE_DISPATCH_ACTION,
            ),
        )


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


async def test_run_mint_decision_surfaces_through_enforcement_read(
    db_engine: AsyncEngine,
    app_engine: AsyncEngine,
    test_user: uuid.UUID,
) -> None:
    """A decision written by the run-mint path is found by the runner enforcement read.

    The enforcement lookup runs through ``background_session`` on a NOBYPASSRLS
    engine (the production RLS/FORCE path), so a subject/action/org/query/RLS
    mismatch between writer and reader would fail closed here.
    """
    decision_tenant = await _seed_tenant(db_engine, test_user, "decision")
    other_tenant = await _seed_tenant(db_engine, test_user, "other", with_pipeline=False)
    try:
        run_id = await _mint_run(db_engine, decision_tenant, test_user)
        app_factory = async_sessionmaker(app_engine, expire_on_commit=False, autobegin=False)

        result = await enforce_runner_dispatch_policy(
            session_factory=app_factory,
            org_id=decision_tenant.org_id,
            run_id=str(run_id),
        )
        assert result.outcome is PolicyOutcome.ALLOW
        assert result.action == CONTROL_PLANE_DISPATCH_ACTION
        assert result.bundle_version == CONTROL_PLANE_POLICY_BUNDLE_VERSION
        assert result.bundle_digest == control_plane_policy_bundle().digest

        with pytest.raises(PolicyEnforcementError) as other_org:
            await enforce_runner_dispatch_policy(
                session_factory=app_factory,
                org_id=other_tenant.org_id,
                run_id=str(run_id),
            )
        assert other_org.value.reason == "no_control_plane_decision"

        with pytest.raises(PolicyEnforcementError) as unknown_run:
            await enforce_runner_dispatch_policy(
                session_factory=app_factory,
                org_id=decision_tenant.org_id,
                run_id=str(uuid.uuid4()),
            )
        assert unknown_run.value.reason == "no_control_plane_decision"
    finally:
        await _cleanup_orgs(db_engine, decision_tenant.org_id, other_tenant.org_id)


async def test_enforcement_fails_closed_on_bundle_version_and_digest_mismatch(
    db_engine: AsyncEngine,
    app_engine: AsyncEngine,
    test_user: uuid.UUID,
) -> None:
    """Enforcement refuses a recorded decision bound to another bundle version or digest."""
    tenant = await _seed_tenant(db_engine, test_user, "mismatch")
    try:
        app_factory = async_sessionmaker(app_engine, expire_on_commit=False, autobegin=False)

        async def _delete_run_decision(run_id: uuid.UUID) -> None:
            async with db_engine.begin() as conn:
                await conn.execute(text("DELETE FROM policy_decisions WHERE subject = :subject"), {"subject": f"run:{run_id}"})

        version_run_id = await _mint_run(db_engine, tenant, test_user)
        await _delete_run_decision(version_run_id)
        await _record_decision(
            db_engine,
            org_id=tenant.org_id,
            run_id=version_run_id,
            bundle_version="2026.12.2",
            rule_description=CONTROL_PLANE_POLICY_RULE_DESCRIPTION,
        )
        with pytest.raises(PolicyEnforcementError) as version_exc:
            await enforce_runner_dispatch_policy(
                session_factory=app_factory,
                org_id=tenant.org_id,
                run_id=str(version_run_id),
            )
        assert version_exc.value.reason == "outcome_bundle_mismatch"

        digest_run_id = await _mint_run(db_engine, tenant, test_user)
        await _delete_run_decision(digest_run_id)
        await _record_decision(
            db_engine,
            org_id=tenant.org_id,
            run_id=digest_run_id,
            bundle_version=CONTROL_PLANE_POLICY_BUNDLE_VERSION,
            rule_description="Different rule description changes the canonical bundle digest.",
        )
        with pytest.raises(PolicyEnforcementError) as digest_exc:
            await enforce_runner_dispatch_policy(
                session_factory=app_factory,
                org_id=tenant.org_id,
                run_id=str(digest_run_id),
            )
        assert digest_exc.value.reason == "outcome_bundle_mismatch"
    finally:
        await _cleanup_orgs(db_engine, tenant.org_id)
