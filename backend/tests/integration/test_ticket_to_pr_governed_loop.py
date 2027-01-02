"""End-to-end and integration proofs for the governed ticket-to-PR loop (TRK-02/TRK-03).

Proof run, real Postgres + real ASGI tracker-intake route:
* a signed Linear tracker delivery creates a real run carrying the canonical
  ticket reference;
* the governed loop executes with the real composition-root tracker and
  source-host adapters (real Linear/GitHub connectors over mocked provider HTTP
  wire fixtures), the real control-plane policy decision point and enforcement
  point, and the real append-only evidence store;
* the run records ticket linkage and pull-request evidence with per-field
  provenance and three recorded allowing policy decisions.

Integration proofs on the same real harness:
* a write with no allowing policy decision is refused before any external
  write and no delivery record is created; and
* a repeated trigger for the same ticket produces one branch and one pull
  request and records the dedupe outcome.

Provider HTTP is mocked with in-process wire fixtures; no live provider parity
is claimed. The trigger path, database writes, policy decisions and evidence
persistence are real.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import uuid
from collections.abc import Callable, Generator
from contextlib import contextmanager
from dataclasses import dataclass
from typing import Any
from unittest.mock import patch

import httpx
import pytest
from cryptography.fernet import Fernet
from httpx import AsyncClient, Response
from sqlalchemy import func, select, text
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker

import farna.connectors.github as github_connectors
import farna.connectors.gitlab as gitlab_connectors
import farna.connectors.jira as jira_connectors
import farna.connectors.linear as linear_connectors
import farna.connectors.ticket_tracker.github as github_ticket_tracker_connectors
from farna.core.policy_decision import DEFAULT_DENY_REASON, author_policy_bundle
from farna.core.ticket_to_pr import (
    DEDUPE_OUTCOME_EVIDENCE_KEY,
    PULL_REQUEST_EVIDENCE_KEY,
    TICKET_LINKAGE_EVIDENCE_KEY,
    TICKET_TO_PR_BRANCH_CREATE_ACTION,
    TICKET_TO_PR_WRITE_ACTIONS,
    PolicyWriteRefusedError,
    TicketToPrPolicyGate,
    execute_governed_ticket_to_pr,
    read_ticket_to_pr_evidence,
)
from farna.core.ticket_to_pr import service as ticket_to_pr_service
from farna.db.models.policy_decision import PolicyDecisionRecord
from farna.db.models.run import Run
from farna.db.models.ticket_to_pr import DELIVERY_STATUS_COMPLETED, TicketToPrDelivery
from farna.db.rls import set_rls_org
from farna.settings import get_settings

pytestmark = pytest.mark.integration

_PROVIDER = "linear"
_SECRET = "ticket-to-pr-integration-secret-1234567890"
_REPO = "acme/repo"
_BRANCH = "farna/ticket/far-3388"
_TICKET_REF = "FAR-3388"
_PR_URL = "https://github.com/acme/repo/pull/17"
_BASE_SHA = "a" * 40
_TREE_SHA = "b" * 40
_COMMIT_SHA = "c" * 40
_LINEAR_TOKEN = "lin_api_ticket_to_pr_integration_token"
_GITHUB_TOKEN = "ghp_" + "g" * 36
_JIRA_TOKEN = "jira_ticket_to_pr_integration_token"
_GITLAB_TOKEN = "glpat-" + "g" * 20
_JIRA_TICKET_REF = "PROJ-123"
_JIRA_BRANCH = "farna/ticket/proj-123"
_JIRA_PR_URL = "https://gitlab.example.test/acme/repo/-/merge_requests/17"

_MINIMAL_GRAPH_NODES = [
    {
        "id": "aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa",
        "node_type": "manual",
        "position": {"x": 0, "y": 0},
    },
]


def _linear_signature(body: bytes, secret: str = _SECRET) -> str:
    return hmac.new(secret.encode(), body, hashlib.sha256).hexdigest()


def _linear_issue_body(*, identifier: str = _TICKET_REF, action: str = "create") -> bytes:
    return json.dumps(
        {
            "type": "Issue",
            "action": action,
            "data": {
                "identifier": identifier,
                "title": "Governed ticket-to-PR integration proof",
                "state": {"name": "In Progress"},
                "url": f"https://linear.app/acme/issue/{identifier}",
            },
        }
    ).encode()


def _post_linear(
    client: AsyncClient,
    trigger_id: uuid.UUID,
    body: bytes,
    *,
    delivery_id: str,
) -> Response:
    return client.post(
        f"/api/v1/triggers/{trigger_id}/tracker/{_PROVIDER}",
        content=body,
        headers={
            "Content-Type": "application/json",
            "Linear-Signature": _linear_signature(body),
            "Linear-Delivery": delivery_id,
        },
    )


def _jira_issue_body(*, issue_key: str = _JIRA_TICKET_REF, event: str = "jira:issue_created") -> bytes:
    return json.dumps(
        {
            "webhookEvent": event,
            "issue": {
                "key": issue_key,
                "fields": {
                    "summary": "Governed Jira ticket-to-PR integration proof",
                    "status": {"name": "In Progress"},
                },
            },
        }
    ).encode()


def _post_jira(
    client: AsyncClient,
    trigger_id: uuid.UUID,
    body: bytes,
    *,
    delivery_id: str,
) -> Response:
    return client.post(
        f"/api/v1/triggers/{trigger_id}/tracker/jira",
        content=body,
        headers={
            "Content-Type": "application/json",
            "X-Hub-Signature": f"sha256={_linear_signature(body)}",
            "X-Atlassian-Webhook-Identifier": delivery_id,
        },
    )


class _FakeTracker:
    def __init__(self) -> None:
        self.reads: list[str] = []
        self.links: list[tuple[str, str]] = []
        self.find_links: list[tuple[str, str]] = []
        self.created_link: dict[str, Any] | None = None

    async def read_ticket(self, issue_ref: str) -> dict[str, Any]:
        self.reads.append(issue_ref)
        return {
            "id": "linear-issue-id",
            "identifier": issue_ref,
            "title": "Governed ticket-to-PR integration proof",
            "status": "In Progress",
            "link": f"https://linear.app/acme/issue/{issue_ref}",
        }

    async def link_ticket(self, issue_ref: str, pull_request_url: str) -> dict[str, Any]:
        self.links.append((issue_ref, pull_request_url))
        result = {"comment_id": "linear-comment-id", "body": f"Linked {pull_request_url}"}
        self.created_link = {"linked_url": pull_request_url, **result}
        return result

    async def find_ticket_link(self, issue_ref: str, pull_request_url: str) -> dict[str, Any] | None:
        self.find_links.append((issue_ref, pull_request_url))
        if self.created_link is None or self.created_link.get("linked_url") != pull_request_url:
            return None
        return {
            "comment_id": self.created_link["comment_id"],
            "body": self.created_link["body"],
            "pull_request_url": pull_request_url,
        }


class _FakeSourceHost:
    def __init__(self, *, pull_request_error: Exception | None = None) -> None:
        self.branches: list[tuple[str, str, str]] = []
        self.pull_requests: list[tuple[str, str, str, str]] = []
        self.read_branches: list[tuple[str, str]] = []
        self.find_pull_requests: list[tuple[str, str, str]] = []
        self.created_branch: dict[str, Any] | None = None
        self.created_pull_request: dict[str, Any] | None = None
        self.pull_request_error = pull_request_error

    async def create_branch(self, repo: str, branch: str, *, from_ref: str = "main") -> dict[str, Any]:
        self.branches.append((repo, branch, from_ref))
        result = {"ref": f"refs/heads/{branch}", "object": {"sha": _BASE_SHA}}
        self.created_branch = result
        return result

    async def read_branch(self, repo: str, branch: str) -> dict[str, Any] | None:
        self.read_branches.append((repo, branch))
        if self.created_branch is None:
            return None
        return dict(self.created_branch)

    async def create_pull_request(
        self,
        repo: str,
        title: str,
        *,
        head: str,
        base: str,
        body: str | None = None,
        draft: bool | None = None,
    ) -> dict[str, Any]:
        del body, draft
        self.pull_requests.append((repo, title, head, base))
        if self.pull_request_error is not None:
            raise self.pull_request_error
        result = {
            "html_url": _PR_URL,
            "number": 17,
            "state": "open",
            "head": {"ref": head},
            "base": {"ref": base, "repo": {"full_name": repo}},
        }
        self.created_pull_request = result
        return dict(result)

    async def find_pull_request(self, repo: str, *, head: str, base: str = "main") -> dict[str, Any] | None:
        self.find_pull_requests.append((repo, head, base))
        if self.created_pull_request is None:
            return None
        return dict(self.created_pull_request)


@dataclass
class _ProviderWire:
    issue_queries: int
    comment_mutations: int
    branch_ref_creates: int
    branch_commit_creates: int
    pull_request_creates: int


def _mock_client_factory(handler: Callable[[httpx.Request], httpx.Response]) -> Callable[..., httpx.AsyncClient]:
    def _factory(*_args: Any, **kwargs: Any) -> httpx.AsyncClient:
        client_kwargs: dict[str, Any] = {}
        if "base_url" in kwargs:
            client_kwargs["base_url"] = str(kwargs["base_url"])
        if "headers" in kwargs:
            client_kwargs["headers"] = kwargs["headers"]
        return httpx.AsyncClient(transport=httpx.MockTransport(handler), **client_kwargs)

    return _factory


@contextmanager
def _provider_wire() -> Generator[_ProviderWire, None, None]:
    """In-process wire fixtures for the real Linear and GitHub connectors."""
    counters = {
        "issue_queries": 0,
        "comment_mutations": 0,
        "branch_ref_creates": 0,
        "branch_commit_creates": 0,
        "pull_request_creates": 0,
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
                json={
                    "data": {
                        "commentCreate": {
                            "success": True,
                            "comment": {"id": "comment-42", "body": body},
                        },
                    },
                },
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
                        "updatedAt": "2026-12-23T09:00:00.000Z",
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
            return httpx.Response(
                201,
                json={"sha": _COMMIT_SHA, "tree": {"sha": _TREE_SHA}, "parents": [_BASE_SHA]},
            )
        if request.method == "POST" and path == f"/repos/{_REPO}/git/refs":
            counters["branch_ref_creates"] += 1
            return httpx.Response(
                201,
                json={"ref": f"refs/heads/{_BRANCH}", "object": {"sha": _COMMIT_SHA}},
            )
        if request.method == "POST" and path == f"/repos/{_REPO}/pulls":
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

    factory = _mock_client_factory(_handler)
    with (
        patch.object(linear_connectors, "pinned_async_client_sync", factory),
        patch.object(github_connectors, "pinned_async_client_sync", factory),
        patch.object(github_ticket_tracker_connectors, "pinned_async_client_sync", factory),
    ):
        wire = _ProviderWire(
            issue_queries=0,
            comment_mutations=0,
            branch_ref_creates=0,
            branch_commit_creates=0,
            pull_request_creates=0,
        )
        try:
            yield wire
        finally:
            wire.issue_queries = counters["issue_queries"]
            wire.comment_mutations = counters["comment_mutations"]
            wire.branch_ref_creates = counters["branch_ref_creates"]
            wire.branch_commit_creates = counters["branch_commit_creates"]
            wire.pull_request_creates = counters["pull_request_creates"]


@contextmanager
def _jira_gitlab_provider_wire() -> Generator[dict[str, int], None, None]:
    """In-process wire fixtures for the real Jira and GitLab connectors."""
    counters = {
        "issue_queries": 0,
        "comment_mutations": 0,
        "branch_creates": 0,
        "merge_request_creates": 0,
    }

    def _jira_handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if request.method == "GET" and path == f"/rest/api/3/issue/{_JIRA_TICKET_REF}":
            counters["issue_queries"] += 1
            return httpx.Response(
                200,
                json={
                    "id": "10001",
                    "key": _JIRA_TICKET_REF,
                    "self": "https://jira.example.test/rest/api/3/issue/10001",
                    "fields": {
                        "summary": "Governed Jira ticket-to-PR integration proof",
                        "status": {"name": "In Progress"},
                        "assignee": {"displayName": "Dana Tait"},
                        "updated": "2026-12-24T10:00:00.000+0000",
                    },
                },
            )
        if request.method == "POST" and path == f"/rest/api/3/issue/{_JIRA_TICKET_REF}/comment":
            counters["comment_mutations"] += 1
            body = json.loads(request.content).get("body")
            return httpx.Response(201, json={"id": "10003", "body": body})
        if request.method == "GET" and path == f"/rest/api/3/issue/{_JIRA_TICKET_REF}/comment":
            return httpx.Response(
                200,
                json={"comments": [], "total": 0, "startAt": 0, "maxResults": 50},
            )
        raise AssertionError(f"unexpected Jira request: {request.method} {request.url}")

    def _gitlab_handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if request.method == "GET" and path == "/oauth/token/info":
            return httpx.Response(200, json={"scope": ["read_api", "write_repository", "api"]})
        if request.method == "POST" and path == f"/api/v4/projects/{_REPO}/repository/branches":
            counters["branch_creates"] += 1
            branch = json.loads(request.content).get("branch", "")
            return httpx.Response(
                201,
                json={
                    "name": branch,
                    "commit": {"id": _BASE_SHA},
                    "web_url": f"https://gitlab.example.test/{_REPO}/-/tree/{branch}",
                },
            )
        if request.method == "POST" and path == f"/api/v4/projects/{_REPO}/merge_requests":
            counters["merge_request_creates"] += 1
            payload = json.loads(request.content)
            return httpx.Response(
                201,
                json={
                    "id": 4201,
                    "iid": 17,
                    "title": payload.get("title"),
                    "state": "opened",
                    "source_branch": payload.get("source_branch"),
                    "target_branch": payload.get("target_branch"),
                    "web_url": _JIRA_PR_URL,
                },
            )
        if request.method == "GET" and path == f"/api/v4/projects/{_REPO}/merge_requests":
            return httpx.Response(200, json=[])
        raise AssertionError(f"unexpected GitLab request: {request.method} {request.url}")

    def _handler(request: httpx.Request) -> httpx.Response:
        if request.url.host == "jira.example.test":
            return _jira_handler(request)
        if request.url.host == "gitlab.example.test":
            return _gitlab_handler(request)
        raise AssertionError(f"unexpected provider request: {request.method} {request.url}")

    factory = _mock_client_factory(_handler)
    with (
        patch.object(jira_connectors, "pinned_async_client_sync", factory),
        patch.object(gitlab_connectors, "pinned_async_client_sync", factory),
    ):
        yield counters


async def _seed_org(db_engine: AsyncEngine) -> uuid.UUID:
    org_id = uuid.uuid4()
    async with db_engine.connect() as conn, conn.begin():
        await conn.execute(
            text("INSERT INTO organisations (id, name, slug, settings_json) VALUES (:id, :name, :slug, '{}'::json)"),
            {"id": str(org_id), "name": f"TicketPr-{org_id.hex[:8]}", "slug": f"ticket-pr-{org_id.hex[:8]}"},
        )
    return org_id


async def _seed_pipeline_and_trigger(
    db_engine: AsyncEngine,
    org_id: uuid.UUID,
    account_id: uuid.UUID,
    *,
    provider: str = _PROVIDER,
    trigger_config: dict[str, Any] | None = None,
) -> tuple[uuid.UUID, uuid.UUID]:
    from tests.helpers.run_binding import insert_local_profile

    pipeline_id = uuid.uuid4()
    trigger_id = uuid.uuid4()
    config: dict[str, Any] = {"tracker_provider": provider, "hmac_secret": _SECRET}
    if trigger_config is not None:
        config.update(trigger_config)
    async with db_engine.connect() as conn, conn.begin():
        profile_id = await insert_local_profile(conn, org_id=org_id, account_id=account_id)
        await conn.execute(
            text(
                (
                    "INSERT INTO pipelines (id, organisation_id, name, account_id, max_concurrent_runs, lock_wait_timeout_seconds, "
                    "node_timeout_seconds, run_context_defaults, graph_nodes_json, default_autonomy_level, visibility, environment_"
                    "profile_id, workspace_id) VALUES (:id, :oid, :name, :uid, 10, 30, 300, '{}'::json, (:graph)::json, 'manual_app"
                    "roval', 'org', :profile, test_default_workspace(:oid))"
                ),
            ),
            {
                "id": str(pipeline_id),
                "oid": str(org_id),
                "name": f"TicketPr-Pipeline-{pipeline_id.hex[:8]}",
                "uid": str(account_id),
                "graph": json.dumps(_MINIMAL_GRAPH_NODES),
                "profile": str(profile_id),
            },
        )
        await conn.execute(
            text(
                "INSERT INTO triggers (name, id, organisation_id, pipeline_id, trigger_type, active, max_concurrent_runs, config_json, account_id) VALUES (:name, :id, :oid, :pid, 'webhook', true, 5, (:config)::json, :uid)",
            ),
            {
                "name": f"TicketPr-Trigger-{trigger_id.hex[:8]}",
                "id": str(trigger_id),
                "oid": str(org_id),
                "pid": str(pipeline_id),
                "config": json.dumps(config),
                "uid": str(account_id),
            },
        )
    return pipeline_id, trigger_id


async def _seed_connector(
    db_engine: AsyncEngine,
    org_id: uuid.UUID,
    account_id: uuid.UUID,
    *,
    connector_type_id: str,
    token: str,
    config_json: dict[str, Any] | None = None,
) -> uuid.UUID:
    connector_id = uuid.uuid4()
    ciphertext = Fernet(get_settings().fernet_key.encode()).encrypt(json.dumps({"token": token}).encode())
    async with db_engine.connect() as conn, conn.begin():
        await conn.execute(
            text(
                "INSERT INTO connector_instances (id, organisation_id, name, connector_type_id, account_id, credentials_ciphertext, config_json, allowed_operations, status, workspace_id) VALUES (:id, :oid, :name, :ctype, :aid, :cred, (:config)::json, '[]'::json, 'active', test_default_workspace(:oid))",  # noqa: E501
            ),
            {
                "id": str(connector_id),
                "oid": str(org_id),
                "name": f"TicketPr-{connector_type_id}-{connector_id.hex[:8]}",
                "ctype": connector_type_id,
                "aid": str(account_id),
                "cred": ciphertext,
                "config": json.dumps(config_json or {}),
            },
        )
    return connector_id


async def _cleanup_orgs(db_engine: AsyncEngine, *org_ids: uuid.UUID) -> None:
    async with db_engine.connect() as conn, conn.begin():
        await conn.execute(
            text("DELETE FROM organisations WHERE id = ANY(:orgs)"),
            {"orgs": [str(org_id) for org_id in org_ids]},
        )


async def _load_run(session: AsyncSession, run_id: uuid.UUID) -> Run:
    run = await session.get(Run, run_id)
    assert run is not None
    return run


@pytest.fixture(autouse=True)
def _no_dispatch() -> Generator[None, None, None]:
    """Never dispatch a queued run during the tracker-intake proofs."""
    with patch("farna.api.routes.webhooks._dispatch_webhook_run", lambda *args, **kwargs: None):
        yield


async def test_governed_ticket_to_pr_proof_run_records_evidence_with_provenance(
    db_engine: AsyncEngine,
    test_user: uuid.UUID,
    integration_client: AsyncClient,
) -> None:
    org_id = await _seed_org(db_engine)
    linear_connector_id = await _seed_connector(
        db_engine,
        org_id,
        test_user,
        connector_type_id="linear",
        token=_LINEAR_TOKEN,
    )
    github_connector_id = await _seed_connector(
        db_engine,
        org_id,
        test_user,
        connector_type_id="github",
        token=_GITHUB_TOKEN,
    )
    _pipeline_id, trigger_id = await _seed_pipeline_and_trigger(
        db_engine,
        org_id,
        test_user,
        trigger_config={
            "ticket_to_pr": {
                "repository": _REPO,
                "base_branch": "main",
                "tracker_connector_instance_id": str(linear_connector_id),
                "source_host_connector_instance_id": str(github_connector_id),
            },
        },
    )
    try:
        body = _linear_issue_body()
        with _provider_wire() as wire:
            response = await _post_linear(integration_client, trigger_id, body, delivery_id=str(uuid.uuid4()))
        assert response.status_code == 202, response.text
        payload = response.json()
        assert payload["status"] == "accepted"
        run_id = uuid.UUID(str(payload["run_id"]))
        assert wire.branch_ref_creates == 1
        assert wire.branch_commit_creates == 1
        assert wire.pull_request_creates == 1
        assert wire.comment_mutations == 1
        assert wire.issue_queries == 2

        factory = async_sessionmaker(db_engine, expire_on_commit=False)
        async with factory() as session, session.begin():
            await set_rls_org(session, org_id)
            run = await _load_run(session, run_id)
            assert run.work_item_refs is not None
            assert run.work_item_refs[0]["ref"] == _TICKET_REF
            delivery = (await session.execute(select(TicketToPrDelivery).where(TicketToPrDelivery.organisation_id == org_id))).scalar_one()
            assert delivery.status == DELIVERY_STATUS_COMPLETED
            assert delivery.ticket_ref == _TICKET_REF
            assert delivery.repository == _REPO
            assert delivery.branch_name == _BRANCH
            assert delivery.pull_request_url == _PR_URL
            assert delivery.pull_request_number == 17
            assert delivery.first_run_id == run_id
            assert len(delivery.policy_decision_ids) == len(TICKET_TO_PR_WRITE_ACTIONS)
            linkage_records = {record["field"]: record for record in delivery.ticket_linkage_evidence["provenance"]}
            assert linkage_records["ticket_title"]["provenance_class"] == "observed"
            assert linkage_records["ticket_title"]["value"] == "Governed ticket-to-PR integration proof"
            assert linkage_records["link_comment_id"]["value"] == "comment-42"
            pr_records = {record["field"]: record for record in delivery.pull_request_evidence["provenance"]}
            assert pr_records["branch_name"]["provenance_class"] == "derived"
            assert pr_records["branch_name"]["method"] == "ticket_to_pr.branch_name"
            assert pr_records["pull_request_url"]["provenance_class"] == "observed"
            assert pr_records["pull_request_url"]["value"] == _PR_URL

            decisions = (
                (
                    await session.execute(
                        select(PolicyDecisionRecord).where(
                            PolicyDecisionRecord.organisation_id == org_id,
                            PolicyDecisionRecord.action.in_(TICKET_TO_PR_WRITE_ACTIONS),
                        ),
                    )
                )
                .scalars()
                .all()
            )
            actions = {row.action: row for row in decisions}
            assert set(actions) == set(TICKET_TO_PR_WRITE_ACTIONS)
            for row in actions.values():
                assert row.outcome == "allow"
                assert row.subject == f"run:{run_id}"
                assert row.policy_bundle_id == "farna-control-ticket-to-pr-writes"
                assert row.policy_bundle_version == "2026.12.1"
            evidence = await read_ticket_to_pr_evidence(session, organisation_id=org_id, run_id=run_id)
            assert set(evidence) == {
                TICKET_LINKAGE_EVIDENCE_KEY,
                PULL_REQUEST_EVIDENCE_KEY,
                DEDUPE_OUTCOME_EVIDENCE_KEY,
            }
            assert evidence[DEDUPE_OUTCOME_EVIDENCE_KEY]["outcome"] == "created"
    finally:
        await _cleanup_orgs(db_engine, org_id)


async def test_governed_ticket_to_pr_selects_jira_and_gitlab_bindings_with_no_pipeline_change(
    db_engine: AsyncEngine,
    test_user: uuid.UUID,
    integration_client: AsyncClient,
) -> None:
    org_id = await _seed_org(db_engine)
    jira_connector_id = await _seed_connector(
        db_engine,
        org_id,
        test_user,
        connector_type_id="jira",
        token=_JIRA_TOKEN,
        config_json={"instance": "jira.example.test"},
    )
    gitlab_connector_id = await _seed_connector(
        db_engine,
        org_id,
        test_user,
        connector_type_id="gitlab",
        token=_GITLAB_TOKEN,
        config_json={"base_url": "https://gitlab.example.test/api/v4"},
    )
    _pipeline_id, trigger_id = await _seed_pipeline_and_trigger(
        db_engine,
        org_id,
        test_user,
        provider="jira",
        trigger_config={
            "ticket_to_pr": {
                "repository": _REPO,
                "base_branch": "main",
                "tracker_connector_instance_id": str(jira_connector_id),
                "source_host_connector_instance_id": str(gitlab_connector_id),
            },
        },
    )
    try:
        body = _jira_issue_body()
        with _jira_gitlab_provider_wire() as counters:
            response = await _post_jira(integration_client, trigger_id, body, delivery_id=str(uuid.uuid4()))
        assert response.status_code == 202, response.text
        payload = response.json()
        assert payload["status"] == "accepted"
        run_id = uuid.UUID(str(payload["run_id"]))
        assert counters["issue_queries"] == 1
        assert counters["comment_mutations"] == 1
        assert counters["branch_creates"] == 1
        assert counters["merge_request_creates"] == 1

        factory = async_sessionmaker(db_engine, expire_on_commit=False)
        async with factory() as session, session.begin():
            await set_rls_org(session, org_id)
            run = await _load_run(session, run_id)
            assert run.work_item_refs is not None
            assert run.work_item_refs[0]["ref"] == _JIRA_TICKET_REF
            delivery = (await session.execute(select(TicketToPrDelivery).where(TicketToPrDelivery.organisation_id == org_id))).scalar_one()
            assert delivery.status == DELIVERY_STATUS_COMPLETED
            assert delivery.ticket_ref == _JIRA_TICKET_REF
            assert delivery.repository == _REPO
            assert delivery.branch_name == _JIRA_BRANCH
            assert delivery.pull_request_url == _JIRA_PR_URL
            assert delivery.pull_request_number == 17
            linkage_records = {record["field"]: record for record in delivery.ticket_linkage_evidence["provenance"]}
            assert linkage_records["ticket_title"]["value"] == "Governed Jira ticket-to-PR integration proof"
            assert linkage_records["ticket_status"]["value"] == "In Progress"
            assert linkage_records["link_comment_id"]["value"] == "10003"
            pr_records = {record["field"]: record for record in delivery.pull_request_evidence["provenance"]}
            assert pr_records["branch_name"]["provenance_class"] == "derived"
            assert pr_records["branch_name"]["value"] == _JIRA_BRANCH
            assert pr_records["pull_request_url"]["value"] == _JIRA_PR_URL
            assert pr_records["pull_request_number"]["value"] == "17"
    finally:
        await _cleanup_orgs(db_engine, org_id)


async def test_repeated_trigger_for_same_ticket_produces_one_branch_and_one_pull_request(
    db_engine: AsyncEngine,
    test_user: uuid.UUID,
    integration_client: AsyncClient,
) -> None:
    org_id = await _seed_org(db_engine)
    _pipeline_id, trigger_id = await _seed_pipeline_and_trigger(db_engine, org_id, test_user)
    tracker = _FakeTracker()
    source_host = _FakeSourceHost()
    try:
        first_response = await _post_linear(
            integration_client,
            trigger_id,
            _linear_issue_body(action="create"),
            delivery_id=str(uuid.uuid4()),
        )
        second_response = await _post_linear(
            integration_client,
            trigger_id,
            _linear_issue_body(action="update"),
            delivery_id=str(uuid.uuid4()),
        )
        assert first_response.status_code == 202, first_response.text
        assert second_response.status_code == 202, second_response.text
        first_run_id = uuid.UUID(str(first_response.json()["run_id"]))
        second_run_id = uuid.UUID(str(second_response.json()["run_id"]))
        assert first_run_id != second_run_id

        factory = async_sessionmaker(db_engine, expire_on_commit=False)
        first = await execute_governed_ticket_to_pr(
            factory,
            organisation_id=org_id,
            run_id=first_run_id,
            tracker=tracker,
            source_host=source_host,
            repository=_REPO,
        )
        second = await execute_governed_ticket_to_pr(
            factory,
            organisation_id=org_id,
            run_id=second_run_id,
            tracker=tracker,
            source_host=source_host,
            repository=_REPO,
        )

        assert first.deduplicated is False
        assert second.deduplicated is True
        assert second.dedupe_outcome == "deduplicated"
        assert second.delivery_id == first.delivery_id
        assert second.branch_name == _BRANCH
        assert second.pull_request_url == _PR_URL
        assert tracker.reads == [_TICKET_REF]
        assert tracker.links == [(_TICKET_REF, _PR_URL)]
        assert source_host.branches == [(_REPO, _BRANCH, "main")]
        assert source_host.pull_requests == [(_REPO, f"{_TICKET_REF}: Governed ticket-to-PR integration proof", _BRANCH, "main")]

        async with factory() as session, session.begin():
            await set_rls_org(session, org_id)
            delivery_count = (
                await session.execute(
                    select(func.count()).select_from(TicketToPrDelivery).where(TicketToPrDelivery.organisation_id == org_id),
                )
            ).scalar_one()
            assert delivery_count == 1
            decision_count = (
                await session.execute(
                    select(func.count())
                    .select_from(PolicyDecisionRecord)
                    .where(
                        PolicyDecisionRecord.organisation_id == org_id,
                        PolicyDecisionRecord.action.in_(TICKET_TO_PR_WRITE_ACTIONS),
                    ),
                )
            ).scalar_one()
            assert decision_count == len(TICKET_TO_PR_WRITE_ACTIONS)
            first_evidence = await read_ticket_to_pr_evidence(session, organisation_id=org_id, run_id=first_run_id)
            second_evidence = await read_ticket_to_pr_evidence(session, organisation_id=org_id, run_id=second_run_id)
            assert first_evidence[DEDUPE_OUTCOME_EVIDENCE_KEY]["outcome"] == "created"
            assert second_evidence[DEDUPE_OUTCOME_EVIDENCE_KEY]["outcome"] == "deduplicated"
            assert second_evidence[DEDUPE_OUTCOME_EVIDENCE_KEY]["first_run_id"] == str(first_run_id)
    finally:
        await _cleanup_orgs(db_engine, org_id)


async def test_write_without_an_allowing_policy_decision_is_refused_before_any_write(
    db_engine: AsyncEngine,
    test_user: uuid.UUID,
    integration_client: AsyncClient,
) -> None:
    org_id = await _seed_org(db_engine)
    _pipeline_id, trigger_id = await _seed_pipeline_and_trigger(db_engine, org_id, test_user)
    tracker = _FakeTracker()
    source_host = _FakeSourceHost()
    deny_all_gate = TicketToPrPolicyGate(author_policy_bundle(bundle_id="no-write-policy", version="1", rules=()))
    try:
        response = await _post_linear(
            integration_client,
            trigger_id,
            _linear_issue_body(),
            delivery_id=str(uuid.uuid4()),
        )
        assert response.status_code == 202, response.text
        run_id = uuid.UUID(str(response.json()["run_id"]))
        factory = async_sessionmaker(db_engine, expire_on_commit=False)
        with pytest.raises(PolicyWriteRefusedError) as excinfo:
            await execute_governed_ticket_to_pr(
                factory,
                organisation_id=org_id,
                run_id=run_id,
                tracker=tracker,
                source_host=source_host,
                repository=_REPO,
                policy_gate=deny_all_gate,
            )
        assert excinfo.value.action == TICKET_TO_PR_BRANCH_CREATE_ACTION
        assert excinfo.value.reason == DEFAULT_DENY_REASON
        async with factory() as session, session.begin():
            await set_rls_org(session, org_id)
            delivery_count = (
                await session.execute(
                    select(func.count()).select_from(TicketToPrDelivery).where(TicketToPrDelivery.organisation_id == org_id),
                )
            ).scalar_one()
            assert delivery_count == 0
            deny_decisions = (
                (
                    await session.execute(
                        select(PolicyDecisionRecord).where(
                            PolicyDecisionRecord.organisation_id == org_id,
                            PolicyDecisionRecord.action == TICKET_TO_PR_BRANCH_CREATE_ACTION,
                        ),
                    )
                )
                .scalars()
                .all()
            )
            assert len(deny_decisions) == 1
            assert deny_decisions[0].outcome == "deny"
            assert deny_decisions[0].reason == DEFAULT_DENY_REASON
        assert not tracker.reads
        assert not tracker.links
        assert not source_host.branches
        assert not source_host.pull_requests
        async with factory() as session, session.begin():
            await set_rls_org(session, org_id)
            evidence = await read_ticket_to_pr_evidence(session, organisation_id=org_id, run_id=run_id)
            assert not evidence
    finally:
        await _cleanup_orgs(db_engine, org_id)


async def test_resume_refuses_fabricated_and_denied_policy_decisions_on_real_postgres(
    db_engine: AsyncEngine,
    test_user: uuid.UUID,
    integration_client: AsyncClient,
) -> None:
    org_id = await _seed_org(db_engine)
    _pipeline_id, trigger_id = await _seed_pipeline_and_trigger(db_engine, org_id, test_user)
    tracker = _FakeTracker()
    source_host = _FakeSourceHost()
    factory = async_sessionmaker(db_engine, expire_on_commit=False)
    try:
        response = await _post_linear(
            integration_client,
            trigger_id,
            _linear_issue_body(),
            delivery_id=str(uuid.uuid4()),
        )
        assert response.status_code == 202, response.text
        run_id = uuid.UUID(str(response.json()["run_id"]))
        fabricated_id = str(uuid.uuid4())
        async with db_engine.connect() as conn, conn.begin():
            await conn.execute(
                text(
                    "INSERT INTO ticket_to_pr_deliveries (id, organisation_id, ticket_ref, repository, status, branch_name, branch_created, branch_ref, policy_decision_ids) VALUES (:id, :oid, :ref, :repo, 'pending', :branch, true, :branch_ref, (:decisions)::jsonb)",
                ),
                {
                    "id": str(uuid.uuid4()),
                    "oid": str(org_id),
                    "ref": _TICKET_REF,
                    "repo": _REPO,
                    "branch": _BRANCH,
                    "branch_ref": f"refs/heads/{_BRANCH}",
                    "decisions": json.dumps([fabricated_id]),
                },
            )
        deny_all_gate = TicketToPrPolicyGate(author_policy_bundle(bundle_id="deny-all-resume", version="1", rules=()))
        with pytest.raises(PolicyWriteRefusedError) as fabricated:
            await execute_governed_ticket_to_pr(
                factory,
                organisation_id=org_id,
                run_id=run_id,
                tracker=tracker,
                source_host=source_host,
                repository=_REPO,
                policy_gate=deny_all_gate,
            )
        assert fabricated.value.reason == ticket_to_pr_service._REASON_DECISION_MISSING
        assert not tracker.reads
        assert not tracker.links
        assert not source_host.branches
        assert not source_host.pull_requests
        async with factory() as session, session.begin():
            await set_rls_org(session, org_id)
            delivery = (await session.execute(select(TicketToPrDelivery).where(TicketToPrDelivery.organisation_id == org_id))).scalar_one()
            assert delivery.status == "pending"
            assert delivery.lease_token is None
            decisions = (
                (
                    await session.execute(
                        select(PolicyDecisionRecord).where(
                            PolicyDecisionRecord.organisation_id == org_id,
                            PolicyDecisionRecord.action.in_(TICKET_TO_PR_WRITE_ACTIONS),
                        ),
                    )
                )
                .scalars()
                .all()
            )
            assert not decisions, f"unexpected recorded decisions: {[(row.action, row.outcome, row.reason) for row in decisions]}"

        async with db_engine.connect() as conn, conn.begin():
            await conn.execute(
                text("DELETE FROM ticket_to_pr_deliveries WHERE organisation_id = :oid"),
                {"oid": str(org_id)},
            )

        with pytest.raises(RuntimeError):
            await execute_governed_ticket_to_pr(
                factory,
                organisation_id=org_id,
                run_id=run_id,
                tracker=tracker,
                source_host=_FakeSourceHost(pull_request_error=RuntimeError("pull request failure")),
                repository=_REPO,
            )
        async with factory() as session, session.begin():
            await set_rls_org(session, org_id)
            pending = (await session.execute(select(TicketToPrDelivery).where(TicketToPrDelivery.organisation_id == org_id))).scalar_one()
            recorded = list(pending.policy_decision_ids)
            assert len(recorded) == len(TICKET_TO_PR_WRITE_ACTIONS)
        resumed_source = _FakeSourceHost()
        with pytest.raises(PolicyWriteRefusedError) as denied:
            await execute_governed_ticket_to_pr(
                factory,
                organisation_id=org_id,
                run_id=run_id,
                tracker=tracker,
                source_host=resumed_source,
                repository=_REPO,
                policy_gate=deny_all_gate,
            )
        assert denied.value.action == TICKET_TO_PR_BRANCH_CREATE_ACTION
        assert not resumed_source.branches
        assert not resumed_source.pull_requests
        async with factory() as session, session.begin():
            await set_rls_org(session, org_id)
            still_pending = (await session.execute(select(TicketToPrDelivery).where(TicketToPrDelivery.organisation_id == org_id))).scalar_one()
            assert still_pending.status == "pending"
            assert still_pending.lease_token is None

        completed = await execute_governed_ticket_to_pr(
            factory,
            organisation_id=org_id,
            run_id=run_id,
            tracker=tracker,
            source_host=resumed_source,
            repository=_REPO,
            policy_gate=TicketToPrPolicyGate.default(),
        )
        assert completed.deduplicated is False
        assert completed.pull_request_url == _PR_URL
        assert set(completed.policy_decision_ids).isdisjoint(recorded)
        async with factory() as session, session.begin():
            await set_rls_org(session, org_id)
            final = (await session.execute(select(TicketToPrDelivery).where(TicketToPrDelivery.organisation_id == org_id))).scalar_one()
            assert final.status == "completed"
            assert final.lease_token is None
    finally:
        await _cleanup_orgs(db_engine, org_id)


async def test_ticket_to_pr_delivery_lookup_is_tenant_isolated_on_real_postgres(
    db_engine: AsyncEngine,
    test_user: uuid.UUID,
    integration_client: AsyncClient,
) -> None:
    org_a = await _seed_org(db_engine)
    org_b = await _seed_org(db_engine)
    _pipeline_id, trigger_b = await _seed_pipeline_and_trigger(db_engine, org_b, test_user)
    factory = async_sessionmaker(db_engine, expire_on_commit=False)
    try:
        response = await _post_linear(
            integration_client,
            trigger_b,
            _linear_issue_body(),
            delivery_id=str(uuid.uuid4()),
        )
        assert response.status_code == 202, response.text
        run_b = uuid.UUID(str(response.json()["run_id"]))
        org_a_delivery_id = uuid.uuid4()
        async with db_engine.connect() as conn, conn.begin():
            await conn.execute(
                text(
                    "INSERT INTO ticket_to_pr_deliveries (id, organisation_id, ticket_ref, repository, status, branch_name) VALUES (:id, :oid, :ref, :repo, 'pending', :branch)",
                ),
                {
                    "id": str(org_a_delivery_id),
                    "oid": str(org_a),
                    "ref": _TICKET_REF,
                    "repo": _REPO,
                    "branch": _BRANCH,
                },
            )
        tracker = _FakeTracker()
        source_host = _FakeSourceHost()
        outcome = await execute_governed_ticket_to_pr(
            factory,
            organisation_id=org_b,
            run_id=run_b,
            tracker=tracker,
            source_host=source_host,
            repository=_REPO,
        )
        assert outcome.delivery_id != org_a_delivery_id
        assert outcome.deduplicated is False
        assert len(source_host.branches) == 1
        assert len(source_host.pull_requests) == 1
        with pytest.raises(ticket_to_pr_service.TicketToPrError) as lookup_error:
            await ticket_to_pr_service._finalise_delivery(
                factory,
                organisation_id=org_b,
                run_id=run_b,
                delivery_id=org_a_delivery_id,
                lease_token="cross-tenant-probe",
                ticket_linkage={},
                pull_request_evidence={},
                dedupe={},
                pull_request_url=_PR_URL,
                pull_request_number=17,
                decision_ids=(),
            )
        assert lookup_error.value.error_code == "ticket_to_pr.delivery_not_found"
        async with db_engine.connect() as conn:
            org_a_row = (
                await conn.execute(
                    text("SELECT status, branch_name FROM ticket_to_pr_deliveries WHERE id = :id"),
                    {"id": str(org_a_delivery_id)},
                )
            ).one()
            org_b_row = (
                await conn.execute(
                    text("SELECT status, branch_name FROM ticket_to_pr_deliveries WHERE organisation_id = :oid"),
                    {"oid": str(org_b)},
                )
            ).one()
        assert org_a_row.status == "pending"
        assert org_a_row.branch_name == _BRANCH
        assert org_b_row.status == "completed"
        assert org_b_row.branch_name == _BRANCH
    finally:
        await _cleanup_orgs(db_engine, org_a, org_b)
