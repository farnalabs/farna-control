"""KEYS-04 integration proof: immediate key lifecycle enforcement + immutable snapshots.

A revoked or rotated key takes effect immediately (the old key is rejected at
once, and a revoked key cannot mint a new broker token or run credential),
while a historical run keeps rendering its original run binding snapshot
provenance unchanged.
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine, async_sessionmaker

from farna.auth.api_key import (
    ApiKeyInvalidError,
    create_api_key,
    revoke_api_key,
    rotate_api_key,
    validate_api_key,
)
from farna.auth.jwt import TenantPrincipal
from farna.core.bundled_runner.runner_dispatch import (
    _resolve_sandbox_envs_with_script_setup,
    _SandboxEnvSetupRequest,
)
from farna.core.credential_issuer import ModuloCredentialIssuer, assert_run_broker_token_mintable
from farna.core.egress_broker import (
    EGRESS_BROKER_TOKEN_ENV,
    EgressTokenMintDeniedError,
    build_container_egress_env,
    reset_default_egress_broker,
)
from farna.db.background import background_session
from tests.integration.test_run_binding_snapshot import (
    _cleanup,
    _create_minted_run,
    _historical_reads,
    _historical_settings,
    _seed_historical_live_config,
    _seed_model_backend,
    _seed_org_account,
    _seed_pipeline_and_profile,
    _seed_snapshot,
)

pytestmark = pytest.mark.integration


async def _seed_membership(
    engine: AsyncEngine,
    org_id: uuid.UUID,
    account_id: uuid.UUID,
    *,
    role: str = "admin",
) -> uuid.UUID:
    membership_id = uuid.uuid4()
    async with engine.begin() as conn:
        await conn.execute(
            text("INSERT INTO org_memberships (id, account_id, organisation_id, role) VALUES (:id, :aid, :oid, :role)"),
            {"id": str(membership_id), "aid": str(account_id), "oid": str(org_id), "role": role},
        )
    return membership_id


async def _seed_run_snapshot(
    db_engine: AsyncEngine,
    monkeypatch: pytest.MonkeyPatch,
    *,
    provider_type: str = "e2b",
) -> dict[str, Any]:
    """Seed an org + a run with a minted binding snapshot."""
    org_id, account_id = await _seed_org_account(db_engine)
    await _seed_membership(db_engine, org_id, account_id)
    pipeline_id, profile_id = await _seed_pipeline_and_profile(
        db_engine,
        org_id,
        account_id,
        provider_type=provider_type,
        profile_config={"api_key": "sk-live-raw-key-lifecycle-secret"},
    )
    backend_id = await _seed_model_backend(
        db_engine,
        org_id,
        account_id,
        model_id="snapshot-model",
        fixture_map={"Hello": "hi"},
    )
    live = await _seed_historical_live_config(db_engine, org_id, account_id, backend_id)
    graph = {
        "nodes": [
            {
                "id": "n1",
                "node_type": "sandbox_agent",
                "agent_id": str(live["agent_id"]),
                "model_backend_id": str(backend_id),
                "model_class": "builder",
                "_model_origin": "node_model_class",
                "_resolved_model": "snapshot-model",
                "connector_binding": {"instance_id": str(live["connector_id"])},
            }
        ],
        "edges": [],
    }
    pins = [{"agent_id": str(live["agent_id"]), "model_backend_id": str(backend_id), "model_id": "snapshot-model"}]
    snapshot_id = await _seed_snapshot(
        db_engine,
        org_id,
        pipeline_id,
        graph,
        environment_profile_id=profile_id,
        model_pins=pins,
    )
    run_id = await _create_minted_run(
        db_engine,
        org_id,
        account_id,
        pipeline_id,
        snapshot_id,
        input_payload={},
        monkeypatch=monkeypatch,
        provider_type=provider_type,
    )
    return {
        "org_id": org_id,
        "account_id": account_id,
        "pipeline_id": pipeline_id,
        "profile_id": profile_id,
        "backend_id": backend_id,
        "snapshot_id": snapshot_id,
        "run_id": run_id,
        "agent_id": live["agent_id"],
        "connector_id": live["connector_id"],
    }


async def _cleanup_seeded(db_engine: AsyncEngine, seeded: dict[str, Any]) -> None:
    async with db_engine.begin() as conn:
        await conn.execute(text("DELETE FROM org_api_keys WHERE organisation_id = :oid"), {"oid": str(seeded["org_id"])})
        await conn.execute(text("DELETE FROM agents WHERE id = :id"), {"id": str(seeded["agent_id"])})
        await conn.execute(text("DELETE FROM connector_instances WHERE id = :id"), {"id": str(seeded["connector_id"])})
    await _cleanup(
        db_engine,
        seeded["org_id"],
        seeded["account_id"],
        seeded["pipeline_id"],
        seeded["snapshot_id"],
        seeded["profile_id"],
        seeded["backend_id"],
    )


async def _historical_snapshot(
    *,
    run_id: uuid.UUID,
    org_id: uuid.UUID,
    account_id: uuid.UUID,
    app_engine: AsyncEngine,
    db_url: str,
) -> tuple[dict[str, Any] | None, dict[str, Any] | None]:
    principal = TenantPrincipal(
        username="key-lifecycle-admin",
        organisation_id=org_id,
        account_id=account_id,
        org_role="admin",
    )
    app_factory = async_sessionmaker(app_engine, expire_on_commit=False, autobegin=False)
    payload, evidence_snapshot, _pack = await _historical_reads(
        run_id=run_id,
        app_factory=app_factory,
        principal=principal,
        settings=_historical_settings(db_url),
    )
    return payload, evidence_snapshot


def _model_slot(payload: dict[str, Any]) -> dict[str, Any]:
    return next(slot for slot in payload["slots"] if slot["slot"] == "model_endpoint")


async def test_revoked_key_cannot_mint_broker_token_and_historical_snapshot_is_unchanged(
    db_engine: AsyncEngine,
    app_engine: AsyncEngine,
    db_url: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """KEYS-04: revoking a key denies a new broker token, while a historical run
    still renders its original snapshot provenance."""
    reset_default_egress_broker()
    seeded = await _seed_run_snapshot(db_engine, monkeypatch)
    org_id: uuid.UUID = seeded["org_id"]
    account_id: uuid.UUID = seeded["account_id"]
    run_id: uuid.UUID = seeded["run_id"]
    factory = async_sessionmaker(db_engine, expire_on_commit=False, autobegin=False)
    try:
        original_payload, original_evidence = await _historical_snapshot(
            run_id=run_id,
            org_id=org_id,
            account_id=account_id,
            app_engine=app_engine,
            db_url=db_url,
        )
        assert original_payload is not None
        assert original_evidence == original_payload
        original_model_slot = _model_slot(original_payload)
        assert original_model_slot["model_requested_classes"] == ["builder"]
        assert original_model_slot["model_requested_identities"] == ["snapshot-model"]
        assert original_model_slot["model_identity_provenance"]["model_requested_classes"]["provenance_class"] == "derived"

        # Mint the run's key (the credential a dispatch would carry).
        async with background_session(org_id, session_factory=factory) as session:
            key_row, full_key = await create_api_key(
                session,
                org_id=org_id,
                name=f"run:{run_id}:node:n1",
                role="runner",
                account_id=account_id,
                expires_at=datetime.now(UTC) + timedelta(hours=1),
                scope="org",
            )
            key_row.run_id = run_id
            await session.flush()

        # Before revocation: the real dispatch seam mints the broker token and
        # the run credential; the direct broker mint also succeeds.
        dispatch_envs, _claimed = await _resolve_sandbox_envs_with_script_setup(
            _SandboxEnvSetupRequest(
                node_def={"node_id": "n1", "capability_scope": {}},
                run_id=str(run_id),
                pipeline_id=str(seeded["pipeline_id"]),
                org_id=str(org_id),
                sandbox_mode="llm",
                state={},
                session_factory=factory,
                wallclock_budget_seconds=None,
                start_time=0.0,
                attempt_key="attempt-1",
                sandbox_timeout=120,
                input_json="{}",
                provider="runner_docker",
                runner_bindings={},
            )
        )
        assert dispatch_envs[EGRESS_BROKER_TOKEN_ENV].startswith("fecb1_")
        assert "FARNA_CONTROL_API_KEY" in dispatch_envs
        await assert_run_broker_token_mintable(session_factory=factory, org_id=org_id, run_id=run_id)
        broker_env = build_container_egress_env(run_id=run_id, org_id=org_id)
        assert broker_env[EGRESS_BROKER_TOKEN_ENV].startswith("fecb1_")
        issued_before = await ModuloCredentialIssuer().issue_for_run(
            session_factory=factory,
            org_id=org_id,
            run_id=run_id,
            node_id="n1",
            sandbox_timeout=120,
        )
        assert issued_before is not None

        # Revoke the key: it dies immediately at validation and at token minting.
        async with background_session(org_id, session_factory=factory) as session:
            revoked = await revoke_api_key(
                session,
                key_row.id,
                org_id,
                actor_account_id=account_id,
                actor_role="admin",
            )
            assert revoked is not None
        async with background_session(org_id, session_factory=factory) as session:
            with pytest.raises(ApiKeyInvalidError):
                await validate_api_key(session, full_key, org_id)

        # Denied token-minting negative case: no new broker token is issued.
        with pytest.raises(EgressTokenMintDeniedError) as exc_info:
            await _resolve_sandbox_envs_with_script_setup(
                _SandboxEnvSetupRequest(
                    node_def={"node_id": "n2", "capability_scope": {}},
                    run_id=str(run_id),
                    pipeline_id=str(seeded["pipeline_id"]),
                    org_id=str(org_id),
                    sandbox_mode="llm",
                    state={},
                    session_factory=factory,
                    wallclock_budget_seconds=None,
                    start_time=0.0,
                    attempt_key="attempt-2",
                    sandbox_timeout=120,
                    input_json="{}",
                    provider="runner_docker",
                    runner_bindings={},
                )
            )
        assert exc_info.value.reason == "key_revoked"
        with pytest.raises(EgressTokenMintDeniedError) as direct_exc:
            await assert_run_broker_token_mintable(session_factory=factory, org_id=org_id, run_id=run_id)
        assert direct_exc.value.reason == "key_revoked"
        assert exc_info.value.error_code == "egress.broker_token_denied"
        issued_after = await ModuloCredentialIssuer().issue_for_run(
            session_factory=factory,
            org_id=org_id,
            run_id=run_id,
            node_id="n2",
            sandbox_timeout=120,
        )
        assert issued_after is None

        # The key lifecycle change never altered the historical snapshot.
        updated_payload, updated_evidence = await _historical_snapshot(
            run_id=run_id,
            org_id=org_id,
            account_id=account_id,
            app_engine=app_engine,
            db_url=db_url,
        )
        assert updated_payload == original_payload
        assert updated_evidence == original_payload
        updated_model_slot = _model_slot(updated_payload)
        assert updated_model_slot == original_model_slot
        async with db_engine.connect() as conn:
            snapshot_slots = (
                await conn.execute(
                    text("SELECT slot, model_identity_provenance FROM run_binding_snapshots WHERE run_id = :rid ORDER BY slot"),
                    {"rid": str(run_id)},
                )
            ).all()
        assert len(snapshot_slots) == 8
    finally:
        await _cleanup_seeded(db_engine, seeded)


async def test_key_rotation_revokes_previous_key_immediately(
    db_engine: AsyncEngine,
    app_engine: AsyncEngine,
    db_url: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Rotation takes effect at once: the old key stops validating as the new one is minted."""
    reset_default_egress_broker()
    seeded = await _seed_run_snapshot(db_engine, monkeypatch)
    org_id: uuid.UUID = seeded["org_id"]
    account_id: uuid.UUID = seeded["account_id"]
    run_id: uuid.UUID = seeded["run_id"]
    factory = async_sessionmaker(db_engine, expire_on_commit=False, autobegin=False)
    try:
        original_payload, _evidence = await _historical_snapshot(
            run_id=run_id,
            org_id=org_id,
            account_id=account_id,
            app_engine=app_engine,
            db_url=db_url,
        )
        assert original_payload is not None

        async with background_session(org_id, session_factory=factory) as session:
            first_key, first_raw = await rotate_api_key(
                session,
                org_id=org_id,
                account_id=account_id,
                name="Default Org API Key",
                role="operator",
            )
        async with background_session(org_id, session_factory=factory) as session:
            validated = await validate_api_key(session, first_raw, org_id)
            assert validated.id == first_key.id

        async with background_session(org_id, session_factory=factory) as session:
            second_key, second_raw = await rotate_api_key(
                session,
                org_id=org_id,
                account_id=account_id,
                name="Default Org API Key",
                role="operator",
            )
        assert second_key.id != first_key.id
        async with background_session(org_id, session_factory=factory) as session:
            with pytest.raises(ApiKeyInvalidError):
                await validate_api_key(session, first_raw, org_id)
        async with background_session(org_id, session_factory=factory) as session:
            live = await validate_api_key(session, second_raw, org_id)
            assert live.id == second_key.id

        # Rotation is a key lifecycle change only: the historical snapshot is untouched.
        rotated_payload, _ = await _historical_snapshot(
            run_id=run_id,
            org_id=org_id,
            account_id=account_id,
            app_engine=app_engine,
            db_url=db_url,
        )
        assert rotated_payload == original_payload
    finally:
        await _cleanup_seeded(db_engine, seeded)


async def test_teardown_revoked_run_key_allows_recovery_rotation(
    db_engine: AsyncEngine,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The run-teardown seal's revocation is lifecycle: a recovered run may rotate."""
    reset_default_egress_broker()
    seeded = await _seed_run_snapshot(db_engine, monkeypatch)
    org_id: uuid.UUID = seeded["org_id"]
    account_id: uuid.UUID = seeded["account_id"]
    run_id: uuid.UUID = seeded["run_id"]
    factory = async_sessionmaker(db_engine, expire_on_commit=False, autobegin=False)
    try:
        async with background_session(org_id, session_factory=factory) as session:
            key_row, full_key = await create_api_key(
                session,
                org_id=org_id,
                name=f"run:{run_id}:node:n1",
                role="runner",
                account_id=account_id,
                expires_at=datetime.now(UTC) + timedelta(hours=1),
                scope="org",
            )
            key_row.run_id = run_id
            await session.flush()
        from farna.auth.api_key import revoke_run_api_key

        async with background_session(org_id, session_factory=factory) as session:
            revoked_count = await revoke_run_api_key(session, run_id=run_id, org_id=org_id)
        assert revoked_count == 1
        async with background_session(org_id, session_factory=factory) as session:
            with pytest.raises(ApiKeyInvalidError):
                await validate_api_key(session, full_key, org_id)
        await assert_run_broker_token_mintable(session_factory=factory, org_id=org_id, run_id=run_id)
        issued = await ModuloCredentialIssuer().issue_for_run(
            session_factory=factory,
            org_id=org_id,
            run_id=run_id,
            node_id="n1-recovered",
            sandbox_timeout=120,
        )
        assert issued is not None
    finally:
        await _cleanup_seeded(db_engine, seeded)


async def test_revoked_owner_state_and_grant_deny_broker_token_minting(
    db_engine: AsyncEngine,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A revoked owner state or a revoked grant denies token minting before any token is issued."""
    reset_default_egress_broker()
    seeded = await _seed_run_snapshot(db_engine, monkeypatch)
    org_id: uuid.UUID = seeded["org_id"]
    account_id: uuid.UUID = seeded["account_id"]
    run_id: uuid.UUID = seeded["run_id"]
    factory = async_sessionmaker(db_engine, expire_on_commit=False, autobegin=False)
    try:
        # Grant-bearing key with the org-level api_key_grants flag OFF: the
        # grant state is revoked, so minting is denied.
        async with background_session(org_id, session_factory=factory) as session:
            grant_key, _grant_raw = await create_api_key(
                session,
                org_id=org_id,
                name=f"run:{run_id}:grant",
                role="runner",
                account_id=account_id,
                expires_at=datetime.now(UTC) + timedelta(hours=1),
                scope="org",
                grants=["pipeline.list"],
            )
            grant_key.run_id = run_id
            await session.flush()
        with pytest.raises(EgressTokenMintDeniedError) as grant_exc:
            await assert_run_broker_token_mintable(session_factory=factory, org_id=org_id, run_id=run_id)
        assert grant_exc.value.reason == "grant_revoked"

        # Revoke the owner's live membership state: a run with no live key state
        # for this owner can no longer mint.
        async with db_engine.begin() as conn:
            await conn.execute(text("DELETE FROM org_api_keys WHERE organisation_id = :oid"), {"oid": str(org_id)})
            await conn.execute(
                text("UPDATE org_memberships SET deactivated_at = CURRENT_TIMESTAMP WHERE account_id = :aid AND organisation_id = :oid"),
                {"aid": str(account_id), "oid": str(org_id)},
            )
        with pytest.raises(EgressTokenMintDeniedError) as owner_exc:
            await assert_run_broker_token_mintable(session_factory=factory, org_id=org_id, run_id=run_id)
        assert owner_exc.value.reason == "owner_state_revoked"
        issued = await ModuloCredentialIssuer().issue_for_run(
            session_factory=factory,
            org_id=org_id,
            run_id=run_id,
            node_id="n1",
            sandbox_timeout=120,
        )
        assert issued is None
    finally:
        await _cleanup_seeded(db_engine, seeded)
