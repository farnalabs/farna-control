"""OpenBaoSecretsBackend — OpenBao KV v2 backend (Vault-API compatible).

OpenBao is the MPL-2.0 fork of HashiCorp Vault 1.14 (Linux Foundation / OpenSSF
governed). It speaks Vault's HTTP API, so this backend shares the KV v2 and
hvac client implementation in :mod:`farna.core.secrets_backend.vault` while
namespacing every secret by the active organisation.

Licensing: OpenBao is MPL-2.0 and can be deployed alongside Farna Control
without the Business Source License restrictions that apply to Vault. Farna
Control supports customers who already run Vault through the ``vault`` backend
but never bundles or embeds either server.

Configured via environment variables:

- ``OPENBAO_ADDR`` — OpenBao server URL (required).
- ``OPENBAO_TOKEN`` — token authentication.
- ``OPENBAO_ROLE_ID`` + ``OPENBAO_SECRET_ID`` — alternative AppRole auth.
- ``OPENBAO_MOUNT_POINT`` — KV v2 mount path (default ``"secret"``).
- ``OPENBAO_PATH_PREFIX`` — path prefix (default ``"farna-control/secrets"``).
- ``OPENBAO_NAMESPACE`` — optional base namespace sent as the
  ``X-Vault-Namespace`` header (OpenBao namespaces).

Per-organisation scoping: the organisation id is read from the active RLS/session
context on every operation and becomes a path segment
(``<prefix>/<organisation_id>/<key>``), so one organisation cannot read another
organisation's secret even with a shared mount and token. An absent session or
org context fails closed.
"""

from __future__ import annotations

import uuid
from typing import TYPE_CHECKING, Any

from farna.core.secrets_backend.vault import VaultCompatibleSecretsBackend
from farna.db.rls import read_rls_org

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession

_ERR_NO_DB_SESSION = "OpenBaoSecretsBackend: no DB session set"

_MODULE_AVAILABLE: bool = True
_hvac: Any = None

try:
    import hvac

    _hvac = hvac
except ImportError:
    _MODULE_AVAILABLE = False


class OpenBaoSecretsBackend(VaultCompatibleSecretsBackend):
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

    _backend_label: str = "OpenBaoSecretsBackend"
    _service_name: str = "OpenBao"
    _addr_env_var: str = "OPENBAO_ADDR"
    _token_env_var: str = "OPENBAO_TOKEN"
    _role_id_env_var: str = "OPENBAO_ROLE_ID"
    _secret_id_env_var: str = "OPENBAO_SECRET_ID"
    _mount_point_env_var: str = "OPENBAO_MOUNT_POINT"
    _path_prefix_env_var: str = "OPENBAO_PATH_PREFIX"
    _namespace_env_var: str | None = "OPENBAO_NAMESPACE"
    _default_path_prefix: str = "farna-control/secrets"

    def __init__(self, session: AsyncSession | None = None) -> None:
        self._session = session
        super().__init__()

    def _sdk_available(self) -> bool:
        return _MODULE_AVAILABLE

    def _sdk(self) -> Any:
        return _hvac

    def set_session(self, session: AsyncSession) -> None:
        """Set or replace the DB session used to resolve the organisation context."""
        self._session = session

    async def _read_org_id_from_session(self) -> uuid.UUID:
        if self._session is None:
            raise RuntimeError(_ERR_NO_DB_SESSION)
        org_id = await read_rls_org(self._session)
        if org_id is None:
            raise RuntimeError("OpenBaoSecretsBackend: RLS organisation context not set. Call set_rls_org(session, org_id) before accessing secrets.")
        return org_id

    def _org_secret_path(self, key: str, org_id: uuid.UUID) -> str:
        self._validate_key_path(key)
        prefix = self._path_prefix.rstrip("/")
        return f"{prefix}/{org_id}/{key}"

    async def _prepare_path(self, key: str) -> str:
        org_id = await self._read_org_id_from_session()
        return self._org_secret_path(key, org_id)
