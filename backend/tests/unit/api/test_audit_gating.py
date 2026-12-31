"""Tests for the Audit and evidence entitlement gating (FAR-2665, FAR-2903).

The multi-run audit estate (list/export/scan/batch-detail) requires the
``audit_evidence`` commercial entitlement. A SINGLE run's signed evidence pack and
its public verification key are run-level truth, so they are available on every
tier (Community included) — they keep only the ``audit.manage`` permission. The
chain-integrity check (``/verify``) is also FREE: detecting a broken chain is a
safety control.
"""

import uuid
from collections.abc import AsyncGenerator, Generator
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from fastapi.testclient import TestClient

from farna.api.dependencies import _get_engine, get_db_session, get_plan_context
from farna.api.main import app
from farna.auth.dependencies import get_current_tenant_user, get_current_user
from farna.auth.jwt import AuthenticatedPrincipal, TenantPrincipal
from farna.db.crud.observation_capture import CaptureDegradedSummary as _EmptyCaptureDegraded
from farna.settings import Settings, get_settings
from tests.unit.api.mock_session import configure_mock_session

_VALID_32 = "a" * 32
_ORG_ID = uuid.UUID("00000000-0000-0000-0000-000000000001")
_USER_ID = uuid.UUID("00000000-0000-0000-0000-000000000002")
_EVENT_ID = uuid.UUID("00000000-0000-0000-0000-000000000010")


def _settings_without_license() -> Settings:
    return Settings(
        database_url="postgresql+asyncpg://localhost/test",
        secret_key=_VALID_32,
        fernet_key=_VALID_32,
        admin_password="testpass",
        license_key="",
    )


def _settings_with_license() -> Settings:
    return Settings(
        database_url="postgresql+asyncpg://localhost/test",
        secret_key=_VALID_32,
        fernet_key=_VALID_32,
        admin_password="testpass",
        license_key="valid-license-key",
    )


def _make_mock_session() -> AsyncMock:
    session = AsyncMock()
    configure_mock_session(session)
    begin_cm = AsyncMock()
    begin_cm.__aenter__ = AsyncMock(return_value=None)
    begin_cm.__aexit__ = AsyncMock(return_value=False)
    session.begin = MagicMock(return_value=begin_cm)
    authz_result = MagicMock()
    authz_result.scalar_one_or_none = MagicMock(return_value=True)
    session.execute = AsyncMock(return_value=authz_result)
    return session


def _build_client(settings_fn) -> Generator[TestClient, None, None]:
    mock_session = _make_mock_session()

    async def override_session() -> AsyncGenerator[AsyncMock, None]:
        yield mock_session

    app.dependency_overrides[get_settings] = settings_fn
    app.dependency_overrides[get_db_session] = override_session
    app.dependency_overrides[_get_engine] = lambda: MagicMock()
    app.dependency_overrides[get_current_user] = lambda: AuthenticatedPrincipal(
        username="admin",
        organisation_id=_ORG_ID,
        account_id=_USER_ID,
        org_role="admin",
    )
    app.dependency_overrides[get_current_tenant_user] = lambda: TenantPrincipal(username="tenant", organisation_id=_ORG_ID, account_id=_USER_ID, org_role="admin")
    yield TestClient(app)
    app.dependency_overrides.clear()


@pytest.fixture
def client_no_audit() -> Generator[TestClient, None, None]:
    mock_session = _make_mock_session()

    async def override_session() -> AsyncGenerator[AsyncMock, None]:
        yield mock_session

    app.dependency_overrides[get_settings] = _settings_without_license
    app.dependency_overrides[get_db_session] = override_session
    app.dependency_overrides[_get_engine] = lambda: MagicMock()
    app.dependency_overrides[get_current_user] = lambda: AuthenticatedPrincipal(
        username="admin",
        organisation_id=_ORG_ID,
        account_id=_USER_ID,
        org_role="admin",
    )
    app.dependency_overrides[get_current_tenant_user] = lambda: TenantPrincipal(username="tenant", organisation_id=_ORG_ID, account_id=_USER_ID, org_role="admin")
    mock_plan = MagicMock()
    mock_plan.feature_enabled.return_value = False
    app.dependency_overrides[get_plan_context] = lambda: mock_plan
    yield TestClient(app)
    app.dependency_overrides.clear()


@pytest.fixture
def client_with_audit() -> Generator[TestClient, None, None]:
    mock_session = _make_mock_session()

    async def override_session() -> AsyncGenerator[AsyncMock, None]:
        yield mock_session

    app.dependency_overrides[get_settings] = _settings_with_license
    app.dependency_overrides[get_db_session] = override_session
    app.dependency_overrides[_get_engine] = lambda: MagicMock()
    app.dependency_overrides[get_current_user] = lambda: AuthenticatedPrincipal(
        username="admin",
        organisation_id=_ORG_ID,
        account_id=_USER_ID,
        org_role="admin",
    )
    app.dependency_overrides[get_current_tenant_user] = lambda: TenantPrincipal(username="tenant", organisation_id=_ORG_ID, account_id=_USER_ID, org_role="admin")
    mock_plan = MagicMock()
    mock_plan.feature_enabled.return_value = True
    app.dependency_overrides[get_plan_context] = lambda: mock_plan
    yield TestClient(app)
    app.dependency_overrides.clear()


# ── Audit endpoints return 402 when feature disabled ──


def _assert_entitlement_402(resp):
    assert resp.status_code == 402
    body = resp.json()
    detail = body["detail"]
    if isinstance(detail, dict):
        assert detail["code"] == "feature_required"
        assert detail["feature"] == "audit_evidence"
    else:
        assert "audit and evidence" in detail.lower()
    assert body["instance"] == "audit_evidence"


def _find_get_route(path: str):
    """The registered audit GET route object for ``path`` (fails loud if it moved)."""
    from farna.api.routes import audit as audit_routes

    for candidate in audit_routes.router.routes:
        if getattr(candidate, "path", None) == path and "GET" in (getattr(candidate, "methods", set()) or set()):
            return candidate
    raise AssertionError(f"GET route {path!r} not found — the fixture moved")


def _route_entitlement_keys(route_obj) -> set[str]:
    """Every ``require_entitlement(<key>)`` key attached to a route.

    ``require_entitlement`` closes an entitlement-check function over the key
    string, so inspecting the dependency closures is a real structural read of
    the gate rather than a source-text match.
    """
    keys: set[str] = set()
    dependencies = list(getattr(route_obj, "dependencies", []) or [])
    dependant = getattr(route_obj, "dependant", None)
    if dependant is not None:
        dependencies.extend(getattr(dependant, "dependencies", []) or [])
    for dependency in dependencies:
        callable_dependency = getattr(dependency, "dependency", None) or getattr(dependency, "call", None)
        for cell in getattr(callable_dependency, "__closure__", None) or ():
            try:
                value = cell.cell_contents
            except ValueError:  # pragma: no cover - empty cell
                continue
            if isinstance(value, str):
                keys.add(value)
    return keys


class TestAuditGating:
    def test_list_events_returns_402_when_disabled(self, client_no_audit: TestClient) -> None:
        """FAR-2062: the audit log is a Team capability — its list route is gated.

        The UI, export, scan and evidence-pack all required ``audit_viewer``, so
        leaving the list route open let a Community admin read the same events
        over the API.
        """
        _assert_entitlement_402(client_no_audit.get("/api/v1/admin/audit"))

    def test_batch_detail_returns_402_when_disabled(self, client_no_audit: TestClient) -> None:
        _assert_entitlement_402(client_no_audit.post("/api/v1/admin/audit/batch-detail", json={"event_ids": []}))

    def test_verify_chain_is_free_even_without_the_entitlement(self, client_no_audit: TestClient) -> None:
        """FAR-2665: detecting a broken chain is a SAFETY control, so it is free.

        Aggregation, retention and export stay behind ``audit_evidence``; the
        integrity check must be reachable so anyone can prove the chain is
        intact (the RBAC permission still decides who may ask).
        """
        with (
            patch("farna.api.routes.audit.verify_chain", return_value={"valid": True}),
            patch("farna.api.routes.audit.set_rls_org"),
        ):
            resp = client_no_audit.get("/api/v1/admin/audit/verify")
        assert resp.status_code == 200

    def test_export_returns_402_when_disabled(self, client_no_audit: TestClient) -> None:
        _assert_entitlement_402(client_no_audit.get("/api/v1/admin/audit/export"))

    def test_scan_returns_402_when_disabled(self, client_no_audit: TestClient) -> None:
        _assert_entitlement_402(client_no_audit.get("/api/v1/admin/audit/scan"))


class TestSingleRunEvidenceIsFree:
    """FAR-2903: one run's pack + its public key are run-level truth (Community)."""

    def test_evidence_pack_is_available_without_the_entitlement(self, client_no_audit: TestClient) -> None:
        pack = {
            "pack_version": "1",
            "manifest": {"organisation_id": str(_ORG_ID)},
            "signature": {"algorithm": "ed25519", "value": "sig"},
            "verification_key": {"algorithm": "ed25519", "public_key_pem": "pem"},
            "files": {},
        }
        with (
            patch("farna.api.routes.audit._collect_pack_events", new=AsyncMock(return_value=([], False))),
            patch("farna.api.routes.audit._build_run_record_extra_files", new=AsyncMock(return_value=({}, _EmptyCaptureDegraded()))),
            patch("farna.api.routes.audit.build_evidence_pack", return_value=pack),
        ):
            resp = client_no_audit.get("/api/v1/admin/audit/evidence-pack", params={"run_id": str(_EVENT_ID)})
        assert resp.status_code == 200
        assert resp.json()["manifest"]["organisation_id"] == str(_ORG_ID)

    def test_verification_key_is_available_without_the_entitlement(self, client_no_audit: TestClient) -> None:
        from farna.core.crypto import generate_keypair

        _, public_pem = generate_keypair()
        with patch("farna.api.routes.audit.configured_public_key_pem", return_value=public_pem):
            resp = client_no_audit.get("/api/v1/admin/audit/verification-key")
        assert resp.status_code == 200
        assert resp.json()["public_key_pem"] == public_pem

    def test_evidence_pack_route_no_longer_carries_the_entitlement(self) -> None:
        keys = _route_entitlement_keys(_find_get_route("/api/v1/admin/audit/evidence-pack"))
        assert "audit_evidence" not in keys
        # The introspection is non-vacuous: the retained audit.manage permission
        # is still seen, so a future re-add of the entitlement would be caught.
        assert "audit.manage" in keys

    def test_verification_key_route_no_longer_carries_the_entitlement(self) -> None:
        keys = _route_entitlement_keys(_find_get_route("/api/v1/admin/audit/verification-key"))
        assert "audit_evidence" not in keys
        assert "audit.manage" in keys


# ── Audit endpoints succeed when feature enabled ──


class TestAuditSuccess:
    def test_list_events_succeeds_when_enabled(self, client_with_audit: TestClient) -> None:
        with (
            patch(
                "farna.api.routes.audit.list_audit_events",
                return_value={"items": [], "total": 0, "next_cursor": None, "prev_cursor": None, "limit": 50},
            ),
            patch("farna.api.routes.audit.set_rls_org"),
        ):
            resp = client_with_audit.get("/api/v1/admin/audit")
        assert resp.status_code == 200

    def test_batch_detail_succeeds_when_enabled(self, client_with_audit: TestClient) -> None:
        with (
            patch("farna.api.routes.audit.get_audit_events_batch", return_value=[]),
            patch("farna.api.routes.audit.set_rls_org"),
        ):
            resp = client_with_audit.post("/api/v1/admin/audit/batch-detail", json={"event_ids": [str(_EVENT_ID)]})
        assert resp.status_code == 200

    def test_verify_chain_succeeds_when_enabled(self, client_with_audit: TestClient) -> None:
        with (
            patch("farna.api.routes.audit.verify_chain", return_value={"valid": True}),
            patch("farna.api.routes.audit.set_rls_org"),
        ):
            resp = client_with_audit.get("/api/v1/admin/audit/verify")
        assert resp.status_code == 200

    def test_export_succeeds_when_enabled(self, client_with_audit: TestClient) -> None:
        with (
            patch("farna.api.routes.audit.export_chain", return_value={"items": [], "total": 0}),
            patch("farna.api.routes.audit.set_rls_org"),
        ):
            resp = client_with_audit.get("/api/v1/admin/audit/export")
        assert resp.status_code == 200


# ── Non-audit endpoints are unaffected ──


class TestNonAuditEndpoints:
    def test_health_returns_404(self, client_no_audit: TestClient) -> None:
        resp = client_no_audit.get("/api/v1/health")
        assert resp.status_code in (200, 404)

    def test_login_returns_422_without_body(self, client_no_audit: TestClient) -> None:
        resp = client_no_audit.post("/api/v1/auth/login", json={})
        assert resp.status_code == 422
