"""Source-host port adapter over the GitHub connector surface."""

from __future__ import annotations

from collections.abc import Awaitable, Callable, Iterable, Mapping, Sequence
from typing import Any, cast

from farna.connectors.base import ConnectorPayload, ConnectorQuery
from farna.core.capability_manifest import CapabilityManifest, load_capability_manifest
from farna.port_contracts import Port
from farna.ports import CapabilityProbeResult
from farna.ports.source_host import (
    CAPABILITY_BRANCH_CREATE,
    CAPABILITY_COMMIT_CREATE,
    CAPABILITY_PULL_REQUEST_CREATE,
    CAPABILITY_PULL_REQUEST_READ,
    CAPABILITY_REPO_READ,
    CAPABILITY_REPO_WRITE,
    SOURCE_HOST_OPTIONAL_CAPABILITIES,
    SOURCE_HOST_REQUIRED_CAPABILITIES,
)
from farna.reference_bindings import (
    BETA_SOURCE_HOST_BINDING,
    REFERENCE_ADAPTER_VERSION,
    binding_adapter_digest,
    binding_manifest_payload,
    reference_degraded_modes,
)

SOURCE_HOST_PORT = "source_host"
SOURCE_HOST_CONTRACT_VERSION = "1.0"

_CAPABILITY_METHODS: dict[str, tuple[str, ...]] = {
    CAPABILITY_BRANCH_CREATE: ("create_branch",),
    CAPABILITY_COMMIT_CREATE: ("write",),
    CAPABILITY_PULL_REQUEST_CREATE: ("write",),
    CAPABILITY_PULL_REQUEST_READ: ("query",),
    CAPABILITY_REPO_READ: ("get_repository", "query"),
    CAPABILITY_REPO_WRITE: ("write",),
}
_CONNECTOR_BASE_MODULES: frozenset[str] = frozenset({"farna.connectors.base"})


class SourceHostAdapterError(RuntimeError):
    """Named fail-closed error for source-host adapter operations."""

    error_code: str = "source_host.adapter_error"

    def __init__(self, message: str, *, error_code: str | None = None) -> None:
        if error_code is not None:
            self.error_code = error_code
        super().__init__(message)


class SourceHostInputError(SourceHostAdapterError):
    """Raised when a source-host operation receives invalid input."""

    error_code = "source_host.invalid_input"


class SourceHostConnectorUnboundError(SourceHostAdapterError):
    """Raised when an operation is attempted with no source-host connector bound."""

    error_code = "source_host.connector_unbound"


class SourceHostAdapter:
    """Adapts a repository host connector (GitHub) to the source-host port contract."""

    __all__ = [  # noqa: RUF012
        "manifest",
        "probe",
        "read_repository",
        "read_pull_request",
        "write_repository_file",
        "create_branch",
        "create_commit",
        "create_pull_request",
    ]

    def __init__(
        self,
        connector: Any | None = None,
        *,
        adapter_identity: str = BETA_SOURCE_HOST_BINDING,
        contract_version: str = SOURCE_HOST_CONTRACT_VERSION,
        adapter_version: str = REFERENCE_ADAPTER_VERSION,
        adapter_digest: str | None = None,
        required_capabilities: Iterable[str] | None = None,
        optional_capabilities: Iterable[str] | None = None,
        degraded_modes: Sequence[Mapping[str, Any]] | None = None,
    ) -> None:
        self._connector = connector
        self._adapter_identity = adapter_identity
        self._contract_version = contract_version
        self._adapter_version = adapter_version
        self._required_capabilities = tuple(sorted(SOURCE_HOST_REQUIRED_CAPABILITIES if required_capabilities is None else required_capabilities))
        self._optional_capabilities = tuple(sorted(SOURCE_HOST_OPTIONAL_CAPABILITIES if optional_capabilities is None else optional_capabilities))
        self._adapter_digest = (
            adapter_digest
            if adapter_digest is not None
            else binding_adapter_digest(
                port=Port.SOURCE_HOST,
                adapter_identifier=adapter_identity,
                adapter_version=adapter_version,
                contract_version=contract_version,
                required_capabilities=self._required_capabilities,
                optional_capabilities=self._optional_capabilities,
            )
        )
        self._degraded_modes = tuple(dict(mode) for mode in (reference_degraded_modes(Port.SOURCE_HOST) if degraded_modes is None else degraded_modes))

    @property
    def adapter_identity(self) -> str:
        """Stable adapter identifier for this binding."""
        return self._adapter_identity

    def manifest(self) -> CapabilityManifest:
        """Return the closed capability manifest for this source-host binding."""
        supported = set(self._required_capabilities) | set(self._optional_capabilities)
        degraded_modes = [mode for mode in self._degraded_modes if mode.get("capability") not in supported]
        return load_capability_manifest(
            binding_manifest_payload(
                Port.SOURCE_HOST,
                adapter_identifier=self._adapter_identity,
                adapter_version=self._adapter_version,
                adapter_digest=self._adapter_digest,
                required_capabilities=self._required_capabilities,
                optional_capabilities=self._optional_capabilities,
                contract_version=self._contract_version,
                degraded_modes=degraded_modes,
            ),
        )

    def probe(self) -> CapabilityProbeResult:
        """Observe the source-host capabilities the bound connector actually provides."""
        manifest = self.manifest()
        if self._connector is None:
            return CapabilityProbeResult(
                port=SOURCE_HOST_PORT,
                contract_version=self._contract_version,
                observed_capabilities=frozenset(),
                succeeded=False,
                detail="no source-host connector is bound",
            )
        try:
            observed = frozenset(capability for capability in manifest.supported_capabilities if _capability_available(self._connector, capability))
        except Exception as exc:
            return CapabilityProbeResult(
                port=SOURCE_HOST_PORT,
                contract_version=self._contract_version,
                observed_capabilities=frozenset(),
                succeeded=False,
                detail=f"source-host capability probe raised {type(exc).__name__}: {exc}",
            )
        succeeded = bool(observed)
        detail = "" if succeeded else "source-host connector exposes no source-host capability method"
        return CapabilityProbeResult(
            port=SOURCE_HOST_PORT,
            contract_version=self._contract_version,
            observed_capabilities=observed,
            succeeded=succeeded,
            detail=detail,
        )

    async def read_repository(self, repo: str, *, path: str | None = None, ref: str = "main") -> dict[str, Any]:
        """Read repository metadata or one repository file."""
        _require_text(repo, "source_host.read_repository requires a non-empty repository reference")
        if path is None:
            return cast("dict[str, Any]", await self._invoke("read_repository", lambda connector: self._read_repository_metadata(connector, repo)))
        _require_text(path, "source_host.read_repository path must not be blank")
        filters: dict[str, Any] = {"repo": repo, "path": path, "ref": ref}

        async def _read_file(connector: Any) -> dict[str, Any]:
            result = await connector.query(ConnectorQuery(resource="file", filters=filters))
            records = list(result.records)
            if not records:
                raise SourceHostAdapterError("source-host file read returned no record", error_code="source_host.empty_result")
            first = records[0]
            return dict(first) if isinstance(first, Mapping) else {"value": first}

        return cast("dict[str, Any]", await self._invoke("read_repository", _read_file))

    @staticmethod
    async def _read_repository_metadata(connector: Any, repo: str) -> dict[str, Any]:
        reader = getattr(connector, "get_repository", None)
        if not callable(reader):
            raise SourceHostAdapterError("source-host connector does not implement get_repository", error_code="source_host.capability_unavailable")
        repository = await reader(repo)
        if not isinstance(repository, Mapping):
            raise SourceHostAdapterError("source-host repository read returned a non-mapping record", error_code="source_host.empty_result")
        return dict(repository)

    async def read_pull_request(self, repo: str, pull_number: int | str) -> dict[str, Any]:
        """Read one pull request by repository and number."""
        _require_text(repo, "source_host.read_pull_request requires a non-empty repository reference")
        pull_ref = str(pull_number).strip()
        _require_text(pull_ref, "source_host.read_pull_request requires a non-empty pull request number")

        async def _read(connector: Any) -> dict[str, Any]:
            result = await connector.query(
                ConnectorQuery(resource="pull", filters={"repo": repo, "pull_number": pull_ref}),
            )
            records = list(result.records)
            if not records:
                raise SourceHostAdapterError("source-host pull read returned no record", error_code="source_host.empty_result")
            first = records[0]
            return dict(first) if isinstance(first, Mapping) else {"value": first}

        return cast("dict[str, Any]", await self._invoke("read_pull_request", _read))

    async def write_repository_file(
        self,
        repo: str,
        path: str,
        content: str,
        *,
        message: str = "Update via Farna Control",
        sha: str | None = None,
    ) -> dict[str, Any]:
        """Write one file into the repository through the bound source host."""
        _require_text(repo, "source_host.write_repository_file requires a non-empty repository reference")
        _require_text(path, "source_host.write_repository_file requires a non-empty path")
        data: dict[str, Any] = {"repo": repo, "path": path, "content": content, "message": message}
        if sha is not None:
            data["sha"] = sha
        return await self._write("file", data)

    async def create_branch(self, repo: str, branch: str, *, from_ref: str = "main") -> dict[str, Any]:
        """Create a branch ref on the repository."""
        _require_text(repo, "source_host.create_branch requires a non-empty repository reference")
        _require_text(branch, "source_host.create_branch requires a non-empty branch name")

        async def _branch(connector: Any) -> dict[str, Any]:
            creator = getattr(connector, "create_branch", None)
            if not callable(creator):
                raise SourceHostAdapterError("source-host connector does not implement create_branch", error_code="source_host.capability_unavailable")
            created = await creator(repo, branch, from_ref=from_ref)
            return dict(created) if isinstance(created, Mapping) else {"result": created}

        return cast("dict[str, Any]", await self._invoke("create_branch", _branch))

    async def create_commit(
        self,
        repo: str,
        actions: list[dict[str, Any]],
        *,
        ref: str = "main",
        message: str = "Update via Farna Control",
    ) -> dict[str, Any]:
        """Create a commit on the repository through a batch of file actions."""
        _require_text(repo, "source_host.create_commit requires a non-empty repository reference")
        if not actions:
            raise SourceHostInputError("source_host.create_commit requires at least one action")
        return await self._write("commit", {"repo": repo, "actions": actions, "ref": ref, "message": message})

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
        """Open a pull request on the repository."""
        _require_text(repo, "source_host.create_pull_request requires a non-empty repository reference")
        _require_text(title, "source_host.create_pull_request requires a non-empty title")
        _require_text(head, "source_host.create_pull_request requires a non-empty head branch")
        _require_text(base, "source_host.create_pull_request requires a non-empty base branch")
        data: dict[str, Any] = {"repo": repo, "title": title, "head": head, "base": base}
        if body is not None:
            data["body"] = body
        if draft is not None:
            data["draft"] = draft
        return await self._write("pr", data)

    async def _write(self, resource: str, data: dict[str, Any]) -> dict[str, Any]:
        async def _write_payload(connector: Any) -> dict[str, Any]:
            result = await connector.write(ConnectorPayload(resource=resource, data=data))
            return dict(result) if isinstance(result, Mapping) else {"result": result}

        return cast("dict[str, Any]", await self._invoke(resource, _write_payload))

    async def _invoke(self, operation: str, call: Callable[[Any], Awaitable[Any]]) -> Any:
        connector = self._connector
        if connector is None:
            raise SourceHostConnectorUnboundError(f"source-host {operation} requires a bound source-host connector")
        try:
            return await call(connector)
        except SourceHostAdapterError:
            raise
        except TimeoutError as exc:
            raise SourceHostAdapterError(f"source-host {operation} timed out: {exc}", error_code="source_host.operation_timeout") from exc
        except ConnectionError as exc:
            raise SourceHostAdapterError(f"source-host {operation} mediator unavailable: {exc}", error_code="source_host.unavailable_mediator") from exc
        except Exception as exc:
            raise SourceHostAdapterError(f"source-host {operation} failed: {type(exc).__name__}: {exc}", error_code="source_host.adapter_exception") from exc


def _require_text(value: str, message: str) -> None:
    if not isinstance(value, str) or not value.strip():
        raise SourceHostInputError(message)


def _capability_available(connector: Any, capability: str) -> bool:
    connector_type = type(connector)
    if capability == CAPABILITY_REPO_READ:
        return _method_overridden(connector_type, "get_repository") and _method_overridden(connector_type, "query")
    required_methods = _CAPABILITY_METHODS[capability]
    return any(_method_overridden(connector_type, method_name) for method_name in required_methods)


def _method_overridden(connector_type: type[Any], method_name: str) -> bool:
    for klass in connector_type.__mro__:
        if method_name in klass.__dict__:
            if klass.__module__ in _CONNECTOR_BASE_MODULES:
                return False
            return callable(getattr(connector_type, method_name, None))
    return False


__all__ = [
    "SOURCE_HOST_CONTRACT_VERSION",
    "SOURCE_HOST_PORT",
    "SourceHostAdapter",
    "SourceHostAdapterError",
    "SourceHostConnectorUnboundError",
    "SourceHostInputError",
]
