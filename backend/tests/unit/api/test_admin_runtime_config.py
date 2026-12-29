"""Unit tests for admin runtime-config route handler."""

import uuid
from collections.abc import Generator
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest
from fastapi.testclient import TestClient

from farna.api.dependencies import _get_engine, get_db_session, get_plan_context
from farna.api.main import app
from farna.api.middleware.sensitive_mask import SENSITIVE_VALUE_MASK, is_sensitive_env_key
from farna.auth.dependencies import get_current_user
from farna.auth.jwt import AuthenticatedPrincipal
from farna.core.runtime_config.store import get_runtime_config_store
from farna.settings import Settings, get_settings
from tests.unit.api.mock_session import configure_mock_session, make_empty_execute_result

_ORG_ID = "00000000-0000-0000-0000-000000000001"


def _make_settings() -> Settings:
    return Settings(
        database_url="postgresql+asyncpg://localhost/test",
        secret_key="a" * 32,
        fernet_key="AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA=",
        admin_password="testpass",
    )


@pytest.fixture(autouse=True)
def _purge_store() -> Generator[None, None, None]:
    import logging

    import farna.core.runtime_config.key_bridge as key_bridge
    import farna.core.runtime_config.store as store_mod

    store_mod._store = None
    key_bridge._BOOT_LOG_LEVEL = None
    root_level = logging.getLogger().level
    yield
    store_mod._store = None
    key_bridge._BOOT_LOG_LEVEL = None
    logging.getLogger().setLevel(root_level)


class _MockAsyncSession:
    """Minimal mock session that supports async with begin() and await execute()."""

    def __init__(self) -> None:
        self.begin = MagicMock(return_value=self._begin_cm())
        self.execute = AsyncMock()
        self.scalars = MagicMock()
        self.first = MagicMock()

    class _BeginContextManager:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *args: object) -> None:
            pass

    def _begin_cm(self):
        return self._BeginContextManager()


def _make_session() -> AsyncMock:
    session = configure_mock_session(AsyncMock(), allow_empty_execute=True)
    session.execute = AsyncMock(return_value=make_empty_execute_result())
    return session


@pytest.fixture
def admin_client() -> Generator[TestClient, None, None]:
    mock_session = _make_session()

    async def override_session():
        yield mock_session

    async def override_plan_context():
        return MagicMock()

    app.dependency_overrides[get_settings] = _make_settings
    app.dependency_overrides[get_db_session] = override_session
    app.dependency_overrides[_get_engine] = lambda: MagicMock()
    app.dependency_overrides[get_current_user] = lambda: AuthenticatedPrincipal(
        username="admin",
        organisation_id=_ORG_ID,
        account_id="u1",
        org_role="admin",
        is_system_admin=True,
    )
    app.dependency_overrides[get_plan_context] = override_plan_context
    yield TestClient(app)
    app.dependency_overrides.clear()


@pytest.fixture
def admin_client_with_session() -> Generator[tuple[TestClient, AsyncMock], None, None]:
    """Admin client exposing its mocked DB session for durable-override assertions."""
    mock_session = _make_session()

    async def override_session():
        yield mock_session

    async def override_plan_context():
        return MagicMock()

    app.dependency_overrides[get_settings] = _make_settings
    app.dependency_overrides[get_db_session] = override_session
    app.dependency_overrides[_get_engine] = lambda: MagicMock()
    app.dependency_overrides[get_current_user] = lambda: AuthenticatedPrincipal(
        username="admin",
        organisation_id=uuid.UUID("00000000-0000-0000-0000-000000000001"),
        account_id=uuid.UUID("00000000-0000-0000-0000-000000000009"),
        org_role="admin",
        is_system_admin=True,
    )
    app.dependency_overrides[get_plan_context] = override_plan_context
    yield TestClient(app), mock_session
    app.dependency_overrides.clear()


@pytest.fixture
def viewer_client() -> Generator[TestClient, None, None]:
    mock_session = _make_session()

    async def override_session():
        yield mock_session

    async def override_plan_context():
        return MagicMock()

    app.dependency_overrides[get_settings] = _make_settings
    app.dependency_overrides[get_db_session] = override_session
    app.dependency_overrides[_get_engine] = lambda: MagicMock()
    app.dependency_overrides[get_current_user] = lambda: AuthenticatedPrincipal(username="viewer", organisation_id=_ORG_ID, account_id="u2", org_role="viewer")
    app.dependency_overrides[get_plan_context] = override_plan_context
    yield TestClient(app)
    app.dependency_overrides.clear()


@pytest.fixture
def unauth_client() -> Generator[TestClient, None, None]:
    app.dependency_overrides[get_settings] = _make_settings
    yield TestClient(app)
    app.dependency_overrides.clear()


class TestIsSensitiveEnvKey:
    def test_database_url_is_sensitive(self) -> None:
        assert is_sensitive_env_key("DATABASE_URL") is True

    def test_secret_key_is_sensitive(self) -> None:
        assert is_sensitive_env_key("SECRET_KEY") is True

    def test_modulo_users_is_sensitive(self) -> None:
        assert is_sensitive_env_key("FARNA_CONTROL_USERS") is True

    def test_fernet_key_is_sensitive(self) -> None:
        assert is_sensitive_env_key("FERNET_KEY") is True

    def test_modulo_admin_password_is_sensitive(self) -> None:
        assert is_sensitive_env_key("FARNA_CONTROL_ADMIN_PASSWORD") is True

    def test_non_sensitive_key(self) -> None:
        assert is_sensitive_env_key("FARNA_CONTROL_LOG_LEVEL") is False

    def test_encryption_pattern(self) -> None:
        assert is_sensitive_env_key("MY_ENCRYPTION_KEY") is True

    def test_signing_pattern(self) -> None:
        assert is_sensitive_env_key("SIGNING_SECRET") is True

    def test_private_pattern(self) -> None:
        assert is_sensitive_env_key("PRIVATE_KEY") is True


class TestRuntimeConfigRoute:
    def test_get_returns_200_for_admin(self, admin_client: TestClient) -> None:
        resp = admin_client.get("/api/v1/admin/runtime-config")
        assert resp.status_code == 200
        data = resp.json()
        assert "items" in data
        assert "has_drift" in data
        assert isinstance(data["has_drift"], bool)

    def test_get_returns_403_for_viewer(self, viewer_client: TestClient) -> None:
        resp = viewer_client.get("/api/v1/admin/runtime-config")
        assert resp.status_code == 403

    def test_get_returns_401_for_unauth(self, unauth_client: TestClient) -> None:
        resp = unauth_client.get("/api/v1/admin/runtime-config")
        assert resp.status_code == 401

    def test_masks_sensitive_values(self, admin_client: TestClient) -> None:
        resp = admin_client.get("/api/v1/admin/runtime-config")
        assert resp.status_code == 200
        data = resp.json()
        items: list[dict[str, Any]] = data["items"]
        for item in items:
            key: str = item["key"]
            if key == "DATABASE_URL":
                for field in ("current_value", "default_value"):
                    val = item.get(field)
                    if val and isinstance(val, str):
                        assert val == SENSITIVE_VALUE_MASK or val.startswith("postgresql"), f"DATABASE_URL.{field} should be masked or have real value: {val}"

    def test_put_override_returns_200(self, admin_client: TestClient) -> None:
        resp = admin_client.put("/api/v1/admin/runtime-config", json={"overrides": {"FARNA_CONTROL_LOG_LEVEL": "DEBUG"}})
        assert resp.status_code == 200
        data = resp.json()
        assert "items" in data
        assert data["has_drift"] is False

    def test_put_unknown_key_returns_400(self, admin_client: TestClient) -> None:
        resp = admin_client.put("/api/v1/admin/runtime-config", json={"overrides": {"NONEXISTENT_KEY": "value"}})
        assert resp.status_code == 400

    def test_put_boot_only_key_returns_400_with_reason(self, admin_client: TestClient) -> None:
        """FAR-1135: overriding a boot-only key must be rejected, not silently accepted."""
        resp = admin_client.put("/api/v1/admin/runtime-config", json={"overrides": {"DATABASE_URL": "postgres://x"}})
        assert resp.status_code == 400
        body = resp.json()
        assert "DATABASE_URL" in body["detail"]
        assert "cannot be overridden at runtime" in body["detail"]
        # Nothing was stored.
        store = get_runtime_config_store()
        assert store.get_override("DATABASE_URL") is None

    def test_put_debug_key_returns_400_security(self, admin_client: TestClient) -> None:
        resp = admin_client.put("/api/v1/admin/runtime-config", json={"overrides": {"DEBUG": "true"}})
        assert resp.status_code == 400
        assert "security-sensitive" in resp.json()["detail"]

    def test_put_invalid_log_level_returns_400(self, admin_client: TestClient) -> None:
        """A value the consumer would ignore must be rejected up front."""
        resp = admin_client.put("/api/v1/admin/runtime-config", json={"overrides": {"FARNA_CONTROL_LOG_LEVEL": "NOTALEVEL"}})
        assert resp.status_code == 400
        assert "Invalid log level" in resp.json()["detail"]

    def test_put_non_integer_concurrency_returns_400(self, admin_client: TestClient) -> None:
        resp = admin_client.put("/api/v1/admin/runtime-config", json={"overrides": {"FARNA_CONTROL_MAX_LOCAL_CONCURRENCY": "lots"}})
        assert resp.status_code == 400
        assert "must be an integer" in resp.json()["detail"]

    def test_put_non_positive_concurrency_returns_400(self, admin_client: TestClient) -> None:
        for value in ("0", "-1"):
            resp = admin_client.put("/api/v1/admin/runtime-config", json={"overrides": {"FARNA_CONTROL_MAX_LOCAL_CONCURRENCY": value}})
            assert resp.status_code == 400, value
            assert "at least 1" in resp.json()["detail"]

    def test_put_positive_concurrency_returns_200(self, admin_client: TestClient) -> None:
        resp = admin_client.put("/api/v1/admin/runtime-config", json={"overrides": {"FARNA_CONTROL_MAX_LOCAL_CONCURRENCY": "5"}})
        assert resp.status_code == 200

    def test_put_strong_scim_token_override_returns_200(self, admin_client: TestClient) -> None:
        """FAR-3661 (AC11 point 5): a strong token rotation is accepted at runtime."""
        rotated = "scim-rotated-7d41c9a2f0b84e63a15c7d90e2b64f18"
        resp = admin_client.put("/api/v1/admin/runtime-config", json={"overrides": {"FARNA_CONTROL_SCIM_TOKEN": rotated}})
        assert resp.status_code == 200, resp.text
        assert get_runtime_config_store().get_override("FARNA_CONTROL_SCIM_TOKEN") == rotated

    def test_put_strong_scim_token_persists_encrypted_durable_row(
        self,
        admin_client_with_session: tuple[TestClient, AsyncMock],
    ) -> None:
        """FAR-3661: the rotation is written encrypted to the deployment-wide store."""
        client, session = admin_client_with_session
        rotated = "scim-rotated-7d41c9a2f0b84e63a15c7d90e2b64f18"
        resp = client.put("/api/v1/admin/runtime-config", json={"overrides": {"FARNA_CONTROL_SCIM_TOKEN": rotated}})
        assert resp.status_code == 200, resp.text
        assert get_runtime_config_store().get_override("FARNA_CONTROL_SCIM_TOKEN") == rotated
        inserts = [call.args[0] for call in session.execute.call_args_list if "INSERT INTO system_config" in str(call.args[0])]
        assert inserts, "the SCIM rotation must be persisted to system_config"
        compiled = [str(statement.compile().params) for statement in inserts]
        assert all(rotated not in params for params in compiled), "the persisted payload must never contain the plaintext token"

    def test_put_clear_scim_token_clears_the_durable_override(
        self,
        admin_client_with_session: tuple[TestClient, AsyncMock],
    ) -> None:
        client, session = admin_client_with_session
        assert get_runtime_config_store().get_override("FARNA_CONTROL_SCIM_TOKEN") is None
        store = get_runtime_config_store()
        store.set_override("FARNA_CONTROL_SCIM_TOKEN", "pre-cleared-token")
        resp = client.put("/api/v1/admin/runtime-config", json={"clear": ["FARNA_CONTROL_SCIM_TOKEN"]})
        assert resp.status_code == 200, resp.text
        assert store.get_override("FARNA_CONTROL_SCIM_TOKEN") is None
        assert session.execute.await_count >= 1

    def test_put_scim_token_persistence_failure_returns_500_without_rotating(
        self,
        admin_client_with_session: tuple[TestClient, AsyncMock],
    ) -> None:
        from sqlalchemy.exc import SQLAlchemyError

        client, session = admin_client_with_session
        session.execute = AsyncMock(side_effect=SQLAlchemyError("db down"))
        rotated = "scim-rotated-7d41c9a2f0b84e63a15c7d90e2b64f18"
        resp = client.put("/api/v1/admin/runtime-config", json={"overrides": {"FARNA_CONTROL_SCIM_TOKEN": rotated}})
        assert resp.status_code == 500
        assert get_runtime_config_store().get_override("FARNA_CONTROL_SCIM_TOKEN") is None

    def test_get_returns_200_when_durable_hydration_hits_a_database_error(
        self,
        admin_client_with_session: tuple[TestClient, AsyncMock],
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        from sqlalchemy.exc import OperationalError

        client, session = admin_client_with_session
        session.execute = AsyncMock(side_effect=OperationalError("stmt", {}, Exception("db down")))
        with caplog.at_level("WARNING", logger="farna.api.routes.admin_runtime_config"):
            resp = client.get("/api/v1/admin/runtime-config")
        assert resp.status_code == 200
        assert "items" in resp.json()
        assert any("Runtime config durable override hydration failed" in record.getMessage() for record in caplog.records)

    @pytest.mark.parametrize("weak", ["short", "z" * 40, "abcdefghijklmnopqrstuvwxyz012345"])
    def test_put_weak_scim_token_override_returns_400(self, admin_client: TestClient, weak: str) -> None:
        resp = admin_client.put("/api/v1/admin/runtime-config", json={"overrides": {"FARNA_CONTROL_SCIM_TOKEN": weak}})
        assert resp.status_code == 400, resp.text
        assert "Invalid SCIM token" in resp.json()["detail"]
        assert weak not in resp.json()["detail"]
        assert get_runtime_config_store().get_override("FARNA_CONTROL_SCIM_TOKEN") is None

    def test_put_hot_key_runs_apply_hook(self, admin_client: TestClient) -> None:
        """FARNA_CONTROL_LOG_LEVEL override is applied to the root logger immediately."""
        import logging

        resp = admin_client.put("/api/v1/admin/runtime-config", json={"overrides": {"FARNA_CONTROL_LOG_LEVEL": "ERROR"}})
        assert resp.status_code == 200
        assert logging.getLogger().level == logging.ERROR

    def test_put_hot_key_hook_failure_does_not_500(self, admin_client: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
        """FAR-1135: the override is committed before the hook runs — a hook
        failure must be logged, not rolled into a 500 (commit-then-error)."""
        import farna.api.routes.admin_runtime_config as route_mod

        def _explode() -> None:
            raise RuntimeError("hook blew up")

        monkeypatch.setitem(route_mod.APPLY_HOOKS, "FARNA_CONTROL_LOG_LEVEL", _explode)
        resp = admin_client.put("/api/v1/admin/runtime-config", json={"overrides": {"FARNA_CONTROL_LOG_LEVEL": "ERROR"}})
        assert resp.status_code == 200
        assert get_runtime_config_store().get_override("FARNA_CONTROL_LOG_LEVEL") == "ERROR"

    def test_put_clear_boot_only_key_is_allowed(self, admin_client: TestClient) -> None:
        """Clearing (never setting) stays allowed for every known key."""
        resp = admin_client.put("/api/v1/admin/runtime-config", json={"clear": ["DATABASE_URL"]})
        assert resp.status_code == 200

    def test_put_clear_returns_200(self, admin_client: TestClient) -> None:
        store = get_runtime_config_store()
        store.set_override("FARNA_CONTROL_LOG_LEVEL", "DEBUG")
        resp = admin_client.put("/api/v1/admin/runtime-config", json={"clear": ["FARNA_CONTROL_LOG_LEVEL"]})
        assert resp.status_code == 200

    def test_put_invalid_overrides_type_returns_400(self, admin_client: TestClient) -> None:
        resp = admin_client.put("/api/v1/admin/runtime-config", json={"overrides": "not-a-dict"})
        assert resp.status_code == 400

    def test_put_invalid_clear_type_returns_400(self, admin_client: TestClient) -> None:
        resp = admin_client.put("/api/v1/admin/runtime-config", json={"clear": "not-a-list"})
        assert resp.status_code == 400

    def test_post_reload_returns_200(self, admin_client: TestClient) -> None:
        resp = admin_client.post("/api/v1/admin/runtime-config/reload")
        assert resp.status_code == 200

    def test_post_reload_returns_items(self, admin_client: TestClient) -> None:
        resp = admin_client.post("/api/v1/admin/runtime-config/reload")
        data = resp.json()
        assert "items" in data

    def test_sensitive_keys_are_masked_in_response(self, admin_client: TestClient) -> None:
        resp = admin_client.get("/api/v1/admin/runtime-config")
        data = resp.json()
        items: list[dict[str, Any]] = data["items"]
        sensitive = {
            "SECRET_KEY",
            "FERNET_KEY",
            "FERNET_KEY_OLD",
            "FARNA_CONTROL_USERS",
            "FARNA_CONTROL_ADMIN_PASSWORD",
            "VAULT_TOKEN",
            "AWS_SECRET_ACCESS_KEY",
            "FARNA_CONTROL_SCIM_TOKEN",
            "FARNA_CONTROL_RATELIMIT_BYPASS_TOKEN",
            "FARNA_CONTROL_E2B_API_KEY",
            "FARNA_CONTROL_LICENSE_KEY",
            "FARNA_CONTROL_SAML_SP_PRIVATE_KEY",
            "DATABASE_URL",
            "OPENBAO_TOKEN",
            "OPENBAO_SECRET_ID",
        }
        for item in items:
            key = item["key"]
            val = item.get("current_value")
            if val and isinstance(val, str) and key in sensitive:
                assert val == SENSITIVE_VALUE_MASK, f"{key} should be masked, got {val}"

    def test_openbao_keys_registered_with_expected_defaults(self, admin_client: TestClient) -> None:
        resp = admin_client.get("/api/v1/admin/runtime-config")
        assert resp.status_code == 200
        items = {item["key"]: item for item in resp.json()["items"]}
        openbao_keys = {
            "OPENBAO_ADDR",
            "OPENBAO_TOKEN",
            "OPENBAO_ROLE_ID",
            "OPENBAO_SECRET_ID",
            "OPENBAO_MOUNT_POINT",
            "OPENBAO_PATH_PREFIX",
            "OPENBAO_NAMESPACE",
        }
        missing = openbao_keys - items.keys()
        assert not missing, f"OpenBao runtime-config keys missing: {sorted(missing)}"
        assert items["OPENBAO_MOUNT_POINT"]["default_value"] == "secret"
        assert items["OPENBAO_PATH_PREFIX"]["default_value"] == "farna-control/secrets"

    def test_openbao_secrets_are_masked_like_vault(
        self,
        admin_client: TestClient,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        monkeypatch.setenv("VAULT_TOKEN", "vault-token")
        monkeypatch.setenv("OPENBAO_TOKEN", "openbao-token")
        monkeypatch.setenv("OPENBAO_SECRET_ID", "openbao-secret")
        monkeypatch.setenv("OPENBAO_ADDR", "http://openbao:8200")
        resp = admin_client.get("/api/v1/admin/runtime-config")
        assert resp.status_code == 200
        items = {item["key"]: item for item in resp.json()["items"]}
        assert items["VAULT_TOKEN"]["current_value"] == SENSITIVE_VALUE_MASK
        assert items["OPENBAO_TOKEN"]["current_value"] == SENSITIVE_VALUE_MASK
        assert items["OPENBAO_SECRET_ID"]["current_value"] == SENSITIVE_VALUE_MASK
        assert items["OPENBAO_ADDR"]["current_value"] == "http://openbao:8200"

    @pytest.mark.parametrize(
        "key",
        [
            "OPENBAO_ADDR",
            "OPENBAO_TOKEN",
            "OPENBAO_ROLE_ID",
            "OPENBAO_SECRET_ID",
            "OPENBAO_MOUNT_POINT",
            "OPENBAO_PATH_PREFIX",
            "OPENBAO_NAMESPACE",
        ],
    )
    def test_put_openbao_key_returns_400_boot_only(self, admin_client: TestClient, key: str) -> None:
        resp = admin_client.put("/api/v1/admin/runtime-config", json={"overrides": {key: "value"}})
        assert resp.status_code == 400
        assert "cannot be overridden at runtime" in resp.json()["detail"]
