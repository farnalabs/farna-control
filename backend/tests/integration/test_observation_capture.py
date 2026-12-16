"""Integration evidence for OBS-01/OBS-02/OBS-03 observation capture.

Runs against real Docker Postgres through the existing integration harness:
allowlisted capture persistence, credential redaction before durable writes,
a scrub-failure tombstone marked capture-degraded, and no unredacted row.
"""

from __future__ import annotations

import base64
import json
import uuid
from datetime import UTC, datetime
from typing import Any

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncEngine, async_sessionmaker

import farna.db.crud.observation_capture as capture_crud
from farna.api.routes.runs import _resolve_masked_input_payload
from farna.capture.contract import CAPTURE_SCHEMA_VERSION, CaptureForbiddenFieldError
from farna.capture.redaction import CaptureScrubError, capture_tombstone_payload
from farna.core.audit_logger import append_audit_event
from farna.core.crypto import generate_keypair
from farna.core.evidence_pack import AUDIT_EVENTS_FILE, build_evidence_pack, decode_ndjson, verify_evidence_pack
from farna.core.evidence_pack.manifest import RUN_RECORD_FILE
from farna.core.evidence_pack.run_record import build_run_record, encode_run_record
from farna.db.crud.observation_capture import capture_record
from farna.db.crud.run import create_run
from farna.db.models.account import Account
from farna.db.models.audit_event import AuditEvent
from farna.db.models.observation_capture import ObservationCapture
from farna.db.models.organisation import Organisation
from farna.db.models.pipeline import Pipeline
from farna.db.models.pipeline_snapshot import PipelineSnapshot
from farna.db.models.run import Run
from farna.db.rls import set_rls_org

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
