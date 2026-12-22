"""End-to-end: a real run record exported, signed, and verified offline (FAR-2814).

This is the composed-system proof the ticket requires. It runs against a real
Docker Postgres (testcontainers, the existing integration harness), seeds a run
with a delivery determination, and drives the REAL export handler
(``evidence_pack_endpoint``) so the pack is assembled from the real run row and
signed with a real Ed25519 key.

It then proves the offline boundary the hard way: the pack and its published
public key are handed to a *separate process* running
``farna-control evidence verify`` with a scrubbed environment (no
``DATABASE_URL``, no ``REDIS_URL``, no signing-key variable, no Farna service
running). That process exits 0 and prints ``VALID``. Finally the run record is
tampered inside the pack and the same offline command must reject it.
"""

from __future__ import annotations

import base64
import json
import os
import subprocess
import sys
import uuid
from datetime import UTC, datetime, timedelta
from pathlib import Path
from unittest.mock import patch

import pytest
from httpx import AsyncClient
from sqlalchemy.ext.asyncio import AsyncEngine, async_sessionmaker

from farna.api.dependencies import _get_session_factory
from farna.api.main import app
from farna.api.routes import audit as audit_route
from farna.auth.jwt import TenantPrincipal, create_access_token
from farna.core.evidence_pack import configured_public_key_pem
from farna.core.evidence_pack.manifest import RUN_RECORD_FILE
from farna.db.models.account import Account
from farna.db.models.audit_event import AuditEvent
from farna.db.models.org_membership import OrgMembership
from farna.db.models.organisation import Organisation
from farna.db.models.pipeline import Pipeline
from farna.db.models.pipeline_snapshot import PipelineSnapshot
from farna.db.models.run import Run
from farna.settings import Settings

pytestmark = pytest.mark.integration

_VALID_32 = "a" * 32
_BASE_TIME = datetime(2026, 12, 5, 9, 0, 0, tzinfo=UTC)
_DELIVERED_PR = "https://github.com/farnalabs/farna-control/pull/4029"


async def _seed(db_engine: AsyncEngine) -> dict[str, uuid.UUID]:
    """Seed an org, pipeline, snapshot, run (with delivery record) and its events."""
    org_id = uuid.uuid4()
    account_id = uuid.uuid4()
    pipeline_id = uuid.uuid4()
    snapshot_id = uuid.uuid4()
    run_id = uuid.uuid4()

    factory = async_sessionmaker(db_engine, expire_on_commit=False)
    async with factory() as session:
        session.add(Organisation(id=org_id, name="Evidence Run Record Org", slug=f"evrec-{org_id.hex[:8]}"))
        session.add(Account(id=account_id, email=f"evrec-{account_id.hex[:8]}@example.com", display_name="Evidence Run User"))
        await session.flush()
        session.add(OrgMembership(organisation_id=org_id, account_id=account_id, role="admin"))
        session.add(Pipeline(id=pipeline_id, organisation_id=org_id, name="Evidence Run Pipeline", account_id=account_id))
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
                run_number=3,
                input_hash="b" * 64,
                langgraph_thread_id=str(uuid.uuid4()),
                created_at=_BASE_TIME,
                started_at=_BASE_TIME + timedelta(seconds=5),
                completed_at=_BASE_TIME + timedelta(minutes=4),
                work_intact=True,
                total_tokens=4321,
                run_classification={
                    "value": "delivered",
                    "reason": "pr_url observed in node output",
                    "delivered_pr_urls": [_DELIVERED_PR],
                    "delivery_confidence": "agent_reported",
                    "work_intact": True,
                },
            )
        )
        session.add_all(
            [
                AuditEvent(
                    id=uuid.uuid4(),
                    organisation_id=org_id,
                    event_type="run.completed",
                    resource_type="run",
                    resource_id=run_id,
                    payload_json={"status": "complete"},
                    previous_hash=None,
                    created_at=_BASE_TIME + timedelta(minutes=4),
                ),
                AuditEvent(
                    id=uuid.uuid4(),
                    organisation_id=org_id,
                    event_type="run.delivery_recorded",
                    resource_type="run",
                    resource_id=run_id,
                    payload_json={"value": "delivered"},
                    previous_hash=None,
                    created_at=_BASE_TIME + timedelta(minutes=4, seconds=1),
                ),
            ]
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


def _offline_env(tmp_dir: Path) -> dict[str, str]:
    """Environment with no Farna service config — the verifier needs only files."""
    return {
        "PATH": os.environ.get("PATH", "/usr/local/bin:/usr/bin:/bin"),
        "HOME": str(tmp_dir),
        "LANG": "C.UTF-8",
    }


def _run_offline_verify(pack_path: Path, key_path: Path, env: dict[str, str]) -> subprocess.CompletedProcess[str]:
    """Run the offline CLI in a separate, service-free process."""
    cli = Path(sys.executable).parent / "farna-control"
    assert cli.exists()
    return subprocess.run(  # noqa: S603 - trusted venv console script with fixed args, no shell
        [str(cli), "evidence", "verify", str(pack_path), "--public-key", str(key_path)],
        check=False,
        capture_output=True,
        text=True,
        env=env,
        timeout=120,
    )


@pytest.mark.asyncio
async def test_real_run_record_verifies_offline_and_tampering_fails(
    db_url: str,
    db_engine: AsyncEngine,
    app_engine: AsyncEngine,
    integration_client: AsyncClient,
    tmp_path: Path,
) -> None:
    seeded = await _seed(db_engine)
    principal = TenantPrincipal(
        username="evidence-admin",
        organisation_id=seeded["org_id"],
        account_id=seeded["account_id"],
        org_role="admin",
    )

    # Drive the real export handler, but bind its DB session factory to the
    # migrated testcontainer (the same seam ``integration_client`` overrides for
    # every other route) instead of the process-global engine.
    factory = async_sessionmaker(app_engine, expire_on_commit=False, autobegin=False)
    with patch.object(audit_route, "_audit_session_factory", return_value=factory):
        pack = await audit_route.evidence_pack_endpoint(
            run_id=str(seeded["run_id"]),
            settings=_settings(db_url),
            principal=principal,
        )

    # 1. The pack carries the run/delivery record as a manifest-covered file.
    assert pack["manifest"]["run_record_file"] == RUN_RECORD_FILE
    assert RUN_RECORD_FILE in pack["files"]
    listed = {entry["path"] for entry in pack["manifest"]["files"]}
    assert RUN_RECORD_FILE in listed
    record_bytes = base64.b64decode(pack["files"][RUN_RECORD_FILE]["content_b64"])
    record = json.loads(record_bytes)
    assert record["run_id"] == str(seeded["run_id"])
    assert record["status"] == "complete"
    assert record["run_number"] == 3
    assert record["run_classification"]["value"] == "delivered"
    assert record["run_classification"]["delivered_pr_urls"] == [_DELIVERED_PR]

    # FAR-3410 / PROV-04: the exported record preserves every provenance class
    # and its qualifier.
    provenance = {entry["field"]: entry for entry in record["field_provenance"]}
    assert provenance["status"]["provenance_class"] == "observed"
    assert provenance["status"]["value"] == "complete"
    assert provenance["run_classification.value"]["provenance_class"] == "derived"
    assert provenance["run_classification.value"]["method"] == "pipeline_engine.classify_run"
    assert provenance["run_classification.delivered_pr_urls"]["provenance_class"] == "reported"
    assert provenance["run_classification.delivered_pr_urls"]["author"] == "agent"
    assert provenance["run_classification.delivered_pr_urls"]["value"] == [_DELIVERED_PR]
    assert provenance["total_cost_usd"]["provenance_class"] == "unavailable"
    assert provenance["total_cost_usd"]["reason"] == "Total cost has not been reported for this run."

    # Contract round-trip: the API run detail carries the SAME table as the
    # signed evidence record.
    token = create_access_token(
        subject=f"user-{seeded['account_id'].hex[:8]}",
        secret_key=_VALID_32,
        organisation_id=str(seeded["org_id"]),
        account_id=str(seeded["account_id"]),
        org_role="admin",
        client_kind="browser",
    )
    app.dependency_overrides[_get_session_factory] = lambda: async_sessionmaker(app_engine, expire_on_commit=False)
    try:
        detail_response = await integration_client.get(
            f"/api/v1/runs/{seeded['run_id']}",
            headers={"Authorization": f"Bearer {token}"},
        )
    finally:
        app.dependency_overrides.pop(_get_session_factory, None)
    assert detail_response.status_code == 200, detail_response.text
    detail = detail_response.json()
    assert detail["field_provenance"] == record["field_provenance"]
    assert detail["status"] == record["status"]
    assert detail["run_classification"] == record["run_classification"]

    # 2. Verify it offline: pack + published key only, no Farna service running.
    pack_path = tmp_path / "pack.json"
    key_path = tmp_path / "verification-key.pem"
    pack_path.write_text(json.dumps(pack), encoding="utf-8")
    key_path.write_text(configured_public_key_pem(), encoding="utf-8")
    env = _offline_env(tmp_path)

    verified = _run_offline_verify(pack_path, key_path, env)
    assert verified.returncode == 0, verified.stdout + verified.stderr
    assert verified.stdout.splitlines()[0] == "VALID"
    assert "files:       ok" in verified.stdout

    # 3. Tamper the run record inside the pack — the offline verifier must fail.
    tampered = json.loads(pack_path.read_text(encoding="utf-8"))
    forged = json.loads(base64.b64decode(tampered["files"][RUN_RECORD_FILE]["content_b64"]))
    forged["run_classification"]["value"] = "not_delivered"
    forged_bytes = json.dumps(forged, sort_keys=True, separators=(",", ":")).encode("utf-8")
    tampered["files"][RUN_RECORD_FILE]["content_b64"] = base64.b64encode(forged_bytes).decode("ascii")
    tampered_path = tmp_path / "tampered-pack.json"
    tampered_path.write_text(json.dumps(tampered), encoding="utf-8")

    rejected = _run_offline_verify(tampered_path, key_path, env)
    assert rejected.returncode == 1
    assert rejected.stdout.splitlines()[0] == "INVALID"
    assert "files:       FAILED" in rejected.stdout
    assert RUN_RECORD_FILE in rejected.stdout
