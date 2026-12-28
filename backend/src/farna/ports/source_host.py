"""Capability names and required sets for the source-host port contract."""

from __future__ import annotations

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
    """The source-host read and write operations the governed ticket-to-PR loop consumes."""

    async def read_branch(self, repo: str, branch: str) -> dict[str, Any] | None:
        """Read *branch* from *repo*, returning its ref mapping or ``None`` when absent."""
        ...

    async def find_pull_request(self, repo: str, *, head: str, base: str = "main") -> dict[str, Any] | None:
        """Find an open pull request from *head* into *base*, or ``None`` when absent."""
        ...

    async def create_branch(self, repo: str, branch: str, *, from_ref: str = "main") -> dict[str, Any]:
        """Create a branch from *from_ref*."""
        ...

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
        """Open a pull request from *head* into *base*."""
        ...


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
