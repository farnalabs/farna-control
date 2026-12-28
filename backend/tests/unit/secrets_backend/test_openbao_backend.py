"""Unit tests for OpenBaoSecretsBackend.

The hvac client is fully mocked, so these tests run without a live OpenBao
instance or the optional *hvac* package. Organisation scoping is exercised
through the same RLS/session seam the Fernet backend uses.
"""

from __future__ import annotations

import asyncio
import uuid
from typing import Any, cast
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from farna.core.secrets_backend.openbao import OpenBaoSecretsBackend
from farna.db.rls import _TENANT_KEY

_ORG_A = uuid.UUID(int=1)
_ORG_B = uuid.UUID(int=2)


@pytest.fixture
def openbao_env(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("OPENBAO_ADDR", "http://openbao:8200")
    monkeypatch.setenv("OPENBAO_TOKEN", "test-token")


@pytest.fixture
def mock_hvac() -> Any:
    with (
        patch("farna.core.secrets_backend.openbao._MODULE_AVAILABLE", True),
        patch("farna.core.secrets_backend.openbao._hvac") as mh,
    ):
        mh.exceptions.InvalidPath = type("InvalidPath", (Exception,), {})
        mh.exceptions.Forbidden = type("Forbidden", (Exception,), {})
        mh.exceptions.VaultError = type("VaultError", (Exception,), {})
        yield mh


def _make_session(
    org_id: uuid.UUID | str | None = _ORG_A,
    *,
    info: Any = None,
    dialect_name: str = "sqlite",
) -> MagicMock:
    """Mock async session whose current_setting query returns *org_id*."""
    session = MagicMock()
    session.info = {} if info is None else info
    bind = MagicMock()
    bind.dialect.name = dialect_name
    session.get_bind = MagicMock(return_value=bind)

    async def mock_execute(stmt: Any, *args: Any, **kwargs: Any) -> Any:
        result = MagicMock()
        if "current_setting" in str(stmt):
            result.scalar.return_value = str(org_id) if org_id is not None else None
        return result

    session.execute = AsyncMock(side_effect=mock_execute)
    return session


def _make_backend(session: Any = None) -> OpenBaoSecretsBackend:
    backend = OpenBaoSecretsBackend(session=session if session is not None else _make_session())
    backend._client = MagicMock()
    return backend


async def _invoke_operation(backend: OpenBaoSecretsBackend, operation: str, key: str) -> None:
    if operation == "set_secret":
        await backend.set_secret(key, "value")
    else:
        await getattr(backend, operation)(key)


_CLIENT_METHODS: dict[str, str] = {
    "get_secret": "read_secret_version",
    "set_secret": "create_or_update_secret",
    "delete_secret": "delete_metadata_and_all_versions",
}


def _client_method(backend: OpenBaoSecretsBackend, operation: str) -> MagicMock:
    method: MagicMock = getattr(backend._client.secrets.kv.v2, _CLIENT_METHODS[operation])
    return method


def _failure_exception(failure: str, mock_hvac: MagicMock) -> BaseException:
    if failure == "timeout":
        return TimeoutError("timed out")
    if failure == "network":
        return ConnectionError("connection refused")
    if failure == "vault-error":
        return cast(BaseException, mock_hvac.exceptions.VaultError("bad request"))
    if failure.startswith("rate-limited-"):
        rate_limit_error = mock_hvac.exceptions.VaultError("rate limited")
        rate_limit_error.status_code = int(failure.rsplit("-", 1)[1])
        return cast(BaseException, rate_limit_error)
    if failure == "cancelled":
        return asyncio.CancelledError()
    raise AssertionError(f"unknown failure kind: {failure}")


class TestOpenBaoConstructionAndAuth:
    def test_missing_addr_raises_value_error(self, monkeypatch: pytest.MonkeyPatch, mock_hvac: MagicMock) -> None:
        monkeypatch.delenv("OPENBAO_ADDR", raising=False)
        monkeypatch.delenv("OPENBAO_TOKEN", raising=False)
        with pytest.raises(ValueError, match="OPENBAO_ADDR is not set"):
            OpenBaoSecretsBackend()

    def test_constructor_raises_without_hvac(self, openbao_env: None) -> None:
        with (
            patch("farna.core.secrets_backend.openbao._MODULE_AVAILABLE", False),
            pytest.raises(RuntimeError, match="hvac"),
        ):
            OpenBaoSecretsBackend()

    async def test_ensure_client_raises_without_hvac(self, openbao_env: None, mock_hvac: MagicMock) -> None:
        backend = OpenBaoSecretsBackend()
        with (
            patch("farna.core.secrets_backend.openbao._MODULE_AVAILABLE", False),
            pytest.raises(RuntimeError, match="hvac"),
        ):
            await backend._ensure_client()

    async def test_ensure_client_uses_token(self, openbao_env: None, mock_hvac: MagicMock) -> None:
        backend = OpenBaoSecretsBackend()
        mock_client = mock_hvac.Client.return_value

        client = await backend._ensure_client()

        assert client is mock_client
        mock_hvac.Client.assert_called_once_with(url="http://openbao:8200")
        assert mock_client.token == "test-token"
        mock_client.auth.approle.login.assert_not_called()

    async def test_ensure_client_uses_namespace(
        self,
        monkeypatch: pytest.MonkeyPatch,
        openbao_env: None,
        mock_hvac: MagicMock,
    ) -> None:
        monkeypatch.setenv("OPENBAO_NAMESPACE", "team-a")
        backend = OpenBaoSecretsBackend()

        await backend._ensure_client()

        mock_hvac.Client.assert_called_once_with(url="http://openbao:8200", namespace="team-a")

    async def test_ensure_client_uses_approle_login(
        self,
        monkeypatch: pytest.MonkeyPatch,
        openbao_env: None,
        mock_hvac: MagicMock,
    ) -> None:
        monkeypatch.delenv("OPENBAO_TOKEN", raising=False)
        monkeypatch.setenv("OPENBAO_ROLE_ID", "role-id")
        monkeypatch.setenv("OPENBAO_SECRET_ID", "secret-id")
        backend = OpenBaoSecretsBackend()
        mock_client = mock_hvac.Client.return_value

        client = await backend._ensure_client()

        assert client is mock_client
        mock_client.auth.approle.login.assert_called_once_with(
            role_id="role-id",
            secret_id="secret-id",
        )

    async def test_ensure_client_missing_credentials_raises(
        self,
        monkeypatch: pytest.MonkeyPatch,
        openbao_env: None,
        mock_hvac: MagicMock,
    ) -> None:
        monkeypatch.delenv("OPENBAO_TOKEN", raising=False)
        monkeypatch.delenv("OPENBAO_ROLE_ID", raising=False)
        monkeypatch.delenv("OPENBAO_SECRET_ID", raising=False)
        backend = OpenBaoSecretsBackend()

        with pytest.raises(RuntimeError, match="failed to authenticate to OpenBao"):
            await backend._ensure_client()

    async def test_ensure_client_incomplete_approle_raises(
        self,
        monkeypatch: pytest.MonkeyPatch,
        openbao_env: None,
        mock_hvac: MagicMock,
    ) -> None:
        monkeypatch.delenv("OPENBAO_TOKEN", raising=False)
        monkeypatch.setenv("OPENBAO_ROLE_ID", "role-id")
        monkeypatch.delenv("OPENBAO_SECRET_ID", raising=False)
        backend = OpenBaoSecretsBackend()

        with pytest.raises(RuntimeError, match="failed to authenticate to OpenBao"):
            await backend._ensure_client()

    async def test_ensure_client_auth_failure_raises_runtime_error(
        self,
        monkeypatch: pytest.MonkeyPatch,
        openbao_env: None,
        mock_hvac: MagicMock,
    ) -> None:
        monkeypatch.delenv("OPENBAO_TOKEN", raising=False)
        monkeypatch.setenv("OPENBAO_ROLE_ID", "role-id")
        monkeypatch.setenv("OPENBAO_SECRET_ID", "secret-id")
        backend = OpenBaoSecretsBackend()

        def login(**kwargs: Any) -> None:
            raise mock_hvac.exceptions.VaultError("invalid credentials")

        mock_hvac.Client.return_value.auth.approle.login = login

        with pytest.raises(RuntimeError, match="failed to authenticate to OpenBao"):
            await backend._ensure_client()

    async def test_ensure_client_auth_cancelled_propagates(
        self,
        monkeypatch: pytest.MonkeyPatch,
        openbao_env: None,
        mock_hvac: MagicMock,
    ) -> None:
        monkeypatch.delenv("OPENBAO_TOKEN", raising=False)
        monkeypatch.setenv("OPENBAO_ROLE_ID", "role-id")
        monkeypatch.setenv("OPENBAO_SECRET_ID", "secret-id")
        backend = OpenBaoSecretsBackend()

        def login(**kwargs: Any) -> None:
            raise asyncio.CancelledError

        mock_hvac.Client.return_value.auth.approle.login = login

        with pytest.raises(asyncio.CancelledError):
            await backend._ensure_client()

    async def test_ensure_client_caches_client(self, openbao_env: None, mock_hvac: MagicMock) -> None:
        backend = OpenBaoSecretsBackend()

        first = await backend._ensure_client()
        second = await backend._ensure_client()

        assert first is second
        mock_hvac.Client.assert_called_once_with(url="http://openbao:8200")

    async def test_ensure_client_rechecks_after_acquiring_lock(self, openbao_env: None, mock_hvac: MagicMock) -> None:
        """A client built while waiting on the lock is reused, not replaced."""
        backend = OpenBaoSecretsBackend()
        sentinel = object()
        backend_ref = backend

        class _SettingLock:
            async def __aenter__(self) -> None:
                backend_ref._client = sentinel

            async def __aexit__(self, *args: object) -> None:
                return None

        backend._client_lock = _SettingLock()  # type: ignore[assignment]

        client = await backend._ensure_client()

        assert client is sentinel
        mock_hvac.Client.assert_not_called()


class TestOpenBaoOrgContext:
    @pytest.mark.parametrize("operation", ["get_secret", "set_secret", "delete_secret"])
    async def test_operations_fail_without_session(self, openbao_env: None, mock_hvac: MagicMock, operation: str) -> None:
        backend = OpenBaoSecretsBackend(session=None)
        backend._client = MagicMock()

        with pytest.raises(RuntimeError, match="no DB session"):
            await _invoke_operation(backend, operation, "my-key")

    @pytest.mark.parametrize("operation", ["get_secret", "set_secret", "delete_secret"])
    async def test_operations_fail_without_org_context(
        self,
        openbao_env: None,
        mock_hvac: MagicMock,
        operation: str,
    ) -> None:
        backend = _make_backend(session=_make_session(org_id=None))

        with pytest.raises(RuntimeError, match="RLS organisation context not set"):
            await _invoke_operation(backend, operation, "my-key")

        getattr(backend._client.secrets.kv.v2, _CLIENT_METHODS[operation]).assert_not_called()

    async def test_generic_backend_reads_org_from_session_info(self, openbao_env: None, mock_hvac: MagicMock) -> None:
        session = _make_session(org_id=None, info={_TENANT_KEY: str(_ORG_A)})
        backend = _make_backend(session=session)
        backend._client.secrets.kv.v2.read_secret_version.return_value = {"data": {"data": {"value": "my-value"}}}

        value = await backend.get_secret("my-key")

        assert value == "my-value"
        backend._client.secrets.kv.v2.read_secret_version.assert_called_once_with(
            path=f"farna-control/secrets/{_ORG_A}/my-key",
            mount_point="secret",
        )

    async def test_postgres_without_guc_fails_closed_despite_foreign_session_info(
        self,
        openbao_env: None,
        mock_hvac: MagicMock,
    ) -> None:
        """Postgres RLS reads only the GUC; a populated session.info must never shadow it."""
        session = _make_session(org_id=None, info={_TENANT_KEY: str(_ORG_B)}, dialect_name="postgresql")
        backend = _make_backend(session=session)

        with pytest.raises(RuntimeError, match="RLS organisation context not set"):
            await backend.get_secret("my-key")

        backend._client.secrets.kv.v2.read_secret_version.assert_not_called()

    async def test_postgres_guc_takes_precedence_over_session_info(self, openbao_env: None, mock_hvac: MagicMock) -> None:
        session = _make_session(org_id=_ORG_A, info={_TENANT_KEY: str(_ORG_B)}, dialect_name="postgresql")
        backend = _make_backend(session=session)
        backend._client.secrets.kv.v2.read_secret_version.return_value = {"data": {"data": {"value": "my-value"}}}

        value = await backend.get_secret("my-key")

        assert value == "my-value"
        backend._client.secrets.kv.v2.read_secret_version.assert_called_once_with(
            path=f"farna-control/secrets/{_ORG_A}/my-key",
            mount_point="secret",
        )

    async def test_invalid_org_id_raises_runtime_error(self, openbao_env: None, mock_hvac: MagicMock) -> None:
        backend = _make_backend(session=_make_session(org_id="not-a-uuid"))

        with pytest.raises(RuntimeError, match="RLS organisation context not set"):
            await backend.get_secret("my-key")

    async def test_non_dict_session_info_fails_closed(self, openbao_env: None, mock_hvac: MagicMock) -> None:
        backend = _make_backend(session=_make_session(org_id=None, info=["not-a-dict"]))

        with pytest.raises(RuntimeError, match="RLS organisation context not set"):
            await backend.get_secret("my-key")

    async def test_set_session_replaces_org_context(self, openbao_env: None, mock_hvac: MagicMock) -> None:
        session_a = _make_session(_ORG_A)
        session_b = _make_session(_ORG_B)
        backend = _make_backend(session=session_a)
        backend._client.secrets.kv.v2.read_secret_version.return_value = {"data": {"data": {"value": "v"}}}

        await backend.get_secret("my-key")
        backend.set_session(session_b)
        await backend.get_secret("my-key")

        paths = [call.kwargs["path"] for call in backend._client.secrets.kv.v2.read_secret_version.call_args_list]
        assert paths == [f"farna-control/secrets/{_ORG_A}/my-key", f"farna-control/secrets/{_ORG_B}/my-key"]


class TestOpenBaoOperations:
    @pytest.mark.parametrize("operation", ["get_secret", "set_secret", "delete_secret"])
    async def test_empty_key_raises_value_error(self, openbao_env: None, mock_hvac: MagicMock, operation: str) -> None:
        backend = _make_backend()

        with pytest.raises(ValueError, match="non-empty"):
            await _invoke_operation(backend, operation, "")

    @pytest.mark.parametrize("operation", ["get_secret", "set_secret", "delete_secret"])
    @pytest.mark.parametrize(
        "key",
        [
            pytest.param("../../etc/passwd", id="dot-dot-prefix"),
            pytest.param("key/../subkey", id="dot-dot-embedded"),
            pytest.param("..", id="dot-dot-only"),
            pytest.param("/absolute/path", id="leading-slash"),
        ],
    )
    async def test_operations_reject_unsafe_paths(
        self,
        openbao_env: None,
        mock_hvac: MagicMock,
        operation: str,
        key: str,
    ) -> None:
        backend = _make_backend()

        with pytest.raises(ValueError, match="invalid secret key"):
            await _invoke_operation(backend, operation, key)

        _client_method(backend, operation).assert_not_called()

    async def test_get_secret_reads_org_scoped_path(self, openbao_env: None, mock_hvac: MagicMock) -> None:
        backend = _make_backend()
        backend._client.secrets.kv.v2.read_secret_version.return_value = {"data": {"data": {"value": "my-value"}}}

        value = await backend.get_secret("my-key")

        assert value == "my-value"
        backend._client.secrets.kv.v2.read_secret_version.assert_called_once_with(
            path=f"farna-control/secrets/{_ORG_A}/my-key",
            mount_point="secret",
        )

    async def test_get_secret_unknown_key_raises_key_error(self, openbao_env: None, mock_hvac: MagicMock) -> None:
        backend = _make_backend()
        backend._client.secrets.kv.v2.read_secret_version.side_effect = mock_hvac.exceptions.InvalidPath()

        with pytest.raises(KeyError):
            await backend.get_secret("unknown-key")

    async def test_get_secret_missing_value_raises_key_error(self, openbao_env: None, mock_hvac: MagicMock) -> None:
        backend = _make_backend()
        backend._client.secrets.kv.v2.read_secret_version.return_value = {"data": {"data": {}}}

        with pytest.raises(KeyError):
            await backend.get_secret("empty-key")

    async def test_get_secret_non_string_value_coerced(self, openbao_env: None, mock_hvac: MagicMock) -> None:
        backend = _make_backend()
        backend._client.secrets.kv.v2.read_secret_version.return_value = {"data": {"data": {"value": 123}}}

        value = await backend.get_secret("numeric-key")

        assert value == "123"

    async def test_get_secret_forbidden_raises_permission_error(self, openbao_env: None, mock_hvac: MagicMock) -> None:
        backend = _make_backend()
        backend._client.secrets.kv.v2.read_secret_version.side_effect = mock_hvac.exceptions.Forbidden()

        with pytest.raises(PermissionError, match="permission denied"):
            await backend.get_secret("restricted-key")

    async def test_set_secret_writes_org_scoped_path(self, openbao_env: None, mock_hvac: MagicMock) -> None:
        backend = _make_backend()

        await backend.set_secret("my-key", "my-value")

        backend._client.secrets.kv.v2.create_or_update_secret.assert_called_once_with(
            path=f"farna-control/secrets/{_ORG_A}/my-key",
            secret={"value": "my-value"},
            mount_point="secret",
        )

    async def test_delete_secret_removes_org_scoped_path(self, openbao_env: None, mock_hvac: MagicMock) -> None:
        backend = _make_backend()

        await backend.delete_secret("my-key")

        backend._client.secrets.kv.v2.delete_metadata_and_all_versions.assert_called_once_with(
            path=f"farna-control/secrets/{_ORG_A}/my-key",
            mount_point="secret",
        )

    async def test_delete_secret_noop_when_missing(self, openbao_env: None, mock_hvac: MagicMock) -> None:
        backend = _make_backend()
        backend._client.secrets.kv.v2.delete_metadata_and_all_versions.side_effect = mock_hvac.exceptions.InvalidPath()

        await backend.delete_secret("missing-key")

        backend._client.secrets.kv.v2.delete_metadata_and_all_versions.assert_called_once()

    async def test_delete_secret_forbidden_wraps_as_runtime_error(self, openbao_env: None, mock_hvac: MagicMock) -> None:
        backend = _make_backend()
        backend._client.secrets.kv.v2.delete_metadata_and_all_versions.side_effect = mock_hvac.exceptions.Forbidden()

        with pytest.raises(RuntimeError, match="unexpected error deleting secret"):
            await backend.delete_secret("my-key")

    async def test_custom_mount_point_and_path_prefix_from_env(
        self,
        monkeypatch: pytest.MonkeyPatch,
        openbao_env: None,
        mock_hvac: MagicMock,
    ) -> None:
        monkeypatch.setenv("OPENBAO_MOUNT_POINT", "  custom-mount  ")
        monkeypatch.setenv("OPENBAO_PATH_PREFIX", "custom/prefix/")
        backend = _make_backend()
        backend._client.secrets.kv.v2.read_secret_version.return_value = {"data": {"data": {"value": "my-value"}}}

        value = await backend.get_secret("my-key")

        assert value == "my-value"
        backend._client.secrets.kv.v2.read_secret_version.assert_called_once_with(
            path=f"custom/prefix/{_ORG_A}/my-key",
            mount_point="custom-mount",
        )

        await backend.set_secret("my-key", "my-value")
        backend._client.secrets.kv.v2.create_or_update_secret.assert_called_once_with(
            path=f"custom/prefix/{_ORG_A}/my-key",
            secret={"value": "my-value"},
            mount_point="custom-mount",
        )

    def test_secret_path_normalizes_trailing_slash(self, openbao_env: None, mock_hvac: MagicMock) -> None:
        backend = _make_backend()
        backend._path_prefix = "farna-control/secrets/"
        assert backend._org_secret_path("my-key", _ORG_A) == f"farna-control/secrets/{_ORG_A}/my-key"

    @pytest.mark.parametrize(
        ("operation", "failure", "expected_exc", "expected_message"),
        [
            pytest.param("get_secret", "timeout", RuntimeError, "timeout reading secret", id="get-timeout"),
            pytest.param("get_secret", "network", RuntimeError, "unexpected error reading secret", id="get-network"),
            pytest.param("get_secret", "vault-error", RuntimeError, "unexpected error reading secret", id="get-vault-error"),
            pytest.param("get_secret", "rate-limited-429", RuntimeError, "rate-limited reading secret", id="get-rate-limited"),
            pytest.param("get_secret", "cancelled", asyncio.CancelledError, None, id="get-cancelled"),
            pytest.param("set_secret", "timeout", RuntimeError, "timeout writing secret", id="set-timeout"),
            pytest.param("set_secret", "network", RuntimeError, "unexpected error writing secret", id="set-network"),
            pytest.param("set_secret", "vault-error", RuntimeError, "unexpected error writing secret", id="set-vault-error"),
            pytest.param("set_secret", "rate-limited-503", RuntimeError, "rate-limited writing secret", id="set-rate-limited"),
            pytest.param("set_secret", "cancelled", asyncio.CancelledError, None, id="set-cancelled"),
            pytest.param("delete_secret", "timeout", RuntimeError, "timeout deleting secret", id="delete-timeout"),
            pytest.param("delete_secret", "network", RuntimeError, "unexpected error deleting secret", id="delete-network"),
            pytest.param(
                "delete_secret",
                "vault-error",
                RuntimeError,
                "unexpected error deleting secret",
                id="delete-vault-error",
            ),
            pytest.param(
                "delete_secret",
                "rate-limited-429",
                RuntimeError,
                "rate-limited deleting secret",
                id="delete-rate-limited",
            ),
            pytest.param("delete_secret", "cancelled", asyncio.CancelledError, None, id="delete-cancelled"),
        ],
    )
    async def test_client_failures_wrap_as_runtime_error_or_propagate_cancellation(
        self,
        openbao_env: None,
        mock_hvac: MagicMock,
        operation: str,
        failure: str,
        expected_exc: type[BaseException],
        expected_message: str | None,
    ) -> None:
        backend = _make_backend()
        _client_method(backend, operation).side_effect = _failure_exception(failure, mock_hvac)
        with pytest.raises(expected_exc, match=expected_message):
            await _invoke_operation(backend, operation, "my-key")


class TestOpenBaoNamespaceIsolation:
    async def test_org_a_and_org_b_secrets_are_isolated(self, openbao_env: None, mock_hvac: MagicMock) -> None:
        store: dict[str, dict[str, Any]] = {}

        def create_or_update(path: str, secret: dict[str, Any], mount_point: str) -> None:
            assert mount_point == "secret"
            store[path] = secret

        def read(path: str, mount_point: str) -> dict[str, Any]:
            assert mount_point == "secret"
            if path not in store:
                raise mock_hvac.exceptions.InvalidPath
            return {"data": {"data": store[path]}}

        def delete(path: str, mount_point: str) -> None:
            assert mount_point == "secret"
            if path not in store:
                raise mock_hvac.exceptions.InvalidPath
            del store[path]

        backend = _make_backend()
        kv = backend._client.secrets.kv.v2
        kv.create_or_update_secret.side_effect = create_or_update
        kv.read_secret_version.side_effect = read
        kv.delete_metadata_and_all_versions.side_effect = delete

        await backend.set_secret("shared-key", "org-a-secret")
        backend.set_session(_make_session(_ORG_B))
        with pytest.raises(KeyError):
            await backend.get_secret("shared-key")

        await backend.set_secret("shared-key", "org-b-secret")
        assert await backend.get_secret("shared-key") == "org-b-secret"

        backend.set_session(_make_session(_ORG_A))
        assert await backend.get_secret("shared-key") == "org-a-secret"
        assert sorted(store) == [
            f"farna-control/secrets/{_ORG_A}/shared-key",
            f"farna-control/secrets/{_ORG_B}/shared-key",
        ]

        await backend.delete_secret("shared-key")
        with pytest.raises(KeyError):
            await backend.get_secret("shared-key")
        backend.set_session(_make_session(_ORG_B))
        assert await backend.get_secret("shared-key") == "org-b-secret"
        assert sorted(store) == [f"farna-control/secrets/{_ORG_B}/shared-key"]
