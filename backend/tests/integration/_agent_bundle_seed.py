"""Shared real-Postgres seed helpers for the FAR-3521 bundle grant tests."""

from __future__ import annotations

import hashlib
import json
import uuid
from datetime import UTC, datetime
from typing import Any

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine

from farna.db.models.agent_bundle_grant import AGENT_BUNDLE_GRANT_AUDIENCE

NODE_ID = uuid.UUID("11111111-1111-1111-1111-111111111111")

__all__ = [
    "NODE_ID",
    "attempt_key_for",
    "fetch_audit_rows",
    "insert_raw_grant",
    "seed_account",
    "seed_agent",
    "seed_bundle_version",
    "seed_org",
    "seed_pipeline_snapshot_run",
]


def attempt_key_for(run_id: uuid.UUID, node_id: uuid.UUID = NODE_ID, claim: int = 1) -> str:
    return f"run:{run_id}:node:{node_id}:{claim}"


def _bundle_text(version_id: uuid.UUID) -> str:
    from farna.core.agent_bundle import canonical_json

    return canonical_json(
        {
            "schemaVersion": 1,
            "agentId": "bundle-agent",
            "agentVersionId": str(version_id),
            "harness": "opencodev1",
            "personaId": "builder",
            "modelId": "gpt-4o-mini",
            "files": [{"path": "personas/builder.yaml", "content": "name: builder\n"}],
        }
    )


async def seed_org(db_engine: AsyncEngine) -> uuid.UUID:
    org_id = uuid.uuid4()
    async with db_engine.begin() as conn:
        await conn.execute(
            text("INSERT INTO organisations (id, name, slug, settings_json) VALUES (:id, :name, :slug, '{}'::json)"),
            {"id": str(org_id), "name": f"bundle-grant-{org_id.hex[:6]}", "slug": f"bundle-grant-{org_id.hex[:8]}"},
        )
    return org_id


async def seed_account(db_engine: AsyncEngine, org_id: uuid.UUID, *, role: str = "admin") -> uuid.UUID:
    account_id = uuid.uuid4()
    async with db_engine.begin() as conn:
        await conn.execute(
            text("INSERT INTO accounts (id, email, display_name, password_hash, auth_provider, active) VALUES (:id, :email, :name, 'hash', 'local', true)"),
            {"id": str(account_id), "email": f"bundle-grant-{account_id.hex[:10]}@example.com", "name": f"bundle grant {account_id.hex[:6]}"},
        )
        await conn.execute(
            text("INSERT INTO org_memberships (id, account_id, organisation_id, role) VALUES (:mid, :aid, :oid, :role)"),
            {"mid": str(uuid.uuid4()), "aid": str(account_id), "oid": str(org_id), "role": role},
        )
    return account_id


async def seed_agent(db_engine: AsyncEngine, org_id: uuid.UUID, account_id: uuid.UUID) -> uuid.UUID:
    agent_id = uuid.uuid4()
    async with db_engine.begin() as conn:
        await conn.execute(
            text(
                "INSERT INTO agents (id, organisation_id, account_id, name, prompt_template, is_executable, prompt_always_visible, prompt_version_history, connector_type_refs, required_environment_capabilities, retry_policy, kind, workspace_id) VALUES (:id, :oid, :aid, :name, 'live agent prompt', true, false, '[]'::jsonb, '[]'::jsonb, '[]'::jsonb, '{}'::jsonb, 'harness', test_default_workspace(:oid))"  # noqa: E501
            ),
            {"id": str(agent_id), "oid": str(org_id), "aid": str(account_id), "name": f"Bundle Agent {agent_id.hex[:6]}"},
        )
    return agent_id


async def seed_bundle_version(
    db_engine: AsyncEngine,
    org_id: uuid.UUID,
    agent_id: uuid.UUID,
    *,
    version_id: uuid.UUID | None = None,
    version_no: int = 1,
    status: str = "published",
    bundle_text: str | None = None,
    digest_override: str | None = None,
) -> tuple[uuid.UUID, str, str]:
    version_id = version_id or uuid.uuid4()
    text_value = bundle_text if bundle_text is not None else _bundle_text(version_id)
    digest = digest_override if digest_override is not None else hashlib.sha256(text_value.encode("utf-8")).hexdigest()
    published = status != "draft"
    async with db_engine.begin() as conn:
        await conn.execute(
            text(
                "INSERT INTO agent_versions (id, organisation_id, agent_id, version_no, status, kind, source, "
                "harness, model_class, required_environment_capabilities, permissions_json, resolved_json, resolved_digest, "
                "bundle_text, bundle_digest, published_at) "
                "VALUES (:id, :oid, :aid, :version_no, :status, 'harness', 'authored', 'opencodev1', 'builder', "
                "'[\"harness:opencodev1\"]'::jsonb, '{}'::jsonb, '{}'::jsonb, :resolved_digest, :bundle_text, :bundle_digest, "
                "CASE WHEN :published THEN CURRENT_TIMESTAMP ELSE NULL END)"
            ),
            {
                "id": str(version_id),
                "oid": str(org_id),
                "aid": str(agent_id),
                "version_no": version_no,
                "status": status,
                "resolved_digest": "b" * 64,
                "bundle_text": text_value,
                "bundle_digest": digest,
                "published": published,
            },
        )
    return version_id, text_value, digest


async def seed_pipeline_snapshot_run(
    db_engine: AsyncEngine,
    org_id: uuid.UUID,
    account_id: uuid.UUID,
    agent_id: uuid.UUID,
    version_id: uuid.UUID,
    *,
    bundle_digest: str,
    node_id: uuid.UUID = NODE_ID,
    run_status: str = "running",
    marker_attempt_key: str | None,
    started_at: datetime | None = None,
) -> tuple[uuid.UUID, uuid.UUID, uuid.UUID]:
    pipeline_id = uuid.uuid4()
    snapshot_id = uuid.uuid4()
    run_id = uuid.uuid4()
    started = started_at if started_at is not None else datetime.now(UTC)
    marker = json.dumps({"state": "dispatching", "attempt_key": marker_attempt_key, "provider": "e2b", "written_at": started.isoformat()}) if marker_attempt_key is not None else None
    node_payload = {"id": str(node_id), "node_type": "sandbox_agent", "position": {"x": 0, "y": 0}, "template_id": "opencode", "agent_prompt": "do work", "agent_commands": ["opencode run"], "agent_version_id": str(version_id)}
    async with db_engine.begin() as conn:
        await conn.execute(
            text(
                "INSERT INTO pipelines (id, organisation_id, name, account_id, max_concurrent_runs, lock_wait_timeout_seconds, "
                "node_timeout_seconds, max_duration_seconds, run_context_defaults, graph_nodes_json, default_autonomy_level, vi"
                "sibility, workspace_id) VALUES (:id, :oid, :name, :aid, 10, 30, 300, 3600, '{}'::json, CAST(:graph AS json), '"
                "manual_approval', 'org', test_default_workspace(:oid))"
            ),
            {"id": str(pipeline_id), "oid": str(org_id), "name": f"bundle-grant-pipeline-{pipeline_id.hex[:8]}", "aid": str(account_id), "graph": json.dumps([node_payload])},
        )
        await conn.execute(
            text(
                "INSERT INTO pipeline_snapshots (id, pipeline_id, organisation_id, snapshot_version, graph_json, "
                "connector_bindings_json, schema_pins_json, prompt_pins_json, model_backend_pins_json, run_context_defaults) "
                "VALUES (:id, :pid, :oid, 1, CAST(:graph AS json), '[]'::json, '[]'::json, '[]'::json, '[]'::json, '{}'::json)"
            ),
            {"id": str(snapshot_id), "pid": str(pipeline_id), "oid": str(org_id), "graph": json.dumps({"nodes": [node_payload], "edges": []})},
        )
        await conn.execute(
            text(
                "INSERT INTO snapshot_agent_pins (id, organisation_id, snapshot_id, node_id, agent_id, agent_version_id, "
                "agent_version_no, kind, harness, model_class, resolved_digest, bundle_digest, capabilities_json, "
                "snippet_pins_json, file_pins_json, mcp_pins_json) "
                "VALUES (:id, :oid, :sid, :nid, :aid, :vid, 1, 'harness', 'opencodev1', 'builder', :resolved_digest, :bundle_digest, "
                "'[\"harness:opencodev1\"]'::jsonb, '[]'::jsonb, '[]'::jsonb, '[]'::jsonb)"
            ),
            {
                "id": str(uuid.uuid4()),
                "oid": str(org_id),
                "sid": str(snapshot_id),
                "nid": str(node_id),
                "aid": str(agent_id),
                "vid": str(version_id),
                "resolved_digest": "b" * 64,
                "bundle_digest": bundle_digest,
            },
        )
        await conn.execute(
            text(
                "INSERT INTO runs (id, organisation_id, pipeline_id, snapshot_id, account_id, trigger_type, status, input_hash, "
                "langgraph_thread_id, run_number, started_at, created_at, claim_token, sandbox_dispatch_state) "
                "VALUES (:id, :oid, :pid, :sid, :aid, 'manual', :status, :hash, :thread, :rn, :started, :created, :tok, :marker)"
            ),
            {
                "id": str(run_id),
                "oid": str(org_id),
                "pid": str(pipeline_id),
                "sid": str(snapshot_id),
                "aid": str(account_id),
                "status": run_status,
                "hash": uuid.uuid4().hex,
                "thread": f"bundle-grant-thread-{run_id.hex}",
                "rn": int(uuid.uuid4().hex[:6], 16) + 1,
                "started": started,
                "created": started,
                "tok": "claim-token",
                "marker": marker,
            },
        )
    return pipeline_id, snapshot_id, run_id


async def insert_raw_grant(
    db_engine: AsyncEngine,
    *,
    org_id: uuid.UUID,
    run_id: uuid.UUID,
    snapshot_id: uuid.UUID,
    node_id: uuid.UUID,
    attempt_id: str,
    agent_version_id: uuid.UUID,
    bundle_digest: str,
    token: str,
    prefix: str,
    hashed: str,
    expires_at: datetime,
    revoked_at: datetime | None = None,
    revoked_reason: str | None = None,
    audience: str = AGENT_BUNDLE_GRANT_AUDIENCE,
) -> uuid.UUID:
    grant_id = uuid.uuid4()
    async with db_engine.begin() as conn:
        await conn.execute(
            text(
                "INSERT INTO agent_bundle_grants (id, organisation_id, run_id, snapshot_id, node_id, attempt_id, "
                "agent_version_id, bundle_digest, audience, lookup_prefix, hashed_secret, expires_at, revoked_at, revoked_reason) "
                "VALUES (:id, :oid, :rid, :sid, :nid, :attempt, :vid, :digest, :audience, :prefix, :hashed, :expires_at, :revoked_at, :revoked_reason)"
            ),
            {
                "id": str(grant_id),
                "oid": str(org_id),
                "rid": str(run_id),
                "sid": str(snapshot_id),
                "nid": str(node_id),
                "attempt": attempt_id,
                "vid": str(agent_version_id),
                "digest": bundle_digest,
                "audience": audience,
                "prefix": prefix,
                "hashed": hashed,
                "expires_at": expires_at,
                "revoked_at": revoked_at,
                "revoked_reason": revoked_reason,
            },
        )
    return grant_id


async def fetch_audit_rows(db_engine: AsyncEngine, org_id: uuid.UUID, event_type: str) -> list[dict[str, Any]]:
    async with db_engine.connect() as conn:
        rows = (
            await conn.execute(
                text("SELECT resource_id, payload_json FROM audit_events WHERE organisation_id = :oid AND event_type = :event ORDER BY created_at ASC"),
                {"oid": str(org_id), "event": event_type},
            )
        ).all()
    return [{"resource_id": row[0], "payload_json": row[1]} for row in rows]
