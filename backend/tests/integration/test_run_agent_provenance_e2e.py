"""FAR-3530: real-Postgres run detail and evidence provenance for Farna Agent pins.

Drives the REAL run-detail endpoint and the REAL single-run evidence export
against a migrated Postgres container: a snapshot carries the pin summary
(`agent_pins_json` / `environment_profile_pins_json`) and the run's telemetry
records the observed runner exit code. The signed run record and the run detail
both expose the same derived pins/digests, while observed and reported facts
stay in their own provenance blocks.
"""

from __future__ import annotations

import base64
import json
import uuid
from datetime import UTC, datetime, timedelta
from unittest.mock import patch

import pytest
from httpx import AsyncClient
from sqlalchemy.ext.asyncio import AsyncEngine, async_sessionmaker

from farna.api.dependencies import _get_session_factory
from farna.api.main import app
from farna.api.routes import audit as audit_route
from farna.auth.jwt import TenantPrincipal, create_access_token
from farna.core.evidence_pack import configured_public_key_pem, verify_evidence_pack
from farna.core.evidence_pack.manifest import RUN_RECORD_FILE
from farna.db.crud.run_node_outputs import replace_run_node_outputs
from farna.db.models.account import Account
from farna.db.models.org_membership import OrgMembership
from farna.db.models.organisation import Organisation
from farna.db.models.pipeline import Pipeline
from farna.db.models.pipeline_snapshot import PipelineSnapshot
from farna.db.models.run import Run
from farna.db.models.workspace import Workspace
from farna.db.rls import set_rls_org
from farna.settings import Settings

pytestmark = pytest.mark.integration

_VALID_32 = "a" * 32
_BASE_TIME = datetime(2026, 12, 5, 9, 0, 0, tzinfo=UTC)
_NODE_ID = "44444444-4444-4444-8444-444444444444"
_AGENT_ID = "11111111-1111-4111-8111-111111111111"
_VERSION_ID = "22222222-2222-4222-8222-222222222222"
_ENV_PROFILE_ID = "55555555-5555-4555-8555-555555555555"
_RESOLVED_DIGEST = "a" * 64
_BUNDLE_DIGEST = "b" * 64
_PROFILE_DIGEST = "c" * 64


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


def _agent_pins_json() -> dict[str, object]:
    return {
        "schemaVersion": 1,
        "nodes": {
            _NODE_ID: {
                "node_id": _NODE_ID,
                "agent_id": _AGENT_ID,
                "agent_name": "PR Reviewer",
                "agent_version_id": _VERSION_ID,
                "agent_version_no": 3,
                "parent_version_id": None,
                "kind": "harness",
                "harness": "opencodev1",
                "model_class": "builder",
                "model_id": "router/builder",
                "bootstrap_version_requirement": "farna-bootstrapper>=0.5.1",
                "resolved_digest": _RESOLVED_DIGEST,
                "bundle_digest": _BUNDLE_DIGEST,
                "capabilities": ["harness:opencodev1"],
                "snippets": [
                    {
                        "field": "role",
                        "targetKey": "role.review",
                        "snippetId": "snip-1",
                        "snippetVersionId": "sv-1",
                        "kind": "role",
                        "slug": "reviewer",
                        "bodySha256": "d" * 64,
                        "origin": "version",
                        "versionId": _VERSION_ID,
                    }
                ],
                "files": [],
                "mcp_servers": [],
            }
        },
    }


def _environment_profile_pins_json() -> dict[str, object]:
    return {
        "schemaVersion": 1,
        "leaves": {
            _NODE_ID: {
                "effective_profile_id": _ENV_PROFILE_ID,
                "scope_source": "node",
                "profile_runtime_digest": _PROFILE_DIGEST,
            }
        },
    }


async def _seed(
    db_engine: AsyncEngine,
    *,
    run_status: str,
    error_code: str | None,
    error_detail: str | None,
    telemetry: dict[str, object],
    outputs: dict[str, object] | None,
) -> dict[str, uuid.UUID]:
    org_id = uuid.uuid4()
    account_id = uuid.uuid4()
    pipeline_id = uuid.uuid4()
    snapshot_id = uuid.uuid4()
    run_id = uuid.uuid4()
    factory = async_sessionmaker(db_engine, expire_on_commit=False)
    async with factory() as session:
        session.add(Organisation(id=org_id, name="Agent Provenance Org", slug=f"agentprov-{org_id.hex[:8]}"))
        session.add(Account(id=account_id, email=f"agentprov-{account_id.hex[:8]}@example.com", display_name="Agent Provenance User"))
        await session.flush()
        session.add(OrgMembership(organisation_id=org_id, account_id=account_id, role="admin"))
        session.add(Pipeline(id=pipeline_id, organisation_id=org_id, name="Agent Provenance Pipeline", account_id=account_id, workspace=Workspace(organisation_id=org_id, name=f"Workspace {uuid.uuid4().hex[:8]}")))
        await session.flush()
        session.add(
            PipelineSnapshot(
                id=snapshot_id,
                organisation_id=org_id,
                pipeline_id=pipeline_id,
                snapshot_version=2,
                graph_json={"nodes": [], "edges": []},
                connector_bindings_json=[],
                schema_pins_json=[],
                prompt_pins_json=[],
                model_backend_pins_json=[],
                config_json={},
                run_context_defaults={},
                agent_pins_json=_agent_pins_json(),
                environment_profile_pins_json=_environment_profile_pins_json(),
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
                status=run_status,
                error_code=error_code,
                error_detail=error_detail,
                run_number=3,
                input_hash="f" * 64,
                langgraph_thread_id=str(uuid.uuid4()),
                created_at=_BASE_TIME,
                started_at=_BASE_TIME + timedelta(seconds=5),
                completed_at=_BASE_TIME + timedelta(minutes=4),
            )
        )
        await session.commit()

    async with factory() as session, session.begin():
        await set_rls_org(session, org_id)
        await replace_run_node_outputs(
            session,
            run_id=run_id,
            organisation_id=org_id,
            outputs=outputs,
            telemetry={_NODE_ID: telemetry},
        )
    return {"org_id": org_id, "account_id": account_id, "pipeline_id": pipeline_id, "snapshot_id": snapshot_id, "run_id": run_id}


def _token(seeded: dict[str, uuid.UUID]) -> str:
    return create_access_token(
        subject=f"user-{seeded['account_id'].hex[:8]}",
        secret_key=_VALID_32,
        organisation_id=str(seeded["org_id"]),
        account_id=str(seeded["account_id"]),
        org_role="admin",
        client_kind="browser",
    )


async def _export_pack(db_url: str, app_engine: AsyncEngine, seeded: dict[str, uuid.UUID]) -> dict[str, object]:
    principal = TenantPrincipal(
        username="agent-provenance-admin",
        organisation_id=seeded["org_id"],
        account_id=seeded["account_id"],
        org_role="admin",
    )
    factory = async_sessionmaker(app_engine, expire_on_commit=False, autobegin=False)
    with patch.object(audit_route, "_audit_session_factory", return_value=factory):
        return await audit_route.evidence_pack_endpoint(
            run_id=str(seeded["run_id"]),
            settings=_settings(db_url),
            principal=principal,
        )


async def _detail_response(app_engine: AsyncEngine, integration_client: AsyncClient, seeded: dict[str, uuid.UUID]) -> dict[str, object]:
    app.dependency_overrides[_get_session_factory] = lambda: async_sessionmaker(app_engine, expire_on_commit=False)
    try:
        response = await integration_client.get(
            f"/api/v1/runs/{seeded['run_id']}",
            headers={"Authorization": f"Bearer {_token(seeded)}"},
        )
    finally:
        app.dependency_overrides.pop(_get_session_factory, None)
    assert response.status_code == 200, response.text
    return response.json()


@pytest.mark.asyncio
async def test_failed_bootstrap_run_provenance_in_detail_and_evidence(
    db_url: str,
    db_engine: AsyncEngine,
    app_engine: AsyncEngine,
    integration_client: AsyncClient,
) -> None:
    seeded = await _seed(
        db_engine,
        run_status="failed",
        error_code="digest_mismatch",
        error_detail="runner bundle bytes did not match the pinned digest",
        telemetry={"exit_code": 78, "status": "failed"},
        outputs=None,
    )

    pack = await _export_pack(db_url, app_engine, seeded)
    assert pack["manifest"]["run_record_file"] == RUN_RECORD_FILE
    record = json.loads(base64.b64decode(pack["files"][RUN_RECORD_FILE]["content_b64"]).decode("utf-8"))
    assert record["error_code"] == "bootstrap.digest_mismatch"
    evidence_provenance = record["agent_provenance"]
    evidence_pin = evidence_provenance["pins"][0]
    assert evidence_pin["agent_name"] == "PR Reviewer"
    assert evidence_pin["agent_version_no"] == 3
    assert evidence_pin["resolved_digest"] == _RESOLVED_DIGEST
    assert evidence_pin["bundle_digest"] == _BUNDLE_DIGEST
    assert evidence_pin["bootstrap_target"] == "opencodev1"
    assert evidence_pin["environment_profile_runtime_digest"] == _PROFILE_DIGEST
    assert evidence_pin["provenance_class"] == "derived"
    assert evidence_provenance["observed"]["run_status"] == "failed"
    assert evidence_provenance["observed"]["error_code"] == "bootstrap.digest_mismatch"
    assert evidence_provenance["observed"]["bootstrap_failure"] == {
        "code": "bootstrap.digest_mismatch",
        "stage": "bootstrap",
    }
    assert not evidence_provenance["reported"]["outputs"]

    verification = verify_evidence_pack(pack, public_key_pem=configured_public_key_pem())
    assert verification.valid is True
    assert verification.files_ok is True
    assert not verification.errors

    detail = await _detail_response(app_engine, integration_client, seeded)
    assert detail["error_code"] == "bootstrap.digest_mismatch"
    provenance = detail["agent_provenance"]
    assert provenance["pins"] == evidence_provenance["pins"]
    assert provenance["observed"]["error_code"] == evidence_provenance["observed"]["error_code"]
    assert provenance["observed"]["exit_codes"] == [{"node_id": _NODE_ID, "exit_code": 78}]
    assert provenance["observed"]["bootstrap_failure"] == {"code": "bootstrap.digest_mismatch", "stage": "bootstrap"}
    assert not provenance["reported"]["outputs"]


@pytest.mark.asyncio
async def test_completed_run_reported_output_is_a_separate_reported_block(
    db_url: str,
    db_engine: AsyncEngine,
    app_engine: AsyncEngine,
    integration_client: AsyncClient,
) -> None:
    seeded = await _seed(
        db_engine,
        run_status="complete",
        error_code=None,
        error_detail=None,
        telemetry={"exit_code": 0, "status": "complete"},
        outputs={
            _NODE_ID: {
                "status": "complete",
                "summary": "Opened pull request",
                "pr_url": "https://github.com/farnalabs/farna-control/pull/11",
            }
        },
    )

    detail = await _detail_response(app_engine, integration_client, seeded)
    provenance = detail["agent_provenance"]
    assert provenance["observed"]["error_code"] is None
    assert provenance["observed"]["bootstrap_failure"] is None
    assert provenance["observed"]["exit_codes"] == [{"node_id": _NODE_ID, "exit_code": 0}]
    reported = provenance["reported"]
    assert reported["provenance_class"] == "reported"
    assert reported["author"] == "agent"
    assert reported["outputs"] == [
        {
            "node_id": _NODE_ID,
            "status": "complete",
            "summary": "Opened pull request",
            "pr_url": "https://github.com/farnalabs/farna-control/pull/11",
        }
    ]
