"""End-to-end: a redacted evidence pack exported, signed, and verified offline (FAR-3215).

Composed-system proof for the pre-signing redaction path: it runs against a real
Docker Postgres (testcontainers), seeds a run with an internal error detail and a
delivery determination plus run-scoped audit events whose payload carries a
secret and a reviewer's display name, and drives the REAL export handler
(``evidence_pack_endpoint``) with ``redact=true``.

It then proves the offline boundary the hard way: the redacted pack and its
published public key are handed to a *separate process* running
``farna-control evidence verify`` with a scrubbed environment. That process exits
0 and prints ``VALID`` while none of the secrets appear in either bundle file.
Finally the redacted ``audit-events.ndjson`` bytes are tampered and the offline
verifier must reject them.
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
from sqlalchemy.ext.asyncio import AsyncEngine, async_sessionmaker

from farna.api.routes import audit as audit_route
from farna.auth.jwt import TenantPrincipal
from farna.core.evidence_pack import AUDIT_EVENTS_FILE, configured_public_key_pem, decode_ndjson
from farna.core.evidence_pack.manifest import RUN_RECORD_FILE
from farna.core.evidence_pack.redaction import PACK_EXCLUDED_FIELDS
from farna.core.evidence_redaction import REDACTED_SENTINEL
from farna.db.models.account import Account
from farna.db.models.audit_event import AuditEvent
from farna.db.models.organisation import Organisation
from farna.db.models.pipeline import Pipeline
from farna.db.models.pipeline_snapshot import PipelineSnapshot
from farna.db.models.run import Run
from farna.db.models.workspace import Workspace
from farna.settings import Settings

pytestmark = pytest.mark.integration

_VALID_32 = "a" * 32
_BASE_TIME = datetime(2026, 12, 12, 9, 0, 0, tzinfo=UTC)
_DELIVERED_PR = "https://github.com/farnalabs/farna-control/pull/9"
_SECRET = "SECRET-E2E"
_REVIEWER = "Dana Reviewer"
_ERROR_DETAIL = "INTERNAL-ERR-XYZ"


async def _seed(db_engine: AsyncEngine) -> dict[str, uuid.UUID]:
    """Seed an org, pipeline, snapshot, run (with delivery record) and its events."""
    org_id = uuid.uuid4()
    account_id = uuid.uuid4()
    pipeline_id = uuid.uuid4()
    snapshot_id = uuid.uuid4()
    run_id = uuid.uuid4()

    factory = async_sessionmaker(db_engine, expire_on_commit=False)
    async with factory() as session:
        session.add(Organisation(id=org_id, name="Evidence Redaction Org", slug=f"evred-{org_id.hex[:8]}"))
        session.add(Account(id=account_id, email=f"evred-{account_id.hex[:8]}@example.com", display_name=_REVIEWER))
        await session.flush()
        session.add(Pipeline(id=pipeline_id, organisation_id=org_id, name="Evidence Redaction Pipeline", account_id=account_id, workspace=Workspace(organisation_id=org_id, name=f"Workspace {uuid.uuid4().hex[:8]}")))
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
                run_number=5,
                input_hash="c" * 64,
                langgraph_thread_id=str(uuid.uuid4()),
                created_at=_BASE_TIME,
                started_at=_BASE_TIME + timedelta(seconds=5),
                completed_at=_BASE_TIME + timedelta(minutes=4),
                error_detail=_ERROR_DETAIL,
                work_intact=True,
                total_tokens=1234,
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
                    event_type="hitl.gate_decided",
                    resource_type="run",
                    resource_id=run_id,
                    payload_json={
                        "decision": "approved",
                        "actor_display_name": _REVIEWER,
                        "raw_output": _SECRET,
                    },
                    previous_hash=None,
                    created_at=_BASE_TIME + timedelta(minutes=3),
                ),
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


def _decoded_bundle_text(pack: dict[str, object]) -> str:
    files = pack["files"]
    assert isinstance(files, dict)
    parts = [base64.b64decode(files[AUDIT_EVENTS_FILE]["content_b64"]).decode("utf-8")]
    parts.append(base64.b64decode(files[RUN_RECORD_FILE]["content_b64"]).decode("utf-8"))
    return "\n".join(parts)


@pytest.mark.asyncio
async def test_redacted_pack_verifies_offline_and_hides_secrets(
    db_url: str,
    db_engine: AsyncEngine,
    app_engine: AsyncEngine,
    tmp_path: Path,
) -> None:
    seeded = await _seed(db_engine)
    principal = TenantPrincipal(
        username="evidence-admin",
        organisation_id=seeded["org_id"],
        account_id=seeded["account_id"],
        org_role="admin",
    )

    factory = async_sessionmaker(app_engine, expire_on_commit=False, autobegin=False)
    with patch.object(audit_route, "_audit_session_factory", return_value=factory):
        pack = await audit_route.evidence_pack_endpoint(
            run_id=str(seeded["run_id"]),
            redact=True,
            settings=_settings(db_url),
            principal=principal,
        )

    # 1. The manifest declares the redaction and a redacted exporter identity.
    assert pack["manifest"]["redaction"]["applied"] is True
    assert pack["manifest"]["redaction"]["chain_recomputed_over_redacted"] is True
    assert pack["manifest"]["exclusion_manifest"]["excluded_fields"] == list(PACK_EXCLUDED_FIELDS)
    assert {"input_payload", "outputs_json", "node_telemetry_json", "fixture_map", "node_labels"} <= set(PACK_EXCLUDED_FIELDS)
    assert pack["manifest"]["exclusion_manifest"]["redacted_fields"] == pack["manifest"]["redaction"]["redacted_fields"]
    assert pack["manifest"]["exporter_identity"] == REDACTED_SENTINEL

    # 2. Neither bundle file carries a secret; the sentinel does.
    decoded = _decoded_bundle_text(pack)
    assert _SECRET not in decoded
    assert _REVIEWER not in decoded
    assert _ERROR_DETAIL not in decoded
    assert _DELIVERED_PR not in decoded
    assert REDACTED_SENTINEL in decoded

    # 3. Verify it offline: pack + published key only, no Farna service running.
    pack_path = tmp_path / "pack.json"
    key_path = tmp_path / "verification-key.pem"
    pack_path.write_text(json.dumps(pack), encoding="utf-8")
    key_path.write_text(configured_public_key_pem(), encoding="utf-8")
    env = _offline_env(tmp_path)

    verified = _run_offline_verify(pack_path, key_path, env)
    assert verified.returncode == 0, verified.stdout + verified.stderr
    assert verified.stdout.splitlines()[0] == "VALID"
    assert "redaction:" in verified.stdout
    assert "exclusions:" in verified.stdout
    assert "completeness is limited to the signed exclusion manifest" in verified.stdout

    # 4. Tamper the redacted events file — the offline verifier must fail.
    tampered = json.loads(pack_path.read_text(encoding="utf-8"))
    events = decode_ndjson(base64.b64decode(tampered["files"][AUDIT_EVENTS_FILE]["content_b64"]))
    events[0]["payload_json"]["seq"] = 99
    lines = [json.dumps(event, sort_keys=True, separators=(",", ":")) for event in events]
    tampered["files"][AUDIT_EVENTS_FILE]["content_b64"] = base64.b64encode(("\n".join(lines) + "\n").encode("utf-8")).decode("ascii")
    tampered_path = tmp_path / "tampered-pack.json"
    tampered_path.write_text(json.dumps(tampered), encoding="utf-8")

    rejected = _run_offline_verify(tampered_path, key_path, env)
    assert rejected.returncode == 1
    assert rejected.stdout.splitlines()[0] == "INVALID"
    assert "files:       FAILED" in rejected.stdout
