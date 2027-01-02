"""SNAP-01/SNAP-02/SNAP-04 integration proofs on real Postgres.

Covers: the base-cell run records populated snapshot rows for every closed
slot; a minted snapshot row cannot be updated (DB trigger); a paused run
resumed after live configuration changed dispatches from the frozen snapshot
for both the model endpoint and the execution-environment binding; and the
historical run record, receipt source and evidence export keep rendering the
original snapshot values after live binding configuration is changed and
removed, without any live binding/config lookup.
"""

from __future__ import annotations

import base64
import json
import re
import uuid
from typing import Any
from unittest.mock import patch

import pytest
from cryptography.fernet import Fernet
from sqlalchemy import event, text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncEngine, async_sessionmaker

import farna.core.model_backend_hub as model_backend_hub
import farna.core.pipeline_execution as pe
from farna.api.routes import audit as audit_route
from farna.api.routes import runs as runs_module
from farna.auth.jwt import TenantPrincipal
from farna.binding_snapshot import (
    clear_run_binding_snapshot,
    frozen_environment_profile,
    get_run_binding_snapshot,
    snapshot_by_slot,
)
from farna.core.bundled_runner import runner_dispatch
from farna.core.bundled_runner.runner_dispatch import SandboxDispatchUnboundError
from farna.core.evidence_pack.manifest import RUN_RECORD_FILE, sha256_hex
from farna.core.pipeline_engine import node_runner
from farna.core.pipeline_engine.decorator import set_model_backend_hub
from farna.core.pipeline_engine.executor import PipelineExecutor
from farna.core.release_evidence.collect import collect_release_records
from farna.core.secret_patterns import SENSITIVE_VALUE_MASK
from farna.db.background import apply_background_grant
from farna.db.crud.run import create_run
from farna.db.rls import set_rls_org
from farna.settings import Settings, get_settings
from tests.integration._agent_cleanup import delete_agent_rows

pytestmark = pytest.mark.integration

_RAW_AUTHORIZATION = "Bearer ghp_00112233445566778899aabbccddeeff00112233"
_RAW_API_KEY = "sk-live-raw-binding-secret"


async def _seed_org_account(engine: AsyncEngine) -> tuple[uuid.UUID, uuid.UUID]:
    org_id = uuid.uuid4()
    account_id = uuid.uuid4()
    async with engine.begin() as conn:
        await conn.execute(
            text("INSERT INTO organisations (id, name, slug, settings_json) VALUES (:id, :name, :slug, '{}'::json)"),
            {"id": str(org_id), "name": f"SnapOrg {org_id.hex[:6]}", "slug": f"snap-{org_id.hex[:8]}"},
        )
        await conn.execute(
            text("INSERT INTO accounts (id, email, display_name, auth_provider, active, password_hash) VALUES (:id, :email, :name, 'local', true, 'hash')"),
            {"id": str(account_id), "email": f"snap-{account_id.hex[:8]}@example.com", "name": "Snap User"},
        )
    return org_id, account_id


async def _seed_pipeline_and_profile(
    engine: AsyncEngine,
    org_id: uuid.UUID,
    account_id: uuid.UUID,
    *,
    provider_type: str | None,
    profile_capabilities: list[str] | None = None,
    profile_config: dict[str, Any] | None = None,
) -> tuple[uuid.UUID, uuid.UUID | None]:
    pipeline_id = uuid.uuid4()
    profile_id: uuid.UUID | None = None
    if provider_type is not None:
        profile_id = uuid.uuid4()
    async with engine.begin() as conn:
        await conn.execute(
            text(
                "INSERT INTO pipelines (id, organisation_id, name, account_id, max_concurrent_runs, lock_wait_timeout_seconds, "
                "node_timeout_seconds, run_context_defaults, graph_nodes_json, default_autonomy_level, visibility, workspace_id"
                ") VALUES (:id, :oid, :name, :aid, 10, 30, 300, '{}'::json, '[]'::json, 'manual_approval', 'org', test_default_"
                "workspace(:oid))"
            ),
            {"id": str(pipeline_id), "oid": str(org_id), "aid": str(account_id), "name": f"SnapPipe {pipeline_id.hex[:6]}"},
        )
        if profile_id is not None:
            await conn.execute(
                text(
                    "INSERT INTO environment_profiles (id, organisation_id, name, provider_type, image_ref, capabilities_json, config_json, network_policy, initialisation_strategy, secret_refs_json, persistence_policy, status, account_id, visibility, workspace_id) VALUES (:id, :oid, :name, :pt, 'python:3.12-slim', CAST(:caps AS json), CAST(:cfg AS json), 'outbound', 'git_clone', '[]'::json, 'ephemeral', 'active', :aid, 'org', test_default_workspace(:oid))"  # noqa: E501
                ),
                {
                    "id": str(profile_id),
                    "oid": str(org_id),
                    "aid": str(account_id),
                    "name": f"SnapProfile {profile_id.hex[:6]}",
                    "pt": provider_type,
                    "caps": json.dumps(profile_capabilities or []),
                    "cfg": json.dumps(profile_config or {}),
                },
            )
    return pipeline_id, profile_id


def _hitl_graph(node_a: str, node_b: str, backend_id: str, gate_config: dict[str, Any]) -> dict[str, Any]:
    return {
        "nodes": [
            {
                "id": node_a,
                "agent_id": str(uuid.uuid4()),
                "role": "agent",
                "prompt_template": "Hello {{ state.run_context.input.name }}",
                "model_backend_id": backend_id,
            },
            {
                "id": node_b,
                "agent_id": str(uuid.uuid4()),
                "role": "agent",
                "prompt_template": "Bye {{ state.run_context.input.name }}",
                "model_backend_id": backend_id,
            },
        ],
        "edges": [
            {
                "id": "e1",
                "source": node_a,
                "target": node_b,
                "type": "normal",
                "hitl_review_config": gate_config,
            }
        ],
    }


async def _seed_snapshot(
    engine: AsyncEngine,
    org_id: uuid.UUID,
    pipeline_id: uuid.UUID,
    graph: dict[str, Any],
    *,
    environment_profile_id: uuid.UUID | None = None,
    model_pins: list[dict[str, Any]] | None = None,
) -> uuid.UUID:
    snapshot_id = uuid.uuid4()
    async with engine.begin() as conn:
        await conn.execute(
            text(
                "INSERT INTO pipeline_snapshots (id, pipeline_id, organisation_id, snapshot_version, graph_json, "
                "connector_bindings_json, schema_pins_json, prompt_pins_json, model_backend_pins_json, "
                "run_context_defaults, config_json, environment_profile_id) VALUES (:id, :pid, :oid, 1, "
                "CAST(:graph AS json), '[]'::json, '[]'::json, '[]'::json, CAST(:pins AS json), '{}'::json, "
                "'{}'::json, :env)"
            ),
            {
                "id": str(snapshot_id),
                "pid": str(pipeline_id),
                "oid": str(org_id),
                "graph": json.dumps(graph),
                "pins": json.dumps(model_pins or []),
                "env": str(environment_profile_id) if environment_profile_id else None,
            },
        )
    return snapshot_id


async def _seed_model_backend(
    engine: AsyncEngine,
    org_id: uuid.UUID,
    account_id: uuid.UUID,
    *,
    model_id: str,
    fixture_map: dict[str, str],
) -> uuid.UUID:
    backend_id = uuid.uuid4()
    ciphertext = Fernet(get_settings().fernet_key.encode()).encrypt(b"unused-key")
    async with engine.begin() as conn:
        await conn.execute(
            text(
                "INSERT INTO model_backends (id, organisation_id, name, display_name, provider, model_id, credentials_ciphertext, default_params, account_id, status, visibility, tier, cost_tracking, currency, workspace_id) VALUES (:id, :oid, :name, :display, 'custom', :mid, :ct, CAST(:params AS json), :aid, 'active', 'org', 'native', 'enabled', 'USD', test_default_workspace(:oid))"  # noqa: E501
            ),
            {
                "id": str(backend_id),
                "oid": str(org_id),
                "name": f"snap-{backend_id.hex[:6]}",
                "display": "Snap Backend",
                "mid": model_id,
                "ct": ciphertext,
                "params": json.dumps({"fixture_map": fixture_map}),
                "aid": str(account_id),
            },
        )
    return backend_id


async def _create_minted_run(
    engine: AsyncEngine,
    org_id: uuid.UUID,
    account_id: uuid.UUID,
    pipeline_id: uuid.UUID,
    snapshot_id: uuid.UUID,
    *,
    input_payload: dict[str, Any],
    monkeypatch: pytest.MonkeyPatch,
    provider_type: str | None = None,
) -> uuid.UUID:
    if provider_type == "local_docker":
        monkeypatch.setenv("FARNA_CONTROL_DOCKER_HOST", "unix:///var/run/docker.sock")
        monkeypatch.delenv("FARNA_CONTROL_E2B_API_KEY", raising=False)
    else:
        monkeypatch.setenv("FARNA_CONTROL_E2B_API_KEY", "integration-e2b-key")
        monkeypatch.delenv("FARNA_CONTROL_DOCKER_HOST", raising=False)
    factory = async_sessionmaker(engine, expire_on_commit=False)
    async with factory() as session, session.begin():
        await set_rls_org(session, org_id)
        from farna.db.rls import set_rls_execution_context

        await set_rls_execution_context(session)
        run = await create_run(
            session,
            org_id=org_id,
            pipeline_id=pipeline_id,
            snapshot_id=snapshot_id,
            trigger_type="manual",
            input_payload=input_payload,
            account_id=account_id,
        )
        assert isinstance(run.id, uuid.UUID)
        return run.id


async def _cleanup(
    engine: AsyncEngine,
    org_id: uuid.UUID,
    account_id: uuid.UUID,
    pipeline_id: uuid.UUID,
    snapshot_id: uuid.UUID,
    profile_id: uuid.UUID | None,
    backend_id: uuid.UUID | None,
) -> None:
    async with engine.begin() as conn:
        await conn.execute(text("DELETE FROM runs WHERE pipeline_id = :pid"), {"pid": str(pipeline_id)})
        await conn.execute(text("DELETE FROM pipeline_snapshots WHERE id = :sid"), {"sid": str(snapshot_id)})
        await conn.execute(text("DELETE FROM pipelines WHERE id = :pid"), {"pid": str(pipeline_id)})
        if profile_id is not None:
            await conn.execute(text("DELETE FROM environment_profiles WHERE id = :id"), {"id": str(profile_id)})
        if backend_id is not None:
            await conn.execute(text("DELETE FROM model_backends WHERE id = :id"), {"id": str(backend_id)})


async def test_base_cell_run_snapshots_every_slot_and_rejects_update(
    db_engine: AsyncEngine,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    org_id, account_id = await _seed_org_account(db_engine)
    pipeline_id, profile_id = await _seed_pipeline_and_profile(db_engine, org_id, account_id, provider_type="e2b")
    backend_id = await _seed_model_backend(
        db_engine,
        org_id,
        account_id,
        model_id="planner-model",
        fixture_map={"hi": "hello"},
    )
    graph = {
        "nodes": [
            {
                "id": "node-1",
                "node_type": "agent",
                "model_class": "builder",
                "model_backend_id": str(backend_id),
                "_model_origin": "node_model_class",
                "_resolved_model": "planner-model",
                "_model_requested_class": "builder",
                "_model_served_identity": "planner-model",
                "_model_served_origin": "gateway_served_class",
            }
        ],
        "edges": [],
    }
    pins = [{"agent_id": str(uuid.uuid4()), "model_backend_id": str(backend_id), "model_id": "planner-model"}]
    snapshot_id = await _seed_snapshot(
        db_engine,
        org_id,
        pipeline_id,
        graph,
        environment_profile_id=profile_id,
        model_pins=pins,
    )
    try:
        run_id = await _create_minted_run(
            db_engine,
            org_id,
            account_id,
            pipeline_id,
            snapshot_id,
            input_payload={},
            monkeypatch=monkeypatch,
            provider_type="e2b",
        )
        factory = async_sessionmaker(db_engine, expire_on_commit=False)
        async with factory() as session, session.begin():
            await set_rls_org(session, org_id)
            rows = list(
                (
                    await session.execute(
                        text(
                            "SELECT slot, contract_version, adapter_identifier, adapter_version, adapter_digest, "
                            "manifest_digest, resolved_capabilities, capability_deltas, model_requested_classes, "
                            "model_requested_identities, model_served_identities, model_identity_origins, "
                            "model_identity_provenance, binding_config FROM run_binding_snapshots WHERE run_id = :rid"
                        ),
                        {"rid": str(run_id)},
                    )
                ).mappings()
            )
        assert len(rows) == 8
        assert {row["slot"] for row in rows} == {
            "agent_runtime",
            "model_endpoint",
            "execution_environment",
            "rules_projection",
            "policy_decision",
            "policy_enforcement",
            "tracker",
            "source_host",
        }
        for row in rows:
            assert row["contract_version"] == "1.0"
            assert row["adapter_identifier"]
            assert row["adapter_version"]
            assert row["adapter_digest"].startswith("sha256:")
            assert row["manifest_digest"].startswith("sha256:")
            if row["slot"] in {"model_endpoint", "execution_environment", "policy_decision", "policy_enforcement"}:
                assert row["resolved_capabilities"]
            else:
                assert not row["resolved_capabilities"]
                assert row["adapter_identifier"] == f"unbound:{row['slot']}"
                assert all(delta["reason"] == "unbound" for delta in row["capability_deltas"])
            assert isinstance(row["capability_deltas"], list)
            assert set(row["model_identity_provenance"]) == {
                "model_requested_classes",
                "model_requested_identities",
                "model_served_identities",
                "model_identity_origins",
            }
            assert isinstance(row["binding_config"], dict)
        model_row = next(row for row in rows if row["slot"] == "model_endpoint")
        assert model_row["model_requested_classes"] == ["builder"]
        assert model_row["model_requested_identities"] == ["planner-model"]
        assert model_row["model_served_identities"] == ["planner-model"]
        assert model_row["model_identity_origins"] == [
            "gateway_served_class",
            "graph_resolved_model",
            "model_backend_pin",
            "node_model_class",
        ]
        assert model_row["model_identity_provenance"]["model_requested_classes"]["provenance_class"] == "derived"
        assert model_row["model_identity_provenance"]["model_served_identities"]["provenance_class"] == "derived"
        assert model_row["model_identity_provenance"]["model_served_identities"]["method"] == "run_snapshot.node_model_served_identity_resolution"
        assert model_row["resolved_capabilities"] == ["completion.invoke", "completion.stream", "health.probe"]
        assert {delta["capability"] for delta in model_row["capability_deltas"]} == {
            "completion.structured",
            "embeddings.create",
            "model.list",
            "usage.report",
        }
        execution_row = next(row for row in rows if row["slot"] == "execution_environment")
        assert execution_row["adapter_identifier"] == "e2b"
        assert execution_row["binding_config"]["environment_profile"]["provider_type"] == "e2b"
        assert execution_row["resolved_capabilities"] == [
            "isolation.enforce",
            "log.tail",
            "workspace.create",
            "workspace.exec",
            "workspace.file.read",
            "workspace.file.write",
            "workspace.teardown",
        ]
        assert {delta["capability"] for delta in execution_row["capability_deltas"]} == {"egress.mediate"}
        for policy_slot in ("policy_decision", "policy_enforcement"):
            policy_row = next(row for row in rows if row["slot"] == policy_slot)
            policy_pin = policy_row["binding_config"]["policy_bundle"]
            assert policy_row["adapter_identifier"] == policy_pin["bundle_id"]
            assert policy_row["adapter_digest"] == f"sha256:{policy_pin['digest']}"
            assert policy_pin["read_only"] is True

        async with db_engine.connect() as conn:
            row_id = (await conn.execute(text("SELECT id FROM run_binding_snapshots WHERE run_id = :rid LIMIT 1"), {"rid": str(run_id)})).scalar_one()
        with pytest.raises(DBAPIError, match="immutable after mint"):
            async with db_engine.begin() as conn:
                await conn.execute(
                    text("UPDATE run_binding_snapshots SET adapter_identifier = 'tampered' WHERE id = :id"),
                    {"id": str(row_id)},
                )
        async with db_engine.connect() as conn:
            persisted = (
                await conn.execute(
                    text("SELECT adapter_identifier FROM run_binding_snapshots WHERE id = :id"),
                    {"id": str(row_id)},
                )
            ).scalar_one()
        assert persisted != "tampered"
    finally:
        await _cleanup(db_engine, org_id, account_id, pipeline_id, snapshot_id, profile_id, backend_id)


async def test_paused_run_resume_uses_frozen_model_identity_after_live_change(
    db_engine: AsyncEngine,
    migrated_db_url: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    org_id, account_id = await _seed_org_account(db_engine)
    pipeline_id, profile_id = await _seed_pipeline_and_profile(db_engine, org_id, account_id, provider_type="local")
    assert profile_id is not None
    backend_id = await _seed_model_backend(
        db_engine,
        org_id,
        account_id,
        model_id="snapshot-model",
        fixture_map={
            "Hello World": json.dumps({"greeting": "hi"}),
            "Bye World": json.dumps({"farewell": "bye"}),
        },
    )
    gate_config: dict[str, Any] = {
        "review_id": "hitl_review_a_b",
        "human_only": False,
        "overdue_threshold_minutes": 60,
        "required_team_id": None,
    }
    graph = _hitl_graph("a", "b", str(backend_id), gate_config)
    pins = [{"agent_id": str(uuid.uuid4()), "model_backend_id": str(backend_id), "model_id": "snapshot-model"}]
    snapshot_id = await _seed_snapshot(
        db_engine,
        org_id,
        pipeline_id,
        graph,
        environment_profile_id=profile_id,
        model_pins=pins,
    )
    recorded_model_ids: list[str] = []
    original_build_backend = model_backend_hub._build_backend

    def _spy_build_backend(provider: str, model_id: str, creds: dict[str, Any], default_params: dict[str, Any]) -> Any:
        recorded_model_ids.append(model_id)
        return original_build_backend(provider, model_id, creds, default_params)

    monkeypatch.setattr(model_backend_hub, "_build_backend", _spy_build_backend)
    run_id = await _create_minted_run(
        db_engine,
        org_id,
        account_id,
        pipeline_id,
        snapshot_id,
        input_payload={"name": "World"},
        monkeypatch=monkeypatch,
    )
    added_backend_id: uuid.UUID | None = None
    try:
        claim_token = await pe.claim_run_async(db_engine, str(run_id), str(org_id))
        assert claim_token is not None
        conn_string = migrated_db_url.replace("+asyncpg", "").replace("+psycopg", "")
        executor = PipelineExecutor(db_engine, checkpointer_conn_string=conn_string)
        try:
            final = await executor.execute(
                run_id=run_id,
                org_id=org_id,
                input_payload={"name": "World"},
                claim_token=claim_token,
            )
        finally:
            set_model_backend_hub(None)
            clear_run_binding_snapshot()
        assert final.status == "awaiting_human"
        async with db_engine.connect() as conn:
            review_id = (
                await conn.execute(
                    text("SELECT review_id FROM hitl_claims WHERE organisation_id = :oid AND run_id = :rid LIMIT 1"),
                    {"oid": str(org_id), "rid": str(run_id)},
                )
            ).scalar_one()
            await conn.execute(
                text("UPDATE hitl_claims SET decision = 'approved', decision_at = now(), decision_payload = CAST(:payload AS json) WHERE organisation_id = :oid AND run_id = :rid AND review_id = :gid"),
                {
                    "payload": json.dumps({"action": "approved", "review_id": str(review_id)}),
                    "oid": str(org_id),
                    "rid": str(run_id),
                    "gid": str(review_id),
                },
            )
            await conn.commit()
        added_backend_id = await _seed_model_backend(
            db_engine,
            org_id,
            account_id,
            model_id="added-live-model",
            fixture_map={"Hello World": json.dumps({"greeting": "injected"})},
        )
        async with db_engine.begin() as conn:
            await conn.execute(
                text("UPDATE model_backends SET model_id = 'changed-live-model', provider = 'openai', name = 'changed-live-name', default_params = '{}'::json WHERE id = :id"),
                {"id": str(backend_id)},
            )
        outcome = await pe.resume_run(
            async_engine=db_engine,
            run_id=str(run_id),
            org_id=str(org_id),
            resume_data={"action": "approved", "review_id": str(review_id)},
        )
        assert outcome.get("status") == "complete"
        assert "snapshot-model" in recorded_model_ids
        assert "changed-live-model" not in recorded_model_ids
        assert "added-live-model" not in recorded_model_ids
    finally:
        set_model_backend_hub(None)
        clear_run_binding_snapshot()
        if added_backend_id is not None:
            async with db_engine.begin() as conn:
                await conn.execute(text("DELETE FROM model_backends WHERE id = :id"), {"id": str(added_backend_id)})
        await _cleanup(db_engine, org_id, account_id, pipeline_id, snapshot_id, profile_id, backend_id)


async def test_paused_run_resume_sandbox_dispatch_uses_frozen_profile_after_live_change(
    db_engine: AsyncEngine,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    org_id, account_id = await _seed_org_account(db_engine)
    pipeline_id, profile_id = await _seed_pipeline_and_profile(db_engine, org_id, account_id, provider_type="local_docker")
    assert profile_id is not None
    snapshot_id = await _seed_snapshot(
        db_engine,
        org_id,
        pipeline_id,
        {"nodes": [{"id": "n1"}], "edges": []},
        environment_profile_id=profile_id,
    )
    run_id = await _create_minted_run(
        db_engine,
        org_id,
        account_id,
        pipeline_id,
        snapshot_id,
        input_payload={},
        monkeypatch=monkeypatch,
        provider_type="local_docker",
    )
    try:
        async with db_engine.begin() as conn:
            await conn.execute(text("UPDATE runs SET status = 'awaiting_human' WHERE id = :rid"), {"rid": str(run_id)})
            await conn.execute(
                text("UPDATE environment_profiles SET provider_type = 'e2b' WHERE id = :id"),
                {"id": str(profile_id)},
            )
        executor = PipelineExecutor(db_engine)
        await executor._init_model_backend_hub(org_id, run_id=run_id)
        snapshots = get_run_binding_snapshot()
        assert snapshots is not None
        slot = snapshot_by_slot(snapshots)["execution_environment"]
        assert frozen_environment_profile(slot).provider_type == "local_docker"

        async def _live_loader(*_args: Any, **_kwargs: Any) -> Any:
            raise AssertionError("resumed dispatch must not load the live environment profile")

        monkeypatch.setattr(runner_dispatch, "load_environment_profile", _live_loader)
        node_runner.set_conformance_ctx(
            async_sessionmaker(db_engine, expire_on_commit=False),
            org_id,
            profile_id,
            pipeline_id,
            [],
            False,
            run_id,
        )
        with pytest.raises(SandboxDispatchUnboundError, match="local_docker"):
            await node_runner._resolve_sandbox_dispatch_route_for_run({"_org_id": str(org_id)}, None)
    finally:
        node_runner._conformance_ctx_cv.set(None)
        clear_run_binding_snapshot()
        await _cleanup(db_engine, org_id, account_id, pipeline_id, snapshot_id, profile_id, None)


async def test_live_environment_binding_change_after_mint_does_not_alter_execution_snapshot(
    db_engine: AsyncEngine,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """EXEC-03: changing the live environment binding after mint leaves the pinned execution snapshot unchanged."""
    from farna.binding_snapshot import binding_snapshot_payload, load_run_binding_snapshot_in_session
    from farna.db.rls import set_rls_execution_context
    from farna.execution_environment_capabilities import EXECUTION_ENVIRONMENT_REQUIRED_CAPABILITIES

    org_id, account_id = await _seed_org_account(db_engine)
    pipeline_id, profile_id = await _seed_pipeline_and_profile(db_engine, org_id, account_id, provider_type="e2b")
    assert profile_id is not None
    snapshot_id = await _seed_snapshot(
        db_engine,
        org_id,
        pipeline_id,
        {"nodes": [{"id": "n1"}], "edges": []},
        environment_profile_id=profile_id,
    )
    run_id = await _create_minted_run(
        db_engine,
        org_id,
        account_id,
        pipeline_id,
        snapshot_id,
        input_payload={},
        monkeypatch=monkeypatch,
        provider_type="e2b",
    )
    factory = async_sessionmaker(db_engine, expire_on_commit=False)
    try:
        async with factory() as session, session.begin():
            await set_rls_org(session, org_id)
            await set_rls_execution_context(session)
            initial = await load_run_binding_snapshot_in_session(session, org_id=org_id, run_id=run_id)
        assert initial is not None
        original_payload = binding_snapshot_payload(initial)
        assert original_payload is not None
        original_execution = next(slot for slot in original_payload["slots"] if slot["slot"] == "execution_environment")
        assert original_execution["adapter_identifier"] == "e2b"
        assert original_execution["contract_version"] == "1.0"
        assert original_execution["adapter_digest"].startswith("sha256:")
        assert original_execution["manifest_digest"].startswith("sha256:")
        assert set(original_execution["resolved_capabilities"]) >= EXECUTION_ENVIRONMENT_REQUIRED_CAPABILITIES
        assert original_execution["capability_deltas"]

        async with db_engine.begin() as conn:
            updated = await conn.execute(
                text("UPDATE environment_profiles SET name = 'changed-live-binding', provider_type = 'local', image_ref = 'changed:image', capabilities_json = CAST(:caps AS json), config_json = CAST(:cfg AS json) WHERE id = :id"),
                {"id": str(profile_id), "caps": json.dumps(["changed.capability"]), "cfg": json.dumps({"changed": True})},
            )
        assert updated.rowcount == 1

        async with factory() as session, session.begin():
            await set_rls_org(session, org_id)
            await set_rls_execution_context(session)
            after = await load_run_binding_snapshot_in_session(session, org_id=org_id, run_id=run_id)
        assert after is not None
        after_payload = binding_snapshot_payload(after)
        assert after_payload == original_payload
        after_execution = next(slot for slot in after_payload["slots"] if slot["slot"] == "execution_environment")
        assert after_execution == original_execution
    finally:
        await _cleanup(db_engine, org_id, account_id, pipeline_id, snapshot_id, profile_id, None)


async def test_paused_run_conformance_uses_frozen_snapshot_after_live_profile_changes(
    db_engine: AsyncEngine,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Live environment-profile changes after mint do not alter conformance decisions."""
    from farna.core.check_engine import CheckDefinition, CheckType
    from farna.core.guardrails.conformance import check_node_start

    org_id, account_id = await _seed_org_account(db_engine)
    pipeline_id, profile_id = await _seed_pipeline_and_profile(
        db_engine,
        org_id,
        account_id,
        provider_type="e2b",
        profile_capabilities=["docker"],
    )
    assert profile_id is not None
    snapshot_id = await _seed_snapshot(
        db_engine,
        org_id,
        pipeline_id,
        {"nodes": [], "edges": []},
        environment_profile_id=profile_id,
    )
    run_id = await _create_minted_run(
        db_engine,
        org_id,
        account_id,
        pipeline_id,
        snapshot_id,
        input_payload={},
        monkeypatch=monkeypatch,
        provider_type="e2b",
    )

    def _guardrail(name: str, capabilities: list[str]) -> CheckDefinition:
        return CheckDefinition(
            id=uuid.uuid4(),
            org_id=org_id,
            pipeline_id=pipeline_id,
            name=name,
            check_type=CheckType.GUARDRAIL,
            config={"action": "block", "interception_point": "input", "required_capabilities": capabilities},
            failure_behaviour="block",
        )

    factory = async_sessionmaker(db_engine, expire_on_commit=False)
    try:
        before = await check_node_start(
            factory,
            org_id=org_id,
            pipeline_id=pipeline_id,
            node_id="n1",
            connector_instance_ids=[],
            environment_profile_id=profile_id,
            agent_id=None,
            claimed_guardrails=[_guardrail("g-docker", ["docker"])],
            run_id=run_id,
        )
        assert before.blocked is False
        assert before.state == "present"

        async with db_engine.begin() as conn:
            await conn.execute(
                text("UPDATE environment_profiles SET capabilities_json = '[]'::json, status = 'inactive' WHERE id = :id"),
                {"id": str(profile_id)},
            )
        after_live_removal = await check_node_start(
            factory,
            org_id=org_id,
            pipeline_id=pipeline_id,
            node_id="n1",
            connector_instance_ids=[],
            environment_profile_id=profile_id,
            agent_id=None,
            claimed_guardrails=[_guardrail("g-docker", ["docker"])],
            run_id=run_id,
        )
        assert after_live_removal.blocked is False
        assert after_live_removal.state == "present"

        async with db_engine.begin() as conn:
            await conn.execute(
                text("UPDATE environment_profiles SET capabilities_json = '[\"git\"]'::json, status = 'active' WHERE id = :id"),
                {"id": str(profile_id)},
            )
        after_live_addition = await check_node_start(
            factory,
            org_id=org_id,
            pipeline_id=pipeline_id,
            node_id="n1",
            connector_instance_ids=[],
            environment_profile_id=profile_id,
            agent_id=None,
            claimed_guardrails=[_guardrail("g-git", ["git"])],
            run_id=run_id,
        )
        assert after_live_addition.blocked is True
        assert after_live_addition.state == "unknown"
    finally:
        await _cleanup(db_engine, org_id, account_id, pipeline_id, snapshot_id, profile_id, None)


async def test_schema_contract_provider_reads_frozen_backend_after_live_change(
    db_engine: AsyncEngine,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The schema-contract provider comes from the minted snapshot after a live backend change."""
    from farna.binding_snapshot import ensure_run_binding_snapshot_in_session, set_run_binding_snapshot
    from farna.core.pipeline_engine.sandbox_agent.provisioning import _resolve_provider_id_from_agent

    org_id, account_id = await _seed_org_account(db_engine)
    pipeline_id, profile_id = await _seed_pipeline_and_profile(db_engine, org_id, account_id, provider_type="local")
    assert profile_id is not None
    backend_id = await _seed_model_backend(
        db_engine,
        org_id,
        account_id,
        model_id="frozen-model",
        fixture_map={"hi": "hello"},
    )
    graph = {
        "nodes": [
            {
                "id": "n1",
                "node_type": "agent",
                "model_backend_id": str(backend_id),
                "_resolved_model": "frozen-model",
            }
        ],
        "edges": [],
    }
    snapshot_id = await _seed_snapshot(
        db_engine,
        org_id,
        pipeline_id,
        graph,
        environment_profile_id=profile_id,
    )
    run_id = await _create_minted_run(
        db_engine,
        org_id,
        account_id,
        pipeline_id,
        snapshot_id,
        input_payload={},
        monkeypatch=monkeypatch,
    )
    factory = async_sessionmaker(db_engine, expire_on_commit=False)
    try:
        async with factory() as session, session.begin():
            await set_rls_org(session, org_id)
            from farna.db.rls import set_rls_execution_context

            await set_rls_execution_context(session)
            snapshots = await ensure_run_binding_snapshot_in_session(session, org_id=org_id, run_id=run_id)
        assert snapshots is not None
        async with db_engine.begin() as conn:
            await conn.execute(
                text("UPDATE model_backends SET provider = 'openai' WHERE id = :id"),
                {"id": str(backend_id)},
            )
        set_run_binding_snapshot(snapshots, run_id=run_id)
        try:
            provider = await _resolve_provider_id_from_agent(
                factory,
                None,
                node_def={"model_backend_id": str(backend_id)},
            )
        finally:
            clear_run_binding_snapshot()
        assert provider == "custom"
    finally:
        await _cleanup(db_engine, org_id, account_id, pipeline_id, snapshot_id, profile_id, backend_id)


async def test_run_snapshot_freezes_model_judge_backend_for_hub(
    db_engine: AsyncEngine,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A distinct model-judge backend used by a check is frozen and registered in the hub."""
    org_id, account_id = await _seed_org_account(db_engine)
    pipeline_id, profile_id = await _seed_pipeline_and_profile(db_engine, org_id, account_id, provider_type="local")
    assert profile_id is not None
    primary_id = await _seed_model_backend(
        db_engine,
        org_id,
        account_id,
        model_id="agent-model",
        fixture_map={"Hi": json.dumps({"ok": True})},
    )
    judge_id = await _seed_model_backend(
        db_engine,
        org_id,
        account_id,
        model_id="judge-model",
        fixture_map={"Judge": json.dumps({"pass": True})},
    )
    check_id = uuid.uuid4()
    async with db_engine.begin() as conn:
        await conn.execute(
            text("INSERT INTO checks (id, organisation_id, pipeline_id, account_id, check_type, name, config_json, version) VALUES (:id, :oid, :pid, :aid, 'model_judge', 'judge', CAST(:config AS json), 1)"),
            {
                "id": str(check_id),
                "oid": str(org_id),
                "pid": str(pipeline_id),
                "aid": str(account_id),
                "config": json.dumps({"backing": {"kind": "model_backend", "model_backend_id": str(judge_id)}}),
            },
        )
    graph = {"nodes": [{"id": "n1", "node_type": "agent", "model_backend_id": str(primary_id)}], "edges": []}
    snapshot_id = await _seed_snapshot(
        db_engine,
        org_id,
        pipeline_id,
        graph,
        environment_profile_id=profile_id,
        model_pins=[{"node_id": "n1", "model_backend_id": str(primary_id)}],
    )
    run_id = await _create_minted_run(
        db_engine,
        org_id,
        account_id,
        pipeline_id,
        snapshot_id,
        input_payload={},
        monkeypatch=monkeypatch,
    )
    hub = None
    try:
        executor = PipelineExecutor(db_engine)
        hub = await executor._init_model_backend_hub(org_id, run_id=run_id)
        assert hub is not None
        assert await hub.get(primary_id) is not None
        assert await hub.get(judge_id) is not None
    finally:
        set_model_backend_hub(None)
        clear_run_binding_snapshot()
        if hub is not None:
            await hub.__aexit__(None, None, None)
        async with db_engine.begin() as conn:
            await conn.execute(text("DELETE FROM checks WHERE id = :id"), {"id": str(check_id)})
            await conn.execute(text("DELETE FROM model_backends WHERE id = :id"), {"id": str(judge_id)})
        await _cleanup(db_engine, org_id, account_id, pipeline_id, snapshot_id, profile_id, primary_id)


async def test_paused_run_resume_fails_closed_when_frozen_model_backend_is_disabled(
    db_engine: AsyncEngine,
    migrated_db_url: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Operator deactivation blocks a minted paused run at resume validation."""
    org_id, account_id = await _seed_org_account(db_engine)
    pipeline_id, profile_id = await _seed_pipeline_and_profile(db_engine, org_id, account_id, provider_type="local")
    assert profile_id is not None
    backend_id = await _seed_model_backend(
        db_engine,
        org_id,
        account_id,
        model_id="snapshot-model",
        fixture_map={
            "Hello World": json.dumps({"greeting": "hi"}),
            "Bye World": json.dumps({"farewell": "bye"}),
        },
    )
    gate_config: dict[str, Any] = {
        "review_id": "hitl_review_a_b",
        "human_only": False,
        "overdue_threshold_minutes": 60,
        "required_team_id": None,
    }
    graph = _hitl_graph("a", "b", str(backend_id), gate_config)
    pins = [{"agent_id": str(uuid.uuid4()), "model_backend_id": str(backend_id), "model_id": "snapshot-model"}]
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
        input_payload={"name": "World"},
        monkeypatch=monkeypatch,
    )
    try:
        claim_token = await pe.claim_run_async(db_engine, str(run_id), str(org_id))
        assert claim_token is not None
        conn_string = migrated_db_url.replace("+asyncpg", "").replace("+psycopg", "")
        executor = PipelineExecutor(db_engine, checkpointer_conn_string=conn_string)
        try:
            final = await executor.execute(
                run_id=run_id,
                org_id=org_id,
                input_payload={"name": "World"},
                claim_token=claim_token,
            )
        finally:
            from farna.core.pipeline_engine.decorator import set_model_backend_hub

            set_model_backend_hub(None)
            clear_run_binding_snapshot()
        assert final.status == "awaiting_human"
        async with db_engine.connect() as conn:
            review_id = (
                await conn.execute(
                    text("SELECT review_id FROM hitl_claims WHERE organisation_id = :oid AND run_id = :rid LIMIT 1"),
                    {"oid": str(org_id), "rid": str(run_id)},
                )
            ).scalar_one()
            await conn.execute(
                text("UPDATE hitl_claims SET decision = 'approved', decision_at = now(), decision_payload = CAST(:payload AS json) WHERE organisation_id = :oid AND run_id = :rid AND review_id = :gid"),
                {
                    "payload": json.dumps({"action": "approved", "review_id": str(review_id)}),
                    "oid": str(org_id),
                    "rid": str(run_id),
                    "gid": str(review_id),
                },
            )
            await conn.commit()
        async with db_engine.begin() as conn:
            await conn.execute(
                text("UPDATE model_backends SET status = 'disabled' WHERE id = :id"),
                {"id": str(backend_id)},
            )
        outcome = await pe.resume_run(
            async_engine=db_engine,
            run_id=str(run_id),
            org_id=str(org_id),
            resume_data={"action": "approved", "review_id": str(review_id)},
        )
        assert outcome.get("status") == "failed"
        async with db_engine.connect() as conn:
            row = (
                (
                    await conn.execute(
                        text("SELECT status, error_detail FROM runs WHERE id = :rid"),
                        {"rid": str(run_id)},
                    )
                )
                .mappings()
                .one()
            )
        assert row["status"] == "failed"
        assert "MODEL_BACKEND_INACTIVE" in (row["error_detail"] or "")
    finally:
        from farna.core.pipeline_engine.decorator import set_model_backend_hub

        set_model_backend_hub(None)
        clear_run_binding_snapshot()
        await _cleanup(db_engine, org_id, account_id, pipeline_id, snapshot_id, profile_id, backend_id)


async def test_paused_run_runner_bindings_use_frozen_facts_after_live_profile_deletion_and_backend_change(
    db_engine: AsyncEngine,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Paused run runner-binding dispatch is independent of live profile/agent/binding/backend config."""
    import farna.core.model_backend_hub as model_backend_hub
    from farna.binding_snapshot import ensure_run_binding_snapshot_in_session, set_run_binding_snapshot
    from farna.db.rls import set_rls_execution_context

    org_id, account_id = await _seed_org_account(db_engine)
    pipeline_id, profile_id = await _seed_pipeline_and_profile(
        db_engine,
        org_id,
        account_id,
        provider_type="local",
        profile_config={"allow_runner_env_bindings": True},
    )
    assert profile_id is not None
    agent_id = uuid.uuid4()
    binding_id = uuid.uuid4()
    backend_id = await _seed_model_backend(
        db_engine,
        org_id,
        account_id,
        model_id="bound-model",
        fixture_map={},
    )
    async with db_engine.begin() as conn:
        await conn.execute(
            text(
                "INSERT INTO agents (id, organisation_id, name, prompt_template, account_id, is_executable, prompt_always_visible, prompt_version_history, connector_type_refs, required_environment_capabilities, retry_policy, workspace_id) VALUES (:id, :oid, :name, 't', :aid, true, false, '[]'::json, '[]'::json, '[]'::json, '{}'::json, test_default_workspace(:oid))"  # noqa: E501
            ),
            {"id": str(agent_id), "oid": str(org_id), "name": "frozen-agent", "aid": str(account_id)},
        )
        await conn.execute(
            text("INSERT INTO agent_runner_bindings (id, organisation_id, agent_id, model_backend_id, target_env_var, source_field, account_id) VALUES (:id, :oid, :aid, :bid, :target, :source, :uid)"),
            {
                "id": str(binding_id),
                "oid": str(org_id),
                "aid": str(agent_id),
                "bid": str(backend_id),
                "target": "OPENCODE_API_KEY",
                "source": "api_key",
                "uid": str(account_id),
            },
        )
    graph = {
        "nodes": [
            {
                "id": "n1",
                "node_type": "sandbox_agent",
                "agent_id": str(agent_id),
                "model_backend_id": str(backend_id),
            }
        ],
        "edges": [],
    }
    snapshot_id = await _seed_snapshot(
        db_engine,
        org_id,
        pipeline_id,
        graph,
        environment_profile_id=profile_id,
        model_pins=[{"node_id": "n1", "model_backend_id": str(backend_id), "model_id": "bound-model"}],
    )
    run_id = await _create_minted_run(
        db_engine,
        org_id,
        account_id,
        pipeline_id,
        snapshot_id,
        input_payload={},
        monkeypatch=monkeypatch,
    )
    recorded_builds: list[tuple[str, str]] = []
    original_build = model_backend_hub._build_backend

    def _spy_build(provider: str, model_id: str, creds: dict[str, Any], default_params: dict[str, Any]) -> Any:
        recorded_builds.append((provider, model_id))
        return original_build(provider, model_id, creds, default_params)

    monkeypatch.setattr(model_backend_hub, "_build_backend", _spy_build)
    factory = async_sessionmaker(db_engine, expire_on_commit=False)
    try:
        async with db_engine.begin() as conn:
            await conn.execute(text("UPDATE runs SET status = 'awaiting_human' WHERE id = :rid"), {"rid": str(run_id)})
        async with factory() as session, session.begin():
            await set_rls_org(session, org_id)
            await set_rls_execution_context(session)
            snapshots = await ensure_run_binding_snapshot_in_session(session, org_id=org_id, run_id=run_id)
        assert snapshots is not None
        # Paused-run live mutations: profile deleted, binding removed (agent cascade),
        # agent name changed, live backend identity/config changed.
        async with db_engine.begin() as conn:
            await conn.execute(text("DELETE FROM environment_profiles WHERE id = :id"), {"id": str(profile_id)})
            await conn.execute(text("DELETE FROM agent_runner_bindings WHERE id = :id"), {"id": str(binding_id)})
            await conn.execute(text("UPDATE agents SET name = 'changed-live-agent' WHERE id = :id"), {"id": str(agent_id)})
            await conn.execute(
                text("UPDATE model_backends SET name = 'changed-live-name', provider = 'openai', model_id = 'changed-live-model', default_params = '{}'::json WHERE id = :id"),
                {"id": str(backend_id)},
            )
        set_run_binding_snapshot(snapshots, run_id=run_id)
        node_runner.set_conformance_ctx(
            factory,
            org_id,
            str(profile_id),
            pipeline_id,
            [],
            False,
            run_id,
        )
        resolved = await node_runner._sandbox_resolve_runner_bindings(
            agent_id=agent_id,
            session_factory=factory,
            org_id=str(org_id),
            run_id=str(run_id),
            node_id="n1",
        )
        assert resolved == {"OPENCODE_API_KEY": "unused-key"}
        assert recorded_builds == [("custom", "bound-model")]
    finally:
        node_runner._conformance_ctx_cv.set(None)
        clear_run_binding_snapshot()
        async with db_engine.begin() as conn:
            await delete_agent_rows(conn, org_id=org_id, agent_ids=[agent_id])
        await _cleanup(db_engine, org_id, account_id, pipeline_id, snapshot_id, profile_id, backend_id)


async def _seed_historical_live_config(
    engine: AsyncEngine,
    org_id: uuid.UUID,
    account_id: uuid.UUID,
    backend_id: uuid.UUID,
) -> dict[str, uuid.UUID]:
    """Seed the live agent, runner binding and connector rows a mint freezes."""
    agent_id = uuid.uuid4()
    binding_id = uuid.uuid4()
    connector_id = uuid.uuid4()
    async with engine.begin() as conn:
        await conn.execute(
            text(
                "INSERT INTO agents (id, organisation_id, name, prompt_template, account_id, is_executable, prompt_always_visible, prompt_version_history, connector_type_refs, required_environment_capabilities, retry_policy, model_backend_id, workspace_id) VALUES (:id, :oid, :name, 't', :aid, true, false, '[]'::json, CAST(:refs AS json), CAST(:caps AS json), '{}'::json, :bid, test_default_workspace(:oid))"  # noqa: E501
            ),
            {
                "id": str(agent_id),
                "oid": str(org_id),
                "name": "snapshot-agent",
                "aid": str(account_id),
                "refs": json.dumps([{"type": "github"}]),
                "caps": json.dumps(["workspace.exec"]),
                "bid": str(backend_id),
            },
        )
        await conn.execute(
            text("INSERT INTO agent_runner_bindings (id, organisation_id, agent_id, model_backend_id, target_env_var, source_field, account_id) VALUES (:id, :oid, :aid, :bid, :target, :source, :uid)"),
            {
                "id": str(binding_id),
                "oid": str(org_id),
                "aid": str(agent_id),
                "bid": str(backend_id),
                "target": "OPENCODE_API_KEY",
                "source": "api_key",
                "uid": str(account_id),
            },
        )
        await conn.execute(
            text(
                "INSERT INTO connector_instances (id, organisation_id, name, connector_type_id, account_id, credentials_ciphertext, config_json, allowed_operations, status, workspace_id) VALUES (:id, :oid, :name, 'github', :aid, :cred, '{}'::json, CAST(:ops AS json), 'active', test_default_workspace(:oid))"  # noqa: E501
            ),
            {
                "id": str(connector_id),
                "oid": str(org_id),
                "aid": str(account_id),
                "name": "snapshot-connector",
                "cred": b"not-a-real-secret",
                "ops": json.dumps(["read"]),
            },
        )
    return {"agent_id": agent_id, "binding_id": binding_id, "connector_id": connector_id}


def _historical_settings(db_url: str) -> Settings:
    return Settings(
        database_url=db_url,
        secret_key="a" * 32,
        fernet_key="a" * 32,
        csrf_enabled=False,
        auth_rate_limit_enabled=False,
        redis_url="",
        admin_password="",
    )


class _SqlRecorder:
    """Collect every SQL statement executed on an engine during a block."""

    def __init__(self) -> None:
        self.statements: list[str] = []

    def __call__(self, _conn: Any, _cursor: Any, statement: str, _parameters: Any, _context: Any, _executemany: bool) -> None:
        self.statements.append(" ".join(statement.lower().split()))


async def _historical_reads(
    *,
    run_id: uuid.UUID,
    app_factory: async_sessionmaker[Any],
    principal: TenantPrincipal,
    settings: Settings,
) -> tuple[dict[str, Any] | None, dict[str, Any] | None, dict[str, Any]]:
    """Drive the real run-record and evidence-export read paths.

    The run-detail response is the run record and the first-run receipt's data
    source; the evidence pack's signed ``run-record.json`` carries the same
    record for an offline auditor.
    """
    run_response = await runs_module.get_run_status(
        run_id,
        factory=app_factory,
        principal=principal,
    )
    run_record_payload = run_response.model_dump(mode="json")["binding_snapshot"]
    with patch.object(audit_route, "_audit_session_factory", lambda _settings: app_factory):
        pack = await audit_route.evidence_pack_endpoint(
            run_id=str(run_id),
            settings=settings,
            principal=principal,
        )
    record_bytes = base64.b64decode(pack["files"][RUN_RECORD_FILE]["content_b64"])
    evidence_record = json.loads(record_bytes)
    return run_record_payload, evidence_record["binding_snapshot"], pack


async def test_historical_reads_resolve_from_snapshot_after_live_config_update_and_removal(
    db_engine: AsyncEngine,
    app_engine: AsyncEngine,
    db_url: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """SNAP-02: historical reads render snapshot values after live config change/removal."""
    org_id, account_id = await _seed_org_account(db_engine)
    pipeline_id, profile_id = await _seed_pipeline_and_profile(
        db_engine,
        org_id,
        account_id,
        provider_type="e2b",
        profile_config={"headers": {"Authorization": _RAW_AUTHORIZATION}, "api_key": _RAW_API_KEY},
    )
    assert profile_id is not None
    backend_id = await _seed_model_backend(
        db_engine,
        org_id,
        account_id,
        model_id="snapshot-model",
        fixture_map={"Hello": "hi"},
    )
    live = await _seed_historical_live_config(db_engine, org_id, account_id, backend_id)
    agent_id = live["agent_id"]
    binding_id = live["binding_id"]
    connector_id = live["connector_id"]
    graph = {
        "nodes": [
            {
                "id": "n1",
                "node_type": "sandbox_agent",
                "agent_id": str(agent_id),
                "model_backend_id": str(backend_id),
                "model_class": "builder",
                "_model_origin": "node_model_class",
                "_resolved_model": "snapshot-model",
                "connector_binding": {"instance_id": str(connector_id)},
            }
        ],
        "edges": [],
    }
    pins = [{"agent_id": str(agent_id), "model_backend_id": str(backend_id), "model_id": "snapshot-model"}]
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
        provider_type="e2b",
    )
    principal = TenantPrincipal(
        username="snapshot-admin",
        organisation_id=org_id,
        account_id=account_id,
        org_role="admin",
    )
    app_factory = async_sessionmaker(app_engine, expire_on_commit=False, autobegin=False)
    settings = _historical_settings(db_url)
    recorder = _SqlRecorder()
    event.listen(app_engine.sync_engine, "before_cursor_execute", recorder)
    try:
        original_payload, original_evidence_snapshot, pack = await _historical_reads(
            run_id=run_id,
            app_factory=app_factory,
            principal=principal,
            settings=settings,
        )
        assert pack["manifest"]["run_record_file"] == RUN_RECORD_FILE
        assert original_payload is not None
        assert original_payload["schema_version"] == "1"
        assert original_evidence_snapshot == original_payload
        slots = {slot["slot"]: slot for slot in original_payload["slots"]}
        assert len(slots) == 8
        model_slot = slots["model_endpoint"]
        assert model_slot["model_requested_classes"] == ["builder"]
        assert model_slot["model_requested_identities"] == ["snapshot-model"]
        model_backends = model_slot["binding_config"]["model_backends"]
        assert len(model_backends) == 1
        assert model_backends[0]["model_backend_id"] == str(backend_id)
        assert model_backends[0]["name"] == f"snap-{backend_id.hex[:6]}"
        assert model_backends[0]["provider"] == "custom"
        assert model_backends[0]["model_id"] == "snapshot-model"
        execution_slot = slots["execution_environment"]
        assert execution_slot["adapter_identifier"] == "e2b"
        execution_config = execution_slot["binding_config"]
        assert execution_config["environment_profile"]["id"] == str(profile_id)
        assert execution_config["environment_profile"]["name"] == f"SnapProfile {profile_id.hex[:6]}"
        assert execution_config["environment_profile"]["provider_type"] == "e2b"
        agent_entries = execution_config["conformance_agents"]
        assert len(agent_entries) == 1
        assert agent_entries[0]["agent_id"] == str(agent_id)
        assert agent_entries[0]["name"] == "snapshot-agent"
        assert agent_entries[0]["required_environment_capabilities"] == ["workspace.exec"]
        assert agent_entries[0]["connector_type_refs"] == [{"type": "github"}]
        assert agent_entries[0]["runner_bindings"] == [
            {
                "target_env_var": "OPENCODE_API_KEY",
                "source_field": "api_key",
                "model_backend_id": str(backend_id),
            }
        ]
        connector_entries = execution_config["conformance_connectors"]
        assert len(connector_entries) == 1
        assert connector_entries[0]["connector_instance_id"] == str(connector_id)
        assert connector_entries[0]["status"] == "active"
        assert connector_entries[0]["connector_type_id"] == "github"
        assert connector_entries[0]["allowed_operations"] == ["read"]
        runner_backends = execution_config["runner_binding_backends"]
        assert len(runner_backends) == 1
        assert runner_backends[0]["model_backend_id"] == str(backend_id)
        assert runner_backends[0]["model_id"] == "snapshot-model"
        frozen_profile_config = execution_config["environment_profile"]["config_json"]
        assert frozen_profile_config["headers"]["Authorization"] == f"Bearer {SENSITIVE_VALUE_MASK}"
        assert frozen_profile_config["api_key"] == SENSITIVE_VALUE_MASK
        for rendered in (original_payload, original_evidence_snapshot):
            assert rendered is not None
            rendered_text = json.dumps(rendered)
            assert _RAW_AUTHORIZATION not in rendered_text
            assert _RAW_API_KEY not in rendered_text
        async with db_engine.connect() as conn:
            stored_binding_config = (
                await conn.execute(
                    text("SELECT binding_config FROM run_binding_snapshots WHERE run_id = :rid AND slot = 'execution_environment'"),
                    {"rid": str(run_id)},
                )
            ).scalar_one()
        stored_profile_config = stored_binding_config["environment_profile"]["config_json"]
        assert stored_profile_config["headers"]["Authorization"] == _RAW_AUTHORIZATION
        assert stored_profile_config["api_key"] == _RAW_API_KEY
        record_bytes = base64.b64decode(pack["files"][RUN_RECORD_FILE]["content_b64"])
        async with app_factory() as session, session.begin():
            await apply_background_grant(session, org_id)
            collected = await collect_release_records(session, org_id=org_id, tickets=[], explicit_run_ids=[run_id])
        assert len(collected.runs) == 1
        assert collected.runs[0].record_sha256 == sha256_hex(record_bytes)

        # Update every live binding/config row the snapshot froze.
        async with db_engine.begin() as conn:
            await conn.execute(
                text("UPDATE model_backends SET name = 'changed-live-name', provider = 'openai', model_id = 'changed-live-model', default_params = '{}'::json WHERE id = :id"),
                {"id": str(backend_id)},
            )
            await conn.execute(
                text("UPDATE environment_profiles SET name = 'changed-live-profile', provider_type = 'local_docker', image_ref = 'changed:image', capabilities_json = CAST(:caps AS json), config_json = CAST(:cfg AS json) WHERE id = :id"),
                {"id": str(profile_id), "caps": json.dumps(["changed.capability"]), "cfg": json.dumps({"changed": True})},
            )
            await conn.execute(
                text("UPDATE agents SET name = 'changed-live-agent', required_environment_capabilities = CAST(:caps AS json), connector_type_refs = CAST(:refs AS json), model_backend_id = NULL WHERE id = :id"),
                {
                    "id": str(agent_id),
                    "caps": json.dumps(["changed.capability"]),
                    "refs": json.dumps([{"changed": True}]),
                },
            )
            await conn.execute(
                text("UPDATE agent_runner_bindings SET target_env_var = 'CHANGED_ENV', source_field = 'changed_field' WHERE id = :id"),
                {"id": str(binding_id)},
            )
            await conn.execute(
                text("UPDATE connector_instances SET status = 'disabled', connector_type_id = 'changed-type', allowed_operations = CAST(:ops AS json) WHERE id = :id"),
                {"id": str(connector_id), "ops": json.dumps(["changed.op"])},
            )

        updated_payload, updated_evidence_snapshot, _pack = await _historical_reads(
            run_id=run_id,
            app_factory=app_factory,
            principal=principal,
            settings=settings,
        )
        assert updated_payload == original_payload
        assert updated_evidence_snapshot == original_payload

        # Remove the live binding configuration entirely.
        async with db_engine.begin() as conn:
            await conn.execute(text("DELETE FROM agents WHERE id = :id"), {"id": str(agent_id)})
            await conn.execute(text("DELETE FROM connector_instances WHERE id = :id"), {"id": str(connector_id)})
            await conn.execute(text("DELETE FROM environment_profiles WHERE id = :id"), {"id": str(profile_id)})
            await conn.execute(text("DELETE FROM model_backends WHERE id = :id"), {"id": str(backend_id)})

        removed_payload, removed_evidence_snapshot, _pack = await _historical_reads(
            run_id=run_id,
            app_factory=app_factory,
            principal=principal,
            settings=settings,
        )

        assert removed_payload == original_payload
        assert removed_evidence_snapshot == original_payload
        # The snapshot itself was read; no live adapter/binding/config row was.
        assert any("run_binding_snapshots" in statement for statement in recorder.statements)
        forbidden_tables = (
            "model_backends",
            "environment_profiles",
            "agents",
            "connector_instances",
            "agent_runner_bindings",
        )
        for table in forbidden_tables:
            pattern = re.compile(rf"\b(?:from|join)\s+(?:public\.)?{re.escape(table)}\b")
            matches = [statement for statement in recorder.statements if pattern.search(statement)]
            assert not matches, f"historical read touched live table {table}: {matches}"
    finally:
        event.remove(app_engine.sync_engine, "before_cursor_execute", recorder)
        async with db_engine.begin() as conn:
            await conn.execute(text("DELETE FROM agents WHERE id = :id"), {"id": str(agent_id)})
            await conn.execute(text("DELETE FROM connector_instances WHERE id = :id"), {"id": str(connector_id)})
        await _cleanup(db_engine, org_id, account_id, pipeline_id, snapshot_id, profile_id, backend_id)


async def test_workspace_rules_compiled_digest_is_pinned_in_run_snapshot_and_survives_live_source_edits(
    db_engine: AsyncEngine,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """RULES-02: the run snapshot records the compiled rules digest and historical reads keep it."""
    compiled_digest = "sha256:" + "d" * 64
    org_id, account_id = await _seed_org_account(db_engine)
    pipeline_id, profile_id = await _seed_pipeline_and_profile(db_engine, org_id, account_id, provider_type="e2b")
    graph = {"nodes": [{"id": "node-1", "node_type": "manual", "position": {"x": 0, "y": 0}}], "edges": []}
    snapshot_id = await _seed_snapshot(db_engine, org_id, pipeline_id, graph, environment_profile_id=profile_id)
    rules_state = {
        "repository_url": "https://github.com/farnalabs/farna-control",
        "repository_ref": "main",
        "source_files": {".farna/resources/rules/house.md": "original source"},
        "compiled_artefact": {"stack_tuple": "python-uv-pytest", "digest": compiled_digest},
        "compiled_artefact_digest": compiled_digest,
        "pinned_digest": compiled_digest,
        "compiled_at": "2026-12-24T12:00:00+00:00",
    }
    async with db_engine.begin() as conn:
        await conn.execute(
            text("UPDATE organisations SET workspace_rules_json = CAST(:rules AS json) WHERE id = :oid"),
            {"oid": str(org_id), "rules": json.dumps(rules_state)},
        )
    try:
        run_id = await _create_minted_run(
            db_engine,
            org_id,
            account_id,
            pipeline_id,
            snapshot_id,
            input_payload={},
            monkeypatch=monkeypatch,
            provider_type="e2b",
        )
        factory = async_sessionmaker(db_engine, expire_on_commit=False)
        async with factory() as session, session.begin():
            await set_rls_org(session, org_id)
            rows = (
                (
                    await session.execute(
                        text("SELECT binding_config FROM run_binding_snapshots WHERE run_id = :rid AND slot = 'rules_projection'"),
                        {"rid": str(run_id)},
                    )
                )
                .mappings()
                .all()
            )
        assert len(rows) == 1
        recorded = rows[0]["binding_config"]
        if isinstance(recorded, str):
            recorded = json.loads(recorded)
        assert recorded["compiled_artefact_digest"] == compiled_digest

        changed_state = {**rules_state, "source_files": {".farna/resources/rules/house.md": "changed repository source"}}
        async with db_engine.begin() as conn:
            await conn.execute(
                text("UPDATE organisations SET workspace_rules_json = CAST(:rules AS json) WHERE id = :oid"),
                {"oid": str(org_id), "rules": json.dumps(changed_state)},
            )
        from farna.binding_snapshot import load_run_binding_snapshot_in_session

        async with factory() as session, session.begin():
            await set_rls_org(session, org_id)
            snapshots = await load_run_binding_snapshot_in_session(session, org_id=org_id, run_id=run_id)
        assert snapshots is not None
        rules_slot = next(snapshot for snapshot in snapshots if snapshot.slot == "rules_projection")
        assert rules_slot.binding_config["compiled_artefact_digest"] == compiled_digest
    finally:
        await _cleanup(db_engine, org_id, account_id, pipeline_id, snapshot_id, profile_id, None)
