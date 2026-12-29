"""Fault-injection proof: policy-floor component absence fails closed (FLOOR-04).

Integration tests against real Postgres remove each required floor component in
turn - the policy decision point, the policy enforcement point and the egress
mediator - and assert the run is refused with its named failure code and one
sentence before any run or job starts or continues.
"""

from __future__ import annotations

import uuid

import pytest
from httpx import AsyncClient
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine, async_sessionmaker

from farna.core.bundled_runner.policy_gate import enforce_runner_dispatch_policy
from farna.core.pipeline_engine.node_sandbox_commands import _build_sandbox_envs
from farna.db.crud.run import create_run
from farna.db.rls import set_rls_org
from farna.floor_components import (
    FLOOR_COMPONENT_ABSENT_SENTENCES,
    FLOOR_COMPONENT_FAILURE_CODES,
    FloorComponent,
    FloorComponentAbsentError,
)
from tests.integration.test_composition_root_mint import (
    _auth_headers,
    _cleanup,
    _seed_pipeline_with_binding,
    _seed_profile,
)
from tests.integration.test_composition_root_mint import _run_count as _pipeline_run_count
from tests.integration.test_policy_decision_control_plane import (
    _cleanup_orgs,
    _mint_run,
    _PolicyTenant,
    _seed_tenant,
)

pytestmark = pytest.mark.integration


def _is_one_sentence(text: str) -> bool:
    return text.endswith(".") and text.count(".") == 1


async def _run_count(db_engine: AsyncEngine, pipeline_id: uuid.UUID) -> int:
    async with db_engine.connect() as conn:
        return int((await conn.execute(text("SELECT count(*) FROM runs WHERE pipeline_id = :id"), {"id": str(pipeline_id)})).scalar_one())


async def _policy_decision_count(db_engine: AsyncEngine, org_id: uuid.UUID) -> int:
    async with db_engine.connect() as conn:
        return int((await conn.execute(text("SELECT count(*) FROM policy_decisions WHERE organisation_id = :oid"), {"oid": str(org_id)})).scalar_one())


async def _run_state(db_engine: AsyncEngine, run_id: uuid.UUID) -> tuple[str, object]:
    async with db_engine.connect() as conn:
        row = (await conn.execute(text("SELECT status, started_at FROM runs WHERE id = :id"), {"id": str(run_id)})).one()
        return str(row[0]), row[1]


async def _mint_direct(db_engine: AsyncEngine, tenant: _PolicyTenant, account_id: uuid.UUID) -> uuid.UUID:
    factory = async_sessionmaker(db_engine, expire_on_commit=False)
    async with factory() as session, session.begin():
        await set_rls_org(session, tenant.org_id)
        run = await create_run(
            session,
            org_id=tenant.org_id,
            pipeline_id=tenant.pipeline_id,
            snapshot_id=tenant.snapshot_id,
            trigger_type="manual",
            input_payload={"probe": "floor-fail-closed"},
            account_id=account_id,
        )
        return run.id


async def test_policy_decision_point_absence_fails_closed_at_mint_before_any_job_starts(
    db_engine: AsyncEngine,
    test_user: uuid.UUID,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Removing the policy decision point refuses the run at mint with its named code and sentence."""
    tenant = await _seed_tenant(db_engine, test_user, "floor-pdp-absent")
    try:
        monkeypatch.setattr("farna.core.policy_decision.point.PolicyDecisionPoint", None)
        with pytest.raises(FloorComponentAbsentError) as exc_info:
            await _mint_direct(db_engine, tenant, test_user)
        error = exc_info.value
        assert error.component is FloorComponent.POLICY_DECISION_POINT
        assert error.error_code == FLOOR_COMPONENT_FAILURE_CODES[FloorComponent.POLICY_DECISION_POINT]
        assert error.sentence == FLOOR_COMPONENT_ABSENT_SENTENCES[FloorComponent.POLICY_DECISION_POINT]
        assert _is_one_sentence(error.sentence)
        assert await _run_count(db_engine, tenant.pipeline_id) == 0
        assert await _policy_decision_count(db_engine, tenant.org_id) == 0
    finally:
        await _cleanup_orgs(db_engine, tenant.org_id)


async def test_policy_enforcement_point_absence_fails_closed_at_mint_and_before_dispatch_continues(
    db_engine: AsyncEngine,
    app_engine: AsyncEngine,
    test_user: uuid.UUID,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Removing the enforcement point refuses mint, and a pre-minted run refuses dispatch before continuing."""
    tenant = await _seed_tenant(db_engine, test_user, "floor-pep-absent")
    try:
        run_id = await _mint_run(db_engine, tenant, test_user)
        monkeypatch.setattr("farna.core.policy_enforcement.point.PolicyEnforcementPoint", None)
        with pytest.raises(FloorComponentAbsentError) as mint_exc:
            await _mint_direct(db_engine, tenant, test_user)
        error = mint_exc.value
        assert error.component is FloorComponent.POLICY_ENFORCEMENT_POINT
        assert error.error_code == FLOOR_COMPONENT_FAILURE_CODES[FloorComponent.POLICY_ENFORCEMENT_POINT]
        assert _is_one_sentence(error.sentence)
        assert await _run_count(db_engine, tenant.pipeline_id) == 1

        app_factory = async_sessionmaker(app_engine, expire_on_commit=False, autobegin=False)
        with pytest.raises(FloorComponentAbsentError) as dispatch_exc:
            await enforce_runner_dispatch_policy(
                session_factory=app_factory,
                org_id=tenant.org_id,
                run_id=str(run_id),
            )
        assert dispatch_exc.value.error_code == error.error_code
        assert dispatch_exc.value.sentence == error.sentence
        status, started_at = await _run_state(db_engine, run_id)
        assert status == "pending"
        assert started_at is None
    finally:
        await _cleanup_orgs(db_engine, tenant.org_id)


async def test_egress_mediator_absence_fails_closed_at_mint_and_dispatch_before_any_job_starts(
    db_engine: AsyncEngine,
    test_user: uuid.UUID,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Removing the egress mediator refuses mint and refuses dispatch before any job starts."""
    tenant = await _seed_tenant(db_engine, test_user, "floor-egress-absent")
    try:
        run_id = await _mint_run(db_engine, tenant, test_user)
        monkeypatch.setattr("farna.core.egress_broker.default_egress_broker", None)
        with pytest.raises(FloorComponentAbsentError) as mint_exc:
            await _mint_direct(db_engine, tenant, test_user)
        error = mint_exc.value
        assert error.component is FloorComponent.EGRESS_MEDIATOR
        assert error.error_code == FLOOR_COMPONENT_FAILURE_CODES[FloorComponent.EGRESS_MEDIATOR]
        assert error.sentence == FLOOR_COMPONENT_ABSENT_SENTENCES[FloorComponent.EGRESS_MEDIATOR]
        assert _is_one_sentence(error.sentence)
        assert await _run_count(db_engine, tenant.pipeline_id) == 1

        with pytest.raises(FloorComponentAbsentError) as dispatch_exc:
            _build_sandbox_envs(
                run_id=str(run_id),
                pipeline_id=str(tenant.pipeline_id),
                org_id=str(tenant.org_id),
                input_json="{}",
                sandbox_mode="llm",
                env_vars_extra={},
            )
        assert dispatch_exc.value.error_code == error.error_code
        assert dispatch_exc.value.sentence == error.sentence
        status, started_at = await _run_state(db_engine, run_id)
        assert status == "pending"
        assert started_at is None
    finally:
        await _cleanup_orgs(db_engine, tenant.org_id)


async def test_rest_run_creation_refuses_absent_policy_decision_point_with_named_code_and_sentence(
    integration_client: AsyncClient,
    db_engine: AsyncEngine,
    test_org: uuid.UUID,
    test_user: uuid.UUID,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """POST /api/v1/runs answers the named failure code and one sentence when a floor component is absent."""
    profile_id = await _seed_profile(db_engine, test_org, test_user, provider_type="local")
    pipeline_id = await _seed_pipeline_with_binding(db_engine, test_org, test_user, profile_id)
    try:
        monkeypatch.setattr("farna.core.policy_decision.point.PolicyDecisionPoint", None)
        response = await integration_client.post(
            "/api/v1/runs",
            json={"pipeline_id": str(pipeline_id)},
            headers=_auth_headers(test_org, test_user),
        )
        assert response.status_code == 409, response.text
        detail = str(response.json().get("detail", ""))
        assert FLOOR_COMPONENT_FAILURE_CODES[FloorComponent.POLICY_DECISION_POINT] in detail
        assert FLOOR_COMPONENT_ABSENT_SENTENCES[FloorComponent.POLICY_DECISION_POINT] in detail
        assert await _pipeline_run_count(db_engine, pipeline_id) == 0
    finally:
        await _cleanup(db_engine, pipeline_id, profile_id)
