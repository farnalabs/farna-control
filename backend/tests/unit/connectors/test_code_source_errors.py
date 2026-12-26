"""Typed provider-neutral code-source errors."""

from __future__ import annotations

from typing import Any

import httpx
import pytest

from farna.connectors.base import (
    ConnectorBase,
    ConnectorPayload,
    ConnectorPermissionError,
    ConnectorQuery,
    ConnectorResult,
    ConnectorType,
    HealthResult,
)
from farna.connectors.code_source import (
    CodeSourceAccessDeniedError,
    CodeSourceAdapter,
    CodeSourceMissingScopeError,
    CodeSourceNotFoundError,
    CodeSourceProvider,
    CodeSourceProviderError,
    CodeSourceRateLimitError,
    CodeSourceValidationError,
    map_provider_error,
)
from farna.connectors.github import GitHubAuthError, GitHubCircuitOpenError, GitHubNetworkError, GitHubNotFoundError, GitHubRateLimitError

_REQUEST = httpx.Request("GET", "https://example.invalid/repos/owner/repo")


def _status_error(status_code: int, body: str = "") -> httpx.HTTPStatusError:
    response = httpx.Response(status_code, request=_REQUEST, text=body)
    return httpx.HTTPStatusError("failed", request=_REQUEST, response=response)


@pytest.mark.parametrize(
    ("exc", "expected_type"),
    [
        (GitHubNotFoundError("missing"), CodeSourceNotFoundError),
        (GitHubAuthError("bad token", status_code=401, error_code="token_expired"), CodeSourceAccessDeniedError),
        (GitHubAuthError("no scope", status_code=403, error_code="insufficient_scope"), CodeSourceMissingScopeError),
        (GitHubRateLimitError("slow down", status_code=429), CodeSourceRateLimitError),
        (GitHubCircuitOpenError("circuit open", retry_after_seconds=5.0), CodeSourceProviderError),
        (GitHubNetworkError("transport failed"), CodeSourceProviderError),
        (_status_error(404), CodeSourceNotFoundError),
        (_status_error(401), CodeSourceAccessDeniedError),
        (_status_error(403, "scope insufficient"), CodeSourceMissingScopeError),
        (_status_error(403, "forbidden"), CodeSourceAccessDeniedError),
        (_status_error(429), CodeSourceRateLimitError),
        (ValueError("GitLab API HTTP 404: not found"), CodeSourceNotFoundError),
        (ValueError("GitLab API HTTP 403: forbidden"), CodeSourceAccessDeniedError),
        (ValueError("GitLab write resource 'mr' requires scope 'api'"), CodeSourceMissingScopeError),
        (ValueError("missing required permission"), CodeSourceMissingScopeError),
        (ValueError("rate limit exceeded"), CodeSourceRateLimitError),
        (ValueError("resource not found"), CodeSourceNotFoundError),
        (ValueError("permission denied"), CodeSourceAccessDeniedError),
    ],
    ids=[
        "github-not-found",
        "github-token-expired",
        "github-insufficient-scope",
        "github-rate-limit",
        "github-circuit-open",
        "github-network-error",
        "http-404",
        "http-401",
        "http-403-scope",
        "http-403-forbidden",
        "http-429",
        "gitlab-http-404",
        "gitlab-http-403",
        "gitlab-missing-scope",
        "missing-required-permission",
        "rate-limit-text",
        "text-not-found",
        "text-permission-denied",
    ],
)
def test_map_provider_error_returns_typed_error(exc: Exception, expected_type: type[Exception]) -> None:
    mapped = map_provider_error(CodeSourceProvider.GITHUB, exc)
    assert isinstance(mapped, expected_type)


def test_map_provider_error_keeps_connector_input_validation_as_client_error() -> None:
    mapped = map_provider_error(CodeSourceProvider.GITHUB, ValueError("GitHub branch creation requires a non-empty 'branch' name"))
    assert isinstance(mapped, CodeSourceValidationError)
    assert mapped.error_code == "validation_failed"


def test_map_provider_error_returns_existing_code_source_error_unchanged() -> None:
    original = CodeSourceNotFoundError("already typed")
    assert map_provider_error(CodeSourceProvider.GITHUB, original) is original


def test_map_provider_error_uses_status_code_attribute() -> None:
    class _StatusError(Exception):
        status_code = 404

    mapped = map_provider_error(CodeSourceProvider.GITHUB, _StatusError("missing"))
    assert isinstance(mapped, CodeSourceNotFoundError)


def test_map_provider_error_does_not_echo_arbitrary_exception_message() -> None:
    mapped = map_provider_error(CodeSourceProvider.GITLAB, RuntimeError("boom token=secret-value"))
    assert isinstance(mapped, CodeSourceProviderError)
    assert "secret-value" not in str(mapped)
    assert mapped.error_code == "provider_error"


class _FailingConnector(ConnectorBase):
    def __init__(self, exc: Exception) -> None:
        self._exc = exc

    @property
    def connector_type(self) -> ConnectorType:
        return ConnectorType.GITHUB

    async def health_check(self) -> HealthResult:
        return HealthResult(ok=True)

    async def query(self, q: ConnectorQuery) -> ConnectorResult:
        raise self._exc

    async def write(self, payload: ConnectorPayload) -> dict[str, Any]:
        raise self._exc


async def test_adapter_maps_query_failure_to_typed_not_found() -> None:
    adapter = CodeSourceAdapter(_FailingConnector(GitHubNotFoundError("missing repo")), CodeSourceProvider.GITHUB, owner="owner", repository="repo")
    with pytest.raises(CodeSourceNotFoundError):
        await adapter.list_branches()


async def test_adapter_maps_write_failure_to_typed_missing_scope() -> None:
    exc = GitHubAuthError("no scope", status_code=403, error_code="insufficient_scope")
    adapter = CodeSourceAdapter(_FailingConnector(exc), CodeSourceProvider.GITHUB, owner="owner", repository="repo")
    with pytest.raises(CodeSourceMissingScopeError):
        await adapter.create_pull_request("Title", "feature")


async def test_adapter_maps_provider_rate_limit() -> None:
    adapter = CodeSourceAdapter(_FailingConnector(GitHubRateLimitError("slow", status_code=429)), CodeSourceProvider.GITHUB, owner="owner", repository="repo")
    with pytest.raises(CodeSourceRateLimitError):
        await adapter.list_open_pull_requests()


async def test_adapter_propagates_write_acl_denial() -> None:
    adapter = CodeSourceAdapter(_FailingConnector(ConnectorPermissionError("write denied")), CodeSourceProvider.GITHUB, owner="owner", repository="repo")
    with pytest.raises(ConnectorPermissionError):
        await adapter.create_pull_request("Title", "feature")


class _FailingBranchConnector(_FailingConnector):
    async def create_branch(self, owner_repo: str, branch: str, *, from_ref: str = "main") -> dict[str, Any]:
        raise self._exc


async def test_adapter_create_branch_propagates_acl_denial() -> None:
    adapter = CodeSourceAdapter(
        _FailingBranchConnector(ConnectorPermissionError("branch denied")),
        CodeSourceProvider.GITHUB,
        owner="owner",
        repository="repo",
    )
    with pytest.raises(ConnectorPermissionError):
        await adapter.create_branch("feature")


async def test_adapter_create_branch_maps_provider_error() -> None:
    adapter = CodeSourceAdapter(
        _FailingBranchConnector(GitHubNotFoundError("missing repo")),
        CodeSourceProvider.GITHUB,
        owner="owner",
        repository="repo",
    )
    with pytest.raises(CodeSourceNotFoundError):
        await adapter.create_branch("feature")


async def test_adapter_maps_connector_validation_error() -> None:
    adapter = CodeSourceAdapter(
        _FailingConnector(ValueError("GitHub branch creation requires a non-empty 'branch' name")),
        CodeSourceProvider.GITHUB,
        owner="owner",
        repository="repo",
    )
    with pytest.raises(CodeSourceValidationError):
        await adapter.create_branch("feature")
