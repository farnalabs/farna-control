"""FAR-3137 — the admin update-check API contract.

Exercises the routes through FastAPI with a fake store and an injected service
(real trust-store verification for the import path). The key acceptance:
when the check is disabled the payload says "latest unknown" and never implies
"up to date".
"""

from __future__ import annotations

import json
from collections.abc import Generator
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import httpx
import pytest
from fastapi.testclient import TestClient

from farna.api.dependencies import _get_engine, get_db_session
from farna.api.main import app
from farna.api.routes import admin_update_check
from farna.auth.dependencies import get_current_user
from farna.auth.jwt import AuthenticatedPrincipal
from farna.core.audit_coverage import audit_session
from farna.core.update_check.models import PersistedCheckResult, UpdateCheckConfig
from farna.core.update_check.service import UpdateCheckService
from farna.settings import Settings
from tests.unit.api.mock_session import configure_mock_session
from tests.unit.core.update_check.helpers import (
    DictStore,
    advisory,
    canonical_bytes,
    generate_keypair,
    sign_bytes,
    trust_store_for,
    v2_manifest_body,
)

_ORG_ID = "00000000-0000-0000-0000-000000000001"


def _settings(*, egress_allowed: bool) -> Settings:
    return Settings(
        database_url="postgresql+asyncpg://localhost/test",
        secret_key="a" * 32,
        fernet_key="a" * 32,
        update_check_egress_allowed=egress_allowed,
    )


async def _session_override() -> Any:
    # The status READ is any-credential (``org.config``), so its authz check runs
    # ``_assert_tenant_permission`` — which reads the per-org kill switch inside
    # ``session.begin()``. A contract-correct mock session supports both.
    yield configure_mock_session(AsyncMock())


async def _audit_session_override() -> Any:
    yield MagicMock()


@pytest.fixture
def client() -> Generator[TestClient, None, None]:
    app.dependency_overrides[get_db_session] = _session_override
    app.dependency_overrides[_get_engine] = lambda: MagicMock()
    app.dependency_overrides[audit_session] = _audit_session_override
    app.dependency_overrides[get_current_user] = lambda: AuthenticatedPrincipal(
        username="sysadmin@test",
        organisation_id=_ORG_ID,
        account_id="u1",
        org_role="admin",
        is_system_admin=True,
    )
    yield TestClient(app)
    app.dependency_overrides.clear()


def _patch_service(monkeypatch: pytest.MonkeyPatch, service: UpdateCheckService) -> None:
    monkeypatch.setattr(admin_update_check, "UpdateCheckService", lambda: service)


def _patch_store(monkeypatch: pytest.MonkeyPatch, store: DictStore) -> None:
    monkeypatch.setattr(admin_update_check, "SessionUpdateCheckStore", lambda _session: store)


def test_get_status_when_disabled_reports_latest_unknown(client: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    _patch_service(monkeypatch, UpdateCheckService(settings=_settings(egress_allowed=False)))
    _patch_store(monkeypatch, DictStore())

    response = client.get("/api/v1/admin/update-check")

    assert response.status_code == 200
    body = response.json()
    assert body["state"] == "disabled"
    assert body["egress_allowed"] is False
    assert body["auto_check_enabled"] is False
    assert body["latest_version"] is None
    assert body["update_available"] is None
    assert "FARNA_CONTROL_UPDATE_CHECK_EGRESS_ALLOWED" in body["message"]


def test_get_status_with_a_verified_result_reports_update_and_advisory(client: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(admin_update_check, "get_version", lambda: "0.4.6")
    settings = _settings(egress_allowed=True)
    _patch_service(monkeypatch, UpdateCheckService(settings=settings))
    store = DictStore(
        config=UpdateCheckConfig(auto_check_enabled=True, feed_url="https://mirror.internal.example/feed.json"),
        last_result=PersistedCheckResult(
            fetched_at="2026-12-10T12:00:00+00:00",
            ok=True,
            source="feed",
            latest_version="0.4.7",
            channel="stable",
            minimum_upgrade_from="0.4.6",
            release_date="2026-12-10",
            notes_url="https://example.test/releases",
            advisories=[advisory(fixed_in="0.4.8", severity="critical")],
        ),
    )
    _patch_store(monkeypatch, store)

    response = client.get("/api/v1/admin/update-check")

    assert response.status_code == 200
    body = response.json()
    assert body["state"] == "update_available"
    assert body["update_available"] is True
    assert body["latest_version"] == "0.4.7"
    assert body["egress_allowed"] is True
    assert body["auto_check_enabled"] is True
    assert body["advisories"][0]["fixed_in"] == "0.4.8"
    assert body["advisories"][0]["severity"] == "critical"
    assert body["advisories"][0]["affected"] is True


def test_put_config_persists_and_returns_status(client: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    _patch_service(monkeypatch, UpdateCheckService(settings=_settings(egress_allowed=False)))
    store = DictStore()
    _patch_store(monkeypatch, store)

    response = client.put(
        "/api/v1/admin/update-check/config",
        json={"auto_check_enabled": True, "feed_url": "https://mirror.internal.example/feed.json", "interval_seconds": 3600},
    )

    assert response.status_code == 200
    assert store.config_writes[-1].auto_check_enabled is True
    assert response.json()["feed_url"] == "https://mirror.internal.example/feed.json"


def test_put_config_rejects_a_non_http_feed_url(client: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    _patch_service(monkeypatch, UpdateCheckService(settings=_settings(egress_allowed=False)))
    _patch_store(monkeypatch, DictStore())

    response = client.put(
        "/api/v1/admin/update-check/config",
        json={"auto_check_enabled": True, "feed_url": "file:///etc/passwd", "interval_seconds": 3600},
    )

    assert response.status_code == 422


@pytest.mark.parametrize("feed_url", ["https://", "https:///feed.json"])
def test_put_config_rejects_a_host_less_feed_url(client: TestClient, monkeypatch: pytest.MonkeyPatch, feed_url: str) -> None:
    _patch_service(monkeypatch, UpdateCheckService(settings=_settings(egress_allowed=False)))
    store = DictStore()
    _patch_store(monkeypatch, store)

    response = client.put(
        "/api/v1/admin/update-check/config",
        json={"auto_check_enabled": True, "feed_url": feed_url, "interval_seconds": 3600},
    )

    assert response.status_code == 422
    assert "hostname" in response.json()["detail"]
    assert not store.config_writes


def test_put_config_rejects_a_userinfo_feed_url(client: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    _patch_service(monkeypatch, UpdateCheckService(settings=_settings(egress_allowed=False)))
    store = DictStore()
    _patch_store(monkeypatch, store)

    response = client.put(
        "/api/v1/admin/update-check/config",
        json={"auto_check_enabled": True, "feed_url": "https://user:pass@mirror.internal.example/feed.json", "interval_seconds": 3600},
    )

    assert response.status_code == 422
    assert "userinfo" in response.json()["detail"]
    assert not store.config_writes


def test_import_valid_manifest_returns_status(client: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(admin_update_check, "get_version", lambda: "0.4.6")
    key = generate_keypair()
    payload = canonical_bytes(v2_manifest_body(latest_version="0.4.7"))
    signature = sign_bytes(payload, key)
    store = DictStore(config=UpdateCheckConfig(auto_check_enabled=True, feed_url="https://mirror.internal.example/feed.json"))
    _patch_service(monkeypatch, UpdateCheckService(settings=_settings(egress_allowed=True), trust_store=trust_store_for(key)))
    _patch_store(monkeypatch, store)

    response = client.post(
        "/api/v1/admin/update-check/import",
        files={
            "manifest": ("RELEASE_MANIFEST.json", payload, "application/json"),
            "signature": ("RELEASE_MANIFEST.json.sig", json.dumps(signature), "application/json"),
        },
    )

    assert response.status_code == 200
    body = response.json()
    assert body["latest_version"] == "0.4.7"
    assert body["state"] == "update_available"


def test_import_tampered_manifest_returns_400(client: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    key = generate_keypair()
    payload = canonical_bytes(v2_manifest_body(latest_version="0.4.7"))
    signature = sign_bytes(payload, key)
    tampered = payload.replace(b"0.4.7", b"9.9.9", 1)
    store = DictStore(config=UpdateCheckConfig(auto_check_enabled=True, feed_url="https://mirror.internal.example/feed.json"))
    _patch_service(monkeypatch, UpdateCheckService(settings=_settings(egress_allowed=True), trust_store=trust_store_for(key)))
    _patch_store(monkeypatch, store)

    response = client.post(
        "/api/v1/admin/update-check/import",
        files={
            "manifest": ("RELEASE_MANIFEST.json", tampered, "application/json"),
            "signature": ("RELEASE_MANIFEST.json.sig", json.dumps(signature), "application/json"),
        },
    )

    assert response.status_code == 400
    assert not store.result_writes


def test_run_when_egress_disabled_raises_conflict_and_audits_error(client: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    recorded: list[dict[str, Any]] = []

    async def capture(_session: Any, _principal: Any, **kwargs: Any) -> None:
        recorded.append(kwargs)

    monkeypatch.setattr("farna.core.audit_coverage.append_audit_event_isolated", capture)
    _patch_service(monkeypatch, UpdateCheckService(settings=_settings(egress_allowed=False)))
    store = DictStore(config=UpdateCheckConfig(auto_check_enabled=True, feed_url="https://m.example/feed"))
    _patch_store(monkeypatch, store)

    response = client.post("/api/v1/admin/update-check/run")

    assert response.status_code == 409
    detail = response.json()["detail"]
    assert "update_check.egress_disabled" in detail
    assert "FARNA_CONTROL_UPDATE_CHECK_EGRESS_ALLOWED" in detail
    assert not store.result_writes
    assert recorded[-1]["event_type"] == "update_check_run"
    assert recorded[-1]["payload"]["outcome"] == "error"


def test_run_requires_system_admin(client: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    _patch_service(monkeypatch, UpdateCheckService(settings=_settings(egress_allowed=True)))
    _patch_store(monkeypatch, DictStore(config=UpdateCheckConfig(auto_check_enabled=False, feed_url="https://m.example/feed")))
    app.dependency_overrides[get_current_user] = lambda: AuthenticatedPrincipal(
        username="orgadmin@test",
        organisation_id=_ORG_ID,
        account_id="u2",
        org_role="admin",
        is_system_admin=False,
    )

    response = client.post("/api/v1/admin/update-check/run")

    assert response.status_code == 403


def test_import_non_json_signature_returns_400(client: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    key = generate_keypair()
    payload = canonical_bytes(v2_manifest_body())
    _patch_service(monkeypatch, UpdateCheckService(settings=_settings(egress_allowed=True), trust_store=trust_store_for(key)))
    _patch_store(monkeypatch, DictStore(config=UpdateCheckConfig(auto_check_enabled=True, feed_url="https://m.example/feed")))

    response = client.post(
        "/api/v1/admin/update-check/import",
        files={
            "manifest": ("RELEASE_MANIFEST.json", payload, "application/json"),
            "signature": ("RELEASE_MANIFEST.json.sig", b"not json", "application/json"),
        },
    )

    assert response.status_code == 400


def test_import_with_an_artifact_file_verifies_its_digest(client: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(admin_update_check, "get_version", lambda: "0.4.6")
    key = generate_keypair()
    artifact_bytes = b"the released bundle bytes"
    payload = canonical_bytes(v2_manifest_body(artifact_name="bundle.tar.gz", artifact_bytes=artifact_bytes))
    signature = sign_bytes(payload, key)
    _patch_service(monkeypatch, UpdateCheckService(settings=_settings(egress_allowed=True), trust_store=trust_store_for(key)))
    _patch_store(monkeypatch, DictStore(config=UpdateCheckConfig(auto_check_enabled=True, feed_url="https://m.example/feed")))

    response = client.post(
        "/api/v1/admin/update-check/import",
        files=[
            ("manifest", ("RELEASE_MANIFEST.json", payload, "application/json")),
            ("signature", ("RELEASE_MANIFEST.json.sig", json.dumps(signature), "application/json")),
            ("artifacts", ("bundle.tar.gz", artifact_bytes, "application/octet-stream")),
        ],
    )

    assert response.status_code == 200
    assert response.json()["latest_version"] == "0.4.7"


def test_run_when_egress_allowed_and_auto_toggle_off_returns_update_status(client: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(admin_update_check, "get_version", lambda: "0.4.6")
    recorded: list[dict[str, Any]] = []

    async def capture(_session: Any, _principal: Any, **kwargs: Any) -> None:
        recorded.append(kwargs)

    monkeypatch.setattr("farna.core.audit_coverage.append_audit_event_isolated", capture)
    key = generate_keypair()
    payload = canonical_bytes(v2_manifest_body(latest_version="0.4.7"))
    signature = sign_bytes(payload, key)
    transport = httpx.MockTransport(lambda _r: httpx.Response(200, json={"manifest": payload.decode("utf-8"), "signature": signature}))
    service = UpdateCheckService(settings=_settings(egress_allowed=True), trust_store=trust_store_for(key), http_client_factory=lambda: httpx.AsyncClient(transport=transport))
    _patch_service(monkeypatch, service)
    store = DictStore(config=UpdateCheckConfig(auto_check_enabled=False, feed_url="https://m.example/feed"))
    _patch_store(monkeypatch, store)

    response = client.post("/api/v1/admin/update-check/run")

    assert response.status_code == 200
    body = response.json()
    assert body["egress_allowed"] is True
    assert body["auto_check_enabled"] is False
    assert body["state"] == "update_available"
    assert body["latest_version"] == "0.4.7"
    assert len(store.result_writes) == 1
    assert recorded[-1]["event_type"] == "update_check_run"
    assert recorded[-1]["payload"]["outcome"] == "success"


def test_put_config_allows_an_empty_feed_url(client: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    _patch_service(monkeypatch, UpdateCheckService(settings=_settings(egress_allowed=False)))
    store = DictStore()
    _patch_store(monkeypatch, store)

    response = client.put(
        "/api/v1/admin/update-check/config",
        json={"auto_check_enabled": False, "feed_url": "", "interval_seconds": 3600},
    )

    assert response.status_code == 200
    assert not store.config_writes[-1].feed_url
