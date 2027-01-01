from __future__ import annotations

import asyncio
import json
import os
import uuid
from collections.abc import Generator
from contextlib import contextmanager
from pathlib import Path
from typing import Any
from unittest.mock import patch

import httpx
import pytest
from cryptography.fernet import Fernet
from httpx import AsyncClient
from sqlalchemy import func, select, text
from sqlalchemy.ext.asyncio import AsyncEngine, async_sessionmaker

import farna.connectors.github as github_connectors
import farna.connectors.linear as linear_connectors
import farna.connectors.ticket_tracker.github as github_ticket_tracker_connectors
from farna.auth.jwt import create_access_token
from farna.db.models.pipeline import Pipeline
from farna.db.models.pipeline_snapshot import PipelineSnapshot
from farna.db.models.policy_decision import PolicyDecisionRecord
from farna.db.models.run import Run
from farna.db.models.run_binding_snapshot import RunBindingSnapshot
from farna.db.models.ticket_to_pr import TicketToPrDelivery
from farna.db.rls import set_rls_org
from farna.settings import get_settings
from tests.architecture.test_agents_catalogue_copy import find_excluded_terms

pytestmark = pytest.mark.integration

_VALID_32 = "a" * 32
_PREFLIGHT_PATH = "/api/v1/onboarding/reference-stack"
_RUN_PATH = "/api/v1/onboarding/reference-stack/run"
_REPO = "acme/repo"
_REPOSITORY_PATH = str(Path(__file__).resolve().parents[1] / "fixtures" / "python_uv_pytest_repository")


def _run_body(**overrides: Any) -> dict[str, Any]:
    body: dict[str, Any] = {
        "ticket_ref": _TICKET_REF,
        "repository": _REPO,
        "base_branch": "main",
        "repository_path": _REPOSITORY_PATH,
    }
    body.update(overrides)
    return body


_TICKET_REF = "FAR-3388"
_BRANCH = "farna/ticket/far-3388"
_PR_URL = "https://github.com/acme/repo/pull/17"
_BASE_SHA = "a" * 40
_TREE_SHA = "b" * 40
_COMMIT_SHA = "c" * 40
_LINEAR_TOKEN = "lin_api_onboarding_reference_token"
_GITHUB_TOKEN = "ghp_" + "g" * 36
_CONNECTIONS = "connections"
_MODEL_ROUTING = "model_routing"
_WORKSPACE_RULES = "workspace_rules"
_EXECUTION_ENVIRONMENT = "execution_environment"
_COMPONENTS = "components"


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


def _headers(org_id: uuid.UUID, account_id: uuid.UUID, role: str = "admin") -> dict[str, str]:
    return {"Authorization": f"Bearer {_token(org_id, account_id, role)}"}


async def _seed_org(db_engine: AsyncEngine) -> tuple[uuid.UUID, uuid.UUID]:
    org_id = uuid.uuid4()
    account_id = uuid.uuid4()
    async with db_engine.connect() as conn, conn.begin():
        await conn.execute(
            text("INSERT INTO organisations (id, name, slug, settings_json) VALUES (:id, :name, :slug, '{}'::json)"),
            {"id": str(org_id), "name": f"Wizard-{org_id.hex[:8]}", "slug": f"wizard-{org_id.hex[:8]}"},
        )
        await conn.execute(
            text("INSERT INTO accounts (id, email, display_name, password_hash, auth_provider, active) VALUES (:id, :email, 'Wizard User', 'hash', 'local', true)"),
            {"id": str(account_id), "email": f"wizard-{account_id.hex[:8]}@example.com"},
        )
        await conn.execute(
            text("INSERT INTO org_memberships (id, account_id, organisation_id, role) VALUES (:mid, :aid, :oid, 'admin')"),
            {"mid": str(uuid.uuid4()), "aid": str(account_id), "oid": str(org_id)},
        )
    return org_id, account_id


async def _seed_team(db_engine: AsyncEngine, org_id: uuid.UUID, account_id: uuid.UUID) -> uuid.UUID:
    team_id = uuid.uuid4()
    async with db_engine.connect() as conn, conn.begin():
        await conn.execute(
            text("INSERT INTO teams (id, organisation_id, name, account_id, notification_endpoints, settings) VALUES (:id, :oid, :name, :aid, '[]'::jsonb, '{}'::jsonb)"),
            {"id": str(team_id), "oid": str(org_id), "name": f"wizard-team-{team_id.hex[:8]}", "aid": str(account_id)},
        )
    return team_id


async def _seed_connector(
    db_engine: AsyncEngine,
    org_id: uuid.UUID,
    account_id: uuid.UUID,
    *,
    connector_type_id: str,
    token: str,
    visibility: str = "org",
    owner_team_id: uuid.UUID | None = None,
) -> uuid.UUID:
    connector_id = uuid.uuid4()
    ciphertext = Fernet(get_settings().fernet_key.encode()).encrypt(json.dumps({"token": token}).encode())
    async with db_engine.connect() as conn, conn.begin():
        await conn.execute(
            text(
                "INSERT INTO connector_instances (id, organisation_id, name, connector_type_id, account_id, credentials_ciphertext, config_json, allowed_operations, status, visibility, owner_team_id, workspace_id) VALUES (:id, :oid, :name, :ctype, :aid, :cred, '{}'::json, '[]'::json, 'active', :visibility, :owner_team_id, test_default_workspace(:oid))"  # noqa: E501
            ),
            {
                "id": str(connector_id),
                "oid": str(org_id),
                "name": f"Wizard-{connector_type_id}-{connector_id.hex[:8]}",
                "ctype": connector_type_id,
                "aid": str(account_id),
                "cred": ciphertext,
                "visibility": visibility,
                "owner_team_id": str(owner_team_id) if owner_team_id is not None else None,
            },
        )
    return connector_id


async def _seed_env_profile(
    db_engine: AsyncEngine,
    org_id: uuid.UUID,
    account_id: uuid.UUID,
    *,
    provider_type: str = "e2b",
    visibility: str = "org",
    owner_team_id: uuid.UUID | None = None,
) -> uuid.UUID:
    profile_id = uuid.uuid4()
    async with db_engine.connect() as conn, conn.begin():
        await conn.execute(
            text(
                "INSERT INTO environment_profiles (id, organisation_id, name, provider_type, config_json, capabilities_json, secret_refs_json, account_id, visibility, owner_team_id, workspace_id) VALUES (:id, :oid, :name, :provider_type, '{}'::json, '[]'::json, '[]'::json, :aid, :visibility, :owner_team_id, test_default_workspace(:oid))"  # noqa: E501
            ),
            {
                "id": str(profile_id),
                "oid": str(org_id),
                "name": f"wizard-profile-{profile_id.hex[:8]}",
                "provider_type": provider_type,
                "aid": str(account_id),
                "visibility": visibility,
                "owner_team_id": str(owner_team_id) if owner_team_id is not None else None,
            },
        )
    return profile_id


async def _seed_model_backend(
    db_engine: AsyncEngine,
    org_id: uuid.UUID,
    account_id: uuid.UUID,
    *,
    visibility: str = "org",
    owner_team_id: uuid.UUID | None = None,
) -> uuid.UUID:
    backend_id = uuid.uuid4()
    sql = "INSERT INTO model_backends (id, organisation_id, name, display_name, provider, model_id, default_params, visibility, credentials_ciphertext, status, account_id, owner_team_id, workspace_id) VALUES (:id, :oid, :name, 'Wizard Backend', 'openai', 'gpt-4o', '{}'::jsonb, :visibility, ''::bytea, 'active', :aid, :owner_team_id, test_default_workspace(:oid))"  # noqa: E501
    async with db_engine.connect() as conn, conn.begin():
        await conn.execute(
            text(sql),
            {
                "id": str(backend_id),
                "oid": str(org_id),
                "name": f"wizard-backend-{backend_id.hex[:8]}",
                "visibility": visibility,
                "aid": str(account_id),
                "owner_team_id": str(owner_team_id) if owner_team_id is not None else None,
            },
        )
    return backend_id


async def _cleanup(db_engine: AsyncEngine, *org_ids: uuid.UUID) -> None:
    async with db_engine.connect() as conn, conn.begin():
        await conn.execute(
            text("DELETE FROM organisations WHERE id = ANY(:orgs)"),
            {"orgs": [str(org_id) for org_id in org_ids]},
        )


@contextmanager
def _provider_wire() -> Generator[dict[str, int], None, None]:
    counters = {
        "issue_queries": 0,
        "comment_mutations": 0,
        "branch_ref_creates": 0,
        "branch_commit_creates": 0,
        "pull_request_creates": 0,
        "fail_pull_request": False,
    }

    def _linear_handler(request: httpx.Request) -> httpx.Response:
        payload = json.loads(request.content)
        query = str(payload.get("query", ""))
        variables = payload.get("variables") or {}
        if "commentCreate" in query:
            counters["comment_mutations"] += 1
            body = (variables.get("input") or {}).get("body")
            return httpx.Response(
                200,
                json={"data": {"commentCreate": {"success": True, "comment": {"id": "comment-42", "body": body}}}},
            )
        counters["issue_queries"] += 1
        identifier = str(variables.get("id", _TICKET_REF))
        return httpx.Response(
            200,
            json={
                "data": {
                    "issue": {
                        "id": "linear-issue-id",
                        "identifier": identifier,
                        "title": "Governed ticket-to-PR integration proof",
                        "state": {"name": "In Progress"},
                        "assignee": {"name": "Duncan Tait"},
                        "url": f"https://linear.app/acme/issue/{identifier}",
                        "updatedAt": "2026-12-28T09:00:00.000Z",
                    },
                },
            },
        )

    def _github_handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if request.method == "GET" and path == f"/repos/{_REPO}/commits/main":
            return httpx.Response(200, json={"sha": _BASE_SHA})
        if request.method == "GET" and path == f"/repos/{_REPO}/git/commits/{_BASE_SHA}":
            return httpx.Response(200, json={"sha": _BASE_SHA, "tree": {"sha": _TREE_SHA}, "parents": []})
        if request.method == "POST" and path == f"/repos/{_REPO}/git/commits":
            counters["branch_commit_creates"] += 1
            return httpx.Response(201, json={"sha": _COMMIT_SHA, "tree": {"sha": _TREE_SHA}, "parents": [_BASE_SHA]})
        if request.method == "POST" and path == f"/repos/{_REPO}/git/refs":
            counters["branch_ref_creates"] += 1
            return httpx.Response(201, json={"ref": f"refs/heads/{_BRANCH}", "object": {"sha": _COMMIT_SHA}})
        if request.method == "GET" and path == f"/repos/{_REPO}/pulls":
            return httpx.Response(200, json=[])
        if request.method == "POST" and path == f"/repos/{_REPO}/pulls":
            if counters["fail_pull_request"]:
                return httpx.Response(404, json={"message": "Not Found"})
            counters["pull_request_creates"] += 1
            return httpx.Response(
                201,
                json={
                    "html_url": _PR_URL,
                    "number": 17,
                    "state": "open",
                    "head": {"ref": _BRANCH},
                    "base": {"ref": "main", "repo": {"full_name": _REPO}},
                },
            )
        raise AssertionError(f"unexpected GitHub request: {request.method} {request.url}")

    def _handler(request: httpx.Request) -> httpx.Response:
        if request.url.host == "api.linear.app" and request.method == "POST" and request.url.path == "/graphql":
            return _linear_handler(request)
        if request.url.host == "api.github.com":
            return _github_handler(request)
        raise AssertionError(f"unexpected provider request: {request.method} {request.url}")

    def _factory(*_args: Any, **kwargs: Any) -> httpx.AsyncClient:
        client_kwargs: dict[str, Any] = {}
        if "base_url" in kwargs:
            client_kwargs["base_url"] = str(kwargs["base_url"])
        if "headers" in kwargs:
            client_kwargs["headers"] = kwargs["headers"]
        return httpx.AsyncClient(transport=httpx.MockTransport(_handler), **client_kwargs)

    with (
        patch.object(linear_connectors, "pinned_async_client_sync", _factory),
        patch.object(github_connectors, "pinned_async_client_sync", _factory),
        patch.object(github_ticket_tracker_connectors, "pinned_async_client_sync", _factory),
    ):
        yield counters


async def _seed_ready_org(db_engine: AsyncEngine) -> tuple[uuid.UUID, uuid.UUID]:
    org_id, account_id = await _seed_org(db_engine)
    await _seed_connector(db_engine, org_id, account_id, connector_type_id="linear", token=_LINEAR_TOKEN)
    await _seed_connector(db_engine, org_id, account_id, connector_type_id="github", token=_GITHUB_TOKEN)
    await _seed_env_profile(db_engine, org_id, account_id)
    await _seed_model_backend(db_engine, org_id, account_id)
    return org_id, account_id


@contextmanager
def _runner_ready() -> Generator[None, None, None]:
    with patch.dict(os.environ, {"FARNA_CONTROL_E2B_API_KEY": "e2b_test_key"}):
        yield


async def _counts_for_org(db_engine: AsyncEngine, org_id: uuid.UUID) -> tuple[int, int, int]:
    factory = async_sessionmaker(db_engine, expire_on_commit=False)
    async with factory() as session, session.begin():
        await set_rls_org(session, org_id)
        runs = (await session.execute(select(func.count()).select_from(Run).where(Run.organisation_id == org_id))).scalar_one()
        deliveries = (await session.execute(select(func.count()).select_from(TicketToPrDelivery).where(TicketToPrDelivery.organisation_id == org_id))).scalar_one()
        pipelines = (await session.execute(select(func.count()).select_from(Pipeline).where(Pipeline.organisation_id == org_id, Pipeline.deleted_at.is_(None)))).scalar_one()
    return int(runs), int(deliveries), int(pipelines)


async def test_wizard_preflight_and_governed_run_produce_one_receipt_with_provenance(
    db_engine: AsyncEngine,
    integration_client: AsyncClient,
) -> None:
    org_id, account_id = await _seed_ready_org(db_engine)
    headers = _headers(org_id, account_id)
    try:
        with _runner_ready():
            preflight_response = await integration_client.get(_PREFLIGHT_PATH, headers=headers)
        assert preflight_response.status_code == 200, preflight_response.text
        preflight = preflight_response.json()
        assert preflight["stack_tuple"] == "python-uv-pytest"
        assert preflight["stack_status"] == "not_yet_supported"
        assert preflight["packaging_shape"] == "Linux amd64, Docker Engine, Compose v2, one host, one runner"
        assert preflight["ready_to_run"] is True
        steps = {step["key"]: step for step in preflight["steps"]}
        assert list(steps) == [_CONNECTIONS, _MODEL_ROUTING, _WORKSPACE_RULES, _EXECUTION_ENVIRONMENT, _COMPONENTS]
        assert steps[_CONNECTIONS]["state"] == "ready"
        assert steps[_MODEL_ROUTING]["state"] == "ready"
        assert steps[_WORKSPACE_RULES]["remedy"] is not None
        assert steps[_EXECUTION_ENVIRONMENT]["state"] == "ready"
        assert steps[_EXECUTION_ENVIRONMENT]["remedy"] is None
        assert steps[_COMPONENTS]["remedy"] is not None
        assert not find_excluded_terms(preflight_response.text)

        with _runner_ready(), _provider_wire() as wire:
            first = await integration_client.post(
                _RUN_PATH,
                headers=headers,
                json=_run_body(),
            )
            assert first.status_code == 200, first.text
            receipt = first.json()
            assert wire["pull_request_creates"] == 1
            assert wire["branch_ref_creates"] == 1
            assert wire["branch_commit_creates"] == 1
            assert wire["comment_mutations"] == 1
            after_first = dict(wire)

            second = await integration_client.post(
                _RUN_PATH,
                headers=headers,
                json=_run_body(),
            )
            assert second.status_code == 200, second.text
            repeated = second.json()
            assert repeated == receipt
            assert wire == after_first

        assert receipt["outcome"] == "created"
        assert receipt["stack_tuple"] == "python-uv-pytest"
        assert receipt["ticket_ref"] == _TICKET_REF
        assert receipt["repository"] == _REPO
        identity = receipt["snapshot_identity"]
        assert identity["run_id"]
        assert identity["minted_at"]
        assert identity["snapshot_digest"].startswith("sha256:")
        assert not find_excluded_terms(json.dumps(receipt))

        actions = {decision["action"]: decision for decision in receipt["policy_decisions"]}
        assert "sandbox.dispatch" in actions
        assert "source_host.branch.create" in actions
        assert "source_host.pull_request.create" in actions
        assert "tracker.ticket.link" in actions
        for decision in receipt["policy_decisions"]:
            assert decision["outcome"] == "allow"
            assert decision["policy_bundle_id"]
            assert decision["policy_bundle_version"]
            assert decision["policy_bundle_digest"]

        records = {record["field"]: record for record in receipt["per_field_provenance"]}
        classes = {record["provenance_class"] for record in receipt["per_field_provenance"]}
        assert classes == {"observed", "derived", "reported", "unavailable"}
        assert records["run_id"]["provenance_class"] == "observed"
        assert records["outcome"]["provenance_class"] == "derived"
        assert records["outcome"]["method"] == "ticket_to_pr.dedupe_lookup"
        assert records["repository"]["provenance_class"] == "observed"
        assert records["repository"]["value"] == _REPO
        assert records["stack_tuple"]["provenance_class"] == "reported"
        assert records["stack_tuple"]["author"] == "version-manifest"
        assert records["stack_tuple"]["value"] == "python-uv-pytest"
        assert records["snapshot_identity.snapshot_digest"]["provenance_class"] == "derived"
        assert records["snapshot_identity.snapshot_digest"]["method"] == "snapshot.canonical_digest"
        assert records["ticket_title"]["provenance_class"] == "reported"
        assert records["ticket_title"]["author"] == "linear"
        assert records["ticket_title"]["value"] == "Governed ticket-to-PR integration proof"
        assert records["model_served_identity"]["provenance_class"] == "unavailable"
        assert records["model_served_identity"]["reason"]
        assert records["run_id"].get("method") is None
        assert records["run_id"].get("author") is None
        assert records["run_id"].get("reason") is None

        runs, deliveries, pipelines = await _counts_for_org(db_engine, org_id)
        assert runs == 1
        assert deliveries == 1
        assert pipelines == 1
        factory = async_sessionmaker(db_engine, expire_on_commit=False)
        async with factory() as session, session.begin():
            await set_rls_org(session, org_id)
            run_id = uuid.UUID(identity["run_id"])
            snapshots = (await session.execute(select(RunBindingSnapshot).where(RunBindingSnapshot.run_id == run_id))).scalars().all()
            assert len(snapshots) == 8
            decisions = (
                (
                    await session.execute(
                        select(PolicyDecisionRecord).where(
                            PolicyDecisionRecord.organisation_id == org_id,
                            PolicyDecisionRecord.subject == f"run:{run_id}",
                        )
                    )
                )
                .scalars()
                .all()
            )
            assert len(decisions) == 4
            delivery = (await session.execute(select(TicketToPrDelivery).where(TicketToPrDelivery.organisation_id == org_id))).scalar_one()
            assert delivery.status == "completed"
            assert delivery.first_run_id == run_id
            assert delivery.pull_request_url == _PR_URL
            run_row = (await session.execute(select(Run).where(Run.id == run_id))).scalar_one()
            assert run_row.status == "complete"
            assert run_row.completed_at is not None
            assert run_row.error_code is None
            assert run_row.status not in {"pending", "running"}
            assert run_row.input_payload["first_run_stack_tuple"] == "python-uv-pytest"
    finally:
        await _cleanup(db_engine, org_id)


async def test_wizard_run_refuses_a_missing_connection_without_creating_a_run(
    db_engine: AsyncEngine,
    integration_client: AsyncClient,
) -> None:
    org_id, account_id = await _seed_org(db_engine)
    headers = _headers(org_id, account_id)
    try:
        with _runner_ready():
            preflight_response = await integration_client.get(_PREFLIGHT_PATH, headers=headers)
        assert preflight_response.status_code == 200, preflight_response.text
        preflight = preflight_response.json()
        assert preflight["ready_to_run"] is False
        assert preflight["stop_state"] == {
            "code": "first_run.reference_stack.tracker_connection_missing",
            "sentence": "No active ticket tracker connection is configured.",
            "remedy": "Open Connections and add a ticket tracker connection, then run the wizard again.",
        }
        steps = {step["key"]: step for step in preflight["steps"]}
        assert steps[_CONNECTIONS]["state"] == "needs_setup"
        assert steps[_CONNECTIONS]["remedy"] is not None
        assert steps[_MODEL_ROUTING]["state"] == "needs_setup"

        with _runner_ready():
            response = await integration_client.post(
                _RUN_PATH,
                headers=headers,
                json=_run_body(),
            )
        assert response.status_code == 409, response.text
        problem = response.json()
        assert problem["code"] == "first_run.reference_stack.tracker_connection_missing"
        assert problem["detail"] == "No active ticket tracker connection is configured."
        assert "Open Connections" in problem["remedy"]
        runs, deliveries, pipelines = await _counts_for_org(db_engine, org_id)
        assert runs == 0
        assert deliveries == 0
        assert pipelines == 0
    finally:
        await _cleanup(db_engine, org_id)


async def test_wizard_run_refuses_a_declined_repository_probe_without_creating_a_run(
    db_engine: AsyncEngine,
    integration_client: AsyncClient,
    tmp_path: Path,
) -> None:
    org_id, account_id = await _seed_ready_org(db_engine)
    headers = _headers(org_id, account_id)
    (tmp_path / "README.md").write_text("# unrecognised repository", encoding="utf-8")
    try:
        with _runner_ready(), _provider_wire() as wire:
            response = await integration_client.post(
                _RUN_PATH,
                headers=headers,
                json=_run_body(repository_path=str(tmp_path)),
            )
        assert response.status_code == 409, response.text
        problem = response.json()
        assert problem["code"] == "first_run.reference_stack.repository_probe_declined"
        assert "no pyproject.toml" in problem["detail"]
        assert "Python with uv and pytest" in problem["remedy"]
        assert wire["pull_request_creates"] == 0
        runs, deliveries, pipelines = await _counts_for_org(db_engine, org_id)
        assert runs == 0
        assert deliveries == 0
        assert pipelines == 0
    finally:
        await _cleanup(db_engine, org_id)


async def test_wizard_run_refuses_a_missing_execution_environment_without_creating_a_run(
    db_engine: AsyncEngine,
    integration_client: AsyncClient,
) -> None:
    org_id, account_id = await _seed_org(db_engine)
    await _seed_connector(db_engine, org_id, account_id, connector_type_id="linear", token=_LINEAR_TOKEN)
    await _seed_connector(db_engine, org_id, account_id, connector_type_id="github", token=_GITHUB_TOKEN)
    await _seed_model_backend(db_engine, org_id, account_id)
    headers = _headers(org_id, account_id)
    try:
        with _runner_ready():
            preflight_response = await integration_client.get(_PREFLIGHT_PATH, headers=headers)
        assert preflight_response.status_code == 200, preflight_response.text
        preflight = preflight_response.json()
        assert preflight["ready_to_run"] is False
        steps = {step["key"]: step for step in preflight["steps"]}
        assert steps[_EXECUTION_ENVIRONMENT]["state"] == "needs_setup"
        assert steps[_EXECUTION_ENVIRONMENT]["remedy"] is not None

        with _runner_ready():
            response = await integration_client.post(
                _RUN_PATH,
                headers=headers,
                json=_run_body(),
            )
        assert response.status_code == 409, response.text
        problem = response.json()
        assert problem["code"] == "first_run.reference_stack.execution_environment_missing"
        assert problem["detail"] == "No runner environment profile is configured."
        assert "Runners" in problem["remedy"]
        runs, deliveries, pipelines = await _counts_for_org(db_engine, org_id)
        assert runs == 0
        assert deliveries == 0
        assert pipelines == 0
    finally:
        await _cleanup(db_engine, org_id)


async def test_wizard_run_refuses_whitespace_and_invalid_inputs_without_creating_rows(
    db_engine: AsyncEngine,
    integration_client: AsyncClient,
) -> None:
    org_id, account_id = await _seed_ready_org(db_engine)
    headers = _headers(org_id, account_id)
    try:
        missing_repository_path = _run_body()
        del missing_repository_path["repository_path"]
        payloads = (
            _run_body(ticket_ref="   "),
            _run_body(repository="   "),
            _run_body(base_branch="   "),
            _run_body(ticket_ref="a/../b"),
            _run_body(repository_path="   "),
            missing_repository_path,
        )
        for payload in payloads:
            response = await integration_client.post(_RUN_PATH, headers=headers, json=payload)
            assert response.status_code == 422, response.text
        runs, deliveries, pipelines = await _counts_for_org(db_engine, org_id)
        assert runs == 0
        assert deliveries == 0
        assert pipelines == 0
    finally:
        await _cleanup(db_engine, org_id)


async def test_wizard_run_concurrent_duplicates_yield_one_run_and_the_same_receipt(
    db_engine: AsyncEngine,
    integration_client: AsyncClient,
) -> None:
    org_id, account_id = await _seed_ready_org(db_engine)
    headers = _headers(org_id, account_id)
    payload = _run_body()
    try:
        with _runner_ready(), _provider_wire() as wire:
            first, second = await asyncio.gather(
                integration_client.post(_RUN_PATH, headers=headers, json=payload),
                integration_client.post(_RUN_PATH, headers=headers, json=payload),
            )
        assert first.status_code == 200, first.text
        assert second.status_code == 200, second.text
        assert first.json() == second.json()
        assert wire["pull_request_creates"] == 1
        assert wire["branch_ref_creates"] == 1
        assert wire["branch_commit_creates"] == 1
        runs, deliveries, pipelines = await _counts_for_org(db_engine, org_id)
        assert runs == 1
        assert deliveries == 1
        assert pipelines == 1
    finally:
        await _cleanup(db_engine, org_id)


async def test_wizard_run_canonicalises_a_spaced_lowercase_ticket_ref_and_replays_one_run(
    db_engine: AsyncEngine,
    integration_client: AsyncClient,
) -> None:
    org_id, account_id = await _seed_ready_org(db_engine)
    headers = _headers(org_id, account_id)
    try:
        with _runner_ready(), _provider_wire() as wire:
            first = await integration_client.post(
                _RUN_PATH,
                headers=headers,
                json=_run_body(ticket_ref="  far 3388  "),
            )
            assert first.status_code == 200, first.text
            receipt = first.json()
            assert receipt["ticket_ref"] == _TICKET_REF
            assert receipt["outcome"] == "created"
            after_first = dict(wire)

            second = await integration_client.post(
                _RUN_PATH,
                headers=headers,
                json=_run_body(ticket_ref="FAR-3388"),
            )
            assert second.status_code == 200, second.text
            assert second.json() == receipt
            assert wire == after_first

        runs, deliveries, pipelines = await _counts_for_org(db_engine, org_id)
        assert runs == 1
        assert deliveries == 1
        assert pipelines == 1
    finally:
        await _cleanup(db_engine, org_id)


@pytest.mark.parametrize(
    ("private_slot", "expected_preflight_step", "expected_code"),
    [
        ("tracker", _CONNECTIONS, "first_run.reference_stack.tracker_connection_team_private"),
        ("source_host", _CONNECTIONS, "first_run.reference_stack.source_host_connection_team_private"),
        ("environment", _EXECUTION_ENVIRONMENT, "first_run.reference_stack.execution_environment_team_private"),
    ],
)
async def test_wizard_refuses_team_private_resources_and_preflight_marks_needs_setup(
    db_engine: AsyncEngine,
    integration_client: AsyncClient,
    private_slot: str,
    expected_preflight_step: str,
    expected_code: str,
) -> None:
    org_id, account_id = await _seed_org(db_engine)
    team_id = await _seed_team(db_engine, org_id, account_id)
    await _seed_connector(
        db_engine,
        org_id,
        account_id,
        connector_type_id="linear",
        token=_LINEAR_TOKEN,
        visibility="team" if private_slot == "tracker" else "org",
        owner_team_id=team_id if private_slot == "tracker" else None,
    )
    await _seed_connector(
        db_engine,
        org_id,
        account_id,
        connector_type_id="github",
        token=_GITHUB_TOKEN,
        visibility="team" if private_slot == "source_host" else "org",
        owner_team_id=team_id if private_slot == "source_host" else None,
    )
    await _seed_env_profile(
        db_engine,
        org_id,
        account_id,
        visibility="team" if private_slot == "environment" else "org",
        owner_team_id=team_id if private_slot == "environment" else None,
    )
    await _seed_model_backend(db_engine, org_id, account_id)
    headers = _headers(org_id, account_id)
    try:
        with _runner_ready():
            preflight_response = await integration_client.get(_PREFLIGHT_PATH, headers=headers)
        assert preflight_response.status_code == 200, preflight_response.text
        preflight = preflight_response.json()
        assert preflight["ready_to_run"] is False
        steps = {step["key"]: step for step in preflight["steps"]}
        assert steps[expected_preflight_step]["state"] == "needs_setup"
        assert steps[expected_preflight_step]["remedy"] is not None
        if private_slot in {"tracker", "source_host"}:
            assert "team-private" in steps[expected_preflight_step]["summary"]
            assert "organisation-wide" in steps[expected_preflight_step]["remedy"]

        with _runner_ready():
            response = await integration_client.post(
                _RUN_PATH,
                headers=headers,
                json=_run_body(),
            )
        assert response.status_code == 409, response.text
        problem = response.json()
        assert problem["code"] == expected_code
        assert problem["detail"]
        runs, deliveries, pipelines = await _counts_for_org(db_engine, org_id)
        assert runs == 0
        assert deliveries == 0
        assert pipelines == 0
    finally:
        await _cleanup(db_engine, org_id)


async def test_wizard_falls_through_to_a_ready_profile_and_uses_it_for_the_run(
    db_engine: AsyncEngine,
    integration_client: AsyncClient,
) -> None:
    org_id, account_id = await _seed_org(db_engine)
    await _seed_connector(db_engine, org_id, account_id, connector_type_id="linear", token=_LINEAR_TOKEN)
    await _seed_connector(db_engine, org_id, account_id, connector_type_id="github", token=_GITHUB_TOKEN)
    kubernetes_profile = await _seed_env_profile(db_engine, org_id, account_id, provider_type="kubernetes")
    e2b_profile = await _seed_env_profile(db_engine, org_id, account_id, provider_type="e2b")
    await _seed_model_backend(db_engine, org_id, account_id)
    headers = _headers(org_id, account_id)
    try:
        with _runner_ready():
            preflight_response = await integration_client.get(_PREFLIGHT_PATH, headers=headers)
        assert preflight_response.status_code == 200, preflight_response.text
        preflight = preflight_response.json()
        assert preflight["ready_to_run"] is True
        steps = {step["key"]: step for step in preflight["steps"]}
        assert steps[_EXECUTION_ENVIRONMENT]["state"] == "ready"
        assert "Kubernetes Runner" not in steps[_EXECUTION_ENVIRONMENT]["summary"]
        assert "wizard-profile-" in steps[_EXECUTION_ENVIRONMENT]["summary"]

        with _runner_ready(), _provider_wire():
            response = await integration_client.post(
                _RUN_PATH,
                headers=headers,
                json=_run_body(),
            )
        assert response.status_code == 200, response.text
        assert response.json()["outcome"] == "created"
        factory = async_sessionmaker(db_engine, expire_on_commit=False)
        async with factory() as session, session.begin():
            await set_rls_org(session, org_id)
            snapshot = (await session.execute(select(PipelineSnapshot).where(PipelineSnapshot.organisation_id == org_id))).scalar_one()
            assert snapshot.environment_profile_id == e2b_profile
            assert snapshot.environment_profile_id != kubernetes_profile
    finally:
        await _cleanup(db_engine, org_id)


async def test_wizard_excludes_a_team_private_model_backend(
    db_engine: AsyncEngine,
    integration_client: AsyncClient,
) -> None:
    org_id, account_id = await _seed_org(db_engine)
    team_id = await _seed_team(db_engine, org_id, account_id)
    await _seed_connector(db_engine, org_id, account_id, connector_type_id="linear", token=_LINEAR_TOKEN)
    await _seed_connector(db_engine, org_id, account_id, connector_type_id="github", token=_GITHUB_TOKEN)
    await _seed_env_profile(db_engine, org_id, account_id, provider_type="e2b")
    await _seed_model_backend(db_engine, org_id, account_id, visibility="team", owner_team_id=team_id)
    headers = _headers(org_id, account_id)
    try:
        with _runner_ready():
            preflight_response = await integration_client.get(_PREFLIGHT_PATH, headers=headers)
        assert preflight_response.status_code == 200, preflight_response.text
        preflight = preflight_response.json()
        assert preflight["ready_to_run"] is False
        steps = {step["key"]: step for step in preflight["steps"]}
        assert steps[_MODEL_ROUTING]["state"] == "needs_setup"

        with _runner_ready():
            response = await integration_client.post(
                _RUN_PATH,
                headers=headers,
                json=_run_body(),
            )
        assert response.status_code == 409, response.text
        assert response.json()["code"] == "first_run.reference_stack.model_routing_missing"
    finally:
        await _cleanup(db_engine, org_id)


async def test_wizard_pending_delivery_resumes_after_a_failed_attempt(
    db_engine: AsyncEngine,
    integration_client: AsyncClient,
) -> None:
    org_id, account_id = await _seed_ready_org(db_engine)
    headers = _headers(org_id, account_id)
    payload = _run_body()
    try:
        with _runner_ready(), _provider_wire() as wire:
            wire["fail_pull_request"] = True
            failed = await integration_client.post(_RUN_PATH, headers=headers, json=payload)
            assert failed.status_code == 500, failed.text
            factory = async_sessionmaker(db_engine, expire_on_commit=False)
            async with factory() as session, session.begin():
                await set_rls_org(session, org_id)
                run = (await session.execute(select(Run).where(Run.organisation_id == org_id))).scalar_one()
                delivery = (await session.execute(select(TicketToPrDelivery).where(TicketToPrDelivery.organisation_id == org_id))).scalar_one()
                assert run.status == "failed"
                assert run.completed_at is not None
                assert run.error_code
                assert delivery.status == "pending"
                assert delivery.policy_decision_ids
                failed_run_id = run.id

            wire["fail_pull_request"] = False
            resumed = await integration_client.post(_RUN_PATH, headers=headers, json=payload)
            assert resumed.status_code == 200, resumed.text
            receipt = resumed.json()
            assert receipt["outcome"] == "created"
            assert receipt["snapshot_identity"]["run_id"] == str(failed_run_id)
            assert wire["pull_request_creates"] == 1
            assert wire["branch_ref_creates"] == 1

            async with factory() as session, session.begin():
                await set_rls_org(session, org_id)
                run_after = (await session.execute(select(Run).where(Run.id == failed_run_id))).scalar_one()
                assert run_after.status == "complete"
                assert run_after.completed_at is not None
                delivery_after = (await session.execute(select(TicketToPrDelivery).where(TicketToPrDelivery.organisation_id == org_id))).scalar_one()
                assert delivery_after.status == "completed"
                assert delivery_after.pull_request_url == _PR_URL
    finally:
        await _cleanup(db_engine, org_id)


async def test_wizard_concurrent_different_tickets_share_one_pipeline_with_distinct_snapshots(
    db_engine: AsyncEngine,
    integration_client: AsyncClient,
) -> None:
    org_id, account_id = await _seed_ready_org(db_engine)
    headers = _headers(org_id, account_id)
    first_payload = _run_body(ticket_ref="FAR-3401")
    second_payload = _run_body(ticket_ref="FAR-3402")
    try:
        with _runner_ready(), _provider_wire() as wire:
            first, second = await asyncio.gather(
                integration_client.post(_RUN_PATH, headers=headers, json=first_payload),
                integration_client.post(_RUN_PATH, headers=headers, json=second_payload),
            )
        assert first.status_code == 200, first.text
        assert second.status_code == 200, second.text
        assert first.json()["snapshot_identity"]["run_id"] != second.json()["snapshot_identity"]["run_id"]
        assert wire["pull_request_creates"] == 2
        runs, deliveries, pipelines = await _counts_for_org(db_engine, org_id)
        assert runs == 2
        assert deliveries == 2
        assert pipelines == 1
        factory = async_sessionmaker(db_engine, expire_on_commit=False)
        async with factory() as session, session.begin():
            await set_rls_org(session, org_id)
            versions = (await session.execute(select(PipelineSnapshot.snapshot_version).where(PipelineSnapshot.organisation_id == org_id))).scalars().all()
            assert sorted(versions) == [1, 2]
    finally:
        await _cleanup(db_engine, org_id)
