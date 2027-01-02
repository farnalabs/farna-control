"""Provider-neutral code-source contract, capability matrix and adapters.

The contract describes onboarding primitives without leaking one forge's
terminology or semantics into callers. Each forge keeps its own transport and
authentication; this module enforces the declared provider matrix and maps
upstream failures to typed, provider-neutral errors.
"""

import difflib
from collections.abc import Mapping
from dataclasses import dataclass, field
from enum import StrEnum
from typing import Any

from farna.connectors.base import (
    ConnectorBase,
    ConnectorPartialWriteError,
    ConnectorPayload,
    ConnectorPermissionError,
    ConnectorQuery,
    ConnectorResult,
    ConnectorType,
    validate_code_source_number,
    validate_code_source_ref,
    validate_code_source_segment,
)

MAX_LIST_LIMIT = 100


class CodeSourceProvider(StrEnum):
    GITHUB = "github"
    GITLAB = "gitlab"
    GITEA = "gitea"
    FORGEJO = "forgejo"
    BITBUCKET = "bitbucket"
    AZURE_REPOS = "azure_repos"
    LOCAL = "local"


class CodeSourceCapability(StrEnum):
    RESOLVE_REF = "resolve_ref"
    REPOSITORY_METADATA = "repository_metadata"
    READ_FILE = "read_file"
    LIST_FILES = "list_files"
    LIST_REPOSITORIES = "list_repositories"
    LIST_BRANCHES = "list_branches"
    LIST_PULL_REQUESTS = "list_pull_requests"
    GET_PULL_REQUEST = "get_pull_request"
    CREATE_BRANCH = "create_branch"
    PUSH_BRANCH = "push_branch"
    CREATE_PULL_REQUEST = "create_pull_request"
    POST_PULL_REQUEST_REVIEW = "post_pull_request_review"
    TRACKER_READ = "tracker_read"


_ALL_FORGE_CAPABILITIES = frozenset(
    {
        CodeSourceCapability.RESOLVE_REF,
        CodeSourceCapability.REPOSITORY_METADATA,
        CodeSourceCapability.READ_FILE,
        CodeSourceCapability.LIST_FILES,
        CodeSourceCapability.LIST_REPOSITORIES,
        CodeSourceCapability.LIST_BRANCHES,
        CodeSourceCapability.LIST_PULL_REQUESTS,
        CodeSourceCapability.GET_PULL_REQUEST,
        CodeSourceCapability.CREATE_BRANCH,
        CodeSourceCapability.PUSH_BRANCH,
        CodeSourceCapability.CREATE_PULL_REQUEST,
        CodeSourceCapability.POST_PULL_REQUEST_REVIEW,
        CodeSourceCapability.TRACKER_READ,
    },
)

CODE_SOURCE_CAPABILITIES: dict[CodeSourceProvider, frozenset[CodeSourceCapability]] = {
    CodeSourceProvider.GITHUB: _ALL_FORGE_CAPABILITIES,
    CodeSourceProvider.GITLAB: _ALL_FORGE_CAPABILITIES,
    CodeSourceProvider.GITEA: _ALL_FORGE_CAPABILITIES,
    CodeSourceProvider.FORGEJO: _ALL_FORGE_CAPABILITIES,
    CodeSourceProvider.BITBUCKET: _ALL_FORGE_CAPABILITIES,
    CodeSourceProvider.AZURE_REPOS: frozenset(
        {
            CodeSourceCapability.RESOLVE_REF,
            CodeSourceCapability.REPOSITORY_METADATA,
            CodeSourceCapability.READ_FILE,
            CodeSourceCapability.LIST_FILES,
            CodeSourceCapability.LIST_REPOSITORIES,
            CodeSourceCapability.LIST_BRANCHES,
            CodeSourceCapability.LIST_PULL_REQUESTS,
            CodeSourceCapability.GET_PULL_REQUEST,
            CodeSourceCapability.CREATE_BRANCH,
            CodeSourceCapability.PUSH_BRANCH,
            CodeSourceCapability.CREATE_PULL_REQUEST,
        },
    ),
    CodeSourceProvider.LOCAL: frozenset(
        {
            CodeSourceCapability.READ_FILE,
            CodeSourceCapability.LIST_FILES,
        },
    ),
}

_CONNECTOR_PROVIDER: dict[ConnectorType, CodeSourceProvider] = {
    ConnectorType.GITHUB: CodeSourceProvider.GITHUB,
    ConnectorType.GITLAB: CodeSourceProvider.GITLAB,
    ConnectorType.GITEA: CodeSourceProvider.GITEA,
    ConnectorType.FORGEJO: CodeSourceProvider.FORGEJO,
    ConnectorType.BITBUCKET: CodeSourceProvider.BITBUCKET,
    ConnectorType.AZURE_REPOS: CodeSourceProvider.AZURE_REPOS,
    ConnectorType.FILESYSTEM: CodeSourceProvider.LOCAL,
}

_LIST_RESOURCES: dict[str, dict[CodeSourceProvider, str]] = {
    "repositories": {
        CodeSourceProvider.GITHUB: "repos",
        CodeSourceProvider.GITLAB: "projects",
        CodeSourceProvider.GITEA: "repos",
        CodeSourceProvider.FORGEJO: "repos",
        CodeSourceProvider.BITBUCKET: "repos",
        CodeSourceProvider.AZURE_REPOS: "repos",
    },
    "branches": {
        CodeSourceProvider.GITHUB: "branches",
        CodeSourceProvider.GITLAB: "branches",
        CodeSourceProvider.GITEA: "branches",
        CodeSourceProvider.FORGEJO: "branches",
        CodeSourceProvider.BITBUCKET: "branches",
        CodeSourceProvider.AZURE_REPOS: "branches",
    },
    "pull_requests": {
        CodeSourceProvider.GITHUB: "pulls",
        CodeSourceProvider.GITLAB: "merge_requests",
        CodeSourceProvider.GITEA: "pulls",
        CodeSourceProvider.FORGEJO: "pulls",
        CodeSourceProvider.BITBUCKET: "pulls",
        CodeSourceProvider.AZURE_REPOS: "pulls",
    },
}

_OPEN_STATE = {
    CodeSourceProvider.GITHUB: "open",
    CodeSourceProvider.GITLAB: "opened",
    CodeSourceProvider.GITEA: "open",
    CodeSourceProvider.FORGEJO: "open",
    CodeSourceProvider.BITBUCKET: "OPEN",
    CodeSourceProvider.AZURE_REPOS: "active",
}


class CodeSourceError(ValueError):
    """Base class for typed code-source contract failures."""

    error_code = "code_source_error"


class UnsupportedCodeSourceCapabilityError(CodeSourceError):
    """The selected provider does not declare an operation."""

    error_code = "unsupported_capability"

    def __init__(self, provider: CodeSourceProvider, capability: CodeSourceCapability) -> None:
        self.provider = provider
        self.capability = capability
        super().__init__(f"{provider.value} does not support code-source capability {capability.value!r}")


class CodeSourceNotFoundError(CodeSourceError):
    error_code = "not_found"


class CodeSourceAccessDeniedError(CodeSourceError):
    error_code = "no_access"


class CodeSourceRateLimitError(CodeSourceError):
    error_code = "rate_limited"


class CodeSourceMissingScopeError(CodeSourceError):
    error_code = "missing_scope"


class CodeSourceProviderError(CodeSourceError):
    error_code = "provider_error"


class CodeSourceValidationError(CodeSourceError):
    error_code = "validation_failed"


def _validate_local_location(source: "CodeSource") -> None:
    if not source.workspace:
        raise ValueError("local code sources require a workspace path or reference")
    if source.owner or source.repository:
        raise ValueError("local code sources cannot use owner/repository")


def _validate_remote_location(source: "CodeSource") -> None:
    if not source.repository:
        raise ValueError(f"{source.provider.value} code sources require a repository")
    if source.provider is not CodeSourceProvider.GITLAB and not source.owner:
        if source.provider is CodeSourceProvider.BITBUCKET:
            role = "workspace"
        elif source.provider is CodeSourceProvider.AZURE_REPOS:
            role = "project"
        else:
            role = "owner"
        raise ValueError(f"{source.provider.value} code sources require owner ({role})")


def _apply_declared_capabilities(source: "CodeSource") -> None:
    declared = frozenset(source.capabilities)
    unsupported = declared - CODE_SOURCE_CAPABILITIES[source.provider]
    if unsupported:
        capability = min(unsupported, key=lambda item: item.value)
        raise UnsupportedCodeSourceCapabilityError(source.provider, capability)
    object.__setattr__(source, "capabilities", declared)


@dataclass(frozen=True)
class CodeSource:
    """A provider-neutral source location supplied during onboarding."""

    provider: CodeSourceProvider
    repository: str | None = None
    owner: str | None = None
    workspace: str | None = None
    ref: str = "main"
    credential_ref: str | None = None
    subfolder: str | None = None
    capabilities: frozenset[CodeSourceCapability] = field(default_factory=frozenset)

    def __post_init__(self) -> None:
        if self.provider is CodeSourceProvider.LOCAL:
            _validate_local_location(self)
        else:
            _validate_remote_location(self)
        if not self.ref.strip():
            raise ValueError("code-source ref must be non-empty")
        _apply_declared_capabilities(self)

    @property
    def location(self) -> str:
        if self.provider is CodeSourceProvider.LOCAL:
            return self.workspace or ""
        if self.owner:
            return f"{self.owner}/{self.repository}"
        return self.repository or ""

    def require(self, capability: CodeSourceCapability) -> None:
        if capability not in CODE_SOURCE_CAPABILITIES[self.provider] or capability not in self.capabilities:
            raise UnsupportedCodeSourceCapabilityError(self.provider, capability)


@dataclass
class CodeSourceList:
    provider: CodeSourceProvider
    items: list[dict[str, Any]] = field(default_factory=list)
    next_cursor: str | None = None
    limit: int = 50


@dataclass(frozen=True)
class CodeSourceOperationParams:
    owner: str | None = None
    repository: str | None = None
    workspace: str | None = None
    ref: str = "main"
    subfolder: str | None = None
    path: str | None = None
    number: str | None = None
    branch: str | None = None
    from_ref: str = "main"
    title: str = ""
    source_branch: str = ""
    target_branch: str = "main"
    description: str = ""
    content: str = ""
    message: str = "Update via Farna Control"
    decision: str = "comment"
    body: str = ""
    limit: int = 50
    cursor: str | None = None


def provider_for_connector(connector_type: ConnectorType | str) -> CodeSourceProvider:
    """Map a native connector type to a code-source provider, fail closed."""
    try:
        connector = ConnectorType(connector_type)
    except ValueError as exc:
        raise CodeSourceError(f"connector {connector_type!r} is not a code-source provider") from exc
    try:
        return _CONNECTOR_PROVIDER[connector]
    except KeyError as exc:
        raise CodeSourceError(f"connector {connector.value!r} is not a code-source provider") from exc


def capabilities_for_connector(connector_type: ConnectorType | str) -> frozenset[CodeSourceCapability]:
    return CODE_SOURCE_CAPABILITIES[provider_for_connector(connector_type)]


def require_capability(provider: CodeSourceProvider, capability: CodeSourceCapability) -> None:
    if capability not in CODE_SOURCE_CAPABILITIES[provider]:
        raise UnsupportedCodeSourceCapabilityError(provider, capability)


def list_query_resource(provider: CodeSourceProvider, kind: str) -> str:
    """Return the existing connector query resource for a bounded listing."""
    capability = {
        "repositories": CodeSourceCapability.LIST_REPOSITORIES,
        "branches": CodeSourceCapability.LIST_BRANCHES,
        "pull_requests": CodeSourceCapability.LIST_PULL_REQUESTS,
    }.get(kind)
    if capability is None:
        raise ValueError(f"unsupported code-source listing kind: {kind!r}")
    require_capability(provider, capability)
    return _LIST_RESOURCES[kind][provider]


_BASE_TERMINOLOGY: dict[str, str] = {
    "repository": "repository",
    "pull_request": "pull request",
    "review": "review",
}


def native_terminology(provider: CodeSourceProvider) -> dict[str, str]:
    """UI nouns that preserve each provider's native terminology."""
    if provider is CodeSourceProvider.GITLAB:
        return {**_BASE_TERMINOLOGY, "repository": "project", "pull_request": "merge request", "review": "approval"}
    if provider is CodeSourceProvider.AZURE_REPOS:
        return {**_BASE_TERMINOLOGY, "review": "approval"}
    return dict(_BASE_TERMINOLOGY)


def capability_for_operation(operation: str) -> CodeSourceCapability | None:
    """The declared capability a code-source operation requires, if known."""
    return _OPERATION_CAPABILITIES.get(operation)


_PROVIDER_ERROR_CODES: dict[str, tuple[type[CodeSourceError], str]] = {
    "not_found": (CodeSourceNotFoundError, "resource not found"),
    "rate_limited": (CodeSourceRateLimitError, "rate limit exceeded"),
    "insufficient_scope": (CodeSourceMissingScopeError, "token is missing required scope"),
    "token_expired": (CodeSourceAccessDeniedError, "authentication failed"),
    "authentication_failed": (CodeSourceAccessDeniedError, "authentication failed"),
}


def _error_for_provider_code(provider: CodeSourceProvider, error_code: Any) -> CodeSourceError | None:
    mapped = _PROVIDER_ERROR_CODES.get(error_code) if isinstance(error_code, str) else None
    if mapped is not None:
        error_class, message = mapped
        return error_class(f"{provider.value} {message}")
    if error_code in {"circuit_open", "network_error", "api_error", "not_modified"}:
        return CodeSourceProviderError(f"{provider.value} request failed ({error_code})")
    return None


def _error_for_status(provider: CodeSourceProvider, status: int | None, text: str) -> CodeSourceError | None:
    if status == 404:
        return CodeSourceNotFoundError(f"{provider.value} resource not found")
    if status == 401:
        return CodeSourceAccessDeniedError(f"{provider.value} authentication failed")
    if status == 403:
        if "scope" in text:
            return CodeSourceMissingScopeError(f"{provider.value} token is missing required scope")
        return CodeSourceAccessDeniedError(f"{provider.value} access denied")
    if status == 429:
        return CodeSourceRateLimitError(f"{provider.value} rate limit exceeded")
    return None


def _error_for_text(provider: CodeSourceProvider, exc: Exception, text: str) -> CodeSourceError | None:
    if type(exc).__name__ == "PathTraversalError":
        return CodeSourceAccessDeniedError(f"{provider.value} path escapes the configured workspace")
    if "requires scope" in text or "missing required" in text:
        return CodeSourceMissingScopeError(f"{provider.value} token is missing required scope")
    if "rate limit" in text:
        return CodeSourceRateLimitError(f"{provider.value} rate limit exceeded")
    if "not found" in text:
        return CodeSourceNotFoundError(f"{provider.value} resource not found")
    if "permission denied" in text:
        return CodeSourceAccessDeniedError(f"{provider.value} access denied")
    if isinstance(exc, ValueError) and not any(marker in text for marker in ("api", "http", "timeout", "connection", "network", "failed", "upstream")):
        return CodeSourceValidationError(str(exc)[:200])
    return None


def map_provider_error(provider: CodeSourceProvider, exc: Exception) -> CodeSourceError:
    """Translate provider/transport failures into typed, safe errors."""
    if isinstance(exc, CodeSourceError):
        return exc
    by_code = _error_for_provider_code(provider, getattr(exc, "error_code", None))
    if by_code is not None:
        return by_code
    response = getattr(exc, "response", None)
    response_text = getattr(response, "text", "") if response is not None else ""
    text = f"{exc} {response_text}".lower()
    by_status = _error_for_status(provider, _status_code(exc), text)
    if by_status is not None:
        return by_status
    by_text = _error_for_text(provider, exc, text)
    if by_text is not None:
        return by_text
    return CodeSourceProviderError(f"{provider.value} request failed ({type(exc).__name__})")


def _status_code(exc: Exception) -> int | None:
    status = getattr(exc, "status_code", None)
    if isinstance(status, int):
        return status
    response = getattr(exc, "response", None)
    if response is not None and isinstance(getattr(response, "status_code", None), int):
        return int(response.status_code)
    if isinstance(exc, ValueError):
        text = str(exc)
        for code in (401, 403, 404, 429):
            if f"HTTP {code}" in text:
                return code
    return None


_OPERATION_CAPABILITIES: dict[str, CodeSourceCapability] = {
    "list_repositories": CodeSourceCapability.LIST_REPOSITORIES,
    "list_branches": CodeSourceCapability.LIST_BRANCHES,
    "list_open_pull_requests": CodeSourceCapability.LIST_PULL_REQUESTS,
    "get_repository": CodeSourceCapability.REPOSITORY_METADATA,
    "resolve_ref": CodeSourceCapability.RESOLVE_REF,
    "read_file": CodeSourceCapability.READ_FILE,
    "list_files": CodeSourceCapability.LIST_FILES,
    "get_pull_request": CodeSourceCapability.GET_PULL_REQUEST,
    "get_pull_request_diff": CodeSourceCapability.GET_PULL_REQUEST,
    "list_pull_request_files": CodeSourceCapability.GET_PULL_REQUEST,
    "list_checks": CodeSourceCapability.GET_PULL_REQUEST,
    "list_pull_request_reviews": CodeSourceCapability.GET_PULL_REQUEST,
    "create_branch": CodeSourceCapability.CREATE_BRANCH,
    "push_branch": CodeSourceCapability.PUSH_BRANCH,
    "create_pull_request": CodeSourceCapability.CREATE_PULL_REQUEST,
    "post_pull_request_review": CodeSourceCapability.POST_PULL_REQUEST_REVIEW,
    "tracker_read": CodeSourceCapability.TRACKER_READ,
}


def _capability_for_method(method: str) -> CodeSourceCapability:
    return _OPERATION_CAPABILITIES[method]


def _validated_ref(value: str, label: str = "ref") -> str:
    try:
        return validate_code_source_ref(value)
    except ValueError as exc:
        raise CodeSourceValidationError(f"invalid {label}: {exc}") from exc


def _validated_segment(value: str, label: str, *, allow_slash: bool = False) -> str:
    try:
        return validate_code_source_segment(value, label, allow_slash=allow_slash)
    except ValueError as exc:
        raise CodeSourceValidationError(f"invalid {label}: {exc}") from exc


def _validated_number(value: str) -> str:
    try:
        return validate_code_source_number(value)
    except ValueError as exc:
        raise CodeSourceValidationError(str(exc)) from exc


class CodeSourceAdapter:
    """Provider-neutral operations over one authenticated connector.

    Each operation checks the declared provider capability before touching the
    connector. Missing operations therefore fail closed with
    :class:`UnsupportedCodeSourceCapabilityError` rather than falling back to a
    different forge's semantics.
    """

    def __init__(
        self,
        connector: ConnectorBase,
        provider: CodeSourceProvider,
        *,
        owner: str | None = None,
        repository: str | None = None,
        workspace: str | None = None,
    ) -> None:
        self._connector = connector
        self.provider = provider
        self._owner = owner
        self._repository = repository
        self._workspace = workspace

    @property
    def default_owner(self) -> str | None:
        return self._owner

    @property
    def default_repository(self) -> str | None:
        return self._repository

    def _require(self, method: str) -> None:
        require_capability(self.provider, _capability_for_method(method))

    def _location(self, repository: str | None, owner: str | None) -> tuple[str | None, str | None]:
        repo = repository or self._repository
        own = owner or self._owner
        if self.provider is CodeSourceProvider.LOCAL:
            return own, repo
        if not repo:
            raise CodeSourceError(f"{self.provider.value} operation requires a repository")
        if self.provider is not CodeSourceProvider.GITLAB and not own:
            raise CodeSourceError(f"{self.provider.value} operation requires an owner/workspace/project")
        allows_slash = self.provider is CodeSourceProvider.GITLAB
        safe_repo = _validated_segment(repo, "repository", allow_slash=allows_slash)
        safe_owner = _validated_segment(own, "owner", allow_slash=allows_slash) if own else None
        return safe_owner, safe_repo

    def _repository_filters(self, repository: str | None = None, owner: str | None = None) -> dict[str, Any]:
        own, repo = self._location(repository, owner)
        match self.provider:
            case CodeSourceProvider.GITHUB | CodeSourceProvider.GITEA | CodeSourceProvider.FORGEJO:
                return {"repo": f"{own}/{repo}"}
            case CodeSourceProvider.GITLAB:
                return {"project": f"{own}/{repo}" if own else repo}
            case CodeSourceProvider.BITBUCKET:
                return {"workspace": own, "repo": repo}
            case CodeSourceProvider.AZURE_REPOS:
                return {"project": own, "repo": repo}
            case _:
                return {"path": self._workspace or ""}

    async def _query(self, method: str, resource: str, filters: dict[str, Any], limit: int, cursor: str | None = None) -> ConnectorResult:
        self._require(method)
        if not 1 <= limit <= MAX_LIST_LIMIT:
            raise CodeSourceValidationError(f"code-source list limit must be between 1 and {MAX_LIST_LIMIT}")
        try:
            return await self._connector.query(
                ConnectorQuery(resource=resource, filters=filters, limit=limit, cursor=cursor),
            )
        except ConnectorPermissionError:
            raise
        except Exception as exc:
            raise map_provider_error(self.provider, exc) from exc

    async def _write(self, method: str, resource: str, data: dict[str, Any]) -> dict[str, Any]:
        self._require(method)
        try:
            return await self._connector.write_code_source(ConnectorPayload(resource=resource, data=data))
        except (ConnectorPermissionError, ConnectorPartialWriteError):
            raise
        except Exception as exc:
            raise map_provider_error(self.provider, exc) from exc

    async def list_repositories(self, *, limit: int = 50, cursor: str | None = None, owner: str | None = None) -> CodeSourceList:
        require_capability(self.provider, CodeSourceCapability.LIST_REPOSITORIES)
        filters: dict[str, Any] = {}
        if self.provider is CodeSourceProvider.BITBUCKET:
            workspace = owner or self._owner
            if not workspace:
                raise CodeSourceError("bitbucket repository listing requires a workspace")
            filters["workspace"] = _validated_segment(workspace, "workspace")
        elif self.provider is CodeSourceProvider.AZURE_REPOS:
            project = owner or self._owner
            if not project:
                raise CodeSourceError("azure_repos repository listing requires a project")
            filters["project"] = _validated_segment(project, "project")
        result = await self._query("list_repositories", list_query_resource(self.provider, "repositories"), filters, limit, cursor)
        return CodeSourceList(provider=self.provider, items=[_normalise_item("repositories", record) for record in result.records], next_cursor=result.next_cursor, limit=limit)

    async def list_branches(self, *, repository: str | None = None, owner: str | None = None, limit: int = 50, cursor: str | None = None) -> CodeSourceList:
        result = await self._query("list_branches", list_query_resource(self.provider, "branches"), self._repository_filters(repository, owner), limit, cursor)
        return CodeSourceList(provider=self.provider, items=[_normalise_item("branches", record) for record in result.records], next_cursor=result.next_cursor, limit=limit)

    async def list_open_pull_requests(self, *, repository: str | None = None, owner: str | None = None, limit: int = 50, cursor: str | None = None) -> CodeSourceList:
        self._require("list_open_pull_requests")
        filters = self._repository_filters(repository, owner)
        filters["state"] = _OPEN_STATE[self.provider]
        result = await self._query("list_open_pull_requests", list_query_resource(self.provider, "pull_requests"), filters, limit, cursor)
        return CodeSourceList(provider=self.provider, items=[_normalise_item("pull_requests", record) for record in result.records], next_cursor=result.next_cursor, limit=limit)

    async def get_repository(self, *, repository: str | None = None, owner: str | None = None) -> dict[str, Any]:
        result = await self._query("get_repository", "repo", self._repository_filters(repository, owner), 1)
        record = _single_record(self.provider, result.records, "repository")
        return _normalise_item("repositories", record)

    async def resolve_ref(self, ref: str | None = None, *, repository: str | None = None, owner: str | None = None) -> dict[str, Any]:
        filters = self._repository_filters(repository, owner)
        filters["ref"] = _validated_ref(ref or "main")
        result = await self._query("resolve_ref", "ref", filters, 1)
        record = _single_record(self.provider, result.records, "ref")
        return _normalise_item("branches", record)

    async def read_file(self, path: str, *, ref: str | None = None, repository: str | None = None, owner: str | None = None) -> dict[str, Any]:
        safe_path = _validated_ref(path, "path")
        if self.provider is CodeSourceProvider.LOCAL:
            result = await self._query("read_file", "file", {"path": safe_path}, 1)
            return _single_record(self.provider, result.records, "file")
        filters = self._repository_filters(repository, owner)
        filters["path"] = safe_path
        filters["ref"] = _validated_ref(ref or "main")
        result = await self._query("read_file", "file", filters, 1)
        return _single_record(self.provider, result.records, "file")

    async def list_files(self, *, ref: str | None = None, subfolder: str | None = None, repository: str | None = None, owner: str | None = None, limit: int = 100, cursor: str | None = None) -> CodeSourceList:
        if self.provider is CodeSourceProvider.LOCAL:
            local_path = _validated_ref(subfolder, "subfolder") if subfolder else "."
            result = await self._query("list_files", "directory", {"path": local_path}, limit, cursor)
            return CodeSourceList(provider=self.provider, items=result.records, next_cursor=result.next_cursor, limit=limit)
        filters = self._repository_filters(repository, owner)
        filters["ref"] = _validated_ref(ref or "main")
        if subfolder:
            filters["path"] = _validated_ref(subfolder, "subfolder")
        filters["recursive"] = True
        result = await self._query("list_files", "tree", filters, limit, cursor)
        return CodeSourceList(provider=self.provider, items=result.records, next_cursor=result.next_cursor, limit=limit)

    def _pull_request_filters(
        self,
        number: str,
        repository: str | None,
        owner: str | None,
    ) -> tuple[str, dict[str, Any]]:
        safe_number = _validated_number(number)
        filters = self._repository_filters(repository, owner)
        filters["pull_number"] = safe_number
        filters["iid"] = safe_number
        return safe_number, filters

    async def get_pull_request(self, number: str, *, repository: str | None = None, owner: str | None = None) -> dict[str, Any]:
        _, filters = self._pull_request_filters(number, repository, owner)
        resource = "merge_request" if self.provider is CodeSourceProvider.GITLAB else "pull"
        result = await self._query("get_pull_request", resource, filters, 1)
        record = _single_record(self.provider, result.records, "pull request")
        return _normalise_item("pull_requests", record)

    async def get_pull_request_diff(self, number: str, *, repository: str | None = None, owner: str | None = None) -> str:
        _, filters = self._pull_request_filters(number, repository, owner)
        if self.provider is CodeSourceProvider.AZURE_REPOS:
            return await self._azure_pull_request_diff(number, repository=repository, owner=owner)
        result = await self._query("get_pull_request_diff", "pr_diff", filters, 1)
        record = _single_record(self.provider, result.records, "pull request diff")
        diff = record.get("diff")
        if not isinstance(diff, str):
            raise CodeSourceValidationError(f"{self.provider.value} pull request diff response is not text")
        return diff

    async def _azure_pull_request_diff(self, number: str, *, repository: str | None, owner: str | None) -> str:
        pull_request = await self.get_pull_request(number, repository=repository, owner=owner)
        source_ref = str(pull_request.get("source_branch") or pull_request.get("head_sha") or "").strip()
        target_ref = str(pull_request.get("target_branch") or "").strip()
        if not source_ref or not target_ref:
            raise CodeSourceValidationError(f"azure_repos pull request {number} is missing a source or target ref to diff")
        files = await self.list_pull_request_files(number, repository=repository, owner=owner)
        chunks: list[str] = []
        for item in files.items:
            path = str(item.get("path") or "")
            if not path:
                continue
            before = await self._pull_request_file_text(path, target_ref, repository=repository, owner=owner)
            after = await self._pull_request_file_text(path, source_ref, repository=repository, owner=owner)
            chunks.extend(difflib.unified_diff(before.splitlines(), after.splitlines(), fromfile=f"a/{path}", tofile=f"b/{path}", lineterm=""))
        return "\n".join(chunks)

    async def _pull_request_file_text(self, path: str, ref: str, *, repository: str | None, owner: str | None) -> str:
        try:
            record = await self.read_file(path, ref=ref, repository=repository, owner=owner)
        except CodeSourceNotFoundError:
            return ""
        return str(record.get("content") or "")

    async def list_pull_request_files(
        self,
        number: str,
        *,
        repository: str | None = None,
        owner: str | None = None,
        limit: int = 100,
        cursor: str | None = None,
    ) -> CodeSourceList:
        _, filters = self._pull_request_filters(number, repository, owner)
        result = await self._query("list_pull_request_files", "pr_files", filters, limit, cursor)
        items = [_normalise_pull_request_file(record) for record in result.records]
        return CodeSourceList(provider=self.provider, items=items, next_cursor=result.next_cursor, limit=limit)

    async def list_checks(
        self,
        number: str,
        ref: str,
        *,
        repository: str | None = None,
        owner: str | None = None,
        limit: int = 100,
        cursor: str | None = None,
    ) -> CodeSourceList:
        _, filters = self._pull_request_filters(number, repository, owner)
        safe_ref = _validated_ref(ref, "ref")
        filters["ref"] = safe_ref
        filters["sha"] = safe_ref
        result = await self._query("list_checks", "checks", filters, limit, cursor)
        items = [_normalise_check(record) for record in result.records]
        return CodeSourceList(provider=self.provider, items=items, next_cursor=result.next_cursor, limit=limit)

    async def list_pull_request_reviews(
        self,
        number: str,
        *,
        repository: str | None = None,
        owner: str | None = None,
        limit: int = 50,
        cursor: str | None = None,
    ) -> CodeSourceList:
        _, filters = self._pull_request_filters(number, repository, owner)
        result = await self._query("list_pull_request_reviews", "pull_reviews", filters, limit, cursor)
        items = [_normalise_review(record) for record in result.records]
        return CodeSourceList(provider=self.provider, items=items, next_cursor=result.next_cursor, limit=limit)

    async def create_branch(self, branch: str, *, from_ref: str = "main", repository: str | None = None, owner: str | None = None) -> dict[str, Any]:
        safe_branch = _validated_ref(branch, "branch")
        safe_from_ref = _validated_ref(from_ref or "main", "from_ref")
        filters = self._repository_filters(repository, owner)
        data: dict[str, Any] = {**filters, "branch": safe_branch, "from_ref": safe_from_ref, "ref": safe_from_ref}
        return await self._write("create_branch", "branch", data)

    async def push_branch(self, branch: str, path: str, content: str, *, message: str = "Update via Farna Control", repository: str | None = None, owner: str | None = None) -> dict[str, Any]:
        own, repo = self._location(repository, owner)
        safe_branch = _validated_ref(branch, "branch")
        safe_path = _validated_ref(path, "path")
        if self.provider is CodeSourceProvider.GITHUB:
            return await self._write(
                "push_branch",
                "commit",
                {
                    "repo": f"{own}/{repo}",
                    "ref": safe_branch,
                    "message": message,
                    "actions": [{"action": "create", "path": safe_path, "content": content}],
                },
            )
        filters = self._repository_filters(repository, owner)
        data: dict[str, Any] = {**filters, "path": safe_path, "content": content, "message": message, "branch": safe_branch, "ref": safe_branch}
        return await self._write("push_branch", "file", data)

    async def create_pull_request(self, title: str, source_branch: str, target_branch: str = "main", *, description: str = "", repository: str | None = None, owner: str | None = None) -> dict[str, Any]:
        self._require("create_pull_request")
        safe_source = _validated_ref(source_branch, "source_branch")
        safe_target = _validated_ref(target_branch or "main", "target_branch")
        filters = self._repository_filters(repository, owner)
        match self.provider:
            case CodeSourceProvider.GITHUB:
                return await self._write("create_pull_request", "pr", {**filters, "title": title, "head": safe_source, "base": safe_target, "body": description})
            case CodeSourceProvider.GITLAB:
                return await self._write("create_pull_request", "merge_request", {**filters, "title": title, "source_branch": safe_source, "target_branch": safe_target, "description": description})
            case CodeSourceProvider.GITEA | CodeSourceProvider.FORGEJO:
                return await self._write("create_pull_request", "pull", {**filters, "title": title, "head": safe_source, "base": safe_target, "body": description})
            case _:
                return await self._write("create_pull_request", "pull", {**filters, "title": title, "source_branch": safe_source, "target_branch": safe_target, "description": description})

    async def _post_github_review(self, filters: dict[str, Any], safe_number: str, decision_key: str, body: str) -> dict[str, Any]:
        events = {"approve": "APPROVE", "request_changes": "REQUEST_CHANGES", "comment": "COMMENT"}
        event = events.get(decision_key)
        if event is None:
            raise CodeSourceValidationError("github review decision must be one of approve, request_changes, comment")
        return await self._write("post_pull_request_review", "pr_review", {**filters, "pull_number": safe_number, "event": event, "body": body})

    async def _post_gitlab_review(self, filters: dict[str, Any], safe_number: str, decision_key: str, body: str) -> dict[str, Any]:
        if decision_key == "comment":
            return await self._write("post_pull_request_review", "mr_comment", {**filters, "iid": safe_number, "body": body})
        if decision_key not in {"approve", "request_changes"}:
            raise CodeSourceValidationError("gitlab review decision must be one of approve, request_changes, comment")
        return await self._write("post_pull_request_review", "mr_review", {**filters, "iid": safe_number, "decision": decision_key, "body": body})

    async def _post_gitea_review(self, filters: dict[str, Any], safe_number: str, decision_key: str, body: str) -> dict[str, Any]:
        events = {"approve": "APPROVED", "request_changes": "REQUEST_CHANGES", "comment": "COMMENT"}
        event = events.get(decision_key)
        if event is None:
            raise CodeSourceValidationError(f"{self.provider.value} review decision must be one of approve, request_changes, comment")
        return await self._write("post_pull_request_review", "review", {**filters, "pull_number": safe_number, "index": safe_number, "event": event, "body": body})

    async def post_pull_request_review(self, number: str, decision: str, *, body: str = "", repository: str | None = None, owner: str | None = None) -> dict[str, Any]:
        safe_number = _validated_number(number)
        decision_key = decision.strip().lower() if isinstance(decision, str) else ""
        filters = self._repository_filters(repository, owner)
        match self.provider:
            case CodeSourceProvider.GITHUB:
                return await self._post_github_review(filters, safe_number, decision_key, body)
            case CodeSourceProvider.GITLAB:
                return await self._post_gitlab_review(filters, safe_number, decision_key, body)
            case CodeSourceProvider.GITEA | CodeSourceProvider.FORGEJO:
                return await self._post_gitea_review(filters, safe_number, decision_key, body)
            case CodeSourceProvider.BITBUCKET:
                if decision_key not in {"approve", "request_changes", "comment"}:
                    raise CodeSourceValidationError("bitbucket review decision must be one of approve, request_changes, comment")
                return await self._write("post_pull_request_review", "pull_review", {**filters, "pull_number": safe_number, "decision": decision_key, "body": body})
            case _:
                raise UnsupportedCodeSourceCapabilityError(self.provider, CodeSourceCapability.POST_PULL_REQUEST_REVIEW)

    async def tracker_read(self, *, repository: str | None = None, owner: str | None = None, limit: int = 50, cursor: str | None = None) -> CodeSourceList:
        self._require("tracker_read")
        filters = self._repository_filters(repository, owner)
        filters["state"] = "open" if self.provider is CodeSourceProvider.BITBUCKET else _OPEN_STATE[self.provider]
        result = await self._query("tracker_read", "issues", filters, limit, cursor)
        return CodeSourceList(provider=self.provider, items=result.records, next_cursor=result.next_cursor, limit=limit)


def _single_record(provider: CodeSourceProvider, records: list[dict[str, Any]], resource: str) -> dict[str, Any]:
    if not records:
        raise CodeSourceNotFoundError(f"{provider.value} {resource} not found")
    return records[0]


_REFS_HEADS_PREFIX = "refs/heads/"


def _strip_refs_heads(value: Any) -> Any:
    if isinstance(value, str) and value.startswith(_REFS_HEADS_PREFIX):
        return value.removeprefix(_REFS_HEADS_PREFIX)
    return value


def _normalise_repository(record: Mapping[str, Any]) -> dict[str, Any]:
    name = _first(record, "full_name", "path_with_namespace", "name_with_namespace", "name", "slug")
    default_branch = _strip_refs_heads(_first(record, "default_branch", "defaultBranch") or _deep_get(record, "mainbranch", "name"))
    return {
        "id": _scalar(_first(record, "id", "uuid", "numId", "repo_id", "name")),
        "name": _scalar(name),
        "url": _scalar(_first(record, "html_url", "web_url", "clone_url", "webUrl", "remoteUrl", "link") or _nested(record.get("links"), "html", "href")),
        "default_branch": _scalar(default_branch),
    }


def _normalise_branch(record: Mapping[str, Any]) -> dict[str, Any]:
    commit = record.get("commit")
    target = record.get("target")
    name = _strip_refs_heads(_first(record, "name", "branch", "ref"))
    return {
        "name": _scalar(name),
        "commit_sha": _scalar(_first(record, "sha", "objectId", "commit_sha") or _nested(commit, "sha") or _nested(commit, "id") or _nested(target, "hash")),
        "protected": bool(record.get("protected", record.get("is_protected", False))),
    }


def _pull_request_head_sha(record: Mapping[str, Any]) -> Any:
    return _deep_get(record, "diff_refs", "head_sha") or _deep_get(record, "head", "sha") or _deep_get(record, "source", "commit", "hash") or _deep_get(record, "lastMergeSourceCommit", "commitId") or record.get("sha") or record.get("head_sha")


def _pull_request_url(record: Mapping[str, Any]) -> Any:
    return _nested(record.get("_links"), "html", "href") or _first(record, "html_url", "web_url", "url") or _nested(record.get("links"), "html", "href")


def _normalise_pull_request(record: Mapping[str, Any]) -> dict[str, Any]:
    source = record.get("source") if isinstance(record.get("source"), Mapping) else {}
    destination = record.get("destination") if isinstance(record.get("destination"), Mapping) else {}
    source_branch = _strip_refs_heads(record.get("sourceRefName") or _deep_get(source, "branch", "name") or _deep_get(record, "head", "ref") or record.get("headRefName") or record.get("source_branch"))
    target_branch = _strip_refs_heads(record.get("targetRefName") or _deep_get(destination, "branch", "name") or _deep_get(record, "base", "ref") or record.get("baseRefName") or record.get("target_branch"))
    number = _first(record, "number", "iid", "pullRequestId", "id")
    return {
        "id": _scalar(_first(record, "id", "pullRequestId", "number", "iid")),
        "number": _scalar(number),
        "title": _scalar(record.get("title")),
        "state": _scalar(record.get("state", record.get("status"))),
        "merged": bool(record.get("merged") or record.get("merged_at")),
        "head_sha": _scalar(_pull_request_head_sha(record)),
        "source_branch": _scalar(source_branch),
        "target_branch": _scalar(target_branch),
        "url": _scalar(_pull_request_url(record)),
    }


def _normalise_pull_request_file(record: Mapping[str, Any]) -> dict[str, Any]:
    path = _first(record, "path", "filename", "new_path", "old_path") or _nested(record.get("new"), "path") or _nested(record.get("old"), "path")
    return {
        "path": _scalar(path),
        "status": _scalar(_first(record, "status", "changeType")),
        "patch": _scalar(_first(record, "patch", "diff")),
    }


def _check_name(record: Mapping[str, Any]) -> Any:
    name = _first(record, "name", "display_name")
    if name is not None:
        return name
    context = record.get("context")
    if isinstance(context, Mapping):
        return _first(context, "name")
    return context if context is not None else _first(record, "description", "id")


def _normalise_check(record: Mapping[str, Any]) -> dict[str, Any]:
    return {
        "name": _scalar(_check_name(record)),
        "status": _scalar(_first(record, "status", "state")),
        "conclusion": _scalar(_first(record, "conclusion")),
        "url": _scalar(_first(record, "details_url", "target_url", "targetUrl", "url")),
    }


def _normalise_review(record: Mapping[str, Any]) -> dict[str, Any]:
    body = _first(record, "body") or _deep_get(record, "content", "raw") or ""
    return {
        "id": _scalar(_first(record, "id")),
        "state": _scalar(_first(record, "state", "status")),
        "body": body if isinstance(body, str) else "",
        "submitted_at": _scalar(_first(record, "submitted_at", "created_at")),
    }


def _normalise_item(kind: str, record: Mapping[str, Any]) -> dict[str, Any]:
    if kind == "repositories":
        return _normalise_repository(record)
    if kind == "branches":
        return _normalise_branch(record)
    if kind == "pull_requests":
        return _normalise_pull_request(record)
    return dict(record)


def _first(record: Mapping[str, Any], *keys: str) -> Any:
    for key in keys:
        if key in record and record[key] is not None:
            return record[key]
    return None


def _nested(value: Any, *keys: str) -> Any:
    if not isinstance(value, Mapping):
        return None
    return _first(value, *keys)


def _deep_get(value: Any, *keys: str) -> Any:
    current: Any = value
    for key in keys:
        if not isinstance(current, Mapping):
            return None
        current = current.get(key)
    return current


def _scalar(value: Any) -> str | int | None:
    if isinstance(value, (str, int)):
        return value
    if isinstance(value, Mapping):
        return _scalar(_first(value, "href", "url", "raw"))
    return None
