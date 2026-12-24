"""Source-host port adapter over the GitHub connector surface."""

from __future__ import annotations

from collections.abc import Awaitable, Callable, Iterable, Mapping, Sequence
from typing import Any, cast

from farna._types import _DICT_STR_ANY
from farna.connectors.base import ConnectorPayload, ConnectorQuery
from farna.core.capability_manifest import CapabilityManifest
from farna.port_adapter_base import PortAdapterBase
from farna.port_contracts import Port
from farna.ports import CapabilityProbeResult
from farna.ports.source_host import (
    SOURCE_HOST_OPTIONAL_CAPABILITIES,
    SOURCE_HOST_REQUIRED_CAPABILITIES,
)
from farna.reference_bindings import (
    BETA_SOURCE_HOST_BINDING,
    GITLAB_SOURCE_HOST_BINDING,
    REFERENCE_ADAPTER_VERSION,
    named_binding_degraded_modes,
)
from farna.tracker_source_host_bindings import (
    SOURCE_HOST_CONTRACT_VERSION,
    SOURCE_HOST_PORT,
    build_source_host_manifest,
    probe_gitlab_source_host_connector,
    probe_source_host_connector,
)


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


_EMPTY_RESULT_ERROR = "source_host.empty_result"
_CAPABILITY_UNAVAILABLE_ERROR = "source_host.capability_unavailable"


def _pull_request_matches(raw: Any, repo: str, head: str, base: str) -> bool:
    """Return True when *raw* is an open PR from *head* into *base* on *repo*."""
    if not isinstance(raw, Mapping):
        return False
    head_block = raw.get("head")
    base_block = raw.get("base")
    if not isinstance(head_block, Mapping) or not isinstance(base_block, Mapping):
        return False
    head_repo = head_block.get("repo")
    base_repo = base_block.get("repo")
    if isinstance(head_repo, Mapping) and head_repo.get("full_name") not in (None, repo):
        return False
    if isinstance(base_repo, Mapping) and base_repo.get("full_name") not in (None, repo):
        return False
    return head_block.get("ref") == head and base_block.get("ref") == base


class SourceHostAdapter(PortAdapterBase):
    """Adapts a repository host connector (GitHub) to the source-host port contract."""

    __all__ = [  # noqa: RUF012 - closed capability name list
        "manifest",
        "probe",
        "read_repository",
        "read_pull_request",
        "read_branch",
        "find_pull_request",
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
        allowed_operations: object = None,
        visibility: str = "org",
        connector_type_id: str | None = None,
    ) -> None:
        super().__init__(
            connector,
            port=Port.SOURCE_HOST,
            adapter_identity=adapter_identity,
            contract_version=contract_version,
            adapter_version=adapter_version,
            adapter_digest=adapter_digest,
            required_capabilities=SOURCE_HOST_REQUIRED_CAPABILITIES if required_capabilities is None else required_capabilities,
            optional_capabilities=SOURCE_HOST_OPTIONAL_CAPABILITIES if optional_capabilities is None else optional_capabilities,
            degraded_modes=degraded_modes,
            allowed_operations=allowed_operations,
            visibility=visibility,
            connector_type_id=connector_type_id,
        )

    def manifest(self) -> CapabilityManifest:
        """Return the closed capability manifest for this source-host binding."""
        return cast(
            "CapabilityManifest",
            build_source_host_manifest(
                adapter_identity=self._adapter_identity,
                adapter_version=self._adapter_version,
                contract_version=self._contract_version,
                adapter_digest=self._adapter_digest,
                required_capabilities=self._required_capabilities,
                optional_capabilities=self._optional_capabilities,
                degraded_modes=self._degraded_modes,
            ),
        )

    def probe(self) -> CapabilityProbeResult:
        """Observe the source-host capabilities the bound connector actually provides."""
        manifest = self.manifest()
        return probe_source_host_connector(
            self._connector,
            manifest.supported_capabilities,
            contract_version=self._contract_version,
            acl=self._acl,
        )

    async def read_repository(self, repo: str, *, path: str | None = None, ref: str = "main") -> dict[str, Any]:
        """Read repository metadata or one repository file."""
        _require_text(repo, "source_host.read_repository requires a non-empty repository reference")
        if path is None:
            return cast(_DICT_STR_ANY, await self._invoke("read_repository", lambda connector: self._read_repository_metadata(connector, repo), acl_operation="read"))
        _require_text(path, "source_host.read_repository path must not be blank")
        filters: dict[str, Any] = {"repo": repo, "path": path, "ref": ref}

        async def _read_file(connector: Any) -> dict[str, Any]:
            result = await connector.query(ConnectorQuery(resource="file", filters=filters))
            records = list(result.records)
            if not records:
                raise SourceHostAdapterError("source-host file read returned no record", error_code=_EMPTY_RESULT_ERROR)
            first = records[0]
            return dict(first) if isinstance(first, Mapping) else {"value": first}

        return cast(_DICT_STR_ANY, await self._invoke("read_repository", _read_file, acl_operation="read"))

    @staticmethod
    async def _read_repository_metadata(connector: Any, repo: str) -> dict[str, Any]:
        reader = getattr(connector, "get_repository", None)
        if not callable(reader):
            raise SourceHostAdapterError("source-host connector does not implement get_repository", error_code=_CAPABILITY_UNAVAILABLE_ERROR)
        repository = await reader(repo)
        if not isinstance(repository, Mapping):
            raise SourceHostAdapterError("source-host repository read returned a non-mapping record", error_code=_EMPTY_RESULT_ERROR)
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
                raise SourceHostAdapterError("source-host pull read returned no record", error_code=_EMPTY_RESULT_ERROR)
            first = records[0]
            return dict(first) if isinstance(first, Mapping) else {"value": first}

        return cast(_DICT_STR_ANY, await self._invoke("read_pull_request", _read, acl_operation="read"))

    async def read_branch(self, repo: str, branch: str) -> dict[str, Any] | None:
        """Read one branch ref, returning ``None`` when the branch is absent."""
        _require_text(repo, "source_host.read_branch requires a non-empty repository reference")
        _require_text(branch, "source_host.read_branch requires a non-empty branch name")

        async def _read(connector: Any) -> dict[str, Any] | None:
            reader = getattr(connector, "get_branch", None)
            if not callable(reader):
                raise SourceHostAdapterError("source-host connector does not implement get_branch", error_code=_CAPABILITY_UNAVAILABLE_ERROR)
            found = await reader(repo, branch)
            if found is None:
                return None
            if not isinstance(found, Mapping):
                raise SourceHostAdapterError("source-host branch read returned a non-mapping record", error_code=_EMPTY_RESULT_ERROR)
            return dict(found)

        return cast("dict[str, Any] | None", await self._invoke("read_branch", _read, acl_operation="read"))

    async def find_pull_request(self, repo: str, *, head: str, base: str = "main") -> dict[str, Any] | None:
        """Find an open pull request from *head* into *base*, or ``None`` when absent."""
        _require_text(repo, "source_host.find_pull_request requires a non-empty repository reference")
        _require_text(head, "source_host.find_pull_request requires a non-empty head branch")
        _require_text(base, "source_host.find_pull_request requires a non-empty base branch")

        async def _find(connector: Any) -> dict[str, Any] | None:
            querier = getattr(connector, "query", None)
            if not callable(querier):
                raise SourceHostAdapterError("source-host connector does not implement query", error_code=_CAPABILITY_UNAVAILABLE_ERROR)
            owner = repo.split("/", 1)[0]
            result = await querier(
                ConnectorQuery(
                    resource="pulls",
                    filters={"repo": repo, "state": "open", "base": base, "head": f"{owner}:{head}"},
                ),
            )
            for raw in result.records:
                if _pull_request_matches(raw, repo, head, base):
                    return dict(raw)
            return None

        return cast("dict[str, Any] | None", await self._invoke("find_pull_request", _find, acl_operation="read"))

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
                raise SourceHostAdapterError("source-host connector does not implement create_branch", error_code=_CAPABILITY_UNAVAILABLE_ERROR)
            created = await creator(repo, branch, from_ref=from_ref)
            return dict(created) if isinstance(created, Mapping) else {"result": created}

        return cast(_DICT_STR_ANY, await self._invoke("create_branch", _branch, acl_operation="write"))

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

        return cast(_DICT_STR_ANY, await self._invoke(resource, _write_payload, acl_operation="write"))

    async def _invoke(self, operation: str, call: Callable[[Any], Awaitable[Any]], *, acl_operation: str) -> Any:
        connector = self._connector
        if connector is None:
            raise SourceHostConnectorUnboundError(f"source-host {operation} requires a bound source-host connector")
        self._acl.check(acl_operation)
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


def _first_mapping(records: Iterable[Any], message: str) -> dict[str, Any]:
    for record in records:
        if isinstance(record, Mapping):
            return dict(record)
        raise SourceHostAdapterError(message, error_code=_EMPTY_RESULT_ERROR)
    raise SourceHostAdapterError(message, error_code=_EMPTY_RESULT_ERROR)


def _translate_actions(actions: Sequence[Any]) -> list[dict[str, Any]]:
    translated: list[dict[str, Any]] = []
    for action in actions:
        if not isinstance(action, Mapping):
            raise SourceHostInputError("source_host.create_commit actions must be mappings")
        item = dict(action)
        if "path" in item and "file_path" not in item:
            item["file_path"] = item.pop("path")
        translated.append(item)
    return translated


def _gitlab_merge_request_matches(raw: Any, head: str, base: str) -> bool:
    if not isinstance(raw, Mapping):
        return False
    return raw.get("source_branch") == head and raw.get("target_branch") == base


def _gitlab_merge_request_record(raw: Mapping[str, Any]) -> dict[str, Any]:
    """Return a GitLab merge request with the port's canonical alias fields."""
    record = dict(raw)
    web_url = record.get("web_url")
    if isinstance(web_url, str) and web_url.strip() and not record.get("html_url"):
        record["html_url"] = web_url
    iid = record.get("iid")
    if isinstance(iid, int) and not isinstance(iid, bool) and "number" not in record:
        record["number"] = iid
    source_branch = record.get("source_branch")
    if isinstance(source_branch, str) and source_branch.strip() and not isinstance(record.get("head"), Mapping):
        record["head"] = {"ref": source_branch}
    target_branch = record.get("target_branch")
    if isinstance(target_branch, str) and target_branch.strip() and not isinstance(record.get("base"), Mapping):
        record["base"] = {"ref": target_branch}
    return record


def _is_gitlab_http_404(exc: ValueError) -> bool:
    """Whether *exc* is the connector's own HTTP 404 error message."""
    return str(exc).startswith("GitLab API HTTP 404:")


class GitLabSourceHostAdapter(SourceHostAdapter):
    """Adapts the existing GitLabConnector to the closed source-host port contract."""

    __all__ = [  # noqa: RUF012 - closed capability name list
        "manifest",
        "probe",
        "read_repository",
        "read_pull_request",
        "read_branch",
        "find_pull_request",
        "write_repository_file",
        "create_branch",
        "create_commit",
        "create_pull_request",
    ]

    def __init__(
        self,
        connector: Any | None = None,
        *,
        adapter_identity: str = GITLAB_SOURCE_HOST_BINDING,
        contract_version: str = SOURCE_HOST_CONTRACT_VERSION,
        adapter_version: str = REFERENCE_ADAPTER_VERSION,
        adapter_digest: str | None = None,
        required_capabilities: Iterable[str] | None = None,
        optional_capabilities: Iterable[str] | None = None,
        degraded_modes: Sequence[Mapping[str, Any]] | None = None,
        allowed_operations: object = None,
        visibility: str = "org",
        connector_type_id: str | None = None,
    ) -> None:
        resolved_degraded = named_binding_degraded_modes(Port.SOURCE_HOST, adapter_identity) if degraded_modes is None else degraded_modes
        super().__init__(
            connector,
            adapter_identity=adapter_identity,
            contract_version=contract_version,
            adapter_version=adapter_version,
            adapter_digest=adapter_digest,
            required_capabilities=SOURCE_HOST_REQUIRED_CAPABILITIES if required_capabilities is None else required_capabilities,
            optional_capabilities=SOURCE_HOST_OPTIONAL_CAPABILITIES if optional_capabilities is None else optional_capabilities,
            degraded_modes=resolved_degraded,
            allowed_operations=allowed_operations,
            visibility=visibility,
            connector_type_id=connector_type_id,
        )

    def probe(self) -> CapabilityProbeResult:
        """Observe the source-host capabilities the bound GitLab connector provides."""
        manifest = self.manifest()
        return probe_gitlab_source_host_connector(
            self._connector,
            manifest.supported_capabilities,
            contract_version=self._contract_version,
            acl=self._acl,
        )

    async def read_repository(self, repo: str, *, path: str | None = None, ref: str = "main") -> dict[str, Any]:
        """Read GitLab project metadata or one repository file."""
        _require_text(repo, "source_host.read_repository requires a non-empty repository reference")
        if path is None:

            async def _project(connector: Any) -> dict[str, Any]:
                result = await connector.query(ConnectorQuery(resource="project", filters={"project": repo}))
                return _first_mapping(result.records, "GitLab project query returned no record")

            return cast(_DICT_STR_ANY, await self._invoke("read_repository", _project, acl_operation="read"))
        _require_text(path, "source_host.read_repository path must not be blank")

        async def _file(connector: Any) -> dict[str, Any]:
            result = await connector.query(
                ConnectorQuery(resource="file", filters={"project": repo, "path": path, "ref": ref}),
            )
            return _first_mapping(result.records, "GitLab file query returned no record")

        return cast(_DICT_STR_ANY, await self._invoke("read_repository", _file, acl_operation="read"))

    async def read_pull_request(self, repo: str, pull_number: int | str) -> dict[str, Any]:
        """Read one GitLab merge request by project and IID."""
        _require_text(repo, "source_host.read_pull_request requires a non-empty repository reference")
        pull_ref = str(pull_number).strip()
        _require_text(pull_ref, "source_host.read_pull_request requires a non-empty pull request number")

        async def _read(connector: Any) -> dict[str, Any]:
            result = await connector.query(
                ConnectorQuery(resource="merge_request", filters={"project": repo, "iid": pull_ref}),
            )
            return _gitlab_merge_request_record(_first_mapping(result.records, "GitLab merge request query returned no record"))

        return cast(_DICT_STR_ANY, await self._invoke("read_pull_request", _read, acl_operation="read"))

    async def read_branch(self, repo: str, branch: str) -> dict[str, Any] | None:
        """Read one branch, returning ``None`` when GitLab reports it absent."""
        _require_text(repo, "source_host.read_branch requires a non-empty repository reference")
        _require_text(branch, "source_host.read_branch requires a non-empty branch name")

        async def _read(connector: Any) -> dict[str, Any] | None:
            try:
                result = await connector.query(
                    ConnectorQuery(resource="branch", filters={"project": repo, "name": branch}),
                )
            except ValueError as exc:
                if not _is_gitlab_http_404(exc):
                    raise
                # GitLab returns 404 for a missing branch AND for a missing
                # or unauthorised project. Confirm the project is accessible
                # before treating the 404 as a confirmed missing branch; a
                # project failure propagates (fail closed).
                await connector.query(ConnectorQuery(resource="project", filters={"project": repo}))
                return None
            if not result.records:
                return None
            return _first_mapping(result.records, "GitLab branch query returned a non-mapping record")

        return cast("dict[str, Any] | None", await self._invoke("read_branch", _read, acl_operation="read"))

    async def find_pull_request(self, repo: str, *, head: str, base: str = "main") -> dict[str, Any] | None:
        """Find an open GitLab merge request from *head* into *base*, or ``None``."""
        _require_text(repo, "source_host.find_pull_request requires a non-empty repository reference")
        _require_text(head, "source_host.find_pull_request requires a non-empty head branch")
        _require_text(base, "source_host.find_pull_request requires a non-empty base branch")

        async def _find(connector: Any) -> dict[str, Any] | None:
            cursor: str | None = None
            seen_cursors: set[str] = set()
            while True:
                result = await connector.query(
                    ConnectorQuery(
                        resource="merge_requests",
                        filters={
                            "project": repo,
                            "state": "opened",
                            "source_branch": head,
                            "target_branch": base,
                        },
                        cursor=cursor,
                    ),
                )
                for raw in result.records:
                    if _gitlab_merge_request_matches(raw, head, base):
                        return _gitlab_merge_request_record(raw)
                next_cursor = result.next_cursor
                if not next_cursor:
                    return None
                if next_cursor in seen_cursors:
                    raise SourceHostAdapterError(
                        f"GitLab merge request pagination repeated cursor {next_cursor!r}",
                        error_code="source_host.pagination_stalled",
                    )
                seen_cursors.add(next_cursor)
                cursor = next_cursor

        return cast("dict[str, Any] | None", await self._invoke("find_pull_request", _find, acl_operation="read"))

    async def write_repository_file(
        self,
        repo: str,
        path: str,
        content: str,
        *,
        message: str = "Update via Farna Control",
        sha: str | None = None,
    ) -> dict[str, Any]:
        """Write one repository file through GitLab's repository files API."""
        _require_text(repo, "source_host.write_repository_file requires a non-empty repository reference")
        _require_text(path, "source_host.write_repository_file requires a non-empty path")
        data: dict[str, Any] = {"project": repo, "path": path, "content": content, "message": message}
        if sha is not None:
            data["sha"] = sha
        return await self._write("file", data)

    async def create_branch(self, repo: str, branch: str, *, from_ref: str = "main") -> dict[str, Any]:
        """Create a GitLab repository branch from *from_ref*."""
        _require_text(repo, "source_host.create_branch requires a non-empty repository reference")
        _require_text(branch, "source_host.create_branch requires a non-empty branch name")
        return await self._write("branch", {"project": repo, "branch": branch, "ref": from_ref})

    async def create_commit(
        self,
        repo: str,
        actions: list[dict[str, Any]],
        *,
        ref: str = "main",
        message: str = "Update via Farna Control",
    ) -> dict[str, Any]:
        """Create a GitLab commit from port-shaped file actions."""
        _require_text(repo, "source_host.create_commit requires a non-empty repository reference")
        if not actions:
            raise SourceHostInputError("source_host.create_commit requires at least one action")
        translated = _translate_actions(actions)
        return await self._write(
            "commit",
            {"project": repo, "actions": translated, "ref": ref, "message": message},
        )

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
        """Open a GitLab merge request from *head* into *base*."""
        _require_text(repo, "source_host.create_pull_request requires a non-empty repository reference")
        _require_text(title, "source_host.create_pull_request requires a non-empty title")
        _require_text(head, "source_host.create_pull_request requires a non-empty head branch")
        _require_text(base, "source_host.create_pull_request requires a non-empty base branch")
        resolved_title = f"Draft: {title}" if draft else title
        data: dict[str, Any] = {
            "project": repo,
            "source_branch": head,
            "target_branch": base,
            "title": resolved_title,
        }
        if body is not None:
            data["description"] = body
        created = await self._write("merge_request", data)
        return _gitlab_merge_request_record(created)


def _require_text(value: str, message: str) -> None:
    if not isinstance(value, str) or not value.strip():
        raise SourceHostInputError(message)


__all__ = [
    "SOURCE_HOST_CONTRACT_VERSION",
    "SOURCE_HOST_PORT",
    "GitLabSourceHostAdapter",
    "SourceHostAdapter",
    "SourceHostAdapterError",
    "SourceHostConnectorUnboundError",
    "SourceHostInputError",
]
