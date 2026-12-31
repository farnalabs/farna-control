"""End-to-end: a human HITL decision travels in the run's signed evidence pack (FAR-3152).

This is the composed-system proof for the ticket. It runs against a real Docker
Postgres (the existing integration harness), seeds a decided HITL gate, drives the
REAL decision path (``HITLManager.approve``) so the run-scoped ``hitl.gate_decided``
event is written by production code, then exports the REAL signed pack
(``evidence_pack_endpoint``) and verifies it offline with only the published key.

It proves the gap is closed: before this change the pack collected only
``resource_type="run"`` events and every HITL decision was ``hitl_claim``-scoped,
so the approval was absent.
"""

from __future__ import annotations

import base64
import uuid
from datetime import UTC, datetime, timedelta
from unittest.mock import patch

import pytest
from sqlalchemy.ext.asyncio import AsyncEngine, async_sessionmaker

from farna.api.routes import audit as audit_route
from farna.auth.jwt import TenantPrincipal
from farna.core.evidence_pack import (
    AUDIT_EVENTS_FILE,
    configured_public_key_pem,
    decode_ndjson,
    verify_evidence_pack,
)
from farna.core.hitl_manager import HITLManager
from farna.core.hitl_manager.evidence import RUN_EVIDENCE_EVENT_TYPE
from farna.db.models.account import Account
from farna.db.models.hitl_claim import HitlClaim
from farna.db.models.organisation import Organisation
from farna.db.models.pipeline import Pipeline
from farna.db.models.pipeline_snapshot import PipelineSnapshot
from farna.db.models.run import Run
from farna.db.models.workspace import Workspace
from farna.db.rls import set_rls_org
from farna.settings import Settings

pytestmark = pytest.mark.integration

_VALID_32 = "a" * 32
_BASE_TIME = datetime(2026, 12, 11, 9, 0, 0, tzinfo=UTC)
_REVIEW_ID = "hitl_review_build_release"
_CLAIM_TOKEN = "opaque-claim-token"
_GATE_LABEL = "Build release"
_ACTOR_NAME = "Dana Reviewer"


async def _seed(db_engine: AsyncEngine) -> dict[str, uuid.UUID]:
    """Seed an org, actor, pipeline/snapshot/run and one undecided HITL gate."""
    org_id = uuid.uuid4()
    account_id = uuid.uuid4()
    pipeline_id = uuid.uuid4()
    snapshot_id = uuid.uuid4()
    run_id = uuid.uuid4()

    factory = async_sessionmaker(db_engine, expire_on_commit=False)
    async with factory() as session:
        session.add(Organisation(id=org_id, name="HITL Evidence Org", slug=f"hitev-{org_id.hex[:8]}"))
        session.add(Account(id=account_id, email=f"reviewer-{account_id.hex[:8]}@example.com", display_name=_ACTOR_NAME))
        await session.flush()
        session.add(Pipeline(id=pipeline_id, organisation_id=org_id, name="HITL Evidence Pipeline", account_id=account_id, workspace=Workspace(organisation_id=org_id, name=f"Workspace {uuid.uuid4().hex[:8]}")))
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
                status="awaiting_human",
                run_number=1,
                input_hash="b" * 64,
                langgraph_thread_id=str(uuid.uuid4()),
                created_at=_BASE_TIME,
            )
        )
        await session.flush()
        session.add(
            HitlClaim(
                id=uuid.uuid4(),
                organisation_id=org_id,
                run_id=run_id,
                review_id=_REVIEW_ID,
                pipeline_id=pipeline_id,
                expires_at=datetime.now(UTC) + timedelta(days=1),
                claim_token=_CLAIM_TOKEN,
                account_id=account_id,
                decision=None,
                gate_config_json={"label": _GATE_LABEL, "human_only": True},
                context_json={"source_node_id": "release-node", "source_node_label": "Release"},
            )
        )
        await session.commit()

    return {"org_id": org_id, "account_id": account_id, "run_id": run_id}


def _settings(db_url: str) -> Settings:
    return Settings(
        database_url=db_url,
        secret_key=_VALID_32,
        fernet_key=_VALID_32,
        csrf_enabled=False,
        auth_rate_limit_enabled=False,
        redis_url="",
        admin_password="",
    )


async def _drive_approval(engine: AsyncEngine, seeded: dict[str, uuid.UUID]) -> None:
    """Run the real decision path under the production (non-superuser) role."""
    factory = async_sessionmaker(engine, expire_on_commit=False, autobegin=False)
    async with factory() as session, session.begin():
        await set_rls_org(session, seeded["org_id"])
        await HITLManager().approve(
            session,
            run_id=seeded["run_id"],
            review_id=_REVIEW_ID,
            org_id=seeded["org_id"],
            claim_token=_CLAIM_TOKEN,
            actor_id=seeded["account_id"],
            client_type="browser",
        )


@pytest.mark.asyncio
async def test_hitl_decision_is_in_the_run_pack_and_verifies_offline(
    db_url: str,
    db_engine: AsyncEngine,
    app_engine: AsyncEngine,
) -> None:
    # Seed as the owner; drive the composed decision + export under the
    # production (non-superuser) role so RLS is genuinely exercised.
    seeded = await _seed(db_engine)
    await _drive_approval(app_engine, seeded)

    principal = TenantPrincipal(
        username="evidence-admin",
        organisation_id=seeded["org_id"],
        account_id=seeded["account_id"],
        org_role="admin",
    )
    export_factory = async_sessionmaker(app_engine, expire_on_commit=False, autobegin=False)
    with patch.object(audit_route, "_audit_session_factory", return_value=export_factory):
        pack = await audit_route.evidence_pack_endpoint(
            run_id=str(seeded["run_id"]),
            settings=_settings(db_url),
            principal=principal,
        )

    events = decode_ndjson(base64.b64decode(pack["files"][AUDIT_EVENTS_FILE]["content_b64"]))
    gate_events = [event for event in events if event["event_type"] == RUN_EVIDENCE_EVENT_TYPE]

    # Exactly one run-scoped decision event, carrying the full contract.
    assert len(gate_events) == 1
    gate_event = gate_events[0]
    assert gate_event["resource_type"] == "run"
    assert gate_event["resource_id"] == str(seeded["run_id"])
    payload = gate_event["payload_json"]
    assert payload["review_id"] == _REVIEW_ID
    assert payload["node_id"] == "release-node"
    assert payload["gate_label"] == _GATE_LABEL
    assert payload["decision"] == "approved"
    assert payload["outcome"] == "approved"
    assert payload["output_modified"] is False
    assert payload["actor_account_id"] == str(seeded["account_id"])
    assert payload["actor_display_name"] == _ACTOR_NAME
    assert payload["credential_class"] == "browser"
    assert payload["required_approvals"] == 1
    assert payload["decided_at"] is not None

    # The pack is a run-scoped chain and verifies offline with only the public key.
    assert pack["manifest"]["audit_chain"]["scope"] == "run"
    result = verify_evidence_pack(pack, public_key_pem=configured_public_key_pem())
    assert result.valid is True
    assert not result.errors
