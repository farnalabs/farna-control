"""SNAP-01/SNAP-04 persistence proofs: mint, immutability, frozen reuse."""

from __future__ import annotations

import logging
import uuid
from collections.abc import AsyncGenerator
from dataclasses import replace
from pathlib import Path
from typing import Any, cast
from unittest.mock import AsyncMock

import pytest
from sqlalchemy import Table, delete, event, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker, create_async_engine

import farna.binding_snapshot.mint as binding_mint
import farna.catalogue_bundle_content as catalogue_bundle_content
import farna.catalogue_bundle_requirements as catalogue_requirements
import farna.core.agent_catalogue as agent_catalogue
from farna.binding_slots import BINDING_SNAPSHOT_SLOT_VALUES
from farna.binding_snapshot import (
    BindingSnapshotIncompleteError,
    BindingSnapshotMintRefusedError,
    ensure_run_binding_snapshot,
    ensure_run_binding_snapshot_in_session,
    frozen_endpoint_profile,
    load_run_binding_snapshot_in_session,
    load_run_binding_snapshots_in_session,
    mint_run_binding_snapshot_in_session,
    validate_complete_slot_set,
)
from farna.binding_snapshot.onboarding_snapshot import verify_run_snapshot_digest
from farna.binding_snapshot.schema import SlotBindingSnapshot
from farna.catalogue_bundle_requirements import (
    CatalogueBundleCapabilityMissingError,
    CatalogueBundleRequirements,
    CatalogueBundleStackMismatchError,
    CatalogueBundleUnknownError,
    CatalogueCapabilityRequirement,
    get_catalogue_bundle_requirements,
)
from farna.composition_root.binding_validation import (
    CAPABILITY_BINDING_REFUSAL_AUDIT_LOCK_TIMEOUT_MS,
    drain_pending_capability_refusal_audits,
)
from farna.core.agent_catalogue import (
    AgentCatalogueBundle,
    AgentCatalogueBundleContent,
    bundle_digest,
    catalogue_source_payload,
    get_agent_catalogue_bundle,
)
from farna.core.capability_manifest import load_capability_manifest
from farna.core.runtime_provider.hub import RuntimeProviderHub
from farna.db.crud.run import create_run
from farna.db.models.account import Account
from farna.db.models.agent import Agent
from farna.db.models.agent_runner_binding import AgentRunnerBinding
from farna.db.models.audit_event import AuditChainHead, AuditEvent
from farna.db.models.base import Base
from farna.db.models.check import Check
from farna.db.models.connector_instance import ConnectorInstance
from farna.db.models.environment_profile import EnvironmentProfile
from farna.db.models.journey import Journey
from farna.db.models.model_backend import ModelBackend
from farna.db.models.observation_capture import ObservationCapture
from farna.db.models.organisation import Organisation
from farna.db.models.pipeline import Pipeline
from farna.db.models.pipeline_snapshot import PipelineSnapshot
from farna.db.models.policy_decision import PolicyDecisionRecord
from farna.db.models.run import Run
from farna.db.models.run_binding_snapshot import RunBindingSnapshot, RunBindingSnapshotImmutableError
from farna.db.models.system_config import SystemConfig
from farna.db.models.team import Team
from farna.endpoint_profiles import GATEWAY_ENDPOINT_BINDING, EndpointProfileConfigurationError
from farna.port_contracts import Port
from farna.ports import REFUSAL_MISSING_REQUIRED_CAPABILITY, BindingDecision, BindingRefusedError, CapabilityProbeResult, UnboundSlotError
from farna.ports.source_host import CAPABILITY_REPO_WRITE, SOURCE_HOST_REQUIRED_CAPABILITIES
from farna.ports.tracker import CAPABILITY_TICKET_READ, CAPABILITY_WORK_ITEM_LIST, TRACKER_REQUIRED_CAPABILITIES
from farna.reference_bindings import reference_binding_payload, reference_degraded_modes
from tests.unit.pipeline_engine.conftest import FakeDispatchProvider

_ORG = uuid.UUID("00000000-0000-0000-0000-000000000011")
_PIPELINE = uuid.UUID("00000000-0000-0000-0000-0000000000a2")
_SNAPSHOT = uuid.UUID("00000000-0000-0000-0000-0000000000b2")
_ACCOUNT = uuid.UUID("00000000-0000-0000-0000-0000000000d2")
_ENV_PROFILE = uuid.UUID("00000000-0000-0000-0000-0000000000e2")
_BACKEND = uuid.uuid4()


@pytest.fixture(autouse=True)
def _registered_e2b_provider(monkeypatch: pytest.MonkeyPatch) -> None:
    hub = RuntimeProviderHub()
    hub.register("e2b", FakeDispatchProvider())
    monkeypatch.setattr("farna.core.runtime_provider.build_hub", lambda: hub)


_TABLES: list[Table] = cast(
    list[Table],
    [
        Organisation.__table__,
        Account.__table__,
        Team.__table__,
        Agent.__table__,
        AgentRunnerBinding.__table__,
        Pipeline.__table__,
        PipelineSnapshot.__table__,
        EnvironmentProfile.__table__,
        ConnectorInstance.__table__,
        ModelBackend.__table__,
        Run.__table__,
        PolicyDecisionRecord.__table__,
        Journey.__table__,
        Check.__table__,
        SystemConfig.__table__,
        ObservationCapture.__table__,
        AuditEvent.__table__,
        AuditChainHead.__table__,
        RunBindingSnapshot.__table__,
    ],
)


@pytest.fixture
async def engine() -> AsyncGenerator[AsyncEngine, None]:
    eng = create_async_engine("sqlite+aiosqlite://", echo=False)
    async with eng.begin() as conn:
        await conn.run_sync(lambda sync_conn: Base.metadata.create_all(sync_conn, tables=_TABLES))
        await conn.exec_driver_sql("PRAGMA foreign_keys = OFF")
    yield eng
    await eng.dispose()


@pytest.fixture
async def session(engine: AsyncEngine) -> AsyncGenerator[AsyncSession, None]:
    maker = async_sessionmaker(engine, expire_on_commit=False)
    async with maker() as s:
        yield s


async def _seed(
    session: AsyncSession,
    *,
    environment_profile_id: uuid.UUID | None = _ENV_PROFILE,
    pipeline_config: dict[str, Any] | None = None,
) -> None:
    session.add(Organisation(id=_ORG, name="snapshot org", slug="snapshot-org"))
    session.add(Account(id=_ACCOUNT, email="snapshot@example.com", display_name="snapshot"))
    session.add(Pipeline(id=_PIPELINE, organisation_id=_ORG, name="snapshot-pipeline", account_id=_ACCOUNT, visibility="org", workspace_id=uuid.uuid4()))
    session.add(
        EnvironmentProfile(
            id=_ENV_PROFILE,
            organisation_id=_ORG,
            name="snapshot-profile",
            provider_type="e2b",
            image_ref="python:3.12-slim",
            account_id=_ACCOUNT,
            visibility="org",
        )
    )
    session.add(
        ModelBackend(
            id=_BACKEND,
            organisation_id=_ORG,
            name="snapshot-backend",
            display_name="Snapshot Backend",
            provider="custom",
            model_id="planner-model",
            credentials_ciphertext=b"cipher",
            default_params={"fixture_map": {"hi": "hello"}},
            account_id=_ACCOUNT,
        )
    )
    graph_json = {
        "nodes": [
            {
                "id": "node-1",
                "node_type": "agent",
                "model_class": "builder",
                "model_backend_id": str(_BACKEND),
                "_model_origin": "node_model_class",
                "_resolved_model": "planner-model",
                "_model_requested_class": "builder",
                "_model_served_identity": "planner-model",
                "_model_served_origin": "gateway_served_class",
            }
        ],
        "edges": [],
    }
    session.add(
        PipelineSnapshot(
            id=_SNAPSHOT,
            organisation_id=_ORG,
            pipeline_id=_PIPELINE,
            snapshot_version=1,
            graph_json=graph_json,
            connector_bindings_json=[],
            schema_pins_json=[],
            prompt_pins_json=[],
            model_backend_pins_json=[{"agent_id": str(uuid.uuid4()), "model_backend_id": str(_BACKEND), "model_id": "planner-model"}],
            run_context_defaults={},
            environment_profile_id=environment_profile_id,
            config_json=dict(pipeline_config or {}),
        )
    )
    await session.flush()


async def _snapshot_rows(session: AsyncSession, run_id: uuid.UUID) -> list[RunBindingSnapshot]:
    result = await session.execute(select(RunBindingSnapshot).where(RunBindingSnapshot.run_id == run_id))
    return list(result.scalars().all())


def _static_binding(payload: dict[str, object]) -> object:
    manifest = load_capability_manifest(payload)

    class _StaticBinding:
        def manifest(self) -> object:
            return manifest

        def probe(self) -> CapabilityProbeResult:
            return CapabilityProbeResult(
                port=manifest.port.value,
                contract_version=manifest.contract_version,
                observed_capabilities=manifest.supported_capabilities,
                succeeded=True,
            )

    return _StaticBinding()


async def _seed_connector(
    session: AsyncSession,
    *,
    connector_type_id: str,
    status: str = "active",
    allowed_operations: list[str] | None = None,
) -> uuid.UUID:
    connector_id = uuid.uuid4()
    session.add(
        ConnectorInstance(
            id=connector_id,
            organisation_id=_ORG,
            name=f"{connector_type_id}-connector",
            connector_type_id=connector_type_id,
            account_id=_ACCOUNT,
            credentials_ciphertext=b"configured-connector-fixture",
            config_json={},
            allowed_operations=allowed_operations if allowed_operations is not None else [],
            visibility="org",
            status=status,
            tier="native",
        )
    )
    await session.flush()
    return connector_id


async def _bind_connector_nodes(session: AsyncSession, *, connector_ids: dict[str, uuid.UUID]) -> None:
    snapshot = await session.get(PipelineSnapshot, _SNAPSHOT)
    assert snapshot is not None
    graph = dict(snapshot.graph_json)
    nodes = list(graph.get("nodes") or [])
    for index, (slot, connector_id) in enumerate(connector_ids.items()):
        nodes.append(
            {
                "id": f"connector-node-{index}-{slot}",
                "node_type": "connector",
                "connector_binding": {"instance_id": str(connector_id)},
            }
        )
    graph["nodes"] = nodes
    snapshot.graph_json = graph
    await session.flush()


async def test_base_cell_run_records_populated_snapshot_for_every_slot(session: AsyncSession) -> None:
    await _seed(session)
    run = await create_run(
        session,
        org_id=_ORG,
        pipeline_id=_PIPELINE,
        snapshot_id=_SNAPSHOT,
        trigger_type="manual",
        input_payload={},
    )
    await session.flush()
    rows = await _snapshot_rows(session, run.id)
    assert len(rows) == len(BINDING_SNAPSHOT_SLOT_VALUES)
    assert tuple(sorted(row.slot for row in rows)) == tuple(sorted(BINDING_SNAPSHOT_SLOT_VALUES))
    slots = tuple(SlotBindingSnapshot.from_record(row) for row in rows)
    validate_complete_slot_set(slots)
    for row in rows:
        assert row.contract_version == "1.0"
        assert row.adapter_identifier
        assert row.adapter_digest.startswith("sha256:")
        assert row.manifest_digest.startswith("sha256:")
        if row.slot in {"model_endpoint", "execution_environment", "policy_decision", "policy_enforcement"}:
            assert row.resolved_capabilities
        else:
            assert not row.resolved_capabilities
            assert row.adapter_identifier == f"unbound:{row.slot}"
            assert row.capability_deltas
            assert all(delta["reason"] == "unbound" for delta in row.capability_deltas)
        assert isinstance(row.capability_deltas, list)
        assert set(row.model_identity_provenance) == {
            "model_requested_classes",
            "model_requested_identities",
            "model_served_identities",
            "model_identity_origins",
        }
        assert row.binding_config is not None
    model_row = next(row for row in rows if row.slot == "model_endpoint")
    assert model_row.model_requested_classes == ["builder"]
    assert model_row.model_requested_identities == ["planner-model"]
    assert model_row.model_served_identities == ["planner-model"]
    assert model_row.model_identity_origins == [
        "gateway_served_class",
        "graph_resolved_model",
        "model_backend_pin",
        "node_model_class",
    ]
    assert model_row.model_identity_provenance["model_requested_classes"]["provenance_class"] == "derived"
    assert model_row.model_identity_provenance["model_served_identities"]["provenance_class"] == "derived"
    assert model_row.model_identity_provenance["model_served_identities"]["method"] == "run_snapshot.node_model_served_identity_resolution"
    assert model_row.resolved_capabilities == ["completion.invoke", "completion.stream", "health.probe"]
    assert {delta["capability"] for delta in model_row.capability_deltas} == {
        "completion.structured",
        "embeddings.create",
        "model.list",
        "usage.report",
    }
    execution_row = next(row for row in rows if row.slot == "execution_environment")
    assert execution_row.adapter_identifier == "e2b"
    assert execution_row.binding_config["environment_profile"]["provider_type"] == "e2b"
    assert execution_row.resolved_capabilities == [
        "isolation.enforce",
        "log.tail",
        "workspace.create",
        "workspace.exec",
        "workspace.file.read",
        "workspace.file.write",
        "workspace.teardown",
    ]
    assert {delta["capability"] for delta in execution_row.capability_deltas} == {"egress.mediate"}


async def test_mint_pins_the_endpoint_profile_frozen_in_the_pipeline_config(session: AsyncSession) -> None:
    await _seed(
        session,
        pipeline_config={"endpoint_profile": {"profile": "gateway", "base_url": "http://127.0.0.1:8080/"}},
    )
    run = await create_run(
        session,
        org_id=_ORG,
        pipeline_id=_PIPELINE,
        snapshot_id=_SNAPSHOT,
        trigger_type="manual",
        input_payload={},
    )
    await session.flush()
    rows = await _snapshot_rows(session, run.id)
    model_row = next(row for row in rows if row.slot == "model_endpoint")
    model_snapshot = SlotBindingSnapshot.from_record(model_row)
    assert model_row.adapter_identifier == GATEWAY_ENDPOINT_BINDING
    assert frozen_endpoint_profile(model_snapshot) == {
        "profile": "gateway",
        "base_url": "http://127.0.0.1:8080",
    }


async def test_ensure_mints_the_endpoint_profile_from_the_frozen_snapshot_config(session: AsyncSession) -> None:
    await _seed(
        session,
        pipeline_config={"endpoint_profile": {"profile": "direct_provider", "provider": "OpenAI", "timeout_seconds": 15}},
    )
    legacy_run = Run(
        id=uuid.uuid4(),
        organisation_id=_ORG,
        pipeline_id=_PIPELINE,
        snapshot_id=_SNAPSHOT,
        trigger_type="manual",
        status="pending",
        run_number=1,
        input_hash="b" * 64,
        langgraph_thread_id=str(uuid.uuid4()),
    )
    session.add(legacy_run)
    await session.flush()

    snapshots = await ensure_run_binding_snapshot_in_session(session, org_id=_ORG, run_id=legacy_run.id)

    assert snapshots is not None
    model_snapshot = next(snapshot for snapshot in snapshots if snapshot.slot == "model_endpoint")
    assert model_snapshot.adapter_identifier == "direct-provider-endpoint"
    assert frozen_endpoint_profile(model_snapshot) == {
        "profile": "direct_provider",
        "provider": "openai",
        "base_url": "https://api.openai.com/v1",
        "timeout_seconds": 15.0,
    }


async def test_mint_rejects_an_invalid_endpoint_profile_in_the_frozen_pipeline_config(session: AsyncSession) -> None:
    await _seed(
        session,
        pipeline_config={"endpoint_profile": {"profile": "gateway", "base_url": "http://example.com"}},
    )
    with pytest.raises(EndpointProfileConfigurationError, match=r"endpoint_profile\.invalid_endpoint"):
        await create_run(
            session,
            org_id=_ORG,
            pipeline_id=_PIPELINE,
            snapshot_id=_SNAPSHOT,
            trigger_type="manual",
            input_payload={},
        )


async def test_run_creation_captures_the_immutable_onboarding_run_snapshot(session: AsyncSession) -> None:
    await _seed(session)
    session.info["_onboarding_source"] = {
        "provider": "github",
        "repository": "org/repo",
        "ref": "main",
        "commit_sha": "abc123",
    }
    run = await create_run(
        session,
        org_id=_ORG,
        pipeline_id=_PIPELINE,
        snapshot_id=_SNAPSHOT,
        trigger_type="manual",
        input_payload={},
    )
    session.info.pop("_onboarding_source", None)
    await session.flush()
    rows = await _snapshot_rows(session, run.id)
    execution_row = next(row for row in rows if row.slot == "execution_environment")
    stored = execution_row.binding_config["onboarding_run_snapshot"]
    assert stored["source"]["state"] == "supplied"
    assert stored["source"]["verified"] is False
    assert stored["source"]["commit_sha"] == "abc123"
    assert stored["environment"]["profile"]["state"] == "resolved"
    assert stored["environment"]["runtime"]["state"] == "resolved"
    assert stored["model"]["state"] == "resolved"
    assert stored["workflow"] == {
        "state": "resolved",
        "pipeline_id": str(_PIPELINE),
        "snapshot_id": str(_SNAPSHOT),
        "snapshot_version": 1,
    }
    assert verify_run_snapshot_digest(stored)
    stored_run = await session.get(Run, run.id)
    assert stored_run is not None
    assert "_onboarding_source" not in (stored_run.input_payload or {})


async def test_mint_refuses_missing_required_tracker_capability_without_adding_rows(session: AsyncSession) -> None:
    await _seed(session)
    payload = reference_binding_payload(Port.TRACKER)
    payload["required_capabilities"] = [capability for capability in payload["required_capabilities"] if capability != CAPABILITY_TICKET_READ]
    run_id = uuid.uuid4()
    with pytest.raises(BindingRefusedError) as exc_info:
        await binding_mint.mint_run_binding_snapshot_in_session(
            session,
            run_id=run_id,
            org_id=_ORG,
            pipeline_id=_PIPELINE,
            graph_json={"nodes": [], "edges": []},
            model_backend_pins_json=[],
            environment_profile_id=_ENV_PROFILE,
            tracker_binding=_static_binding(payload),
        )
    assert exc_info.value.code == REFUSAL_MISSING_REQUIRED_CAPABILITY
    assert exc_info.value.decision.missing_required == (CAPABILITY_TICKET_READ,)
    assert not await _snapshot_rows(session, run_id)


async def test_create_run_records_named_audit_for_required_capability_refusal(session: AsyncSession, monkeypatch: pytest.MonkeyPatch) -> None:
    await _seed(session)
    linear_id = await _seed_connector(session, connector_type_id="linear")
    await _bind_connector_nodes(session, connector_ids={"tracker": linear_id})
    payload = reference_binding_payload(Port.TRACKER)
    payload["required_capabilities"] = [capability for capability in payload["required_capabilities"] if capability != CAPABILITY_TICKET_READ]
    audit_factory = async_sessionmaker(session.bind, expire_on_commit=False)
    monkeypatch.setattr("farna.db.session.AsyncSessionLocal", audit_factory)
    append_audit = AsyncMock(return_value=True)
    monkeypatch.setattr("farna.core.audit_logger.background.append_background_audit_event", append_audit)
    with pytest.raises(BindingRefusedError, match=r"ticket\.read"):
        await create_run(
            session,
            org_id=_ORG,
            pipeline_id=_PIPELINE,
            snapshot_id=_SNAPSHOT,
            trigger_type="manual",
            input_payload={},
            connector_binding_resolver=lambda _surfaces: (_static_binding(payload), None),
        )
    # The refusal audit is deferred until the caller transaction ends, so no
    # fresh-session append is attempted while the caller can still hold the
    # organisation's audit-chain row lock.
    append_audit.assert_not_awaited()
    await session.rollback()
    await drain_pending_capability_refusal_audits(session)
    append_audit.assert_awaited_once()
    call_kwargs = append_audit.await_args.kwargs
    assert call_kwargs["org_id"] == _ORG
    assert call_kwargs["event_type"] == "run.binding_capability_refused"
    assert call_kwargs["resource_type"] == "pipeline"
    assert call_kwargs["resource_id"] == _PIPELINE
    assert call_kwargs["actor_source"] == "run_mint"
    assert call_kwargs["payload_json"] == {
        "pipeline_id": str(_PIPELINE),
        "attempted_snapshot_id": str(_SNAPSHOT),
        "trigger_type": "manual",
        "port": Port.TRACKER.value,
        "adapter_identifier": "linear",
        "refusal_code": REFUSAL_MISSING_REQUIRED_CAPABILITY,
        "missing_required_capabilities": [CAPABILITY_TICKET_READ],
    }
    assert call_kwargs["log_key"] == "run.binding_capability_refused.audit_append_failed"
    assert call_kwargs["lock_timeout_ms"] == CAPABILITY_BINDING_REFUSAL_AUDIT_LOCK_TIMEOUT_MS


async def test_create_run_refusal_audit_survives_rolled_back_transaction(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'audit-isolation.db'}", echo=False)
    try:
        async with engine.begin() as conn:
            await conn.run_sync(lambda sync_conn: Base.metadata.create_all(sync_conn, tables=_TABLES))
        maker = async_sessionmaker(engine, expire_on_commit=False)
        audit_maker = async_sessionmaker(engine, expire_on_commit=False)
        monkeypatch.setattr("farna.db.session.AsyncSessionLocal", audit_maker)
        async with maker() as session:
            await _seed(session)
            await session.commit()
            decision = BindingDecision(
                port="execution_environment",
                eligible=False,
                refusal_code=REFUSAL_MISSING_REQUIRED_CAPABILITY,
                missing_required=("workspace.exec",),
                capability_deltas=(),
                available_capabilities=frozenset(),
            )

            async def _refuse(*_args: Any, **_kwargs: Any) -> None:
                raise BindingRefusedError(decision, adapter_identity="e2b")

            monkeypatch.setattr("farna.composition_root.binding_validation.validate_snapshot_installation_bindings", _refuse)
            with pytest.raises(BindingRefusedError, match=r"workspace\.exec"):
                await create_run(
                    session,
                    org_id=_ORG,
                    pipeline_id=_PIPELINE,
                    snapshot_id=_SNAPSHOT,
                    trigger_type="manual",
                    input_payload={},
                )
            await session.rollback()
            await drain_pending_capability_refusal_audits(session)
        async with maker() as verify:
            audits = list((await verify.execute(select(AuditEvent).where(AuditEvent.organisation_id == _ORG))).scalars().all())
            runs = list((await verify.execute(select(Run).where(Run.pipeline_id == _PIPELINE))).scalars().all())
        assert not runs
        assert len(audits) == 1
        assert audits[0].event_type == "run.binding_capability_refused"
        assert audits[0].payload_json["port"] == "execution_environment"
        assert audits[0].payload_json["adapter_identifier"] == "e2b"
        assert audits[0].payload_json["missing_required_capabilities"] == ["workspace.exec"]
        assert audits[0].resource_type == "pipeline"
        assert audits[0].resource_id == _PIPELINE
    finally:
        await engine.dispose()


async def test_create_run_refusal_survives_audit_append_failure(
    session: AsyncSession,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    await _seed(session)
    linear_id = await _seed_connector(session, connector_type_id="linear")
    await _bind_connector_nodes(session, connector_ids={"tracker": linear_id})
    payload = reference_binding_payload(Port.TRACKER)
    payload["required_capabilities"] = [capability for capability in payload["required_capabilities"] if capability != CAPABILITY_TICKET_READ]
    monkeypatch.setattr("farna.db.session.AsyncSessionLocal", async_sessionmaker(session.bind, expire_on_commit=False))
    monkeypatch.setattr(
        "farna.core.audit_logger.background.append_audit_event",
        AsyncMock(side_effect=RuntimeError("audit store unavailable")),
    )
    caplog.set_level(logging.WARNING, logger="farna.core.audit_logger.background")
    with pytest.raises(BindingRefusedError, match=r"ticket\.read"):
        await create_run(
            session,
            org_id=_ORG,
            pipeline_id=_PIPELINE,
            snapshot_id=_SNAPSHOT,
            trigger_type="manual",
            input_payload={},
            connector_binding_resolver=lambda _surfaces: (_static_binding(payload), None),
        )
    await session.rollback()
    await drain_pending_capability_refusal_audits(session)
    assert "run.binding_capability_refused.audit_append_failed" in caplog.text


async def test_create_run_refusal_audit_survives_guardrail_skip_contention_on_rollback(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A caller audit write (guardrail.skipped) holds the audit-chain row lock.

    The refusal audit must still be persisted after the caller rolls back its
    transaction (which also discards guardrail.skipped) — never dropped by a
    lock-timeout while the caller transaction is still open.
    """
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'audit-contention.db'}", echo=False)

    @event.listens_for(engine.sync_engine, "connect")
    def _disable_pysqlite_implicit_transactions(dbapi_connection: Any, connection_record: Any) -> None:
        del connection_record
        dbapi_connection.isolation_level = None

    @event.listens_for(engine.sync_engine, "begin")
    def _emit_explicit_begin(connection: Any) -> None:
        connection.exec_driver_sql("BEGIN")

    try:
        async with engine.begin() as conn:
            await conn.run_sync(lambda sync_conn: Base.metadata.create_all(sync_conn, tables=_TABLES))
        maker = async_sessionmaker(engine, expire_on_commit=False)
        audit_maker = async_sessionmaker(engine, expire_on_commit=False)
        monkeypatch.setattr("farna.db.session.AsyncSessionLocal", audit_maker)
        monkeypatch.setattr("farna.core.guardrails.notify_guardrail_event", AsyncMock())
        async with maker() as session:
            await _seed(session)
            snapshot = await session.get(PipelineSnapshot, _SNAPSHOT)
            assert snapshot is not None
            snapshot.guardrail_pins_json = [
                {
                    "id": str(uuid.uuid4()),
                    "org_id": str(_ORG),
                    "pipeline_id": str(_PIPELINE),
                    "node_id": None,
                    "name": "ghost-block",
                    "check_type": "guardrail",
                    "config_json": {
                        "action": "observe",
                        "interception_point": "input",
                        "type": "regex",
                        "field": "body",
                        "pattern": r"GHOST_MARKER_\d{4}",
                    },
                    "failure_behaviour": "warn",
                    "pass_threshold": None,
                    "suite_id": None,
                    "is_muted": False,
                }
            ]
            snapshot.guardrail_pins_fingerprint = None
            await session.commit()
            payload = reference_binding_payload(Port.TRACKER)
            payload["required_capabilities"] = [capability for capability in payload["required_capabilities"] if capability != CAPABILITY_TICKET_READ]
            with pytest.raises(BindingRefusedError, match=r"ticket\.read"):
                await create_run(
                    session,
                    org_id=_ORG,
                    pipeline_id=_PIPELINE,
                    snapshot_id=_SNAPSHOT,
                    trigger_type="manual",
                    input_payload={"body": "clean"},
                    is_replay=True,
                    connector_binding_resolver=lambda _surfaces: (_static_binding(payload), None),
                )
            uncommitted_audits = (await session.execute(select(AuditEvent).where(AuditEvent.organisation_id == _ORG))).scalars().all()
            assert [event.event_type for event in uncommitted_audits] == ["guardrail.skipped"]
            await session.rollback()
            await drain_pending_capability_refusal_audits(session)
        async with maker() as verify:
            audits = list((await verify.execute(select(AuditEvent).where(AuditEvent.organisation_id == _ORG))).scalars().all())
            runs = list((await verify.execute(select(Run).where(Run.pipeline_id == _PIPELINE))).scalars().all())
        assert not runs
        assert len(audits) == 1
        assert audits[0].event_type == "run.binding_capability_refused"
        assert audits[0].payload_json["port"] == Port.TRACKER.value
        assert audits[0].payload_json["adapter_identifier"] == "linear"
        assert audits[0].payload_json["missing_required_capabilities"] == [CAPABILITY_TICKET_READ]
        assert audits[0].resource_type == "pipeline"
        assert audits[0].resource_id == _PIPELINE
    finally:
        await engine.dispose()


async def test_mint_persists_optional_source_host_capability_delta(session: AsyncSession) -> None:
    await _seed(session)
    payload = reference_binding_payload(Port.SOURCE_HOST)
    payload["optional_capabilities"] = [capability for capability in payload["optional_capabilities"] if capability != CAPABILITY_REPO_WRITE]
    run_id = uuid.uuid4()
    snapshots = await binding_mint.mint_run_binding_snapshot_in_session(
        session,
        run_id=run_id,
        org_id=_ORG,
        pipeline_id=_PIPELINE,
        graph_json={"nodes": [], "edges": []},
        model_backend_pins_json=[],
        environment_profile_id=_ENV_PROFILE,
        source_host_binding=_static_binding(payload),
    )
    source_snapshot = next(snapshot for snapshot in snapshots if snapshot.slot == Port.SOURCE_HOST.value)
    delta = next(entry for entry in source_snapshot.capability_deltas if entry.capability == CAPABILITY_REPO_WRITE)
    assert delta.display_row()["requirement"] == "optional"
    rows = await _snapshot_rows(session, run_id)
    source_row = next(row for row in rows if row.slot == Port.SOURCE_HOST.value)
    assert any(entry["capability"] == CAPABILITY_REPO_WRITE for entry in source_row.capability_deltas)
    restored = SlotBindingSnapshot.from_record(source_row)
    restored_delta = next(entry for entry in restored.capability_deltas if entry.capability == CAPABILITY_REPO_WRITE)
    assert restored_delta.display_row()["effect"]
    assert restored_delta.display_row()["reference"] == delta.reference


async def test_mint_binds_tracker_and_source_host_from_configured_connectors(session: AsyncSession) -> None:
    await _seed(session)
    linear_id = await _seed_connector(session, connector_type_id="linear")
    github_id = await _seed_connector(session, connector_type_id="github")
    await _bind_connector_nodes(session, connector_ids={"tracker": linear_id, "source_host": github_id})
    run = await create_run(
        session,
        org_id=_ORG,
        pipeline_id=_PIPELINE,
        snapshot_id=_SNAPSHOT,
        trigger_type="manual",
        input_payload={},
    )
    await session.flush()
    rows = await _snapshot_rows(session, run.id)
    tracker_row = next(row for row in rows if row.slot == "tracker")
    source_host_row = next(row for row in rows if row.slot == "source_host")
    assert tracker_row.adapter_identifier == "linear"
    assert set(tracker_row.resolved_capabilities) == set(TRACKER_REQUIRED_CAPABILITIES)
    assert tracker_row.binding_config["binding"] == "linear"
    tracker_delta = next(delta for delta in tracker_row.capability_deltas if delta["capability"] == CAPABILITY_WORK_ITEM_LIST)
    declared_mode = reference_degraded_modes(Port.TRACKER)[0]
    assert tracker_delta["reason"] == declared_mode["reason"]
    assert tracker_delta["effect"] == declared_mode["effect"]
    assert tracker_delta["required"] is False
    assert source_host_row.adapter_identifier == "github"
    assert set(source_host_row.resolved_capabilities) == {*SOURCE_HOST_REQUIRED_CAPABILITIES, CAPABILITY_REPO_WRITE}
    assert not source_host_row.capability_deltas


async def test_mint_binds_added_named_bindings_from_configured_connectors(session: AsyncSession) -> None:
    await _seed(session)
    jira_id = await _seed_connector(session, connector_type_id="jira")
    gitlab_id = await _seed_connector(session, connector_type_id="gitlab")
    await _bind_connector_nodes(session, connector_ids={"tracker": jira_id, "source_host": gitlab_id})
    run = await create_run(
        session,
        org_id=_ORG,
        pipeline_id=_PIPELINE,
        snapshot_id=_SNAPSHOT,
        trigger_type="manual",
        input_payload={},
    )
    await session.flush()
    rows = await _snapshot_rows(session, run.id)
    tracker_row = next(row for row in rows if row.slot == "tracker")
    source_host_row = next(row for row in rows if row.slot == "source_host")
    assert tracker_row.adapter_identifier == "jira"
    assert set(tracker_row.resolved_capabilities) == set(TRACKER_REQUIRED_CAPABILITIES)
    assert tracker_row.binding_config["binding"] == "jira"
    tracker_delta = next(delta for delta in tracker_row.capability_deltas if delta["capability"] == CAPABILITY_WORK_ITEM_LIST)
    declared_mode = reference_degraded_modes(Port.TRACKER)[0]
    assert tracker_delta["reason"] == declared_mode["reason"]
    assert tracker_delta["effect"] == declared_mode["effect"]
    assert source_host_row.adapter_identifier == "gitlab"
    assert set(source_host_row.resolved_capabilities) == {*SOURCE_HOST_REQUIRED_CAPABILITIES, CAPABILITY_REPO_WRITE}
    assert source_host_row.binding_config["binding"] == "gitlab"
    assert not source_host_row.capability_deltas


async def test_mint_records_unbound_when_graph_connector_is_disabled(session: AsyncSession) -> None:
    await _seed(session)
    linear_id = await _seed_connector(session, connector_type_id="linear", status="disabled")
    await _bind_connector_nodes(session, connector_ids={"tracker": linear_id})
    run = await create_run(
        session,
        org_id=_ORG,
        pipeline_id=_PIPELINE,
        snapshot_id=_SNAPSHOT,
        trigger_type="manual",
        input_payload={},
    )
    await session.flush()
    tracker_row = next(row for row in await _snapshot_rows(session, run.id) if row.slot == "tracker")
    assert tracker_row.adapter_identifier == "unbound:tracker"
    assert not tracker_row.resolved_capabilities
    assert all(delta["reason"] == "unbound" for delta in tracker_row.capability_deltas)


async def test_mint_records_unbound_when_bound_connector_acl_lacks_required_capability(session: AsyncSession) -> None:
    await _seed(session)
    linear_id = await _seed_connector(session, connector_type_id="linear", allowed_operations=["read"])
    await _bind_connector_nodes(session, connector_ids={"tracker": linear_id})
    run = await create_run(
        session,
        org_id=_ORG,
        pipeline_id=_PIPELINE,
        snapshot_id=_SNAPSHOT,
        trigger_type="manual",
        input_payload={},
    )
    await session.flush()
    tracker_row = next(row for row in await _snapshot_rows(session, run.id) if row.slot == "tracker")
    assert tracker_row.adapter_identifier == "unbound:tracker"
    assert not tracker_row.resolved_capabilities
    assert all(delta["reason"] == "unbound" for delta in tracker_row.capability_deltas)


async def test_mint_fails_closed_when_bound_tracker_adapter_lacks_required_capability(
    session: AsyncSession,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    await _seed(session)
    linear_id = await _seed_connector(session, connector_type_id="linear")
    await _bind_connector_nodes(session, connector_ids={"tracker": linear_id})
    payload = reference_binding_payload(Port.TRACKER)
    payload["required_capabilities"] = [capability for capability in payload["required_capabilities"] if capability != CAPABILITY_TICKET_READ]
    import farna.composition_root.tracker as tracker_composition
    from farna.api.services.run_binding_resolution import resolve_configured_tracker_source_host_adapters

    monkeypatch.setattr(tracker_composition, "build_tracker_adapter_for_connector_type", lambda _type_id, _surface=None: _static_binding(payload))
    monkeypatch.setattr("farna.db.session.AsyncSessionLocal", async_sessionmaker(session.bind, expire_on_commit=False))
    with pytest.raises(BindingRefusedError) as exc_info:
        await create_run(
            session,
            org_id=_ORG,
            pipeline_id=_PIPELINE,
            snapshot_id=_SNAPSHOT,
            trigger_type="manual",
            input_payload={},
            connector_binding_resolver=resolve_configured_tracker_source_host_adapters,
        )
    assert exc_info.value.code == REFUSAL_MISSING_REQUIRED_CAPABILITY
    assert exc_info.value.adapter_identity == "linear"
    await session.rollback()
    await drain_pending_capability_refusal_audits(session)
    rows = list((await session.execute(select(RunBindingSnapshot))).scalars().all())
    assert not rows


async def test_mint_resolver_only_fills_missing_explicit_bindings(session: AsyncSession) -> None:
    await _seed(session)
    explicit_tracker = _static_binding(reference_binding_payload(Port.TRACKER))
    explicit_source_host = _static_binding(reference_binding_payload(Port.SOURCE_HOST))
    resolver_source_host = _static_binding(reference_binding_payload(Port.SOURCE_HOST))
    resolver_tracker = _static_binding(reference_binding_payload(Port.TRACKER))
    snapshots = await binding_mint.mint_run_binding_snapshot_in_session(
        session,
        run_id=uuid.uuid4(),
        org_id=_ORG,
        pipeline_id=_PIPELINE,
        graph_json={"nodes": []},
        model_backend_pins_json=[],
        environment_profile_id=_ENV_PROFILE,
        tracker_binding=explicit_tracker,
        connector_binding_resolver=lambda _surfaces: (None, resolver_source_host),
    )
    assert next(snapshot for snapshot in snapshots if snapshot.slot == "tracker").adapter_identifier == "linear"
    assert next(snapshot for snapshot in snapshots if snapshot.slot == "source_host").adapter_identifier == "github"
    snapshots_second = await binding_mint.mint_run_binding_snapshot_in_session(
        session,
        run_id=uuid.uuid4(),
        org_id=_ORG,
        pipeline_id=_PIPELINE,
        graph_json={"nodes": []},
        model_backend_pins_json=[],
        environment_profile_id=_ENV_PROFILE,
        source_host_binding=explicit_source_host,
        connector_binding_resolver=lambda _surfaces: (resolver_tracker, None),
    )
    assert next(snapshot for snapshot in snapshots_second if snapshot.slot == "tracker").adapter_identifier == "linear"
    assert next(snapshot for snapshot in snapshots_second if snapshot.slot == "source_host").adapter_identifier == "github"

    def _must_not_run(_surfaces: tuple[dict[str, Any], ...]) -> tuple[Any | None, Any | None]:
        raise AssertionError("resolver must not run when both explicit bindings are supplied")

    snapshots_third = await binding_mint.mint_run_binding_snapshot_in_session(
        session,
        run_id=uuid.uuid4(),
        org_id=_ORG,
        pipeline_id=_PIPELINE,
        graph_json={"nodes": []},
        model_backend_pins_json=[],
        environment_profile_id=_ENV_PROFILE,
        tracker_binding=explicit_tracker,
        source_host_binding=explicit_source_host,
        connector_binding_resolver=_must_not_run,
    )
    assert next(snapshot for snapshot in snapshots_third if snapshot.slot == "tracker").adapter_identifier == "linear"


async def test_snapshot_row_cannot_be_updated_after_mint(session: AsyncSession) -> None:
    await _seed(session)
    run = await create_run(
        session,
        org_id=_ORG,
        pipeline_id=_PIPELINE,
        snapshot_id=_SNAPSHOT,
        trigger_type="manual",
        input_payload={},
    )
    await session.flush()
    await session.commit()
    run_id = run.id
    row = (await _snapshot_rows(session, run_id))[0]
    row_id = row.id
    original = row.adapter_identifier
    row.adapter_identifier = "tampered"
    with pytest.raises(RunBindingSnapshotImmutableError):
        await session.flush()
    await session.rollback()
    reloaded = await _snapshot_rows(session, run_id)
    assert reloaded
    assert next(entry for entry in reloaded if entry.id == row_id).adapter_identifier == original


async def test_ensure_mints_a_legacy_run_once_and_never_re_resolves_live_configuration(session: AsyncSession) -> None:
    await _seed(session)
    run = Run(
        id=uuid.uuid4(),
        organisation_id=_ORG,
        pipeline_id=_PIPELINE,
        snapshot_id=_SNAPSHOT,
        trigger_type="manual",
        status="pending",
        run_number=1,
        input_hash="a" * 64,
        langgraph_thread_id=str(uuid.uuid4()),
    )
    session.add(run)
    await session.flush()
    assert not await _snapshot_rows(session, run.id)
    first = await ensure_run_binding_snapshot_in_session(session, org_id=_ORG, run_id=run.id)
    assert first is not None
    assert len(first) == len(BINDING_SNAPSHOT_SLOT_VALUES)
    rows = await _snapshot_rows(session, run.id)
    execution_row = next(row for row in rows if row.slot == "execution_environment")
    assert execution_row.binding_config["environment_profile"]["provider_type"] == "e2b"
    live_profile = (await session.execute(select(EnvironmentProfile).where(EnvironmentProfile.id == _ENV_PROFILE))).scalar_one()
    live_profile.provider_type = "runner_docker"
    await session.flush()
    second = await ensure_run_binding_snapshot_in_session(session, org_id=_ORG, run_id=run.id)
    assert second is not None
    execution_again = next(row for row in await _snapshot_rows(session, run.id) if row.slot == "execution_environment")
    assert execution_again.id == execution_row.id
    assert execution_again.binding_config["environment_profile"]["provider_type"] == "e2b"


async def test_ensure_mints_a_legacy_run_with_configured_connector_binding(session: AsyncSession) -> None:
    await _seed(session)
    linear_id = await _seed_connector(session, connector_type_id="linear")
    await _bind_connector_nodes(session, connector_ids={"tracker": linear_id})
    legacy_run = Run(
        id=uuid.uuid4(),
        organisation_id=_ORG,
        pipeline_id=_PIPELINE,
        snapshot_id=_SNAPSHOT,
        trigger_type="manual",
        status="pending",
        run_number=1,
        input_hash="f" * 64,
        langgraph_thread_id=str(uuid.uuid4()),
    )
    session.add(legacy_run)
    await session.flush()
    snapshots = await ensure_run_binding_snapshot_in_session(session, org_id=_ORG, run_id=legacy_run.id)
    assert snapshots is not None
    tracker = next(snapshot for snapshot in snapshots if snapshot.slot == "tracker")
    assert tracker.adapter_identifier == "linear"
    assert set(tracker.resolved_capabilities) == set(TRACKER_REQUIRED_CAPABILITIES)


async def test_mint_refuses_a_missing_bound_environment_profile(session: AsyncSession) -> None:
    await _seed(session, environment_profile_id=uuid.uuid4())
    with pytest.raises((BindingSnapshotMintRefusedError, UnboundSlotError)):
        await create_run(
            session,
            org_id=_ORG,
            pipeline_id=_PIPELINE,
            snapshot_id=_SNAPSHOT,
            trigger_type="manual",
            input_payload={},
        )


async def _seed_extra_backend(session: AsyncSession, *, model_id: str, provider: str) -> uuid.UUID:
    backend_id = uuid.uuid4()
    session.add(
        ModelBackend(
            id=backend_id,
            organisation_id=_ORG,
            name=f"backend-{model_id}",
            display_name=f"Backend {model_id}",
            provider=provider,
            model_id=model_id,
            credentials_ciphertext=b"cipher",
            default_params={},
            account_id=_ACCOUNT,
        )
    )
    await session.flush()
    return backend_id


async def test_mint_freezes_fallback_backend_chain(session: AsyncSession) -> None:
    await _seed(session)
    fallback_id = await _seed_extra_backend(session, model_id="fallback-model", provider="openai")
    primary = (await session.execute(select(ModelBackend).where(ModelBackend.id == _BACKEND))).scalar_one()
    primary.fallback_backend_ids = [str(fallback_id)]
    await session.flush()
    run = await create_run(
        session,
        org_id=_ORG,
        pipeline_id=_PIPELINE,
        snapshot_id=_SNAPSHOT,
        trigger_type="manual",
        input_payload={},
    )
    await session.flush()
    model_row = next(row for row in await _snapshot_rows(session, run.id) if row.slot == "model_endpoint")
    frozen = {entry["model_backend_id"]: entry for entry in model_row.binding_config["model_backends"]}
    assert set(frozen) == {str(_BACKEND), str(fallback_id)}
    assert frozen[str(fallback_id)]["provider"] == "openai"
    assert frozen[str(fallback_id)]["model_id"] == "fallback-model"
    assert model_row.model_requested_identities == ["planner-model"]


async def test_mint_freezes_run_variant_model_backend_override(session: AsyncSession) -> None:
    await _seed(session)
    override_id = await _seed_extra_backend(session, model_id="override-model", provider="openai")
    run = await create_run(
        session,
        org_id=_ORG,
        pipeline_id=_PIPELINE,
        snapshot_id=_SNAPSHOT,
        trigger_type="manual",
        input_payload={},
        variant_config_snapshot={"_run_overrides": {"model_backend_id": str(override_id)}},
    )
    await session.flush()
    model_row = next(row for row in await _snapshot_rows(session, run.id) if row.slot == "model_endpoint")
    frozen = {entry["model_backend_id"]: entry for entry in model_row.binding_config["model_backends"]}
    assert set(frozen) == {str(_BACKEND), str(override_id)}
    assert frozen[str(override_id)]["provider"] == "openai"
    assert set(model_row.model_requested_identities) == {"planner-model", "override-model"}


async def test_mint_freezes_model_judge_check_backend(session: AsyncSession) -> None:
    await _seed(session)
    judge_id = await _seed_extra_backend(session, model_id="judge-model", provider="openai")
    session.add(
        Check(
            id=uuid.uuid4(),
            organisation_id=_ORG,
            pipeline_id=_PIPELINE,
            account_id=_ACCOUNT,
            check_type="model_judge",
            name="judge",
            config_json={"backing": {"kind": "model_backend", "model_backend_id": str(judge_id)}},
        )
    )
    await session.flush()
    run = await create_run(
        session,
        org_id=_ORG,
        pipeline_id=_PIPELINE,
        snapshot_id=_SNAPSHOT,
        trigger_type="manual",
        input_payload={},
    )
    await session.flush()
    model_row = next(row for row in await _snapshot_rows(session, run.id) if row.slot == "model_endpoint")
    frozen = {entry["model_backend_id"]: entry for entry in model_row.binding_config["model_backends"]}
    assert set(frozen) == {str(_BACKEND), str(judge_id)}
    assert frozen[str(judge_id)]["provider"] == "openai"
    assert set(model_row.model_requested_identities) == {"planner-model", "judge-model"}


async def test_mint_excludes_disabled_model_backend(session: AsyncSession) -> None:
    await _seed(session)
    backend = (await session.execute(select(ModelBackend).where(ModelBackend.id == _BACKEND))).scalar_one()
    backend.status = "disabled"
    await session.flush()
    run = await create_run(
        session,
        org_id=_ORG,
        pipeline_id=_PIPELINE,
        snapshot_id=_SNAPSHOT,
        trigger_type="manual",
        input_payload={},
    )
    await session.flush()
    model_row = next(row for row in await _snapshot_rows(session, run.id) if row.slot == "model_endpoint")
    assert not model_row.binding_config["model_backends"]
    assert model_row.adapter_identifier == "unbound:model_endpoint"
    assert not model_row.resolved_capabilities
    assert model_row.model_requested_identities == ["planner-model"]


async def test_mint_freezes_runner_binding_definitions_and_backend_facts(session: AsyncSession) -> None:
    await _seed(session)
    agent_id = uuid.uuid4()
    session.add(
        Agent(
            id=agent_id,
            organisation_id=_ORG,
            account_id=_ACCOUNT,
            name="binding-agent",
            prompt_template="do work",
        )
    )
    session.add(
        AgentRunnerBinding(
            organisation_id=_ORG,
            account_id=_ACCOUNT,
            agent_id=agent_id,
            model_backend_id=_BACKEND,
            target_env_var="OPENCODE_API_KEY",
            source_field="api_key",
        )
    )
    snapshot = await session.get(PipelineSnapshot, _SNAPSHOT)
    assert snapshot is not None
    snapshot.graph_json = {
        "nodes": [
            {
                "id": "node-1",
                "node_type": "agent",
                "agent_id": str(agent_id),
                "model_class": "builder",
                "model_backend_id": str(_BACKEND),
                "_model_origin": "node_model_class",
                "_resolved_model": "planner-model",
                "_model_requested_class": "builder",
                "_model_served_identity": "planner-model",
                "_model_served_origin": "gateway_served_class",
            }
        ],
        "edges": [],
    }
    await session.flush()
    run = await create_run(
        session,
        org_id=_ORG,
        pipeline_id=_PIPELINE,
        snapshot_id=_SNAPSHOT,
        trigger_type="manual",
        input_payload={},
    )
    await session.flush()
    rows = await _snapshot_rows(session, run.id)
    model_row = next(row for row in rows if row.slot == "model_endpoint")
    frozen_model = {entry["model_backend_id"]: entry for entry in model_row.binding_config["model_backends"]}
    assert frozen_model[str(_BACKEND)]["name"] == "snapshot-backend"
    execution_row = next(row for row in rows if row.slot == "execution_environment")
    agents = {entry["agent_id"]: entry for entry in execution_row.binding_config["conformance_agents"]}
    assert agents[str(agent_id)]["name"] == "binding-agent"
    assert agents[str(agent_id)]["runner_bindings"] == [
        {
            "target_env_var": "OPENCODE_API_KEY",
            "source_field": "api_key",
            "model_backend_id": str(_BACKEND),
        }
    ]
    backend_facts = {entry["model_backend_id"]: entry for entry in execution_row.binding_config["runner_binding_backends"]}
    assert backend_facts[str(_BACKEND)]["name"] == "snapshot-backend"
    assert backend_facts[str(_BACKEND)]["provider"] == "custom"
    assert backend_facts[str(_BACKEND)]["model_id"] == "planner-model"


async def test_mint_skips_malformed_and_cyclic_model_backend_fallback_ids(session: AsyncSession) -> None:
    await _seed(session)
    backend = (await session.execute(select(ModelBackend).where(ModelBackend.id == _BACKEND))).scalar_one()
    backend.fallback_backend_ids = ["not-a-uuid", str(_BACKEND)]
    await session.flush()
    run = await create_run(
        session,
        org_id=_ORG,
        pipeline_id=_PIPELINE,
        snapshot_id=_SNAPSHOT,
        trigger_type="manual",
        input_payload={},
    )
    await session.flush()
    model_row = next(row for row in await _snapshot_rows(session, run.id) if row.slot == "model_endpoint")
    frozen = {entry["model_backend_id"]: entry for entry in model_row.binding_config["model_backends"]}
    assert set(frozen) == {str(_BACKEND)}
    assert frozen[str(_BACKEND)]["fallback_backend_ids"] == ["not-a-uuid", str(_BACKEND)]
    assert model_row.model_requested_identities == ["planner-model"]


async def test_mint_run_binding_snapshot_in_session_refuses_missing_profile(session: AsyncSession) -> None:
    missing_profile_id = uuid.uuid4()
    with pytest.raises(BindingSnapshotMintRefusedError) as excinfo:
        await mint_run_binding_snapshot_in_session(
            session,
            run_id=uuid.uuid4(),
            org_id=_ORG,
            graph_json={"nodes": []},
            model_backend_pins_json=[],
            environment_profile_id=missing_profile_id,
        )
    assert "environment profile" in str(excinfo.value)


async def test_ensure_returns_none_when_slot_row_reader_reports_non_list(
    session: AsyncSession,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def _no_rows(*args: object, **kwargs: object) -> None:
        del args, kwargs

    monkeypatch.setattr(binding_mint, "_select_run_slot_rows", _no_rows)
    result = await ensure_run_binding_snapshot_in_session(session, org_id=_ORG, run_id=uuid.uuid4())
    assert result is None


async def test_ensure_refuses_missing_run_and_missing_snapshot(session: AsyncSession) -> None:
    await _seed(session)
    with pytest.raises(BindingSnapshotMintRefusedError) as run_error:
        await ensure_run_binding_snapshot_in_session(session, org_id=_ORG, run_id=uuid.uuid4())
    assert "was not found" in str(run_error.value)
    missing_snapshot_run = Run(
        id=uuid.uuid4(),
        organisation_id=_ORG,
        pipeline_id=_PIPELINE,
        snapshot_id=uuid.uuid4(),
        trigger_type="manual",
        status="pending",
        run_number=2,
        input_hash="b" * 64,
        langgraph_thread_id=str(uuid.uuid4()),
    )
    session.add(missing_snapshot_run)
    await session.flush()
    with pytest.raises(BindingSnapshotMintRefusedError) as snapshot_error:
        await ensure_run_binding_snapshot_in_session(session, org_id=_ORG, run_id=missing_snapshot_run.id)
    assert "run snapshot" in str(snapshot_error.value)


async def test_ensure_reraises_integrity_error_when_no_snapshot_rows_land(
    session: AsyncSession,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    await _seed(session)
    legacy_run = Run(
        id=uuid.uuid4(),
        organisation_id=_ORG,
        pipeline_id=_PIPELINE,
        snapshot_id=_SNAPSHOT,
        trigger_type="manual",
        status="pending",
        run_number=2,
        input_hash="c" * 64,
        langgraph_thread_id=str(uuid.uuid4()),
    )
    session.add(legacy_run)
    await session.flush()

    async def _raise_integrity(*args: object, **kwargs: object) -> None:
        del args, kwargs
        raise IntegrityError("insert", {}, Exception("duplicate key"))

    monkeypatch.setattr(binding_mint, "mint_run_binding_snapshot_in_session", _raise_integrity)
    with pytest.raises(IntegrityError):
        await ensure_run_binding_snapshot_in_session(session, org_id=_ORG, run_id=legacy_run.id)


async def test_ensure_returns_concurrently_written_rows_after_integrity_error(
    session: AsyncSession,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    await _seed(session)
    minted_run = await create_run(
        session,
        org_id=_ORG,
        pipeline_id=_PIPELINE,
        snapshot_id=_SNAPSHOT,
        trigger_type="manual",
        input_payload={},
    )
    await session.flush()
    concurrent_rows = await _snapshot_rows(session, minted_run.id)
    legacy_run = Run(
        id=uuid.uuid4(),
        organisation_id=_ORG,
        pipeline_id=_PIPELINE,
        snapshot_id=_SNAPSHOT,
        trigger_type="manual",
        status="pending",
        run_number=2,
        input_hash="d" * 64,
        langgraph_thread_id=str(uuid.uuid4()),
    )
    session.add(legacy_run)
    await session.flush()
    calls = 0

    async def _select_with_race(*args: object, **kwargs: object) -> list[RunBindingSnapshot]:
        del args, kwargs
        nonlocal calls
        calls += 1
        if calls == 1:
            return []
        return concurrent_rows

    async def _raise_integrity(*args: object, **kwargs: object) -> None:
        del args, kwargs
        raise IntegrityError("insert", {}, Exception("duplicate key"))

    monkeypatch.setattr(binding_mint, "_select_run_slot_rows", _select_with_race)
    monkeypatch.setattr(binding_mint, "mint_run_binding_snapshot_in_session", _raise_integrity)
    result = await ensure_run_binding_snapshot_in_session(session, org_id=_ORG, run_id=legacy_run.id)
    assert result is not None
    assert len(result) == len(BINDING_SNAPSHOT_SLOT_VALUES)
    assert calls == 2


async def test_ensure_run_binding_snapshot_uses_background_transaction(
    engine: AsyncEngine,
    session: AsyncSession,
) -> None:
    await _seed(session)
    legacy_run = Run(
        id=uuid.uuid4(),
        organisation_id=_ORG,
        pipeline_id=_PIPELINE,
        snapshot_id=_SNAPSHOT,
        trigger_type="manual",
        status="pending",
        run_number=2,
        input_hash="e" * 64,
        langgraph_thread_id=str(uuid.uuid4()),
    )
    session.add(legacy_run)
    await session.commit()
    maker = async_sessionmaker(engine, expire_on_commit=False)
    snapshots = await ensure_run_binding_snapshot(maker, org_id=_ORG, run_id=legacy_run.id)
    assert snapshots is not None
    assert len(snapshots) == len(BINDING_SNAPSHOT_SLOT_VALUES)
    async with maker() as verify_session:
        rows = await _snapshot_rows(verify_session, legacy_run.id)
    assert len(rows) == len(BINDING_SNAPSHOT_SLOT_VALUES)


async def test_historical_loader_reads_only_the_minted_snapshot_rows(session: AsyncSession) -> None:
    """SNAP-02: the historical loader returns the minted rows, never a live lookup or a mint."""
    await _seed(session)
    run = await create_run(
        session,
        org_id=_ORG,
        pipeline_id=_PIPELINE,
        snapshot_id=_SNAPSHOT,
        trigger_type="manual",
        input_payload={},
    )
    await session.flush()

    snapshots = await load_run_binding_snapshot_in_session(session, org_id=_ORG, run_id=run.id)

    assert snapshots is not None
    assert {snapshot.slot for snapshot in snapshots} == set(BINDING_SNAPSHOT_SLOT_VALUES)
    assert await load_run_binding_snapshot_in_session(session, org_id=uuid.uuid4(), run_id=run.id) is None

    await session.execute(delete(RunBindingSnapshot).where(RunBindingSnapshot.run_id == run.id))
    await session.flush()

    assert await load_run_binding_snapshot_in_session(session, org_id=_ORG, run_id=run.id) is None


async def test_historical_batch_loader_groups_runs_and_skips_legacy(session: AsyncSession) -> None:
    await _seed(session)
    minted_run = await create_run(
        session,
        org_id=_ORG,
        pipeline_id=_PIPELINE,
        snapshot_id=_SNAPSHOT,
        trigger_type="manual",
        input_payload={},
    )
    legacy_run = Run(
        id=uuid.uuid4(),
        organisation_id=_ORG,
        pipeline_id=_PIPELINE,
        snapshot_id=_SNAPSHOT,
        trigger_type="manual",
        status="pending",
        run_number=2,
        input_hash="f" * 64,
        langgraph_thread_id=str(uuid.uuid4()),
    )
    session.add(legacy_run)
    await session.flush()

    assert not await load_run_binding_snapshots_in_session(session, org_id=_ORG, run_ids=[])

    snapshots_by_run = await load_run_binding_snapshots_in_session(
        session,
        org_id=_ORG,
        run_ids=[minted_run.id, legacy_run.id],
    )

    assert set(snapshots_by_run) == {minted_run.id, legacy_run.id}
    minted_snapshots = snapshots_by_run[minted_run.id]
    assert minted_snapshots is not None
    assert {snapshot.slot for snapshot in minted_snapshots} == set(BINDING_SNAPSHOT_SLOT_VALUES)
    assert snapshots_by_run[legacy_run.id] is None

    foreign_org = await load_run_binding_snapshots_in_session(
        session,
        org_id=uuid.uuid4(),
        run_ids=[minted_run.id, legacy_run.id],
    )
    assert foreign_org == {minted_run.id: None, legacy_run.id: None}


async def test_historical_batch_loader_fails_closed_on_an_incomplete_snapshot(session: AsyncSession) -> None:
    await _seed(session)
    run = await create_run(
        session,
        org_id=_ORG,
        pipeline_id=_PIPELINE,
        snapshot_id=_SNAPSHOT,
        trigger_type="manual",
        input_payload={},
    )
    await session.flush()
    await session.execute(
        delete(RunBindingSnapshot).where(
            RunBindingSnapshot.run_id == run.id,
            RunBindingSnapshot.slot == "agent_runtime",
        )
    )
    await session.flush()

    with pytest.raises(BindingSnapshotIncompleteError):
        await load_run_binding_snapshots_in_session(session, org_id=_ORG, run_ids=[run.id])


async def _seed_catalogue_agent(session: AsyncSession, identifier: str, version: str | None = None) -> uuid.UUID:
    bundle = get_agent_catalogue_bundle(identifier, version)
    assert bundle is not None
    agent_id = uuid.uuid4()
    session.add(
        Agent(
            id=agent_id,
            organisation_id=_ORG,
            account_id=_ACCOUNT,
            name=bundle.name,
            prompt_template=bundle.prompt_template,
            catalogue_source=catalogue_source_payload(bundle),
        )
    )
    snapshot = await session.get(PipelineSnapshot, _SNAPSHOT)
    assert snapshot is not None
    snapshot.graph_json = {
        "nodes": [
            {
                "id": "catalogue-node",
                "node_type": "agent",
                "agent_id": str(agent_id),
                "model_class": "builder",
                "model_backend_id": str(_BACKEND),
                "_model_origin": "node_model_class",
                "_resolved_model": "planner-model",
                "_model_requested_class": "builder",
                "_model_served_identity": "planner-model",
                "_model_served_origin": "gateway_served_class",
            }
        ],
        "edges": [],
    }
    await session.flush()
    return agent_id


async def test_catalogue_satisfied_bundle_mints_normally(session: AsyncSession) -> None:
    await _seed(session)
    agent_id = await _seed_catalogue_agent(session, "runtime-repository")
    run = await create_run(
        session,
        org_id=_ORG,
        pipeline_id=_PIPELINE,
        snapshot_id=_SNAPSHOT,
        trigger_type="manual",
        input_payload={},
    )
    await session.flush()
    rows = await _snapshot_rows(session, run.id)
    execution_row = next(row for row in rows if row.slot == "execution_environment")
    agents = {entry["agent_id"]: entry for entry in execution_row.binding_config["conformance_agents"]}
    source = agents[str(agent_id)]["catalogue_source"]
    assert source["identifier"] == "runtime-repository"
    assert source["version"] == "1.0.0"
    assert source["provenance_class"] == "observed"


async def test_catalogue_unsupported_run_stack_fails_mint_with_named_error(
    session: AsyncSession,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    await _seed(session)
    await _seed_catalogue_agent(session, "runtime-repository")
    monkeypatch.setattr(catalogue_requirements, "current_run_stack_tuple", lambda: "typescript-pnpm-vitest")
    monkeypatch.setattr("farna.core.audit_logger.background.append_background_audit_event", AsyncMock(return_value=True))
    with pytest.raises(CatalogueBundleStackMismatchError) as excinfo:
        await create_run(
            session,
            org_id=_ORG,
            pipeline_id=_PIPELINE,
            snapshot_id=_SNAPSHOT,
            trigger_type="manual",
            input_payload={},
        )
    error = excinfo.value
    assert error.code == catalogue_requirements.CATALOGUE_BUNDLE_STACK_TUPLE_MISMATCH_CODE
    assert "runtime-repository" in str(error)
    assert "python-uv-pytest" in str(error)
    assert "typescript-pnpm-vitest" in str(error)
    await session.rollback()
    await drain_pending_capability_refusal_audits(session)


async def test_catalogue_absent_required_capability_fails_mint_with_named_error(
    session: AsyncSession,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    await _seed(session)
    await _seed_catalogue_agent(session, "persona-pull-request-reviewer")
    monkeypatch.setattr("farna.core.audit_logger.background.append_background_audit_event", AsyncMock(return_value=True))
    with pytest.raises(CatalogueBundleCapabilityMissingError) as excinfo:
        await create_run(
            session,
            org_id=_ORG,
            pipeline_id=_PIPELINE,
            snapshot_id=_SNAPSHOT,
            trigger_type="manual",
            input_payload={},
        )
    error = excinfo.value
    assert error.code == catalogue_requirements.CATALOGUE_BUNDLE_REQUIRED_CAPABILITY_MISSING_CODE
    assert error.requirement_port == "source_host"
    assert error.capability == "pull_request.read"
    assert error.adapter_identifier == "unbound:source_host"
    await session.rollback()
    await drain_pending_capability_refusal_audits(session)


async def test_catalogue_malformed_provenance_fails_mint_with_named_error(
    session: AsyncSession,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    await _seed(session)
    agent_id = await _seed_catalogue_agent(session, "runtime-repository")
    agent = await session.get(Agent, agent_id)
    assert agent is not None
    agent.catalogue_source = ["not", "a", "mapping"]
    await session.flush()
    monkeypatch.setattr("farna.core.audit_logger.background.append_background_audit_event", AsyncMock(return_value=True))
    with pytest.raises(CatalogueBundleUnknownError) as excinfo:
        await create_run(
            session,
            org_id=_ORG,
            pipeline_id=_PIPELINE,
            snapshot_id=_SNAPSHOT,
            trigger_type="manual",
            input_payload={},
        )
    error = excinfo.value
    assert error.code == catalogue_requirements.CATALOGUE_BUNDLE_UNKNOWN_CODE
    assert "<missing>" in str(error)
    await session.rollback()
    await drain_pending_capability_refusal_audits(session)


def _register_new_current_version(monkeypatch: pytest.MonkeyPatch) -> tuple[AgentCatalogueBundle, str]:
    identifier = "runtime-repository"
    old_bundle = get_agent_catalogue_bundle(identifier, "1.0.0")
    old_requirements = get_catalogue_bundle_requirements(identifier, "1.0.0")
    assert old_bundle is not None
    assert old_requirements is not None
    new_content = AgentCatalogueBundleContent(
        identifier=old_bundle.identifier,
        name=old_bundle.name,
        kind=old_bundle.kind,
        description="Current repository runtime that also needs pull request reads.",
        prompt_template=old_bundle.prompt_template,
        agent_commands=old_bundle.agent_commands,
        required_environment_capabilities=old_bundle.required_environment_capabilities,
        connector_type_refs=old_bundle.connector_type_refs,
    )
    provisional = AgentCatalogueBundle(
        identifier=new_content.identifier,
        name=new_content.name,
        kind=new_content.kind,
        version="1.1.0",
        description=new_content.description,
        prompt_template=new_content.prompt_template,
        agent_commands=new_content.agent_commands,
        required_environment_capabilities=new_content.required_environment_capabilities,
        connector_type_refs=new_content.connector_type_refs,
    )
    new_requirements = CatalogueBundleRequirements(
        identifier=identifier,
        version="1.1.0",
        compatible_stack_tuples=("python-uv-pytest",),
        required_capabilities=(
            *old_requirements.required_capabilities,
            CatalogueCapabilityRequirement(port="source_host", capability="pull_request.read"),
        ),
        content_digest=bundle_digest(provisional),
    )
    deprecated_old = replace(
        old_requirements,
        deprecated=True,
        deprecation_notice="Version 1.0.0 is deprecated. Use version 1.1.0.",
        replaced_by_version="1.1.0",
    )
    updated_requirements = dict(catalogue_requirements.CATALOGUE_BUNDLE_REQUIREMENTS)
    updated_requirements[(identifier, "1.0.0")] = deprecated_old
    updated_requirements[(identifier, "1.1.0")] = new_requirements
    updated_versions = dict(catalogue_requirements.CATALOGUE_BUNDLE_CURRENT_VERSIONS)
    updated_versions[identifier] = "1.1.0"
    updated_content = dict(catalogue_bundle_content.CATALOGUE_BUNDLE_CONTENT_VERSIONS)
    updated_content[(identifier, "1.1.0")] = new_content
    monkeypatch.setattr(catalogue_requirements, "CATALOGUE_BUNDLE_REQUIREMENTS", updated_requirements)
    monkeypatch.setattr(catalogue_requirements, "CATALOGUE_BUNDLE_CURRENT_VERSIONS", updated_versions)
    monkeypatch.setattr(catalogue_bundle_content, "CATALOGUE_BUNDLE_CONTENT_VERSIONS", updated_content)
    return old_bundle, bundle_digest(old_bundle)


async def test_catalogue_pinned_historical_version_mints_after_deprecation(
    session: AsyncSession,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    await _seed(session)
    old_bundle, old_digest = _register_new_current_version(monkeypatch)
    agent_id = await _seed_catalogue_agent(session, "runtime-repository", "1.0.0")
    run = await create_run(
        session,
        org_id=_ORG,
        pipeline_id=_PIPELINE,
        snapshot_id=_SNAPSHOT,
        trigger_type="manual",
        input_payload={},
    )
    await session.flush()
    rows = await _snapshot_rows(session, run.id)
    execution_row = next(row for row in rows if row.slot == "execution_environment")
    agents = {entry["agent_id"]: entry for entry in execution_row.binding_config["conformance_agents"]}
    pinned = agents[str(agent_id)]["catalogue_source"]
    assert pinned["version"] == "1.0.0"
    assert pinned["digest"] == old_digest
    current = get_agent_catalogue_bundle("runtime-repository")
    assert current is not None
    assert current.version == "1.1.0"
    resolved_requirements = catalogue_requirements.resolve_catalogue_bundle_pin("runtime-repository", old_bundle.version, old_digest)
    assert resolved_requirements.version == "1.0.0"
    assert resolved_requirements.deprecated is True
    resolved = agent_catalogue.get_agent_catalogue_bundle("runtime-repository", old_bundle.version)
    assert resolved is not None
    assert resolved.description == old_bundle.description
