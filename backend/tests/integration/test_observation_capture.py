"""Integration evidence for OBS-01/OBS-02/OBS-03 observation capture.

Runs against real Docker Postgres through the existing integration harness:
allowlisted capture persistence, credential redaction before durable writes,
a scrub-failure tombstone marked capture-degraded, and no unredacted row.
"""

from __future__ import annotations

import base64
import json
import uuid
from collections.abc import AsyncGenerator
from datetime import UTC, datetime
from typing import Any

import pytest
from langchain_core.messages import BaseMessage
from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker

import farna.core.pipeline_execution as pe
import farna.db.crud.observation_capture as capture_crud
import farna.db.models  # noqa: F401  (registers every table for the durable-record scan)
from farna.api.routes.runs import _resolve_masked_input_payload
from farna.capture.contract import CAPTURE_SCHEMA_VERSION, CaptureForbiddenFieldError
from farna.capture.redaction import CaptureScrubError, capture_tombstone_payload
from farna.core.audit_logger import append_audit_event
from farna.core.check_engine.evidence_layer import append_evidence
from farna.core.crypto import generate_keypair
from farna.core.evidence_pack import AUDIT_EVENTS_FILE, build_evidence_pack, decode_ndjson, verify_evidence_pack
from farna.core.evidence_pack.manifest import RUN_RECORD_FILE
from farna.core.evidence_pack.run_record import build_run_record, encode_run_record
from farna.core.feedback_manager import FeedbackManager
from farna.core.guardrails.compensation import compensate_blocked_run
from farna.core.hitl_manager import HITLManager
from farna.core.model_backend_hub import ModelBackendHub
from farna.core.pipeline_engine.classify import ClassificationResult, RunClassificationValue, persist_classification
from farna.core.pipeline_engine.decorator import set_model_backend_hub
from farna.core.pipeline_engine.event_store import RunEvent, RunEventStore
from farna.core.pipeline_engine.executor import PipelineExecutor
from farna.core.pipeline_engine.recovery import recover_node
from farna.db.crud.error_tracking import create_error_event
from farna.db.crud.observation_capture import capture_record
from farna.db.crud.run import create_run, update_run_status
from farna.db.crud.variant_group import upsert_batch_state
from farna.db.models.account import Account
from farna.db.models.audit_event import AuditEvent
from farna.db.models.base import Base
from farna.db.models.hitl_claim import HitlClaim
from farna.db.models.observation_capture import ObservationCapture
from farna.db.models.org_membership import OrgMembership
from farna.db.models.organisation import Organisation
from farna.db.models.pipeline import Pipeline
from farna.db.models.pipeline_snapshot import PipelineSnapshot
from farna.db.models.run import Run
from farna.db.rls import set_rls_org
from farna.model_backends.base import ModelBackendBase
from farna.model_backends.stub.backend import StubModelBackend
from farna.settings import get_settings
from tests.helpers.run_binding import seed_bound_local_profile

pytestmark = pytest.mark.integration

_BASE_TIME = datetime(2026, 12, 15, 9, 0, 0, tzinfo=UTC)


async def _seed_run(db_engine: AsyncEngine) -> uuid.UUID:
    org_id = uuid.uuid4()
    account_id = uuid.uuid4()
    pipeline_id = uuid.uuid4()
    snapshot_id = uuid.uuid4()
    run_id = uuid.uuid4()
    factory = async_sessionmaker(db_engine, expire_on_commit=False)
    async with factory() as session:
        session.add(Organisation(id=org_id, name="Capture Integration Org", slug=f"capint-{org_id.hex[:8]}"))
        session.add(Account(id=account_id, email=f"capint-{account_id.hex[:8]}@example.com", display_name="Capture Integration User"))
        await session.flush()
        session.add(Pipeline(id=pipeline_id, organisation_id=org_id, name="Capture Integration Pipeline", account_id=account_id))
        await session.flush()
        session.add(
            PipelineSnapshot(
                id=snapshot_id,
                organisation_id=org_id,
                pipeline_id=pipeline_id,
                snapshot_version=1,
                graph_json={"nodes": []},
                connector_bindings_json=[],
                schema_pins_json=[],
                prompt_pins_json=[],
                model_backend_pins_json=[],
                config_json={},
                run_context_defaults={},
            )
        )
        await session.flush()
        session.add(
            Run(
                id=run_id,
                organisation_id=org_id,
                pipeline_id=pipeline_id,
                snapshot_id=snapshot_id,
                trigger_type="manual",
                status="complete",
                run_number=1,
                input_hash="c" * 64,
                langgraph_thread_id=str(uuid.uuid4()),
                created_at=_BASE_TIME,
                started_at=_BASE_TIME,
                completed_at=_BASE_TIME,
            )
        )
        await session.commit()
    return run_id


def _all_keys(value: Any) -> set[str]:
    keys: set[str] = set()
    if isinstance(value, dict):
        for key, item in value.items():
            keys.add(str(key))
            keys.update(_all_keys(item))
    elif isinstance(value, list):
        for item in value:
            keys.update(_all_keys(item))
    return keys


async def test_seeded_run_persists_only_allowlisted_capture_metadata(db_engine: AsyncEngine) -> None:
    run_id = await _seed_run(db_engine)
    factory = async_sessionmaker(db_engine, expire_on_commit=False)
    payloads = {
        "configuration_snapshot": {
            "snapshot_id": str(uuid.uuid4()),
            "pipeline_id": str(uuid.uuid4()),
            "contract_version": CAPTURE_SCHEMA_VERSION,
            "node_count": 0,
            "provenance": "observed",
            "configuration": {"trigger_type": "manual"},
        },
        "governance_event": {"event_id": "evt-1", "event_type": "run.started", "sequence": 1},
        "tool_call_metadata": {"call_id": "tc-1", "tool_name": "read_file", "argument_keys": ["path"]},
        "model_call_metadata": {"call_id": "mc-1", "requested_model_class": "builder", "total_tokens": 5},
        "approval": {"approval_id": "ap-1", "decision": "approved", "actor_id": "actor-1"},
        "policy_decision": {"decision_id": "pd-1", "action": "block", "policy_version": 1},
    }
    async with factory() as session:
        for record_class, payload in payloads.items():
            capture_record(session, run_id=run_id, record_class=record_class, payload=payload)
        await session.commit()

        with pytest.raises(CaptureForbiddenFieldError):
            capture_record(
                session,
                run_id=run_id,
                record_class="approval",
                payload={"approval_id": "ap-2", "decision": "approved", "memory": "private"},
            )
        await session.rollback()

        rows = (await session.execute(select(ObservationCapture).where(ObservationCapture.run_id == run_id))).scalars().all()
        assert len(rows) == 6
        classes = {row.capture_class for row in rows}
        assert classes == set(payloads)
        allowed_keys = {
            "snapshot_id",
            "pipeline_id",
            "contract_version",
            "content_hash",
            "node_count",
            "provenance",
            "configuration",
            "trigger_type",
            "event_id",
            "event_type",
            "sequence",
            "call_id",
            "tool_name",
            "argument_keys",
            "requested_model_class",
            "total_tokens",
            "approval_id",
            "decision",
            "actor_id",
            "decision_id",
            "action",
            "policy_version",
        }
        for row in rows:
            assert row.schema_version == CAPTURE_SCHEMA_VERSION
            assert _all_keys(row.payload) <= allowed_keys


_SEEDED_CREDENTIAL = "ghp_" + ("a" * 40)


async def _seed_pipeline_for_create_run(db_engine: AsyncEngine) -> tuple[uuid.UUID, uuid.UUID, uuid.UUID, uuid.UUID]:
    org_id = uuid.uuid4()
    account_id = uuid.uuid4()
    pipeline_id = uuid.uuid4()
    snapshot_id = uuid.uuid4()
    factory = async_sessionmaker(db_engine, expire_on_commit=False)
    async with factory() as session:
        session.add(Organisation(id=org_id, name="Capture Credential Org", slug=f"capcred-{org_id.hex[:8]}"))
        session.add(Account(id=account_id, email=f"capcred-{account_id.hex[:8]}@example.com", display_name="Capture Credential User"))
        await session.flush()
        session.add(Pipeline(id=pipeline_id, organisation_id=org_id, name="Capture Credential Pipeline", account_id=account_id))
        await session.flush()
        profile_id = await seed_bound_local_profile(session, org_id=org_id, account_id=account_id)
        session.add(
            PipelineSnapshot(
                id=snapshot_id,
                organisation_id=org_id,
                pipeline_id=pipeline_id,
                snapshot_version=1,
                graph_json={"nodes": [], "edges": []},
                connector_bindings_json=[],
                schema_pins_json=[],
                prompt_pins_json=[],
                model_backend_pins_json=[],
                config_json={},
                run_context_defaults={},
                environment_profile_id=profile_id,
            )
        )
        await session.commit()
    return org_id, account_id, pipeline_id, snapshot_id


async def test_real_postgres_seeded_credential_is_absent_from_capture_audit_and_pack(db_engine: AsyncEngine) -> None:
    org_id, account_id, pipeline_id, snapshot_id = await _seed_pipeline_for_create_run(db_engine)
    factory = async_sessionmaker(db_engine, expire_on_commit=False)
    async with factory() as session, session.begin():
        await set_rls_org(session, org_id)
        run = await create_run(
            session,
            org_id=org_id,
            pipeline_id=pipeline_id,
            snapshot_id=snapshot_id,
            trigger_type="manual",
            input_payload={"spec": f"use {_SEEDED_CREDENTIAL}", "api_key": "opaque-api-secret"},
            account_id=account_id,
        )
        run_id = run.id
        capture_record(
            session,
            run_id=run_id,
            record_class="governance_event",
            payload={
                "event_id": "evt-secret",
                "event_type": "run.started",
                "resource_id": _SEEDED_CREDENTIAL,
                "sequence": 2,
            },
        )
        await append_audit_event(
            session,
            org_id=org_id,
            event_type="run.started",
            resource_type="run",
            resource_id=run_id,
            payload_json={"api_key": "opaque-api-secret", "detail": _SEEDED_CREDENTIAL},
        )
        await session.flush()

    async with factory() as session:
        run = await session.get(Run, run_id)
        assert run is not None
        rows = (await session.execute(select(ObservationCapture).where(ObservationCapture.run_id == run_id))).scalars().all()
        events = (await session.execute(select(AuditEvent).where(AuditEvent.resource_id == run_id))).scalars().all()
        persisted_input = json.dumps(run.input_payload, default=str)
        operator_view = json.dumps(_resolve_masked_input_payload(run), default=str)
        receipt = json.dumps(build_run_record(run), default=str)
        run_record_bytes = encode_run_record(run).decode("utf-8")
        captures_text = json.dumps([row.payload for row in rows], default=str)
        audits_text = json.dumps([event.payload_json for event in events], default=str)
        for surface in (persisted_input, operator_view, receipt, run_record_bytes, captures_text, audits_text):
            assert _SEEDED_CREDENTIAL not in surface
            assert "opaque-api-secret" not in surface

        private_pem, public_pem = generate_keypair()
        event_dicts = [
            {
                "id": str(event.id),
                "event_type": event.event_type,
                "actor_user_id": None,
                "resource_type": event.resource_type,
                "resource_id": str(event.resource_id),
                "payload_json": event.payload_json,
                "request_id": event.request_id,
                "previous_hash": event.previous_hash,
                "created_at": event.created_at.isoformat(),
            }
            for event in events
        ]
        pack = build_evidence_pack(
            organisation_id=str(run.organisation_id),
            events=event_dicts,
            extra_files={RUN_RECORD_FILE: encode_run_record(run)},
            run_ids=[str(run_id)],
            private_key_pem=private_pem,
            scope="run",
        )
        pack_text = json.dumps(pack)
        assert _SEEDED_CREDENTIAL not in pack_text
        assert "opaque-api-secret" not in pack_text
        event_bytes = base64.b64decode(pack["files"][AUDIT_EVENTS_FILE]["content_b64"])
        record_bytes = base64.b64decode(pack["files"][RUN_RECORD_FILE]["content_b64"])
        assert _SEEDED_CREDENTIAL not in json.dumps(decode_ndjson(event_bytes))
        assert _SEEDED_CREDENTIAL not in record_bytes.decode("utf-8")
        assert verify_evidence_pack(pack, public_key_pem=public_pem).valid is True


async def test_real_postgres_scrub_failure_writes_tombstone_and_no_raw_row(
    db_engine: AsyncEngine,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    run_id = await _seed_run(db_engine)
    factory = async_sessionmaker(db_engine, expire_on_commit=False)
    async with factory() as session:

        def failing_scrub(payload: Any) -> dict[str, Any]:
            raise CaptureScrubError("injected scrub failure")

        monkeypatch.setattr(capture_crud, "scrub_capture_payload", failing_scrub)
        capture_record(
            session,
            run_id=run_id,
            record_class="approval",
            payload={"approval_id": "approval-secret", "actor_id": _SEEDED_CREDENTIAL, "decision": "approved"},
        )
        await session.commit()

        row = (
            await session.execute(
                select(ObservationCapture).where(
                    ObservationCapture.run_id == run_id,
                    ObservationCapture.capture_class == "approval",
                )
            )
        ).scalar_one()
        assert row.capture_degraded is True
        assert row.payload == capture_tombstone_payload()
        assert _SEEDED_CREDENTIAL not in json.dumps(row.payload, default=str)
        assert "approval-secret" not in json.dumps(row.payload, default=str)
        assert "actor_id" not in row.payload


class _StubAdapter(ModelBackendBase):
    """Adapts StubModelBackend (BaseChatModel) to ModelBackendBase async invoke."""

    def __init__(self, fixture_map: dict[str, str]) -> None:
        self._inner = StubModelBackend(fixture_map)

    async def invoke(self, messages: list[BaseMessage], **kwargs: Any) -> BaseMessage:
        return await self._inner.ainvoke(messages, **kwargs)

    def stream(self, messages: list[BaseMessage], tools: list[dict] | None = None, **kwargs: Any) -> Any:
        return self._inner.astream(messages, tools=tools, **kwargs)

    @property
    def backend_id(self) -> str:
        return "stub"


async def _assert_secrets_absent_from_all_rows(
    db_engine: AsyncEngine,
    *,
    org_id: uuid.UUID,
    account_id: uuid.UUID,
    run_ids: list[uuid.UUID],
    forbidden: list[str],
) -> None:
    """Serialise every durable row and assert none of the forbidden credentials
    appears anywhere. Tables reachable by org/account/run are filtered; any
    remaining table is scanned unfiltered (the seeded values are unique)."""
    async with db_engine.connect() as conn:
        for table in Base.metadata.sorted_tables:
            columns = table.c
            # Raw SELECT * avoids ORM-declared column drift against the
            # migration-built schema; every matching row is serialised.
            quoted_table = f'"{table.name}"'
            params: dict[str, Any] = {}
            if "organisation_id" in columns:
                where = '"organisation_id" = :org'
                params = {"org": org_id}
            elif "org_id" in columns:
                where = '"org_id" = :org'
                params = {"org": org_id}
            elif "run_id" in columns:
                clauses: list[str] = []
                for idx, rid in enumerate(run_ids):
                    clauses.append(f'"run_id" = :rid{idx}')
                    params[f"rid{idx}"] = rid
                where = " OR ".join(clauses)
            elif table.name == "accounts":
                where = '"id" = :org'
                params = {"org": account_id}
            elif table.name == "organisations":
                where = '"id" = :org'
                params = {"org": org_id}
            else:
                where = "true"
            # Table/column names come from Base metadata; values stay bound.
            result = await conn.execute(text(f"SELECT * FROM {quoted_table} WHERE {where}"), params)  # noqa: S608
            rows = [dict(row) for row in result.mappings().all()]
            serialised = json.dumps(rows, default=str)
            for secret in forbidden:
                assert secret not in serialised, f"seeded credential persisted in durable table {table.name}"


async def test_real_postgres_seeded_credential_absent_from_every_durable_record_after_real_run(
    db_engine: AsyncEngine,
    app_engine: AsyncEngine,
    migrated_db_url: str,
) -> None:
    """OBS-02: execute a real PipelineExecutor run whose input and node output
    carry a seeded credential, exercise the recovery/error-detail and variant
    batch-state durable sinks, then scan every durable row, operator view and
    signed evidence output for the credential."""
    del migrated_db_url
    org_id = uuid.uuid4()
    account_id = uuid.uuid4()
    pipeline_id = uuid.uuid4()
    snapshot_id = uuid.uuid4()
    node_id = str(uuid.uuid4())
    backend_id = uuid.uuid4()
    graph = {
        "nodes": [
            {
                "id": node_id,
                "agent_id": str(uuid.uuid4()),
                "role": "agent",
                "prompt_template": "Hello {{ state.run_context.input.name }}",
                "model_backend_id": str(backend_id),
            }
        ],
        "edges": [],
    }
    factory = async_sessionmaker(db_engine, expire_on_commit=False)
    async with factory() as session:
        session.add(Organisation(id=org_id, name="Real Run Credential Org", slug=f"realcred-{org_id.hex[:8]}"))
        session.add(Account(id=account_id, email=f"realcred-{account_id.hex[:8]}@example.com", display_name="Real Run Credential User"))
        await session.flush()
        session.add(Pipeline(id=pipeline_id, organisation_id=org_id, name="Real Run Credential Pipeline", account_id=account_id))
        await session.flush()
        profile_id = await seed_bound_local_profile(session, org_id=org_id, account_id=account_id)
        session.add(
            PipelineSnapshot(
                id=snapshot_id,
                organisation_id=org_id,
                pipeline_id=pipeline_id,
                snapshot_version=1,
                graph_json=graph,
                connector_bindings_json=[],
                schema_pins_json=[],
                prompt_pins_json=[],
                model_backend_pins_json=[],
                config_json={},
                run_context_defaults={},
                environment_profile_id=profile_id,
            )
        )
        await session.commit()

    async with factory() as session, session.begin():
        await set_rls_org(session, org_id)
        run = await create_run(
            session,
            org_id=org_id,
            pipeline_id=pipeline_id,
            snapshot_id=snapshot_id,
            trigger_type="manual",
            input_payload={"name": "World", "api_key": _SEEDED_CREDENTIAL, "notes": f"use {_SEEDED_CREDENTIAL}"},
            account_id=account_id,
        )
        run_id = run.id
        stored_input = dict(run.input_payload or {})

    claim_token = await pe.claim_run_async(app_engine, str(run_id), str(org_id))
    assert claim_token is not None, "claim must succeed under RLS"
    hub = ModelBackendHub()
    await hub.__aenter__()
    hub.register(
        backend_id,
        _StubAdapter(
            {
                "Hello World": json.dumps(
                    {
                        "greeting": "Hello, World!",
                        "leaked_token": _SEEDED_CREDENTIAL,
                        "api_key": "opaque-api-secret",
                    }
                )
            }
        ),
    )
    set_model_backend_hub(hub)
    settings = get_settings()
    conn_string = str(settings.database_url).replace("+asyncpg", "").replace("+psycopg", "")
    executor = PipelineExecutor(db_engine, checkpointer_conn_string=conn_string)
    try:
        final = await executor.execute(
            run_id=run_id,
            org_id=org_id,
            input_payload=stored_input,
            claim_token=claim_token,
        )
    finally:
        set_model_backend_hub(None)
        await hub.__aexit__(None, None, None)
    assert final.status == "complete", f"run must complete, got {final.status}"

    # Exercise the other durable sinks with the same seeded credential: a
    # failed run's error_detail + node recovery markers, and batch state.
    second_run_id = uuid.uuid4()
    async with factory() as session, session.begin():
        await set_rls_org(session, org_id)
        second = await create_run(
            session,
            org_id=org_id,
            pipeline_id=pipeline_id,
            snapshot_id=snapshot_id,
            trigger_type="manual",
            input_payload={"name": "World"},
            account_id=account_id,
        )
        second_run_id = second.id
        await update_run_status(
            session,
            second_run_id,
            "failed",
            error_code="executor_failed",
            error_detail=f"upstream failed using {_SEEDED_CREDENTIAL}",
        )
        await recover_node(
            session,
            org_id=org_id,
            run_id=second_run_id,
            node_id=node_id,
            input_data={
                "review": "approved",
                "api_key": "opaque-api-secret",
                "notes": f"use {_SEEDED_CREDENTIAL}",
            },
            actor_id=account_id,
        )
        await upsert_batch_state(
            session,
            batch_id=uuid.uuid4(),
            org_id=org_id,
            input_payload={"api_key": "opaque-api-secret", "notes": f"use {_SEEDED_CREDENTIAL}"},
        )
        await create_error_event(
            session,
            org_id=org_id,
            fingerprint=uuid.uuid4().hex,
            level="error",
            message=f"failed using {_SEEDED_CREDENTIAL}",
            source="saq",
            context_json={"api_key": "opaque-api-secret", "note": f"use {_SEEDED_CREDENTIAL}"},
        )
    event_store = RunEventStore(async_sessionmaker(db_engine, expire_on_commit=False))
    await event_store.append_batch(
        [
            RunEvent(
                seq=await event_store.max_seq(second_run_id) + 1,
                event_type="node_failed",
                run_id=second_run_id,
                payload={"node_id": node_id, "error": f"failed {_SEEDED_CREDENTIAL}", "api_key": "opaque-api-secret"},
            )
        ]
    )

    # Exercise a real HITL gate briefing and decision through HITLManager: both
    # hitl_claims JSONB columns (context_json / gate_config_json and the
    # persisted decision_payload with modified_output/notes/reason/answer) are
    # durable credential sinks of the same class.
    hitl_review_id = f"hitl_review_{uuid.uuid4().hex[:8]}"
    hitl_manager = HITLManager()
    async with factory() as session, session.begin():
        await set_rls_org(session, org_id)
        third = await create_run(
            session,
            org_id=org_id,
            pipeline_id=pipeline_id,
            snapshot_id=snapshot_id,
            trigger_type="manual",
            input_payload={"name": "World"},
            account_id=account_id,
        )
        third_run_id = third.id
        await update_run_status(session, third_run_id, "awaiting_human")
        await hitl_manager.create_gate(
            session,
            run_id=third_run_id,
            review_id=hitl_review_id,
            pipeline_id=pipeline_id,
            org_id=org_id,
            context_json={
                "description": f"brief using {_SEEDED_CREDENTIAL}",
                "condition": None,
                "trigger": "node",
                "source_node_id": node_id,
                "source_node_label": "Agent",
                "artifacts": [{"node_id": node_id, "summary": f"did work with {_SEEDED_CREDENTIAL}"}],
                "reason": f"because {_SEEDED_CREDENTIAL}",
                "pipeline_name": "Real Run Credential Pipeline",
                "subject": f"value with {_SEEDED_CREDENTIAL}",
                "subject_parent": {"api_key": "opaque-api-secret", "note": f"use {_SEEDED_CREDENTIAL}"},
                "subject_leaf_key": "api_key",
                "consequences": None,
                "response_contract": {"options": [{"id": "ok", "label": f"use {_SEEDED_CREDENTIAL}"}]},
            },
            gate_config_json={"label": f"Credential gate {_SEEDED_CREDENTIAL}", "human_only": True},
        )
        claimed = await hitl_manager.claim(
            session,
            run_id=third_run_id,
            review_id=hitl_review_id,
            org_id=org_id,
            claimant_id=account_id,
        )
        claim_token = claimed.claim_token
        assert claim_token is not None
        modified_output = {
            "summary": "human edit",
            "api_key": "opaque-api-secret",
            "note": f"used {_SEEDED_CREDENTIAL}",
        }
        await hitl_manager.approve_with_modification(
            session,
            run_id=third_run_id,
            review_id=hitl_review_id,
            org_id=org_id,
            claim_token=claim_token,
            actor_id=account_id,
            modified_output=modified_output,
            decision_payload={
                "action": "approved",
                "review_id": hitl_review_id,
                "modified_output": dict(modified_output),
                "notes": f"reviewed with {_SEEDED_CREDENTIAL}",
                "reason": f"reason {_SEEDED_CREDENTIAL}",
                "answer": {"kind": "choice", "option_id": "ship", "detail": _SEEDED_CREDENTIAL},
            },
        )
        # Exercise the remaining durable sinks with credential-bearing content:
        # guardrail compensation summary + classification record on the run,
        # a feedback record (rejected output / reason), and an evidence fact.
        await compensate_blocked_run(
            session,
            third,
            guardrail_block=f"blocked with {_SEEDED_CREDENTIAL}",
            blocking_check_name="credential-test",
            executed_nodes={},
        )
        await FeedbackManager(session, org_id).create_feedback_record(
            run_id=third_run_id,
            review_id=hitl_review_id,
            account_id=account_id,
            rejection_reason=f"rejected with {_SEEDED_CREDENTIAL}",
            rejected_output={"api_key": "opaque-api-secret", "note": f"use {_SEEDED_CREDENTIAL}"},
            producing_node_id=node_id,
            feedback_handler_type="human",
        )
        credential_url = f"https://x-access-token:{_SEEDED_CREDENTIAL}@github.com/farnalabs/farna-control/pull/1"
        await persist_classification(
            session,
            third,
            ClassificationResult(
                RunClassificationValue.delivered,
                f"delivered with {_SEEDED_CREDENTIAL}",
                delivered_pr_urls=(credential_url,),
                pr_url_provenance=((credential_url, "declared"),),
            ),
        )
        append_evidence(
            session,
            organisation_id=org_id,
            key="node_has_work",
            subject_type="run",
            subject_id=str(third_run_id),
            value={"api_key": "opaque-api-secret", "note": f"use {_SEEDED_CREDENTIAL}"},
            producer_type="run",
        )

    forbidden = [_SEEDED_CREDENTIAL, "opaque-api-secret"]
    run_ids = [run_id, second_run_id, third_run_id]
    async with db_engine.connect() as conn:
        first_run_rows = (
            await conn.execute(
                text("SELECT COUNT(*) FROM run_node_outputs WHERE run_id = :rid"),
                {"rid": run_id},
            )
        ).scalar_one()
        recovery_rows = (
            await conn.execute(
                text("SELECT COUNT(*) FROM run_node_outputs WHERE run_id = :rid"),
                {"rid": second_run_id},
            )
        ).scalar_one()
        batch_rows = (
            await conn.execute(
                text("SELECT COUNT(*) FROM variant_batch_state WHERE organisation_id = :oid"),
                {"oid": org_id},
            )
        ).scalar_one()
        hitl_decided_rows = (
            await conn.execute(
                text("SELECT COUNT(*) FROM hitl_claims WHERE organisation_id = :oid AND decision IS NOT NULL"),
                {"oid": org_id},
            )
        ).scalar_one()
        feedback_rows = (
            await conn.execute(
                text("SELECT COUNT(*) FROM feedback_records WHERE organisation_id = :oid"),
                {"oid": org_id},
            )
        ).scalar_one()
        evidence_rows = (
            await conn.execute(
                text("SELECT COUNT(*) FROM evidence WHERE organisation_id = :oid"),
                {"oid": org_id},
            )
        ).scalar_one()
        third_run_sinks = (
            await conn.execute(
                text("SELECT COUNT(*) FROM runs WHERE id = :rid AND blocked_partial_summary IS NOT NULL AND run_classification IS NOT NULL"),
                {"rid": third_run_id},
            )
        ).scalar_one()
    assert int(first_run_rows) > 0, "the real run must have written node outputs for the scan to be meaningful"
    assert int(recovery_rows) > 0, "node recovery must have written outputs/telemetry for the scan to be meaningful"
    assert int(batch_rows) > 0, "variant batch state must exist for the scan to be meaningful"
    assert int(hitl_decided_rows) > 0, "a real HITL decision must exist for the scan to be meaningful"
    assert int(feedback_rows) > 0, "a credential-bearing feedback record must exist for the scan to be meaningful"
    assert int(evidence_rows) > 0, "a credential-bearing evidence row must exist for the scan to be meaningful"
    assert int(third_run_sinks) > 0, "the blocked summary + classification sinks must exist for the scan to be meaningful"

    async with factory() as session:
        claimed_row = (await session.execute(select(HitlClaim).where(HitlClaim.run_id == third_run_id))).scalar_one()
        assert claimed_row.decision == "approved"
        persisted_decision = json.dumps(claimed_row.decision_payload, default=str)
        persisted_context = json.dumps(claimed_row.context_json, default=str)
        persisted_config = json.dumps(claimed_row.gate_config_json, default=str)
        for surface in (persisted_decision, persisted_context, persisted_config):
            for secret in forbidden:
                assert secret not in surface
        assert "<redacted>" in persisted_decision
        assert "<redacted>" in persisted_context
        assert "Credential gate" in persisted_config

    await _assert_secrets_absent_from_all_rows(
        db_engine,
        org_id=org_id,
        account_id=account_id,
        run_ids=run_ids,
        forbidden=forbidden,
    )

    async with factory() as session:
        run = await session.get(Run, run_id)
        assert run is not None
        events = (await session.execute(select(AuditEvent).where(AuditEvent.resource_id == run_id))).scalars().all()
        persisted_input = json.dumps(run.input_payload, default=str)
        operator_view = json.dumps(_resolve_masked_input_payload(run), default=str)
        receipt = json.dumps(build_run_record(run), default=str)
        run_record_bytes = encode_run_record(run).decode("utf-8")
        audits_text = json.dumps([event.payload_json for event in events], default=str)
        for surface in (persisted_input, operator_view, receipt, run_record_bytes, audits_text):
            for secret in forbidden:
                assert secret not in surface

        private_pem, public_pem = generate_keypair()
        event_dicts = [
            {
                "id": str(event.id),
                "event_type": event.event_type,
                "actor_user_id": None,
                "resource_type": event.resource_type,
                "resource_id": str(event.resource_id),
                "payload_json": event.payload_json,
                "request_id": event.request_id,
                "previous_hash": event.previous_hash,
                "created_at": event.created_at.isoformat(),
            }
            for event in events
        ]
        pack = build_evidence_pack(
            organisation_id=str(run.organisation_id),
            events=event_dicts,
            extra_files={RUN_RECORD_FILE: encode_run_record(run)},
            run_ids=[str(run_id)],
            private_key_pem=private_pem,
            scope="run",
        )
        pack_text = json.dumps(pack)
        event_bytes = base64.b64decode(pack["files"][AUDIT_EVENTS_FILE]["content_b64"])
        record_bytes = base64.b64decode(pack["files"][RUN_RECORD_FILE]["content_b64"])
        decoded_events = json.dumps(decode_ndjson(event_bytes))
        record_text = record_bytes.decode("utf-8")
        for secret in forbidden:
            assert secret not in pack_text
            assert secret not in decoded_events
            assert secret not in record_text
        assert verify_evidence_pack(pack, public_key_pem=public_pem).valid is True


async def test_real_postgres_agent_activity_view_shows_no_seeded_credentials(
    db_engine: AsyncEngine,
    app_engine: AsyncEngine,
    db_url: str,
) -> None:
    """OBS-04: seeded credentials never surface in the redacted operator view.

    Seeds a credential into the run input and into capture records (one via the
    OBS-02 scrubbing write path, one raw stored row that bypasses it), then reads
    the run through the real GET /api/v1/runs/{run_id}/agent-activity route as
    an org admin. The response carries no seeded credential, the raw stored row
    is withheld as capture-degraded, and the access leaves an attributable
    audit event naming the acting account and the run.
    """
    from httpx import ASGITransport, AsyncClient

    from farna.api.dependencies import _get_engine, get_db_session, get_plan_context
    from farna.api.main import app
    from farna.auth.jwt import create_access_token
    from farna.settings import Settings, get_settings

    org_id = uuid.uuid4()
    account_id = uuid.uuid4()
    pipeline_id = uuid.uuid4()
    snapshot_id = uuid.uuid4()
    run_id = uuid.uuid4()
    sealed = "sk-" + ("b" * 40)  # nosec - test-only value
    factory = async_sessionmaker(db_engine, expire_on_commit=False)
    async with factory() as session:
        session.add(Organisation(id=org_id, name="Activity Scan Org", slug=f"actscan-{org_id.hex[:8]}"))
        session.add(Account(id=account_id, email=f"actscan-{account_id.hex[:8]}@example.com", display_name="Activity Scan Admin"))
        await session.flush()
        session.add(OrgMembership(organisation_id=org_id, account_id=account_id, role="admin"))
        await session.flush()
        session.add(Pipeline(id=pipeline_id, organisation_id=org_id, name="Activity Scan Pipeline", account_id=account_id))
        await session.flush()
        session.add(
            PipelineSnapshot(
                id=snapshot_id,
                organisation_id=org_id,
                pipeline_id=pipeline_id,
                snapshot_version=1,
                graph_json={"nodes": [], "edges": []},
                connector_bindings_json=[],
                schema_pins_json=[],
                prompt_pins_json=[],
                model_backend_pins_json=[],
                config_json={},
                run_context_defaults={},
            )
        )
        await session.flush()
        session.add(
            Run(
                id=run_id,
                organisation_id=org_id,
                pipeline_id=pipeline_id,
                snapshot_id=snapshot_id,
                trigger_type="manual",
                status="complete",
                run_number=1,
                input_hash="d" * 64,
                input_payload={"api_key": sealed, "notes": f"use {sealed}"},
                langgraph_thread_id=str(uuid.uuid4()),
                created_at=_BASE_TIME,
                started_at=_BASE_TIME,
                completed_at=_BASE_TIME,
            )
        )
        await session.flush()
        capture_record(
            session,
            run_id=run_id,
            record_class="governance_event",
            payload={"event_id": "evt-secret", "event_type": "run.started", "resource_id": sealed, "sequence": 1},
        )
        capture_record(
            session,
            run_id=run_id,
            record_class="model_call_metadata",
            payload={"call_id": "call-scrubbed", "served_model_id": sealed, "requested_model_class": "builder", "total_tokens": 1},
        )
        session.add(
            ObservationCapture(
                run_id=run_id,
                capture_class="tool_call_metadata",
                schema_version=CAPTURE_SCHEMA_VERSION,
                payload={"call_id": "call-raw", "tool_name": "read_file", "argument_keys": [sealed]},
            )
        )
        await session.commit()

    settings = Settings(
        database_url=db_url,
        secret_key="a" * 32,
        fernet_key="a" * 32,
        csrf_enabled=False,
        auth_rate_limit_enabled=False,
        redis_url="",
        admin_password="",
    )

    async def override_session() -> AsyncGenerator[AsyncSession, None]:
        app_factory = async_sessionmaker(app_engine, expire_on_commit=False, autobegin=False)
        async with app_factory() as session:
            yield session

    app.dependency_overrides[get_settings] = lambda: settings
    app.dependency_overrides[_get_engine] = lambda: app_engine
    app.dependency_overrides[get_db_session] = override_session
    app.dependency_overrides[get_plan_context] = lambda: None
    try:
        token = create_access_token(
            subject=f"user-{account_id.hex[:8]}",
            secret_key="a" * 32,
            organisation_id=str(org_id),
            account_id=str(account_id),
            org_role="admin",
            client_kind="browser",
        )
        transport = ASGITransport(app=app)
        async with AsyncClient(transport=transport, base_url="http://test", timeout=30.0) as client:
            response = await client.get(
                f"/api/v1/runs/{run_id}/agent-activity",
                headers={"Authorization": f"Bearer {token}"},
            )
    finally:
        app.dependency_overrides.clear()

    assert response.status_code == 200, response.text
    body_text = response.text
    assert sealed not in body_text
    payload = response.json()
    assert payload["capture_degraded"] is True
    assert payload["tool_calls"]
    assert payload["tool_calls"][0]["capture_degraded"] is True
    assert not payload["tool_calls"][0]["fields"]
    assert payload["governance_events"]
    assert payload["governance_events"][0]["capture_degraded"] is False
    assert payload["governance_events"][0]["fields"]["resource_id"] != sealed
    assert payload["governance_events"][0]["fields"]["resource_id"]

    async with factory() as session:
        audit_rows = (
            (
                await session.execute(
                    select(AuditEvent).where(
                        AuditEvent.organisation_id == org_id,
                        AuditEvent.event_type == "run_agent_activity_viewed",
                    )
                )
            )
            .scalars()
            .all()
        )
        assert len(audit_rows) == 1
        event = audit_rows[0]
        assert event.account_id == account_id
        assert event.resource_type == "run"
        assert event.resource_id == run_id
        assert event.payload_json["outcome"] == "success"
