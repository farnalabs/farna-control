"""Unit tests for GitHubConnector.create_branch (source-host branch creation)."""

from __future__ import annotations

import json

import httpx
import pytest
import respx

from farna.connectors.github import GitHubConnector

TOKEN = "ghp_test_token"
_BASE = "https://api.github.com"


@respx.mock
async def test_create_branch_creates_ref_from_resolved_commit() -> None:
    connector = GitHubConnector(token=TOKEN)
    respx.get(f"{_BASE}/repos/owner/repo/commits/main").mock(return_value=httpx.Response(200, json={"sha": "base-sha"}))
    create_route = respx.post(f"{_BASE}/repos/owner/repo/git/refs").mock(
        return_value=httpx.Response(201, json={"ref": "refs/heads/feature/test", "object": {"sha": "base-sha"}}),
    )
    result = await connector.create_branch("owner/repo", "feature/test")
    assert result["ref"] == "refs/heads/feature/test"
    assert len(create_route.calls) == 1
    request = create_route.calls[0].request
    assert json.loads(request.content) == {"ref": "refs/heads/feature/test", "sha": "base-sha"}


@respx.mock
async def test_create_branch_uses_main_when_from_ref_is_blank() -> None:
    connector = GitHubConnector(token=TOKEN)
    resolve_route = respx.get(f"{_BASE}/repos/owner/repo/commits/main").mock(return_value=httpx.Response(200, json={"sha": "main-sha"}))
    respx.post(f"{_BASE}/repos/owner/repo/git/refs").mock(
        return_value=httpx.Response(201, json={"ref": "refs/heads/refs/heads/feature/test", "object": {"sha": "main-sha"}}),
    )
    result = await connector.create_branch("owner/repo", "feature/test", from_ref=" ")
    assert result["object"]["sha"] == "main-sha"
    assert len(resolve_route.calls) == 1


async def test_create_branch_rejects_blank_branch_name() -> None:
    connector = GitHubConnector(token=TOKEN)
    with pytest.raises(ValueError, match="non-empty 'branch' name"):
        await connector.create_branch("owner/repo", " ")


async def test_create_branch_rejects_invalid_repo_reference() -> None:
    connector = GitHubConnector(token=TOKEN)
    with pytest.raises(ValueError, match="owner/name"):
        await connector.create_branch("not-a-repo", "feature/test")


@respx.mock
async def test_get_repository_reads_repository_metadata() -> None:
    connector = GitHubConnector(token=TOKEN)
    route = respx.get(f"{_BASE}/repos/owner/repo").mock(
        return_value=httpx.Response(200, json={"full_name": "owner/repo", "default_branch": "main"}),
    )
    result = await connector.get_repository("owner/repo")
    assert result["full_name"] == "owner/repo"
    assert len(route.calls) == 1
    await connector.get_repository("owner/repo")
    assert len(route.calls) == 2
