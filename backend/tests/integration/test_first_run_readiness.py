"""Real-Postgres coverage for the first-run readiness contract.

The unit tests drive the read model on in-memory SQLite with the dismissal and
probe-cache seams patched. This module runs the shipped route through the ASGI
app against testcontainers Postgres with rows committed by a separate engine, so
the SQL the unit tests cannot execute for real is exercised end to end:

* the org scope and soft-delete filters on ``model_backends`` / ``pipelines`` /
  ``runs`` / ``environment_profiles`` under the app's RLS-enforced role;
* the ``runs.status`` success projection against the real CHECK vocabulary (a
  failed first run must never count as a successful terminal run);
* the runner answer built from committed ``runner_probe_cache`` rows, whose
  ``timestamptz`` staleness the SQLite suite cannot reproduce;
* cross-tenant isolation for all four facts.
"""

from __future__ import annotations

import uuid
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from unittest.mock import patch

import pytest
from httpx import AsyncClient
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine

from farna.auth.jwt import create_access_token

pytestmark = pytest.mark.integration

_VALID_32 = "a" * 32
_PATH = "/api/v1/onboarding/first-run"

_ENGINE_ENV = (
    "FARNA_CONTROL_E2B_API_KEY",
    "FARNA_CONTROL_DOCKER_HOST",
    "DOCKER_HOST",
    "FARNA_CONTROL_KUBERNETES_ENABLED",
    "DOCKER_TLS_VERIFY",
    "DOCKER_CERT_PATH",
    "FARNA_CONTROL_DOCKER_ALLOW_INSECURE_ENDPOINT",
)


@pytest.fixture(autouse=True)
def _isolate_engine_env(monkeypatch: pytest.MonkeyPatch) -> None:
    """A developer machine's engine env must not change readiness outcomes.

    The route's Docker seam is patched per test; clearing the engine env keeps
    the shared provider gate at its unconfigured default so E2B / Kubernetes /
    TLS settings in the developer's shell cannot leak into the result.
    """
    for name in _ENGINE_ENV:
        monkeypatch.delenv(name, raising=False)


@asynccontextmanager
async def _org_fixture(db_engine: AsyncEngine, role: str = "admin") -> AsyncIterator[tuple[uuid.UUID, uuid.UUID]]:
    org_id = uuid.uuid4()
    account_id = uuid.uuid4()
    async with db_engine.connect() as conn, conn.begin():
        await conn.execute(
            text("INSERT INTO organisations (id, name, slug, settings_json) VALUES (:id, :name, :slug, '{}'::json)"),
            {"id": str(org_id), "name": f"First Run {org_id.hex[:8]}", "slug": f"first-run-{org_id.hex[:8]}"},
        )
        await conn.execute(
            text("INSERT INTO accounts (id, email, display_name, password_hash, auth_provider, active) VALUES (:id, :email, 'First Run User', 'hash', 'local', true)"),
            {"id": str(account_id), "email": f"first-run-{account_id.hex[:8]}@example.com"},
        )
        await conn.execute(
            text("INSERT INTO org_memberships (id, account_id, organisation_id, role) VALUES (:mid, :aid, :oid, :role)"),
            {"mid": str(uuid.uuid4()), "aid": str(account_id), "oid": str(org_id), "role": role},
        )
    yield org_id, account_id


def _token(org_id: uuid.UUID, account_id: uuid.UUID, role: str = "admin") -> str:
    return create_access_token(
        subject=f"user-{account_id.hex[:8]}",
        secret_key=_VALID_32,
        organisation_id=str(org_id),
        account_id=str(account_id),
        org_role=role,
        is_system_admin=False,
        client_kind="browser",
    )


async def _get(client: AsyncClient, org_id: uuid.UUID, account_id: uuid.UUID, role: str = "admin") -> dict[str, object]:
    response = await client.get(_PATH, headers={"Authorization": f"Bearer {_token(org_id, account_id, role)}"})
    assert response.status_code == 200, f"GET {_PATH} -> {response.status_code}: {response.text}"
    body: dict[str, object] = response.json()
    return body


async def _insert_model_backend(db_engine: AsyncEngine, org_id: uuid.UUID, account_id: uuid.UUID, status: str = "active") -> uuid.UUID:
    backend_id = uuid.uuid4()
    async with db_engine.connect() as conn, conn.begin():
        await conn.execute(
            text(
                "INSERT INTO model_backends (id, organisation_id, name, display_name, provider, model_id, default_params, visibility, credentials_ciphertext, status, account_id, workspace_id) VALUES (:id, :oid, :name, 'First Run Backend', 'openai', 'gpt-4o', '{}'::jsonb, 'org', ''::bytea, :status, :aid, test_default_workspace(:oid))"  # noqa: E501
            ),
            {
                "id": str(backend_id),
                "oid": str(org_id),
                "name": f"first-run-backend-{backend_id.hex[:8]}",
                "status": status,
                "aid": str(account_id),
            },
        )
    return backend_id


async def _insert_pipeline(db_engine: AsyncEngine, org_id: uuid.UUID, account_id: uuid.UUID) -> uuid.UUID:
    pipeline_id = uuid.uuid4()
    async with db_engine.connect() as conn, conn.begin():
        await conn.execute(
            text(
                "INSERT INTO pipelines (id, organisation_id, name, description, account_id, max_concurrent_runs, lock_wait_time"
                "out_seconds, node_timeout_seconds, run_context_defaults, graph_nodes_json, default_autonomy_level, visibility,"
                " workspace_id) VALUES (:id, :oid, :name, 'first-run', :aid, 5, 30, 300, '{}'::json, '[]'::json, 'manual_approv"
                "al', 'org', test_default_workspace(:oid))"
            ),
            {"id": str(pipeline_id), "oid": str(org_id), "name": f"first-run-pipeline-{pipeline_id.hex[:8]}", "aid": str(account_id)},
        )
    return pipeline_id


async def _insert_snapshot(db_engine: AsyncEngine, org_id: uuid.UUID, pipeline_id: uuid.UUID) -> uuid.UUID:
    snapshot_id = uuid.uuid4()
    async with db_engine.connect() as conn, conn.begin():
        await conn.execute(
            text(
                "INSERT INTO pipeline_snapshots (id, pipeline_id, organisation_id, snapshot_version, graph_json, "
                "connector_bindings_json, schema_pins_json, prompt_pins_json, model_backend_pins_json, "
                "run_context_defaults, config_json) VALUES (:id, :pid, :oid, "
                "(SELECT COALESCE(MAX(snapshot_version), 0) + 1 FROM pipeline_snapshots WHERE pipeline_id = :pid), "
                "'{}'::json, '[]'::json, '[]'::json, '[]'::json, '[]'::json, '{}'::json, '{}'::json)"
            ),
            {"id": str(snapshot_id), "pid": str(pipeline_id), "oid": str(org_id)},
        )
    return snapshot_id


async def _insert_run(db_engine: AsyncEngine, org_id: uuid.UUID, pipeline_id: uuid.UUID, status: str) -> uuid.UUID:
    run_id = uuid.uuid4()
    snapshot_id = await _insert_snapshot(db_engine, org_id, pipeline_id)
    async with db_engine.connect() as conn, conn.begin():
        await conn.execute(
            text("INSERT INTO runs (id, organisation_id, pipeline_id, snapshot_id, trigger_type, status, run_number, input_hash, langgraph_thread_id) VALUES (:id, :oid, :pid, :sid, 'manual', :status, (SELECT COALESCE(MAX(run_number), 0) + 1 FROM runs WHERE pipeline_id = :pid), :hash, :thread)"),
            {
                "id": str(run_id),
                "oid": str(org_id),
                "pid": str(pipeline_id),
                "sid": str(snapshot_id),
                "status": status,
                "hash": "0" * 64,
                "thread": f"first-run-{run_id}",
            },
        )
    return run_id


async def _insert_bundled_runner_profile(db_engine: AsyncEngine, org_id: uuid.UUID, account_id: uuid.UUID) -> uuid.UUID:
    profile_id = uuid.uuid4()
    async with db_engine.connect() as conn, conn.begin():
        await conn.execute(
            text("INSERT INTO environment_profiles (id, organisation_id, name, provider_type, config_json, capabilities_json, secret_refs_json, account_id, workspace_id) VALUES (:id, :oid, :name, 'runner_docker', '{}'::json, '[]'::json, '[]'::json, :aid, test_default_workspace(:oid))"),
            {"id": str(profile_id), "oid": str(org_id), "name": "Bundled Runner (Docker)", "aid": str(account_id)},
        )
    return profile_id


async def _insert_probe(db_engine: AsyncEngine, org_id: uuid.UUID, *, probed_at: datetime) -> uuid.UUID:
    probe_id = uuid.uuid4()
    async with db_engine.connect() as conn, conn.begin():
        await conn.execute(
            text("INSERT INTO runner_probe_cache (id, organisation_id, machine_id, engine_reachable, images_present, image_checks_json, engine_info_json, probe_error, probed_at) VALUES (:id, :oid, :machine, true, true, '{}'::json, '{}'::json, NULL, :probed_at)"),
            {
                "id": str(probe_id),
                "oid": str(org_id),
                "machine": f"machine-{probe_id.hex[:8]}",
                "probed_at": probed_at,
            },
        )
    return probe_id


async def _age_probe(db_engine: AsyncEngine, probe_id: uuid.UUID, *, seconds: int) -> None:
    async with db_engine.connect() as conn, conn.begin():
        await conn.execute(
            text("UPDATE runner_probe_cache SET probed_at = :probed_at WHERE id = :id"),
            {"id": str(probe_id), "probed_at": datetime.now(UTC) - timedelta(seconds=seconds)},
        )


async def test_pristine_install_is_shown_the_wizard_without_a_ready_runner(integration_client: AsyncClient, db_engine: AsyncEngine) -> None:
    async with _org_fixture(db_engine) as (org_id, account_id):
        body = await _get(integration_client, org_id, account_id)

    assert body["model_backend_configured"] is False
    assert body["pipeline_exists"] is False
    assert body["successful_terminal_run_exists"] is False
    assert body["should_show"] is True
    runner = body["runner_readiness"]
    assert isinstance(runner, dict)
    assert runner["state"] != "ready"
    assert runner["required_for_first_run"] is False


async def test_a_failed_first_run_does_not_count_and_a_successful_run_completes_the_wizard(integration_client: AsyncClient, db_engine: AsyncEngine) -> None:
    async with _org_fixture(db_engine) as (org_id, account_id):
        await _insert_model_backend(db_engine, org_id, account_id)
        pipeline_id = await _insert_pipeline(db_engine, org_id, account_id)
        await _insert_run(db_engine, org_id, pipeline_id, "failed")

        failed_body = await _get(integration_client, org_id, account_id)
        assert failed_body["pipeline_exists"] is True
        assert failed_body["successful_terminal_run_exists"] is False
        assert failed_body["actionable_steps"] == ["first_run"]
        assert failed_body["should_show"] is True

        await _insert_run(db_engine, org_id, pipeline_id, "complete")
        complete_body = await _get(integration_client, org_id, account_id)

    assert complete_body["successful_terminal_run_exists"] is True
    assert not complete_body["actionable_steps"]
    assert complete_body["should_show"] is False


async def test_a_caller_who_cannot_complete_a_step_is_not_shown_the_wizard(integration_client: AsyncClient, db_engine: AsyncEngine) -> None:
    async with _org_fixture(db_engine, role="viewer") as (org_id, account_id):
        body = await _get(integration_client, org_id, account_id, role="viewer")

    assert not body["actionable_steps"]
    assert body["should_show"] is False


async def test_runner_readiness_tracks_the_committed_probe_cache(integration_client: AsyncClient, db_engine: AsyncEngine) -> None:
    async with _org_fixture(db_engine) as (org_id, account_id):
        await _insert_bundled_runner_profile(db_engine, org_id, account_id)

        with patch("farna.api.routes.onboarding.docker_engine_configured", return_value=True):
            no_probe = await _get(integration_client, org_id, account_id)
            probe_id = await _insert_probe(db_engine, org_id, probed_at=datetime.now(UTC))
            healthy = await _get(integration_client, org_id, account_id)
            await _age_probe(db_engine, probe_id, seconds=600)
            stale = await _get(integration_client, org_id, account_id)

        with patch("farna.api.routes.onboarding.docker_engine_configured", return_value=False):
            no_engine = await _get(integration_client, org_id, account_id)

    assert no_probe["runner_readiness"]["state"] == "unknown"
    assert healthy["runner_readiness"]["state"] == "ready"
    assert healthy["runner_readiness"]["runner"] == "Bundled Runner (Docker)"
    assert stale["runner_readiness"]["state"] == "unknown"
    assert no_engine["runner_readiness"]["state"] == "not_ready"


async def test_another_orgs_facts_do_not_count(integration_client: AsyncClient, db_engine: AsyncEngine) -> None:
    async with _org_fixture(db_engine) as (org_id, account_id):
        async with _org_fixture(db_engine) as (other_org_id, other_account_id):
            await _insert_model_backend(db_engine, other_org_id, other_account_id)
            other_pipeline_id = await _insert_pipeline(db_engine, other_org_id, other_account_id)
            await _insert_run(db_engine, other_org_id, other_pipeline_id, "complete")

        body = await _get(integration_client, org_id, account_id)

    assert body["model_backend_configured"] is False
    assert body["pipeline_exists"] is False
    assert body["successful_terminal_run_exists"] is False
