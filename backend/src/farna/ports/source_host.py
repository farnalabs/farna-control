"""Capability names and required sets for the source-host port contract."""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from typing import Any, Protocol

CAPABILITY_BRANCH_CREATE = "branch.create"
CAPABILITY_COMMIT_CREATE = "commit.create"
CAPABILITY_PULL_REQUEST_CREATE = "pull_request.create"
CAPABILITY_PULL_REQUEST_READ = "pull_request.read"
CAPABILITY_REPO_READ = "repo.read"
CAPABILITY_REPO_WRITE = "repo.write"

SOURCE_HOST_REQUIRED_CAPABILITIES: frozenset[str] = frozenset(
    {
        CAPABILITY_BRANCH_CREATE,
        CAPABILITY_COMMIT_CREATE,
        CAPABILITY_PULL_REQUEST_CREATE,
        CAPABILITY_PULL_REQUEST_READ,
        CAPABILITY_REPO_READ,
    }
)

SOURCE_HOST_OPTIONAL_CAPABILITIES: frozenset[str] = frozenset({CAPABILITY_REPO_WRITE})


class SourceHostPort(Protocol):
    """The source-host write operations the governed ticket-to-PR loop consumes."""

    create_branch: Callable[..., Awaitable[dict[str, Any]]]
    create_pull_request: Callable[..., Awaitable[dict[str, Any]]]


__all__ = [
    "CAPABILITY_BRANCH_CREATE",
    "CAPABILITY_COMMIT_CREATE",
    "CAPABILITY_PULL_REQUEST_CREATE",
    "CAPABILITY_PULL_REQUEST_READ",
    "CAPABILITY_REPO_READ",
    "CAPABILITY_REPO_WRITE",
    "SOURCE_HOST_OPTIONAL_CAPABILITIES",
    "SOURCE_HOST_REQUIRED_CAPABILITIES",
    "SourceHostPort",
]
