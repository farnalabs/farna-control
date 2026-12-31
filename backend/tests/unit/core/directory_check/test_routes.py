"""The admin routes: write-only credential, validation, permissions and gating (FAR-3735)."""

from __future__ import annotations

import json
import uuid
from collections.abc import Generator
from typing import Any
from unittest.mock import AsyncMock, patch

import pytest
from cryptography.exceptions import UnsupportedAlgorithm
from cryptography.fernet import Fernet
from fastapi.testclient import TestClient

from farna.api.dependencies import _get_engine, get_db_session, get_plan_context, get_plan_context_any_credential
from farna.api.main import app
from farna.auth.dependencies import get_current_tenant_user, get_current_tenant_user_or_api_key
from farna.auth.jwt import TenantPrincipal
from farna.core.audit_coverage import audit_session
from farna.core.feature_flags import DbPlanContext, FeatureFlagRegistry
from farna.db.models.directory_check import DirectoryCheckRun, DirectoryConnection, DirectoryGroupLink
from farna.settings import get_settings
from tests.unit.core.directory_check.conftest import ADMIN_ID, ORG_ID, TEAM_ID, Database
from tests.unit.core.directory_check.fakes import OKTA_DOMAIN, TENANT_ID, private_key_pem
from tests.unit.scim.helpers import make_settings

_BASE = "/api/v1/admin/directory-check"
_PEM = private_key_pem()
_FERNET_KEY = Fernet.generate_key().decode()
_OKTA = {"provider": "okta", "domain": OKTA_DOMAIN, "client_id": "0oa1", "key_id": "k1", "credential": _PEM}
_ENTRA = {"provider": "entra", "tenant_id": TENANT_ID, "client_id": "app-1", "credential": "s3cret", "match_attribute": "mail_nickname"}
_LINKS = {"items": [{"team_id": str(TEAM_ID), "group_id": "00g1"}]}
_CONNECTION_RESPONSE_KEYS = {
    "configured",
    "provider",
    "domain",
    "tenant_id",
    "client_id",
    "key_id",
    "match_attribute",
    "updated_at",
}


def _client(database: Database, *, role: str = "admin", tier: str = "team") -> TestClient:
    principal = TenantPrincipal(username="admin@x.io", organisation_id=ORG_ID, account_id=ADMIN_ID, org_role=role)
    plan = DbPlanContext(FeatureFlagRegistry(current_tier=tier))
    app.dependency_overrides.update(
        {
            get_settings: lambda: make_settings(),
            get_db_session: database.session,
            audit_session: database.session,
            _get_engine: lambda: None,
            get_plan_context: lambda: plan,
            get_plan_context_any_credential: lambda: plan,
            get_current_tenant_user: lambda: principal,
            get_current_tenant_user_or_api_key: lambda: principal,
        }
    )
    return TestClient(app)


@pytest.fixture(autouse=True)
def audit() -> Generator[AsyncMock, None, None]:
    previous = dict(app.dependency_overrides)
    settings = make_settings(fernet_key=_FERNET_KEY)
    with (
        patch("farna.core.audit_coverage.append_audit_event", new=AsyncMock()) as appended,
        patch("farna.api.routes.admin_directory_check.get_settings", return_value=settings),
    ):
        yield appended
    app.dependency_overrides.clear()
    app.dependency_overrides.update(previous)


@pytest.fixture
def client(database: Database) -> TestClient:
    return _client(database)


def _stored(database: Database) -> str:
    (row,) = database.all(DirectoryConnection)
    return Fernet(_FERNET_KEY).decrypt(row.credential_ciphertext).decode()


def test_the_credential_is_encrypted_and_never_returned(client: TestClient, database: Database, audit: AsyncMock) -> None:
    assert client.get(f"{_BASE}/connection").json()["configured"] is False

    saved = client.put(f"{_BASE}/connection", json=_OKTA)
    read = client.get(f"{_BASE}/connection")

    assert saved.status_code == 200, saved.text
    assert set(saved.json()) == _CONNECTION_RESPONSE_KEYS
    assert set(read.json()) == _CONNECTION_RESPONSE_KEYS
    assert "credential_ciphertext" not in saved.text + read.text
    assert "PRIVATE KEY" not in saved.text + read.text
    assert (read.json()["provider"], read.json()["domain"], read.json()["key_id"]) == ("okta", OKTA_DOMAIN, "k1")

    (row,) = database.all(DirectoryConnection)
    assert Fernet(_FERNET_KEY).decrypt(row.credential_ciphertext).decode() == _PEM.strip()
    assert row.credential_ciphertext != _PEM.strip().encode()
    assert b"BEGIN" not in row.credential_ciphertext

    assert audit.await_args is not None
    call = audit.await_args
    assert call.kwargs["resource_id"] == row.id
    payload = call.kwargs["payload_json"]
    assert payload == {
        "provider": "okta",
        "credential_replaced": True,
        "http_method": "PUT",
        "path": f"{_BASE}/connection",
        "outcome": "success",
        "principal_kind": "human",
    }
    serialised = json.dumps(payload)
    assert "PRIVATE KEY" not in serialised
    assert _PEM.strip() not in serialised
    assert row.credential_ciphertext.hex() not in serialised
    assert all(value != row.credential_ciphertext for value in payload.values())


def test_the_stored_credential_is_kept_only_for_the_same_target(client: TestClient, database: Database) -> None:
    client.put(f"{_BASE}/connection", json=_OKTA)
    client.put(f"{_BASE}/group-links", json=_LINKS)
    without = {key: value for key, value in _OKTA.items() if key != "credential"}

    same = client.put(f"{_BASE}/connection", json=without)
    moved = client.put(f"{_BASE}/connection", json={**without, "domain": "other.okta.com"})

    assert (same.status_code, moved.status_code) == (200, 422)
    assert _stored(database) == _PEM.strip()
    assert len(database.all(DirectoryGroupLink)) == 1


def test_changing_provider_drops_the_group_links(client: TestClient, database: Database) -> None:
    client.put(f"{_BASE}/connection", json=_OKTA)
    client.put(f"{_BASE}/group-links", json=_LINKS)

    response = client.put(f"{_BASE}/connection", json=_ENTRA)

    assert response.status_code == 200, response.text
    assert (response.json()["domain"], response.json()["key_id"], response.json()["match_attribute"]) == (None, None, "mail_nickname")
    assert not database.all(DirectoryGroupLink)


@pytest.mark.parametrize(
    "body",
    [
        {**_OKTA, "domain": "evil.example.com"},
        {**_OKTA, "domain": None},
        {**_OKTA, "client_id": "a b"},
        {**_OKTA, "match_attribute": "mail_nickname"},
        {**_OKTA, "credential": "not a key"},
        {**_OKTA, "credential": "x" * 20000},
        {**_OKTA, "credential": "   "},
        {**_ENTRA, "tenant_id": "common"},
        {**_ENTRA, "tenant_id": None},
        {**_ENTRA, "credential": None},
    ],
    ids=[
        "domain-not-okta",
        "domain-missing",
        "client-id-invalid",
        "okta-match-attribute",
        "credential-not-pem",
        "credential-too-long",
        "credential-blank",
        "tenant-not-uuid",
        "tenant-missing",
        "entra-credential-missing",
    ],
)
def test_invalid_connections_are_refused(client: TestClient, database: Database, body: dict[str, Any]) -> None:
    response = client.put(f"{_BASE}/connection", json=body)

    assert response.status_code == 422, response.text
    assert not database.all(DirectoryConnection)


def test_an_unsupported_private_key_pem_is_refused_without_storing(client: TestClient, database: Database) -> None:
    with patch(
        "farna.api.routes.admin_directory_check.load_pem_private_key",
        side_effect=UnsupportedAlgorithm("unsupported key"),
    ):
        response = client.put(f"{_BASE}/connection", json=_OKTA)

    assert response.status_code == 422, response.text
    assert not database.all(DirectoryConnection)


def test_deleting_the_connection_removes_the_links(client: TestClient, database: Database) -> None:
    client.put(f"{_BASE}/connection", json=_OKTA)
    client.put(f"{_BASE}/group-links", json=_LINKS)

    first = client.delete(f"{_BASE}/connection")
    second = client.delete(f"{_BASE}/connection")

    assert (first.status_code, second.status_code) == (204, 404)
    assert not database.all(DirectoryConnection)
    assert not database.all(DirectoryGroupLink)


def test_deleting_the_connection_audits_the_deleted_resource(client: TestClient, database: Database, audit: AsyncMock) -> None:
    client.put(f"{_BASE}/connection", json=_OKTA)
    (row,) = database.all(DirectoryConnection)
    audit.reset_mock()

    response = client.delete(f"{_BASE}/connection")

    assert response.status_code == 204
    assert audit.await_args is not None
    assert audit.await_args.kwargs["event_type"] == "directory_connection_deleted"
    assert audit.await_args.kwargs["resource_id"] == row.id
    assert audit.await_args.kwargs["payload_json"]["outcome"] == "success"


def test_group_links_are_replaced_and_checked_against_real_teams(client: TestClient) -> None:
    doubled = {"items": _LINKS["items"] * 2}

    saved = client.put(f"{_BASE}/group-links", json=doubled)
    unknown = client.put(f"{_BASE}/group-links", json={"items": [{"team_id": str(uuid.uuid4()), "group_id": "g"}]})
    hostile = client.put(f"{_BASE}/group-links", json={"items": [{"team_id": str(TEAM_ID), "group_id": "g/../users"}]})

    assert (saved.status_code, unknown.status_code, hostile.status_code) == (200, 422, 422)
    assert client.get(f"{_BASE}/group-links").json() == _LINKS


def test_starting_a_check_queues_it_and_refuses_a_second(client: TestClient, database: Database) -> None:
    assert client.post(f"{_BASE}/runs").status_code == 409
    client.put(f"{_BASE}/connection", json=_OKTA)
    assert client.post(f"{_BASE}/runs").status_code == 409
    client.put(f"{_BASE}/group-links", json=_LINKS)

    with patch("farna.core.directory_check.runner.enqueue_check", new=AsyncMock()) as enqueue:
        started = client.post(f"{_BASE}/runs")
        again = client.post(f"{_BASE}/runs")

    assert (started.status_code, again.status_code) == (202, 409)
    assert enqueue.await_count == 1
    latest = client.get(f"{_BASE}/runs/latest").json()["run"]
    assert (latest["id"], latest["status"], latest["findings"]) == (started.json()["id"], "running", [])


def test_a_check_that_cannot_be_queued_is_marked_failed(client: TestClient, database: Database) -> None:
    client.put(f"{_BASE}/connection", json=_OKTA)
    client.put(f"{_BASE}/group-links", json=_LINKS)

    with patch("farna.core.directory_check.runner.enqueue_check", new=AsyncMock(side_effect=ConnectionError)):
        response = client.post(f"{_BASE}/runs")

    assert response.status_code == 503, response.text
    (row,) = database.all(DirectoryCheckRun)
    assert (row.status, row.error_code) == ("failed", "enqueue_failed")


def test_no_run_yet(client: TestClient) -> None:
    assert client.get(f"{_BASE}/runs/latest").json() == {"run": None}


@pytest.mark.parametrize(
    ("method", "path", "body"),
    [
        ("get", "/connection", None),
        ("put", "/connection", _OKTA),
        ("delete", "/connection", None),
        ("get", "/group-links", None),
        ("put", "/group-links", _LINKS),
        ("get", "/runs/latest", None),
        ("post", "/runs", None),
    ],
)
def test_every_route_needs_an_admin_and_the_scim_entitlement(database: Database, method: str, path: str, body: dict[str, Any] | None) -> None:
    kwargs: dict[str, Any] = {} if body is None else {"json": body}

    operator = _client(database, role="operator").request(method, f"{_BASE}{path}", **kwargs)
    community = _client(database, tier="community").request(method, f"{_BASE}{path}", **kwargs)

    assert (operator.status_code, community.status_code) == (403, 402)
    assert not database.all(DirectoryConnection)
