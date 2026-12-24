"""OpenBaoSecretsBackend — OpenBao KV v2 backend (Vault-API compatible).

OpenBao is the MPL-2.0 fork of HashiCorp Vault 1.14 (Linux Foundation / OpenSSF
governed). It speaks Vault's HTTP API, so this backend uses the optional *hvac*
client and the same KV v2 operations as :mod:`farna.core.secrets_backend.vault`,
with one behavioural difference: every secret is namespaced by the active
organisation.

Licensing: OpenBao is MPL-2.0 and can be deployed alongside Farna Control
without the Business Source License restrictions that apply to Vault. Farna
Control supports customers who already run Vault through the ``vault`` backend
but never bundles or embeds either server.

Configured via environment variables:

- ``OPENBAO_ADDR`` — OpenBao server URL (required).
- ``OPENBAO_TOKEN`` — token authentication.
- ``OPENBAO_ROLE_ID`` + ``OPENBAO_SECRET_ID`` — alternative AppRole auth.
- ``OPENBAO_MOUNT_POINT`` — KV v2 mount path (default ``"secret"``).
- ``OPENBAO_PATH_PREFIX`` — path prefix (default ``"modulo/secrets"``).
- ``OPENBAO_NAMESPACE`` — optional base namespace sent as the
  ``X-Vault-Namespace`` header (OpenBao namespaces).

Per-organisation scoping: the organisation id is read from the active RLS/session
context on every operation and becomes a path segment
(``<prefix>/<organisation_id>/<key>``), so one organisation cannot read another
organisation's secret even with a shared mount and token. An absent session or
org context fails closed.
"""

from __future__ import annotations

import asyncio
import os
import uuid
from typing import TYPE_CHECKING, Any

from sqlalchemy import text
from sqlalchemy.exc import OperationalError, ProgrammingError

from farna.core.secrets_backend import SecretsBackend, logger, run_sync, validate_key
from farna.db.rls import _TENANT_KEY

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession

_TIMEOUT: float = 30.0
_DB_TIMEOUT: float = 10.0
_ERR_NO_DB_SESSION = "OpenBaoSecretsBackend: no DB session set"

_MODULE_AVAILABLE: bool = True
_hvac: Any = None

try:
    import hvac

    _hvac = hvac
except ImportError:
    _MODULE_AVAILABLE = False


_OPENBAO_RATELIMIT_ERROR_CODES: set[int] = {429, 503}


class OpenBaoSecretsBackend(SecretsBackend):
    """Read/write secrets from OpenBao KV v2, scoped per organisation.

    Raises:
        RuntimeError: If *hvac* is not installed.
        ValueError: If ``OPENBAO_ADDR`` is not set.

    """

    #: Every read/write is prefixed with the active organisation id, so a key
    #: belonging to another organisation is a different path (and reads as
    #: missing). The credential-reference cross-org guard therefore allows
    #: this backend in a multi-org deployment.
    organisation_scoped: bool = True

    def __init__(self, session: AsyncSession | None = None) -> None:
        if not _MODULE_AVAILABLE:
            raise RuntimeError("The 'hvac' package is required for OpenBaoSecretsBackend. Install it with: pip install hvac")

        self._addr: str = (os.environ.get("OPENBAO_ADDR") or "").strip()
        if not self._addr:
            raise ValueError("OpenBaoSecretsBackend: OPENBAO_ADDR is not set")

        self._token: str | None = (os.environ.get("OPENBAO_TOKEN") or "").strip() or None
        self._role_id: str | None = (os.environ.get("OPENBAO_ROLE_ID") or "").strip() or None
        self._secret_id: str | None = (os.environ.get("OPENBAO_SECRET_ID") or "").strip() or None
        self._mount_point: str = (os.environ.get("OPENBAO_MOUNT_POINT") or "secret").strip()
        self._path_prefix: str = (os.environ.get("OPENBAO_PATH_PREFIX") or "modulo/secrets").strip()
        self._namespace: str | None = (os.environ.get("OPENBAO_NAMESPACE") or "").strip() or None

        self._session = session
        self._client: Any = None
        self._client_lock: asyncio.Lock = asyncio.Lock()

    def set_session(self, session: AsyncSession) -> None:
        """Set or replace the DB session used to resolve the organisation context."""
        self._session = session

    async def _read_org_id_from_session(self) -> uuid.UUID:
        """Read ``app.organisation_id`` from the current session configuration.

        Mirrors :class:`FernetSecretsBackend`: reads
        ``current_setting('app.organisation_id', true)`` and falls back to
        ``session.info[_TENANT_KEY]`` on the SQLite test backend. The org id is
        read on every operation (never cached) so reusing one backend across
        organisations always scopes by the active context. Absent context fails
        closed.
        """
        if self._session is None:
            raise RuntimeError(_ERR_NO_DB_SESSION)

        org_id_str: str | None = None
        try:
            result = await asyncio.wait_for(
                self._session.execute(text("SELECT current_setting('app.organisation_id', true)")),
                timeout=_DB_TIMEOUT,
            )
            org_id_str = result.scalar()
        except (OperationalError, ProgrammingError):
            logger.debug("OpenBaoSecretsBackend: current_setting not available, falling back to session.info (non-Postgres backend)")

        if not org_id_str:
            info = getattr(self._session, "info", {})
            if isinstance(info, dict):
                org_id_str = info.get(_TENANT_KEY)

        if not org_id_str:
            raise RuntimeError("OpenBaoSecretsBackend: RLS organisation context not set. Call set_rls_org(session, org_id) before accessing secrets.")
        try:
            return uuid.UUID(str(org_id_str))
        except (ValueError, AttributeError) as exc:
            raise RuntimeError(f"OpenBaoSecretsBackend: invalid organisation_id format: {org_id_str!r}") from exc

    def _validate_key_path(self, key: str) -> None:
        if ".." in key or key.startswith("/"):
            raise ValueError(f"OpenBaoSecretsBackend: invalid secret key: {key!r}")

    def _secret_path(self, key: str, org_id: uuid.UUID) -> str:
        self._validate_key_path(key)
        prefix = self._path_prefix.rstrip("/")
        return f"{prefix}/{org_id}/{key}"

    async def _ensure_client(self) -> Any:
        """Return a configured hvac client, creating one if needed."""
        if not _MODULE_AVAILABLE:
            raise RuntimeError("The 'hvac' package is required for OpenBaoSecretsBackend. Install it with: pip install hvac")
        if self._client is not None:
            return self._client

        async with self._client_lock:
            if self._client is not None:
                return self._client

            client_kwargs: dict[str, Any] = {"url": self._addr}
            if self._namespace:
                client_kwargs["namespace"] = self._namespace
            client = _hvac.Client(**client_kwargs)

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
                    raise RuntimeError("OpenBaoSecretsBackend: neither OPENBAO_TOKEN nor OPENBAO_ROLE_ID+OPENBAO_SECRET_ID are set")
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                logger.exception("OpenBaoSecretsBackend: failed to authenticate to OpenBao at %s", self._addr)
                raise RuntimeError("OpenBaoSecretsBackend: failed to authenticate to OpenBao") from exc

            self._client = client
            return self._client

    async def get_secret(self, key: str) -> str:
        key = validate_key(key)
        self._validate_key_path(key)
        org_id = await self._read_org_id_from_session()
        client = await self._ensure_client()
        path = self._secret_path(key, org_id)

        try:
            response = await run_sync(
                client.secrets.kv.v2.read_secret_version,
                path=path,
                mount_point=self._mount_point,
                timeout_seconds=_TIMEOUT,
            )
        except _hvac.exceptions.InvalidPath:
            raise KeyError(key) from None
        except _hvac.exceptions.Forbidden as exc:
            logger.warning("OpenBaoSecretsBackend: permission denied reading secret %s", key)
            raise PermissionError("OpenBaoSecretsBackend: permission denied reading secret") from exc
        except TimeoutError:
            logger.exception("OpenBaoSecretsBackend: timeout reading secret %s", key)
            raise RuntimeError("OpenBaoSecretsBackend: timeout reading secret") from None
        except _hvac.exceptions.VaultError as exc:
            if getattr(exc, "status_code", None) in _OPENBAO_RATELIMIT_ERROR_CODES:
                logger.warning("OpenBaoSecretsBackend: rate-limited reading secret %s", key)
                raise RuntimeError("OpenBaoSecretsBackend: rate-limited reading secret") from exc
            logger.exception("OpenBaoSecretsBackend: OpenBao error reading secret %s: %s", key, exc)
            raise RuntimeError("OpenBaoSecretsBackend: unexpected error reading secret") from exc
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            logger.exception("OpenBaoSecretsBackend: unexpected error reading secret %s: %s", key, exc)
            raise RuntimeError("OpenBaoSecretsBackend: unexpected error reading secret") from exc

        data: dict[str, Any] = response.get("data", {})
        secret_data: dict[str, Any] = data.get("data", {})

        value = secret_data.get("value")
        if value is None:
            raise KeyError(key)

        return str(value)

    async def set_secret(self, key: str, value: str) -> None:
        key = validate_key(key)
        self._validate_key_path(key)
        org_id = await self._read_org_id_from_session()
        client = await self._ensure_client()
        path = self._secret_path(key, org_id)

        try:
            await run_sync(
                client.secrets.kv.v2.create_or_update_secret,
                path=path,
                secret={"value": value},
                mount_point=self._mount_point,
                timeout_seconds=_TIMEOUT,
            )
        except TimeoutError:
            logger.exception("OpenBaoSecretsBackend: timeout writing secret %s", key)
            raise RuntimeError("OpenBaoSecretsBackend: timeout writing secret") from None
        except _hvac.exceptions.VaultError as exc:
            if getattr(exc, "status_code", None) in _OPENBAO_RATELIMIT_ERROR_CODES:
                logger.warning("OpenBaoSecretsBackend: rate-limited writing secret %s", key)
                raise RuntimeError("OpenBaoSecretsBackend: rate-limited writing secret") from exc
            logger.exception("OpenBaoSecretsBackend: OpenBao error writing secret %s: %s", key, exc)
            raise RuntimeError("OpenBaoSecretsBackend: unexpected error writing secret") from exc
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            logger.exception("OpenBaoSecretsBackend: unexpected error writing secret %s: %s", key, exc)
            raise RuntimeError("OpenBaoSecretsBackend: unexpected error writing secret") from exc

    async def delete_secret(self, key: str) -> None:
        key = validate_key(key)
        self._validate_key_path(key)
        org_id = await self._read_org_id_from_session()
        client = await self._ensure_client()
        path = self._secret_path(key, org_id)

        try:
            await run_sync(
                client.secrets.kv.v2.delete_metadata_and_all_versions,
                path=path,
                mount_point=self._mount_point,
                timeout_seconds=_TIMEOUT,
            )
        except _hvac.exceptions.InvalidPath:
            pass
        except TimeoutError:
            logger.exception("OpenBaoSecretsBackend: timeout deleting secret %s", key)
            raise RuntimeError("OpenBaoSecretsBackend: timeout deleting secret") from None
        except _hvac.exceptions.VaultError as exc:
            if getattr(exc, "status_code", None) in _OPENBAO_RATELIMIT_ERROR_CODES:
                logger.warning("OpenBaoSecretsBackend: rate-limited deleting secret %s", key)
                raise RuntimeError("OpenBaoSecretsBackend: rate-limited deleting secret") from exc
            logger.exception("OpenBaoSecretsBackend: OpenBao error deleting secret %s: %s", key, exc)
            raise RuntimeError("OpenBaoSecretsBackend: unexpected error deleting secret") from exc
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            logger.exception("OpenBaoSecretsBackend: unexpected error deleting secret %s: %s", key, exc)
            raise RuntimeError("OpenBaoSecretsBackend: unexpected error deleting secret") from exc
