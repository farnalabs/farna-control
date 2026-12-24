"""Fernet-key canonicalisation at the rotation route and shared helper.

Regression coverage for the cryptography>=51 strict urlsafe validation:

* the shared ``farna.fernet_key`` helpers canonicalise every dialect of a valid
  32-byte key and reject a value that is not a key (synchronously);
* POST /admin/rotation/rotate-key accepts a standard-base64 key
  (``openssl rand -base64 32``) and forwards the CANONICAL urlsafe form to the
  background rotation, instead of failing at ``Fernet()`` after the 202;
* an unconstructable key is rejected with a synchronous 422, not accepted and
  then failed in the background.
"""

from __future__ import annotations

import base64
import uuid
from collections.abc import AsyncGenerator, Generator
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from fastapi.testclient import TestClient

from farna.api.dependencies import _get_engine, get_db_session, get_plan_context
from farna.api.main import app
from farna.auth.dependencies import get_current_user
from farna.auth.jwt import AuthenticatedPrincipal
from farna.fernet_key import canonicalise_fernet_key, validate_fernet_key
from farna.settings import Settings, get_settings
from tests.unit.api.mock_session import configure_rls_preamble

_ORG_ID = uuid.UUID("00000000-0000-0000-0000-000000000001")
_USER_ID = uuid.UUID("00000000-0000-0000-0000-000000000002")
_ROTATE_KEY_URL = "/api/v1/admin/rotation/rotate-key"

# 32 bytes whose STANDARD base64 contains '+' and '/'.
_RAW = b"\xfb\xff\xbf" * 10 + b"\x01\x02"
_STANDARD_KEY = base64.b64encode(_RAW).decode("ascii")
_URLSAFE_KEY = base64.urlsafe_b64encode(_RAW).decode("ascii")
_VALID_KEY = "9u9GToDRLOtSKkZGkZlFnXlJpNdIay2y5vUsVC5J0Bk="


def test_standard_and_urlsafe_encodings_differ() -> None:
    assert "+" in _STANDARD_KEY or "/" in _STANDARD_KEY
    assert _STANDARD_KEY != _URLSAFE_KEY


class TestSharedHelper:
    def test_canonicalises_standard_base64_to_the_same_bytes(self) -> None:
        canonical = canonicalise_fernet_key(_STANDARD_KEY)
        assert canonical == _URLSAFE_KEY
        assert base64.urlsafe_b64decode(canonical) == _RAW

    def test_leaves_non_32_byte_value_unchanged(self) -> None:
        assert canonicalise_fernet_key("a" * 32) == "a" * 32

    def test_leaves_undecodable_value_unchanged(self) -> None:
        value = "not base64 !!! not base64 !!! not base64"
        assert canonicalise_fernet_key(value) == value

    def test_validate_returns_canonical_for_standard_base64(self) -> None:
        assert validate_fernet_key(_STANDARD_KEY) == _URLSAFE_KEY

    @pytest.mark.parametrize("bad", ["a" * 32, "short", "not base64 !!! not base64 !!! not base64"])
    def test_validate_raises_for_an_unconstructable_key(self, bad: str) -> None:
        with pytest.raises(ValueError, match="not a valid Fernet key"):
            validate_fernet_key(bad)


def _make_settings() -> Settings:
    return Settings(
        database_url="postgresql+asyncpg://localhost/test",
        secret_key="a" * 32,
        fernet_key=_VALID_KEY,
        admin_password="testpass",
        redis_url="",
        system_database_url="postgresql+asyncpg://localhost/system",
    )


def _make_mock_session() -> AsyncMock:
    session = AsyncMock()
    configure_rls_preamble(session)
    begin_cm = AsyncMock()
    begin_cm.__aenter__ = AsyncMock(return_value=None)
    begin_cm.__aexit__ = AsyncMock(return_value=False)
    session.begin = MagicMock(return_value=begin_cm)
    return session


def _principal() -> AuthenticatedPrincipal:
    return AuthenticatedPrincipal(
        username="admin",
        organisation_id=_ORG_ID,
        account_id=_USER_ID,
        org_role="admin",
        is_system_admin=True,
    )


@pytest.fixture
def client() -> Generator[TestClient, None, None]:
    async def override_session() -> AsyncGenerator[AsyncMock, None]:
        yield _make_mock_session()

    async def override_user() -> AuthenticatedPrincipal:
        return _principal()

    app.dependency_overrides[get_settings] = _make_settings
    app.dependency_overrides[get_db_session] = override_session
    app.dependency_overrides[get_current_user] = override_user
    app.dependency_overrides[_get_engine] = lambda: MagicMock()
    mock_plan = MagicMock()
    mock_plan.feature_enabled.return_value = True
    app.dependency_overrides[get_plan_context] = lambda: mock_plan
    yield TestClient(app)
    app.dependency_overrides.clear()


@pytest.fixture(autouse=True)
def _reset_rotation_owner() -> Generator[None, None, None]:
    from farna.api.routes import admin_rotation

    admin_rotation._rotation_owner = None
    yield
    admin_rotation._rotation_owner = None


def test_rotate_key_canonicalises_a_standard_base64_key(client: TestClient) -> None:
    from farna.api.routes import admin_rotation

    background = AsyncMock()
    with (
        patch.object(admin_rotation, "_run_rotation_background", new=background),
        patch.object(admin_rotation, "append_audit_event", new=AsyncMock()),
    ):
        resp = client.post(_ROTATE_KEY_URL, json={"new_fernet_key": _STANDARD_KEY})

    assert resp.status_code == 202, resp.text
    assert background.call_args.kwargs["new_key"] == _URLSAFE_KEY


def test_rotate_key_canonicalises_a_standard_base64_old_key(client: TestClient) -> None:
    from farna.api.routes import admin_rotation

    background = AsyncMock()
    with (
        patch.object(admin_rotation, "_run_rotation_background", new=background),
        patch.object(admin_rotation, "append_audit_event", new=AsyncMock()),
    ):
        resp = client.post(_ROTATE_KEY_URL, json={"new_fernet_key": _VALID_KEY, "old_fernet_key": _STANDARD_KEY})

    assert resp.status_code == 202, resp.text
    assert background.call_args.kwargs["old_key"] == _URLSAFE_KEY


def test_rotate_key_rejects_an_unconstructable_key_synchronously(client: TestClient) -> None:
    from farna.api.routes import admin_rotation

    background = AsyncMock()
    with (
        patch.object(admin_rotation, "_run_rotation_background", new=background),
        patch.object(admin_rotation, "append_audit_event", new=AsyncMock()),
    ):
        resp = client.post(_ROTATE_KEY_URL, json={"new_fernet_key": "a" * 32})

    assert resp.status_code == 422, resp.text
    background.assert_not_called()


_ROTATION_STATUS_URL = "/api/v1/admin/rotation/status"


def _org_admin_principal(*, key_grants: frozenset[str] | None = None) -> AuthenticatedPrincipal:
    return AuthenticatedPrincipal(
        username="org-admin",
        organisation_id=_ORG_ID,
        account_id=_USER_ID,
        org_role="admin",
        is_system_admin=False,
        key_grants=key_grants,
    )


@pytest.mark.parametrize(
    ("method", "url", "body"),
    [
        ("POST", _ROTATE_KEY_URL, {"new_fernet_key": _VALID_KEY}),
        ("GET", _ROTATION_STATUS_URL, None),
    ],
    ids=["rotate-key", "rotation-status"],
)
def test_non_system_admin_cannot_access_rotation_endpoints(
    client: TestClient,
    method: str,
    url: str,
    body: dict[str, str] | None,
) -> None:
    """Route-level proof: an org admin (not is_system_admin) is denied both routes."""
    app.dependency_overrides[get_current_user] = lambda: _org_admin_principal()
    resp = client.request(method, url, json=body)
    assert resp.status_code == 403, resp.text
    assert resp.json()["detail"] == "Permission 'admin.rotation.manage' requires system admin role"


@pytest.mark.parametrize(
    ("method", "url", "body"),
    [
        ("POST", _ROTATE_KEY_URL, {"new_fernet_key": _VALID_KEY}),
        ("GET", _ROTATION_STATUS_URL, None),
    ],
    ids=["rotate-key", "rotation-status"],
)
def test_old_broad_permission_does_not_grant_rotation_access(
    client: TestClient,
    method: str,
    url: str,
    body: dict[str, str] | None,
) -> None:
    """The broad old key does not authorize rotation; the response names the new key."""
    app.dependency_overrides[get_current_user] = lambda: _org_admin_principal(
        key_grants=frozenset({"system.config.manage"}),
    )
    resp = client.request(method, url, json=body)
    assert resp.status_code == 403, resp.text
    assert resp.json()["detail"] == "Permission 'admin.rotation.manage' requires system admin role"


def test_rotation_routes_declare_dedicated_system_permission() -> None:
    """Both rotation routes advertise admin.rotation.manage, not system.config.manage."""
    from tests.unit.api.route_introspection import get_all_apiroutes, get_permission_tag

    expected = {"POST": _ROTATE_KEY_URL, "GET": _ROTATION_STATUS_URL}
    routes = get_all_apiroutes(app)
    for method, path in expected.items():
        route = next(r for r in routes if r.path == path and method in (r.methods or set()))
        tag = get_permission_tag(route)
        assert tag is not None
        assert tag["permission"] == "admin.rotation.manage"
        assert tag["permission_kind"] == "system"
        assert tag["permission"] != "system.config.manage"
