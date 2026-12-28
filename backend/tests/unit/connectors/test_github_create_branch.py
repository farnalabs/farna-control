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
async def test_create_branch_creates_an_empty_commit_then_ref_from_it() -> None:
    connector = GitHubConnector(token=TOKEN)
    respx.get(f"{_BASE}/repos/owner/repo/commits/main").mock(return_value=httpx.Response(200, json={"sha": "base-sha"}))
    base_commit_route = respx.get(f"{_BASE}/repos/owner/repo/git/commits/base-sha").mock(
        return_value=httpx.Response(200, json={"sha": "base-sha", "tree": {"sha": "tree-sha"}}),
    )
    commit_route = respx.post(f"{_BASE}/repos/owner/repo/git/commits").mock(
        return_value=httpx.Response(201, json={"sha": "commit-sha", "tree": {"sha": "tree-sha"}, "parents": ["base-sha"]}),
    )
    create_route = respx.post(f"{_BASE}/repos/owner/repo/git/refs").mock(
        return_value=httpx.Response(201, json={"ref": "refs/heads/feature/test", "object": {"sha": "commit-sha"}}),
    )
    result = await connector.create_branch("owner/repo", "feature/test")
    assert result["ref"] == "refs/heads/feature/test"
    assert len(base_commit_route.calls) == 1
    assert len(commit_route.calls) == 1
    assert json.loads(commit_route.calls[0].request.content) == {
        "message": "Initialize feature/test for governed ticket-to-PR delivery",
        "tree": "tree-sha",
        "parents": ["base-sha"],
    }
    assert len(create_route.calls) == 1
    assert json.loads(create_route.calls[0].request.content) == {"ref": "refs/heads/feature/test", "sha": "commit-sha"}


@respx.mock
async def test_create_branch_uses_main_when_from_ref_is_blank() -> None:
    connector = GitHubConnector(token=TOKEN)
    resolve_route = respx.get(f"{_BASE}/repos/owner/repo/commits/main").mock(return_value=httpx.Response(200, json={"sha": "main-sha"}))
    respx.get(f"{_BASE}/repos/owner/repo/git/commits/main-sha").mock(
        return_value=httpx.Response(200, json={"sha": "main-sha", "tree": {"sha": "tree-sha"}}),
    )
    respx.post(f"{_BASE}/repos/owner/repo/git/commits").mock(
        return_value=httpx.Response(201, json={"sha": "commit-sha", "tree": {"sha": "tree-sha"}}),
    )
    respx.post(f"{_BASE}/repos/owner/repo/git/refs").mock(
        return_value=httpx.Response(201, json={"ref": "refs/heads/refs/heads/feature/test", "object": {"sha": "commit-sha"}}),
    )
    result = await connector.create_branch("owner/repo", "feature/test", from_ref=" ")
    assert result["object"]["sha"] == "commit-sha"
    assert len(resolve_route.calls) == 1


@respx.mock
async def test_create_branch_refuses_when_base_commit_tree_or_commit_sha_is_missing() -> None:
    connector = GitHubConnector(token=TOKEN)
    respx.get(f"{_BASE}/repos/owner/repo/commits/main").mock(return_value=httpx.Response(200, json={"sha": "base-sha"}))
    respx.get(f"{_BASE}/repos/owner/repo/git/commits/base-sha").mock(return_value=httpx.Response(200, json={"sha": "base-sha"}))
    with pytest.raises(ValueError, match="base commit tree"):
        await connector.create_branch("owner/repo", "feature/test")

    respx.get(f"{_BASE}/repos/owner/repo/git/commits/base-sha").mock(
        return_value=httpx.Response(200, json={"sha": "base-sha", "tree": {"sha": "tree-sha"}}),
    )
    respx.post(f"{_BASE}/repos/owner/repo/git/commits").mock(return_value=httpx.Response(201, json={"tree": {"sha": "tree-sha"}}))
    with pytest.raises(ValueError, match="no commit SHA"):
        await connector.create_branch("owner/repo", "feature/test")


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
    respx.get(f"{_BASE}/repos/owner/repo/git/commits/{sha}").mock(
        return_value=httpx.Response(200, json={"sha": sha, "tree": {"sha": "tree-sha"}}),
    )
    respx.post(f"{_BASE}/repos/owner/repo/git/commits").mock(
        return_value=httpx.Response(201, json={"sha": "commit-sha", "tree": {"sha": "tree-sha"}}),
    )
    respx.post(f"{_BASE}/repos/owner/repo/git/refs").mock(
        return_value=httpx.Response(201, json={"ref": "refs/heads/feature/test", "object": {"sha": "commit-sha"}}),
    )
    result = await connector.create_branch("owner/repo", "feature/test", from_ref=sha)
    assert result["ref"] == "refs/heads/feature/test"
    with pytest.raises(ValueError, match="non-empty git ref"):
        await connector._resolve_commit_sha("owner/repo", " ", "branch")
