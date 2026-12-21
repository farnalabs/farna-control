"""SNAP-01/SNAP-04 integration proofs on real Postgres.

Covers: the base-cell run records populated snapshot rows for every closed
slot; a minted snapshot row cannot be updated (DB trigger); and a paused run
resumed after live configuration changed dispatches from the frozen snapshot
for both the model endpoint and the execution-environment binding.
"""

from __future__ import annotations

import json
import uuid
from typing import Any

import pytest
from cryptography.fernet import Fernet
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncEngine, async_sessionmaker

import farna.core.model_backend_hub as model_backend_hub
import farna.core.pipeline_execution as pe
from farna.binding_snapshot import (
    clear_run_binding_snapshot,
    frozen_environment_profile,
    get_run_binding_snapshot,
    snapshot_by_slot,
)
from farna.core.bundled_runner import runner_dispatch
from farna.core.bundled_runner.runner_dispatch import SandboxDispatchUnboundError
from farna.core.pipeline_engine import node_runner
from farna.core.pipeline_engine.decorator import set_model_backend_hub
from farna.core.pipeline_engine.executor import PipelineExecutor
from farna.db.crud.run import create_run
from farna.db.rls import set_rls_org
from farna.settings import get_settings

pytestmark = pytest.mark.integration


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
                "INSERT INTO pipelines (id, organisation_id, name, account_id, max_concurrent_runs, "
                "lock_wait_timeout_seconds, node_timeout_seconds, run_context_defaults, graph_nodes_json, "
                "default_autonomy_level, visibility) VALUES (:id, :oid, :name, :aid, 10, 30, 300, '{}'::json, "
                "'[]'::json, 'manual_approval', 'org')"
            ),
            {"id": str(pipeline_id), "oid": str(org_id), "aid": str(account_id), "name": f"SnapPipe {pipeline_id.hex[:6]}"},
        )
        if profile_id is not None:
            await conn.execute(
                text(
                    "INSERT INTO environment_profiles (id, organisation_id, name, provider_type, image_ref, "
                    "capabilities_json, config_json, network_policy, initialisation_strategy, secret_refs_json, "
                    "persistence_policy, status, account_id, visibility) VALUES (:id, :oid, :name, :pt, "
                    "'python:3.12-slim', CAST(:caps AS json), CAST(:cfg AS json), 'outbound', 'git_clone', '[]'::json, "
                    "'ephemeral', 'active', :aid, 'org')"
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
                "INSERT INTO model_backends (id, organisation_id, name, display_name, provider, model_id, "
                "credentials_ciphertext, default_params, account_id, status, visibility, tier, cost_tracking, currency) "
                "VALUES (:id, :oid, :name, :display, 'custom', :mid, :ct, CAST(:params AS json), :aid, 'active', "
                "'org', 'native', 'enabled', 'USD')"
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
            if row["slot"] in {"model_endpoint", "execution_environment"}:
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
    """A distinct model-judge backend used by an eval is frozen and registered in the hub."""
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
    eval_id = uuid.uuid4()
    async with db_engine.begin() as conn:
        await conn.execute(
            text("INSERT INTO evals (id, organisation_id, pipeline_id, account_id, eval_type, name, config_json, version) VALUES (:id, :oid, :pid, :aid, 'model_judge', 'judge', CAST(:config AS json), 1)"),
            {
                "id": str(eval_id),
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
            await conn.execute(text("DELETE FROM evals WHERE id = :id"), {"id": str(eval_id)})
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
                "INSERT INTO agents (id, organisation_id, name, prompt_template, account_id, is_executable, "
                "prompt_always_visible, prompt_version_history, connector_type_refs, "
                "required_environment_capabilities, retry_policy) "
                "VALUES (:id, :oid, :name, 't', :aid, true, false, '[]'::json, '[]'::json, '[]'::json, '{}'::json)"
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
            await conn.execute(text("DELETE FROM agents WHERE id = :id"), {"id": str(agent_id)})
        await _cleanup(db_engine, org_id, account_id, pipeline_id, snapshot_id, profile_id, backend_id)
