"""Unit tests for GitHubConnector.create_branch (source-host branch creation)."""

from __future__ import annotations

import json

import httpx
import pytest
import respx

from farna.connectors.base import ConnectorQuery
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


@respx.mock
async def test_get_branch_reads_existing_ref_and_encodes_slashes() -> None:
    connector = GitHubConnector(token=TOKEN)
    route = respx.get(f"{_BASE}/repos/owner/repo/git/ref/heads/feature/test").mock(
        return_value=httpx.Response(200, json={"ref": "refs/heads/feature/test", "object": {"sha": "base-sha"}}),
    )
    result = await connector.get_branch("owner/repo", "feature/test")
    assert result is not None
    assert result["ref"] == "refs/heads/feature/test"
    assert len(route.calls) == 1
    assert route.calls[0].request.method == "GET"


@respx.mock
async def test_get_branch_returns_none_when_ref_is_missing_in_an_existing_repo() -> None:
    connector = GitHubConnector(token=TOKEN)
    respx.get(f"{_BASE}/repos/owner/repo/git/ref/heads/missing").mock(return_value=httpx.Response(404, json={"message": "Not Found"}))
    repo_route = respx.get(f"{_BASE}/repos/owner/repo").mock(return_value=httpx.Response(200, json={"full_name": "owner/repo"}))
    assert await connector.get_branch("owner/repo", "missing") is None
    assert len(repo_route.calls) == 1


@respx.mock
async def test_get_branch_raises_when_the_repository_itself_is_not_found() -> None:
    connector = GitHubConnector(token=TOKEN)
    respx.get(f"{_BASE}/repos/owner/repo/git/ref/heads/missing").mock(return_value=httpx.Response(404, json={"message": "Not Found"}))
    respx.get(f"{_BASE}/repos/owner/repo").mock(return_value=httpx.Response(404, json={"message": "Not Found"}))
    with pytest.raises(ValueError, match="Not Found"):
        await connector.get_branch("owner/repo", "missing")


async def test_get_branch_rejects_blank_branch_and_invalid_repo() -> None:
    connector = GitHubConnector(token=TOKEN)
    with pytest.raises(ValueError, match="non-empty 'branch' name"):
        await connector.get_branch("owner/repo", " ")
    with pytest.raises(ValueError, match="owner/name"):
        await connector.get_branch("not-a-repo", "feature/test")
    with pytest.raises(ValueError, match="not a safe ref path"):
        await connector.get_branch("owner/repo", "../escape")
    with pytest.raises(ValueError, match="not a safe ref path"):
        await connector.get_branch("owner/repo", "feature//test")
    with pytest.raises(ValueError, match="not a safe ref path"):
        await connector.get_branch("owner/repo", "a/./b")
    with pytest.raises(ValueError, match="safe characters"):
        await connector.get_branch("owner/repo?x=1", "main")


async def test_create_branch_rejects_unsafe_branch_reference() -> None:
    connector = GitHubConnector(token=TOKEN)
    with pytest.raises(ValueError, match="not a safe ref path"):
        await connector.create_branch("owner/repo", "..\\escape")
    with pytest.raises(ValueError, match="not a safe ref path"):
        await connector.create_branch("owner/repo", "feature", from_ref="../escape")


@respx.mock
async def test_query_pulls_filters_by_head_and_base_and_rejects_unsafe_repo() -> None:
    connector = GitHubConnector(token=TOKEN)
    route = respx.get(f"{_BASE}/repos/owner/repo/pulls").mock(return_value=httpx.Response(200, json=[]))
    result = await connector.query(
        ConnectorQuery(
            resource="pulls",
            filters={"repo": "owner/repo", "state": "open", "base": "main", "head": "owner:feature/test"},
        ),
    )
    assert not result.records
    assert len(route.calls) == 1
    params = dict(route.calls[0].request.url.params)
    assert params["base"] == "main"
    assert params["head"] == "owner:feature/test"
    with pytest.raises(ValueError, match="owner/name"):
        await connector.query(
            ConnectorQuery(resource="pulls", filters={"repo": "owner/repo/../escape"}),
        )
    for bad_filter in ({"repo": "owner/repo", "head": ""}, {"repo": "owner/repo", "base": 123}):
        with pytest.raises(ValueError, match="non-empty string"):
            await connector.query(ConnectorQuery(resource="pulls", filters=bad_filter))


@respx.mock
async def test_create_branch_accepts_a_commit_sha_ref_and_rejects_blank_resolution() -> None:
    connector = GitHubConnector(token=TOKEN)
    sha = "a" * 40
    respx.get(f"{_BASE}/repos/owner/repo/commits/{sha}").mock(return_value=httpx.Response(200, json={"sha": sha}))
    respx.post(f"{_BASE}/repos/owner/repo/git/refs").mock(
        return_value=httpx.Response(201, json={"ref": "refs/heads/feature/test", "object": {"sha": sha}}),
    )
    result = await connector.create_branch("owner/repo", "feature/test", from_ref=sha)
    assert result["ref"] == "refs/heads/feature/test"
    with pytest.raises(ValueError, match="non-empty git ref"):
        await connector._resolve_commit_sha("owner/repo", " ", "branch")
