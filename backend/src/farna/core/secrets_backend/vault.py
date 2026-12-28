"""Vault-compatible KV v2 secrets backend base and HashiCorp Vault subclass.

Requires the *hvac* package (optional dependency). If *hvac* is not installed
all operations raise ``RuntimeError`` with a clear installation hint.

Configured via environment variables for Vault:

- ``VAULT_ADDR`` — Vault server URL (required).
- ``VAULT_TOKEN`` — Vault token for authentication.
- ``VAULT_ROLE_ID`` + ``VAULT_SECRET_ID`` — alternative AppRole auth.
- ``VAULT_MOUNT_POINT`` — KV v2 mount path (default ``"secret"``).
- ``VAULT_PATH_PREFIX`` — path prefix (default ``"modulo/secrets"``).
"""

from __future__ import annotations

import asyncio
import os
from collections.abc import Awaitable
from typing import Any

from farna.core.secrets_backend import SecretsBackend, logger, run_sync, validate_key

_TIMEOUT: float = 30.0

_MODULE_AVAILABLE: bool = True
_hvac: Any = None

try:
    import hvac

    _hvac = hvac
except ImportError:
    _MODULE_AVAILABLE = False


_VAULT_RATELIMIT_ERROR_CODES: set[int] = {429, 503}


async def _resolve_prepared_path(prepared: str | Awaitable[str]) -> str:
    if isinstance(prepared, Awaitable):
        return await prepared
    return prepared


class VaultCompatibleSecretsBackend(SecretsBackend):
    """Shared Vault-API-compatible KV v2 implementation for Vault and OpenBao.

    Subclasses supply the SDK module, environment variable names, labels and
    (optionally) organisation-scoped path resolution.
    """

    _backend_label: str = "VaultSecretsBackend"
    _service_name: str = "Vault"
    _addr_env_var: str = "VAULT_ADDR"
    _token_env_var: str = "VAULT_TOKEN"
    _role_id_env_var: str = "VAULT_ROLE_ID"
    _secret_id_env_var: str = "VAULT_SECRET_ID"
    _mount_point_env_var: str = "VAULT_MOUNT_POINT"
    _path_prefix_env_var: str = "VAULT_PATH_PREFIX"
    _namespace_env_var: str | None = None
    _default_mount_point: str = "secret"
    _default_path_prefix: str = "modulo/secrets"

    def _sdk_available(self) -> bool:
        raise NotImplementedError

    def _sdk(self) -> Any:
        raise NotImplementedError

    def __init__(self) -> None:
        if not self._sdk_available():
            raise RuntimeError(f"The 'hvac' package is required for {self._backend_label}. Install it with: pip install hvac")

        self._addr: str = (os.environ.get(self._addr_env_var) or "").strip()
        if not self._addr:
            raise ValueError(f"{self._backend_label}: {self._addr_env_var} is not set")

        self._token: str | None = (os.environ.get(self._token_env_var) or "").strip() or None
        self._role_id: str | None = (os.environ.get(self._role_id_env_var) or "").strip() or None
        self._secret_id: str | None = (os.environ.get(self._secret_id_env_var) or "").strip() or None
        self._mount_point: str = (os.environ.get(self._mount_point_env_var) or self._default_mount_point).strip()
        self._path_prefix: str = (os.environ.get(self._path_prefix_env_var) or self._default_path_prefix).strip()
        namespace_env = os.environ.get(self._namespace_env_var) if self._namespace_env_var else None
        self._namespace: str | None = (namespace_env or "").strip() or None

        self._client: Any = None
        self._client_lock: asyncio.Lock = asyncio.Lock()

    def _client_kwargs(self) -> dict[str, Any]:
        kwargs: dict[str, Any] = {"url": self._addr}
        if self._namespace:
            kwargs["namespace"] = self._namespace
        return kwargs

    async def _ensure_client(self) -> Any:
        if not self._sdk_available():
            raise RuntimeError(f"The 'hvac' package is required for {self._backend_label}. Install it with: pip install hvac")
        if self._client is not None:
            return self._client

        async with self._client_lock:
            if self._client is not None:
                return self._client

            sdk = self._sdk()
            client = sdk.Client(**self._client_kwargs())

            try:
                if self._token:
                    client.token = self._token
                elif self._role_id and self._secret_id:
                    await run_sync(
                        client.auth.approle.login,
                        role_id=self._role_id,
                        secret_id=self._secret_id,
                        timeout_seconds=_TIMEOUT,
                    )
                else:
                    raise RuntimeError(f"{self._backend_label}: neither {self._token_env_var} nor {self._role_id_env_var}+{self._secret_id_env_var} are set")
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                logger.exception("%s: failed to authenticate to %s at %s", self._backend_label, self._service_name, self._addr)
                raise RuntimeError(f"{self._backend_label}: failed to authenticate to {self._service_name}") from exc

            self._client = client
            return self._client

    def _validate_key_path(self, key: str) -> None:
        if ".." in key or key.startswith("/"):
            raise ValueError(f"{self._backend_label}: invalid secret key: {key!r}")

    def _secret_path(self, key: str) -> str:
        self._validate_key_path(key)
        prefix = self._path_prefix.rstrip("/")
        return f"{prefix}/{key}"

    def _prepare_path(self, key: str) -> str | Awaitable[str]:
        return self._secret_path(key)

    async def get_secret(self, key: str) -> str:
        key = validate_key(key)
        self._validate_key_path(key)
        path = await _resolve_prepared_path(self._prepare_path(key))
        client = await self._ensure_client()
        sdk = self._sdk()

        try:
            response = await run_sync(
                client.secrets.kv.v2.read_secret_version,
                path=path,
                mount_point=self._mount_point,
                timeout_seconds=_TIMEOUT,
            )
        except sdk.exceptions.InvalidPath:
            raise KeyError(key) from None
        except sdk.exceptions.Forbidden as exc:
            logger.warning("%s: permission denied reading secret %s", self._backend_label, key)
            raise PermissionError(f"{self._backend_label}: permission denied reading secret") from exc
        except TimeoutError:
            logger.exception("%s: timeout reading secret %s", self._backend_label, key)
            raise RuntimeError(f"{self._backend_label}: timeout reading secret") from None
        except sdk.exceptions.VaultError as exc:
            if getattr(exc, "status_code", None) in _VAULT_RATELIMIT_ERROR_CODES:
                logger.warning("%s: rate-limited reading secret %s", self._backend_label, key)
                raise RuntimeError(f"{self._backend_label}: rate-limited reading secret") from exc
            logger.exception("%s: %s error reading secret %s: %s", self._backend_label, self._service_name, key, exc)
            raise RuntimeError(f"{self._backend_label}: unexpected error reading secret") from exc
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            logger.exception("%s: unexpected error reading secret %s: %s", self._backend_label, key, exc)
            raise RuntimeError(f"{self._backend_label}: unexpected error reading secret") from exc

        data: dict[str, Any] = response.get("data", {})
        secret_data: dict[str, Any] = data.get("data", {})

        value = secret_data.get("value")
        if value is None:
            raise KeyError(key)

        return str(value)

    async def set_secret(self, key: str, value: str) -> None:
        key = validate_key(key)
        self._validate_key_path(key)
        path = await _resolve_prepared_path(self._prepare_path(key))
        client = await self._ensure_client()
        sdk = self._sdk()

        try:
            await run_sync(
                client.secrets.kv.v2.create_or_update_secret,
                path=path,
                secret={"value": value},
                mount_point=self._mount_point,
                timeout_seconds=_TIMEOUT,
            )
        except TimeoutError:
            logger.exception("%s: timeout writing secret %s", self._backend_label, key)
            raise RuntimeError(f"{self._backend_label}: timeout writing secret") from None
        except sdk.exceptions.VaultError as exc:
            if getattr(exc, "status_code", None) in _VAULT_RATELIMIT_ERROR_CODES:
                logger.warning("%s: rate-limited writing secret %s", self._backend_label, key)
                raise RuntimeError(f"{self._backend_label}: rate-limited writing secret") from exc
            logger.exception("%s: %s error writing secret %s: %s", self._backend_label, self._service_name, key, exc)
            raise RuntimeError(f"{self._backend_label}: unexpected error writing secret") from exc
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            logger.exception("%s: unexpected error writing secret %s: %s", self._backend_label, key, exc)
            raise RuntimeError(f"{self._backend_label}: unexpected error writing secret") from exc

    async def delete_secret(self, key: str) -> None:
        key = validate_key(key)
        self._validate_key_path(key)
        path = await _resolve_prepared_path(self._prepare_path(key))
        client = await self._ensure_client()
        sdk = self._sdk()

        try:
            await run_sync(
                client.secrets.kv.v2.delete_metadata_and_all_versions,
                path=path,
                mount_point=self._mount_point,
                timeout_seconds=_TIMEOUT,
            )
        except sdk.exceptions.InvalidPath:
            pass
        except TimeoutError:
            logger.exception("%s: timeout deleting secret %s", self._backend_label, key)
            raise RuntimeError(f"{self._backend_label}: timeout deleting secret") from None
        except sdk.exceptions.VaultError as exc:
            if getattr(exc, "status_code", None) in _VAULT_RATELIMIT_ERROR_CODES:
                logger.warning("%s: rate-limited deleting secret %s", self._backend_label, key)
                raise RuntimeError(f"{self._backend_label}: rate-limited deleting secret") from exc
            logger.exception("%s: %s error deleting secret %s: %s", self._backend_label, self._service_name, key, exc)
            raise RuntimeError(f"{self._backend_label}: unexpected error deleting secret") from exc
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            logger.exception("%s: unexpected error deleting secret %s: %s", self._backend_label, key, exc)
            raise RuntimeError(f"{self._backend_label}: unexpected error deleting secret") from exc


class VaultSecretsBackend(VaultCompatibleSecretsBackend):
    """Read/write secrets from HashiCorp Vault KV v2 engine.

    The constructor reads configuration from environment variables (see module
    docstring). No arguments are required — everything comes from env vars.

    Raises:
        RuntimeError: If *hvac* is not installed.

    """

    #: Vault KV resolves a GLOBAL path namespace (``<prefix>/<key>``) — there is
    #: no per-organisation partition. The credential-reference path refuses such
    #: a backend in a multi-org deployment rather than risk a cross-org read
    #: (FAR-1640).
    organisation_scoped: bool = False

    def _sdk_available(self) -> bool:
        return _MODULE_AVAILABLE

    def _sdk(self) -> Any:
        return _hvac
