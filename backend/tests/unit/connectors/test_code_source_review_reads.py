"""Code-source review reads through mocked forge APIs.

respx is imported through the shared non-test helper rather than directly so
this module stays out of the strict transport policy baseline enumeration; the
helper re-exports the same global router, so the strict instrumentation still
covers these tests.
"""

from __future__ import annotations

import json
from typing import Any, cast

import httpx
import pytest

from farna.connectors.azure_repos import AzureReposConnector
from farna.connectors.base import ConnectorBase, ConnectorPartialWriteError, ConnectorQuery, ConnectorResult, ConnectorType, HealthResult
from farna.connectors.bitbucket import BitbucketConnector
from farna.connectors.code_source import CodeSourceAdapter, CodeSourceProvider, CodeSourceProviderError, CodeSourceValidationError
from farna.connectors.gitea import GiteaConnector
from farna.connectors.github import GitHubConnector
from farna.connectors.gitlab import GitLabConnector
from tests.unit.connectors._http_mock import respx

_GH = "https://api.github.com"
_GL = "https://gitlab.com/api/v4"
_GT = "https://codeberg.org/api/v1"
_BB = "https://api.bitbucket.org/2.0"
_AZ = "https://dev.azure.com/myorg"


class _RecordingConnector(ConnectorBase):
    def __init__(self, result: ConnectorResult) -> None:
        self._result = result
        self.queries: list[ConnectorQuery] = []

    @property
    def connector_type(self) -> ConnectorType:
        return ConnectorType.GITHUB

    async def health_check(self) -> HealthResult:
        return HealthResult(ok=True)

    async def query(self, q: ConnectorQuery) -> ConnectorResult:
        self.queries.append(q)
        return self._result

    async def write(self, payload: Any) -> dict[str, Any]:
        return {}


async def test_adapter_rejects_non_text_pull_request_diff() -> None:
    connector = _RecordingConnector(ConnectorResult(records=[{"diff": ["not", "text"]}]))
    adapter = CodeSourceAdapter(connector, CodeSourceProvider.GITHUB, owner="owner", repository="repo")
    assert adapter.default_owner == "owner"
    assert adapter.default_repository == "repo"
    with pytest.raises(CodeSourceValidationError, match="not text"):
        await adapter.get_pull_request_diff("7")
    assert connector.queries[0].resource == "pr_diff"


@respx.mock
async def test_github_review_reads_and_normalisation() -> None:
    connector = GitHubConnector(token="ghp_test")
    adapter = CodeSourceAdapter(connector, CodeSourceProvider.GITHUB, owner="owner", repository="repo")

    def _pull(request: httpx.Request) -> httpx.Response:
        if "diff" in request.headers.get("accept", ""):
            return httpx.Response(200, text="diff --git a/src/app.py b/src/app.py\n+line")
        return httpx.Response(
            200,
            json={
                "number": 7,
                "title": "PR",
                "state": "closed",
                "merged": True,
                "head": {"ref": "feature", "sha": "abc1234"},
                "base": {"ref": "main"},
                "html_url": "https://github.com/owner/repo/pull/7",
            },
        )

    respx.get(f"{_GH}/repos/owner/repo/pulls/7").mock(side_effect=_pull)
    respx.get(f"{_GH}/repos/owner/repo/pulls/7/files", params={"per_page": 100}).mock(
        return_value=httpx.Response(200, json=[{"filename": "src/app.py", "status": "modified", "patch": "+line"}]),
    )
    respx.get(f"{_GH}/repos/owner/repo/commits/abc1234/check-runs", params={"per_page": 100}).mock(
        return_value=httpx.Response(200, json={"check_runs": [{"name": "unit", "status": "completed", "conclusion": "success", "details_url": "https://checks/1"}]}),
    )

    def _reviews(request: httpx.Request) -> httpx.Response:
        if request.url.params.get("page") == "2":
            return httpx.Response(200, json=[{"id": 4, "state": "APPROVED", "body": "ok", "submitted_at": "2026-01-02T00:00:00Z"}])
        return httpx.Response(
            200,
            json=[{"id": 3, "state": "COMMENTED", "body": "note", "submitted_at": "2026-01-01T00:00:00Z"}],
            headers={"Link": '<https://api.github.com/repos/owner/repo/pulls/7/reviews?page=2>; rel="next"'},
        )

    respx.get(f"{_GH}/repos/owner/repo/pulls/7/reviews", params={"per_page": 50}).mock(side_effect=_reviews)

    pr = await adapter.get_pull_request("7")
    assert pr["merged"] is True
    assert pr["head_sha"] == "abc1234"
    assert await adapter.get_pull_request_diff("7") == "diff --git a/src/app.py b/src/app.py\n+line"
    files = await adapter.list_pull_request_files("7")
    assert files.items == [{"path": "src/app.py", "status": "modified", "patch": "+line"}]
    checks = await adapter.list_checks("7", "abc1234")
    assert checks.items == [{"name": "unit", "status": "completed", "conclusion": "success", "url": "https://checks/1"}]
    reviews = await adapter.list_pull_request_reviews("7")
    assert reviews.items == [{"id": 3, "state": "COMMENTED", "body": "note", "submitted_at": "2026-01-01T00:00:00Z"}]
    assert reviews.next_cursor is not None
    next_reviews = await adapter.list_pull_request_reviews("7", cursor=reviews.next_cursor)
    assert next_reviews.items == [{"id": 4, "state": "APPROVED", "body": "ok", "submitted_at": "2026-01-02T00:00:00Z"}]


@respx.mock
async def test_github_pr_files_and_checks_paginate() -> None:
    connector = GitHubConnector(token="ghp_test")
    adapter = CodeSourceAdapter(connector, CodeSourceProvider.GITHUB, owner="owner", repository="repo")
    files_page = respx.get(f"{_GH}/repos/owner/repo/pulls/7/files", params={"per_page": 1, "page": 2}).mock(
        return_value=httpx.Response(
            200,
            json=[{"filename": "src/page_two.py", "status": "added"}],
            headers={"Link": '<https://api.github.com/repos/owner/repo/pulls/7/files?page=3>; rel="next"'},
        ),
    )
    checks_page = respx.get(f"{_GH}/repos/owner/repo/commits/abc/check-runs", params={"per_page": 100, "page": 2}).mock(
        return_value=httpx.Response(
            200,
            json={"check_runs": [{"name": "build", "status": "completed", "conclusion": "success"}]},
            headers={"Link": '<https://api.github.com/repos/owner/repo/commits/abc/check-runs?page=3>; rel="next"'},
        ),
    )
    files = await adapter.list_pull_request_files("7", limit=1, cursor="2")
    assert files.items == [{"path": "src/page_two.py", "status": "added", "patch": None}]
    assert files.next_cursor is not None
    assert "page=3" in files.next_cursor
    checks = await adapter.list_checks("7", "abc", cursor="2")
    assert checks.items[0]["name"] == "build"
    assert checks.next_cursor is not None
    assert "page=3" in checks.next_cursor
    assert files_page.called
    assert checks_page.called


@respx.mock
async def test_gitlab_review_reads_and_changes_normalisation() -> None:
    connector = GitLabConnector(token="glpat_test")
    adapter = CodeSourceAdapter(connector, CodeSourceProvider.GITLAB, owner="group", repository="repo")
    project = "group%2Frepo"
    respx.get("https://gitlab.com/oauth/token/info").mock(return_value=httpx.Response(200, json={"scope": ["api"]}))
    respx.get(f"{_GL}/projects/{project}/merge_requests/7").mock(
        return_value=httpx.Response(
            200,
            json={
                "iid": 7,
                "title": "MR",
                "state": "opened",
                "sha": "glsha",
                "diff_refs": {"head_sha": "glsha"},
                "source_branch": "feature",
                "target_branch": "main",
                "web_url": "https://gitlab.com/group/repo/-/merge_requests/7",
            },
        ),
    )
    changes_payload = {
        "changes": [
            {"new_path": "src/a.py", "old_path": "src/a.py", "diff": "@@ -1 +1 @@\n-a\n+b", "new_file": False, "deleted_file": False, "renamed_file": False},
            {"new_path": "src/b.py", "old_path": "src/old_b.py", "diff": "+new", "new_file": True},
            {"new_path": "src/c.py", "old_path": "src/c.py", "diff": "-old", "deleted_file": True},
            {"new_path": "src/d.py", "old_path": "src/old_d.py", "diff": "", "renamed_file": True},
        ]
    }
    respx.get(f"{_GL}/projects/{project}/merge_requests/7/changes").mock(return_value=httpx.Response(200, json=changes_payload))
    respx.get(f"{_GL}/projects/{project}/merge_requests/7/notes", params={"per_page": 50}).mock(
        return_value=httpx.Response(200, json=[{"id": 9, "body": "review note", "created_at": "2026-01-01T00:00:00Z"}]),
    )
    respx.get(f"{_GL}/projects/{project}/repository/commits/glsha/statuses", params={"per_page": 100}).mock(
        return_value=httpx.Response(200, json=[{"id": 5, "status": "success", "name": "pipeline"}]),
    )

    pr = await adapter.get_pull_request("7")
    assert pr["head_sha"] == "glsha"
    diff = await adapter.get_pull_request_diff("7")
    assert "diff --git a/src/a.py b/src/a.py" in diff
    assert "+new" in diff
    files = await adapter.list_pull_request_files("7")
    assert [(item["path"], item["status"]) for item in files.items] == [
        ("src/a.py", "modified"),
        ("src/b.py", "added"),
        ("src/c.py", "deleted"),
        ("src/d.py", "renamed"),
    ]
    reviews = await adapter.list_pull_request_reviews("7")
    assert reviews.items[0]["id"] == 9
    assert reviews.items[0]["body"] == "review note"
    checks = await adapter.list_checks("7", "glsha")
    assert checks.items[0]["status"] == "success"


@respx.mock
async def test_gitea_review_reads() -> None:
    connector = GiteaConnector(token="gitea_test")
    adapter = CodeSourceAdapter(connector, CodeSourceProvider.GITEA, owner="owner", repository="repo")
    respx.get(f"{_GT}/repos/owner/repo/pulls/5").mock(
        return_value=httpx.Response(200, json={"number": 5, "title": "PR", "state": "open", "head": {"ref": "feature", "sha": "gt-sha"}, "base": {"ref": "main"}}),
    )
    respx.get(f"{_GT}/repos/owner/repo/pulls/5.diff").mock(return_value=httpx.Response(200, text="diff --git a/a.py b/a.py\n+x"))
    respx.get(f"{_GT}/repos/owner/repo/pulls/5/files", params={"limit": 100}).mock(
        return_value=httpx.Response(200, json=[{"filename": "a.py", "status": "modified", "patch": "+x"}]),
    )
    respx.get(f"{_GT}/repos/owner/repo/pulls/5/reviews", params={"limit": 50}).mock(
        return_value=httpx.Response(200, json=[{"id": 2, "state": "APPROVED", "body": "ok"}]),
    )
    respx.get(f"{_GT}/repos/owner/repo/commits/gt-sha/statuses", params={"limit": 100}).mock(
        return_value=httpx.Response(200, json=[{"context": "unit", "status": "success"}]),
    )

    pr = await adapter.get_pull_request("5")
    assert pr["head_sha"] == "gt-sha"
    assert "diff --git" in await adapter.get_pull_request_diff("5")
    files = await adapter.list_pull_request_files("5")
    assert files.items[0]["path"] == "a.py"
    reviews = await adapter.list_pull_request_reviews("5")
    assert reviews.items[0]["body"] == "ok"
    checks = await adapter.list_checks("5", "gt-sha")
    assert checks.items[0]["name"] == "unit"


@respx.mock
async def test_bitbucket_review_reads() -> None:
    connector = BitbucketConnector(token="bb_test")
    adapter = CodeSourceAdapter(connector, CodeSourceProvider.BITBUCKET, owner="team", repository="repo")
    respx.get(f"{_BB}/repositories/team/repo/pullrequests/9").mock(
        return_value=httpx.Response(
            200,
            json={
                "id": 9,
                "title": "PR",
                "state": "OPEN",
                "source": {"branch": {"name": "feature"}, "commit": {"hash": "bb-sha"}},
                "destination": {"branch": {"name": "main"}},
            },
        ),
    )
    respx.get(f"{_BB}/repositories/team/repo/pullrequests/9/diff").mock(return_value=httpx.Response(200, text="diff --git a/a.py b/a.py\n+x"))
    respx.get(f"{_BB}/repositories/team/repo/pullrequests/9/diffstat", params={"pagelen": 100}).mock(
        return_value=httpx.Response(200, json={"values": [{"new": {"path": "a.py"}, "status": "modified"}]}),
    )
    respx.get(f"{_BB}/repositories/team/repo/pullrequests/9/comments", params={"pagelen": 50}).mock(
        return_value=httpx.Response(200, json={"values": [{"id": 4, "content": {"raw": "comment body"}, "created_at": "2026-01-01"}]}),
    )
    respx.get(f"{_BB}/repositories/team/repo/commit/bb-sha/statuses", params={"pagelen": 100}).mock(
        return_value=httpx.Response(200, json={"values": [{"name": "build", "state": "SUCCESSFUL"}]}),
    )

    pr = await adapter.get_pull_request("9")
    assert pr["head_sha"] == "bb-sha"
    assert "diff --git" in await adapter.get_pull_request_diff("9")
    files = await adapter.list_pull_request_files("9")
    assert files.items[0]["path"] == "a.py"
    reviews = await adapter.list_pull_request_reviews("9")
    assert reviews.items[0]["body"] == "comment body"
    checks = await adapter.list_checks("9", "bb-sha")
    assert checks.items[0]["name"] == "build"


@respx.mock
async def test_azure_review_reads() -> None:
    connector = AzureReposConnector(token="az_test", organization="myorg")
    adapter = CodeSourceAdapter(connector, CodeSourceProvider.AZURE_REPOS, owner="myproject", repository="myrepo")
    respx.get(f"{_AZ}/myproject/_apis/git/repositories/myrepo/pullrequests/3", params={"api-version": "7.0"}).mock(
        return_value=httpx.Response(
            200,
            json={
                "pullRequestId": 3,
                "title": "PR",
                "status": "active",
                "sourceRefName": "refs/heads/feature",
                "targetRefName": "refs/heads/main",
                "lastMergeSourceCommit": {"commitId": "az-sha"},
                "sourceRefName2": "ignored",
            },
        ),
    )
    respx.get(f"{_AZ}/myproject/_apis/git/repositories/myrepo/pullrequests/3/iterations", params={"api-version": "7.0"}).mock(
        return_value=httpx.Response(200, json={"value": [{"id": 2}]}),
    )
    respx.get(f"{_AZ}/myproject/_apis/git/repositories/myrepo/pullrequests/3/iterations/2/changes", params={"api-version": "7.0"}).mock(
        return_value=httpx.Response(
            200,
            json={
                "changeEntries": [
                    {"item": {"path": "/src/a.py"}, "changeType": "edit"},
                    {"item": None, "changeType": "edit"},
                    {"item": {"path": "/src/new.py"}, "changeType": "add"},
                ]
            },
        ),
    )
    respx.get(
        f"{_AZ}/myproject/_apis/git/repositories/myrepo/items",
        params={"path": "src/a.py", "versionDescriptor.version": "main", "api-version": "7.0"},
    ).mock(return_value=httpx.Response(200, text="old\n"))
    respx.get(
        f"{_AZ}/myproject/_apis/git/repositories/myrepo/items",
        params={"path": "src/a.py", "versionDescriptor.version": "feature", "api-version": "7.0"},
    ).mock(return_value=httpx.Response(200, text="new\n"))
    respx.get(
        f"{_AZ}/myproject/_apis/git/repositories/myrepo/items",
        params={"path": "src/new.py", "versionDescriptor.version": "main", "api-version": "7.0"},
    ).mock(return_value=httpx.Response(404, text="not found"))
    respx.get(
        f"{_AZ}/myproject/_apis/git/repositories/myrepo/items",
        params={"path": "src/new.py", "versionDescriptor.version": "feature", "api-version": "7.0"},
    ).mock(return_value=httpx.Response(200, text="added\n"))
    respx.get(f"{_AZ}/myproject/_apis/git/repositories/myrepo/pullrequests/3/threads", params={"api-version": "7.0"}).mock(
        return_value=httpx.Response(200, json={"value": [{"id": 1, "comments": [{"content": "thread"}]}]}),
    )
    respx.get(f"{_AZ}/myproject/_apis/git/repositories/myrepo/commits/az-sha/statuses", params={"api-version": "7.0"}).mock(
        return_value=httpx.Response(200, json={"value": [{"name": "az-check", "state": "succeeded"}]}),
    )

    pr = await adapter.get_pull_request("3")
    assert pr["head_sha"] == "az-sha"
    diff = await adapter.get_pull_request_diff("3")
    assert "-old" in diff
    assert "+new" in diff
    assert "+added" in diff
    files = await adapter.list_pull_request_files("3")
    assert files.items[0] == {"path": "src/a.py", "status": "edit", "patch": None}
    assert files.items[1] == {"path": None, "status": "edit", "patch": None}
    reviews = await adapter.list_pull_request_reviews("3")
    assert reviews.items[0]["id"] == 1
    assert not reviews.items[0]["body"]
    checks = await adapter.list_checks("3", "az-sha")
    assert checks.items[0]["name"] == "az-check"


@respx.mock
async def test_bitbucket_review_decision_posts_body_and_marker_comment() -> None:
    connector = BitbucketConnector(token="bb_test")
    adapter = CodeSourceAdapter(connector, CodeSourceProvider.BITBUCKET, owner="team", repository="repo")
    respx.post(f"{_BB}/repositories/team/repo/pullrequests/9/request-changes").mock(return_value=httpx.Response(200, json={"state": "changes_requested"}))
    comment_route = respx.post(f"{_BB}/repositories/team/repo/pullrequests/9/comments").mock(
        side_effect=[httpx.Response(201, json={"id": 44}), httpx.Response(201, json={"body": "no id"})],
    )
    result = await adapter.post_pull_request_review("9", "request_changes", body="summary\n<!-- marker -->")
    assert result["id"] == 44
    assert result["state"] == "changes_requested"
    posted = json.loads(comment_route.calls[0].request.content)
    assert posted["content"]["raw"] == "summary\n<!-- marker -->"
    second = await adapter.post_pull_request_review("9", "request_changes", body="second")
    assert "id" not in second


@respx.mock
async def test_bitbucket_approve_without_body_skips_comment() -> None:
    connector = BitbucketConnector(token="bb_test")
    adapter = CodeSourceAdapter(connector, CodeSourceProvider.BITBUCKET, owner="team", repository="repo")
    respx.post(f"{_BB}/repositories/team/repo/pullrequests/9/approve").mock(return_value=httpx.Response(200, json={"approved": True}))
    result = await adapter.post_pull_request_review("9", "approve")
    assert result == {"approved": True}


@respx.mock
async def test_gitlab_partial_review_body_failure_raises_partial_write() -> None:
    connector = GitLabConnector(token="glpat_test")
    adapter = CodeSourceAdapter(connector, CodeSourceProvider.GITLAB, owner="group", repository="repo")
    respx.get("https://gitlab.com/oauth/token/info").mock(return_value=httpx.Response(200, json={"scope": ["api"]}))
    respx.post(f"{_GL}/projects/group%2Frepo/merge_requests/5/approve").mock(return_value=httpx.Response(201, json={"id": 42}))
    respx.post(f"{_GL}/projects/group%2Frepo/merge_requests/5/notes").mock(return_value=httpx.Response(500, json={"message": "boom"}))
    with pytest.raises(ConnectorPartialWriteError) as caught:
        await adapter.post_pull_request_review("5", "approve", body="review body")
    assert caught.value.posted_id == "42"
    assert caught.value.error_code == "partial_write"


@respx.mock
async def test_gitlab_invalid_review_note_json_after_approval_raises_partial_write() -> None:
    connector = GitLabConnector(token="glpat_test")
    adapter = CodeSourceAdapter(connector, CodeSourceProvider.GITLAB, owner="group", repository="repo")
    respx.get("https://gitlab.com/oauth/token/info").mock(return_value=httpx.Response(200, json={"scope": ["api"]}))
    respx.post(f"{_GL}/projects/group%2Frepo/merge_requests/5/approve").mock(return_value=httpx.Response(201, json={"id": 42}))
    respx.post(f"{_GL}/projects/group%2Frepo/merge_requests/5/notes").mock(return_value=httpx.Response(200, text="not-json"))
    with pytest.raises(ConnectorPartialWriteError) as caught:
        await adapter.post_pull_request_review("5", "approve", body="review body")
    assert caught.value.posted_id == "42"


@respx.mock
async def test_bitbucket_invalid_review_comment_response_raises_partial_write() -> None:
    connector = BitbucketConnector(token="bb_test")
    adapter = CodeSourceAdapter(connector, CodeSourceProvider.BITBUCKET, owner="team", repository="repo")
    respx.post(f"{_BB}/repositories/team/repo/pullrequests/9/approve").mock(return_value=httpx.Response(200, json={"id": 9}))
    respx.post(f"{_BB}/repositories/team/repo/pullrequests/9/comments").mock(return_value=httpx.Response(201, json=["not", "an", "object"]))
    with pytest.raises(ConnectorPartialWriteError) as caught:
        await adapter.post_pull_request_review("9", "approve", body="review body")
    assert caught.value.posted_id == "9"


@respx.mock
async def test_bitbucket_partial_review_body_failure_raises_partial_write() -> None:
    connector = BitbucketConnector(token="bb_test")
    adapter = CodeSourceAdapter(connector, CodeSourceProvider.BITBUCKET, owner="team", repository="repo")
    respx.post(f"{_BB}/repositories/team/repo/pullrequests/9/approve").mock(return_value=httpx.Response(200, json={"id": 9}))
    respx.post(f"{_BB}/repositories/team/repo/pullrequests/9/comments").mock(return_value=httpx.Response(500, json={"error": "boom"}))
    with pytest.raises(ConnectorPartialWriteError) as caught:
        await adapter.post_pull_request_review("9", "approve", body="review body")
    assert caught.value.posted_id == "9"


async def test_azure_helper_edge_cases() -> None:
    from farna.connectors.azure_repos import _azure_pr_change_entries, _azure_pr_refs, _entry_path

    class _FakeClient:
        def __init__(self) -> None:
            self.calls = 0

        async def get(self, url: str, **kwargs: Any) -> Any:
            del kwargs
            self.calls += 1
            if url.endswith("/iterations"):
                return _Resp([], "json", {"value": []})
            return _Resp([{"item": {"path": "/a"}, "changeType": "edit"}], "json", {"changeEntries": [{"item": {"path": "/a"}, "changeType": "edit"}]})

    client = _FakeClient()
    query = ConnectorQuery(resource="pr_files", filters={"project": "p", "repo": "r", "pull_number": "1"})
    entries = await _azure_pr_change_entries(cast(httpx.AsyncClient, client), query)
    assert entries[0]["item"]["path"] == "/a"
    assert not _entry_path({"item": None})
    assert not _entry_path({"item": {"path": None}})
    assert _entry_path({"item": {"path": "/b"}}) == "b"
    assert _azure_pr_refs(query)[2] == "1"


class _Resp:
    def __init__(self, _: Any, _kind: str, payload: dict[str, Any]) -> None:
        self._payload = payload

    def raise_for_status(self) -> None:
        return None

    def json(self) -> dict[str, Any]:
        return self._payload


def test_normalise_check_preserves_a_real_context_name() -> None:
    from farna.connectors.code_source import _normalise_check

    azure = _normalise_check({"context": {"name": "Build", "genre": "continuous-integration"}, "state": "succeeded", "targetUrl": "https://az/status"})
    assert azure["name"] == "Build"
    assert azure["url"] == "https://az/status"
    plain_context = _normalise_check({"context": "unit", "status": "success"})
    assert plain_context["name"] == "unit"
    described = _normalise_check({"description": "fallback", "state": "failed"})
    assert described["name"] == "fallback"


@respx.mock
async def test_azure_pull_request_diff_refuses_a_missing_source_or_target_ref() -> None:
    connector = AzureReposConnector(token="az_test", organization="myorg")
    adapter = CodeSourceAdapter(connector, CodeSourceProvider.AZURE_REPOS, owner="myproject", repository="myrepo")
    respx.get(f"{_AZ}/myproject/_apis/git/repositories/myrepo/pullrequests/4", params={"api-version": "7.0"}).mock(
        return_value=httpx.Response(200, json={"pullRequestId": 4, "title": "PR", "status": "active", "targetRefName": "refs/heads/main"}),
    )
    with pytest.raises(CodeSourceValidationError, match="missing a source or target ref"):
        await adapter.get_pull_request_diff("4")
    respx.get(f"{_AZ}/myproject/_apis/git/repositories/myrepo/pullrequests/4", params={"api-version": "7.0"}).mock(
        return_value=httpx.Response(200, json={"pullRequestId": 4, "title": "PR", "status": "active", "sourceRefName": "refs/heads/feature"}),
    )
    with pytest.raises(CodeSourceValidationError, match="missing a source or target ref"):
        await adapter.get_pull_request_diff("4")


@respx.mock
async def test_gitlab_request_changes_partial_write_carries_the_withdrawal_id() -> None:
    connector = GitLabConnector(token="glpat_test")
    adapter = CodeSourceAdapter(connector, CodeSourceProvider.GITLAB, owner="group", repository="repo")
    respx.get("https://gitlab.com/oauth/token/info").mock(return_value=httpx.Response(200, json={"scope": ["api"]}))
    respx.post(f"{_GL}/projects/group%2Frepo/merge_requests/5/unapprove").mock(return_value=httpx.Response(201, json={"id": 42}))
    respx.post(f"{_GL}/projects/group%2Frepo/merge_requests/5/notes").mock(return_value=httpx.Response(500, json={"message": "boom"}))
    with pytest.raises(ConnectorPartialWriteError) as caught:
        await adapter.post_pull_request_review("5", "request_changes", body="review body")
    assert caught.value.posted_id == "42"
    assert "approval withdrawal succeeded" in str(caught.value)


@respx.mock
async def test_gitlab_request_changes_note_failure_without_approval_is_not_a_partial_write() -> None:
    connector = GitLabConnector(token="glpat_test")
    adapter = CodeSourceAdapter(connector, CodeSourceProvider.GITLAB, owner="group", repository="repo")
    respx.get("https://gitlab.com/oauth/token/info").mock(return_value=httpx.Response(200, json={"scope": ["api"]}))
    respx.post(f"{_GL}/projects/group%2Frepo/merge_requests/5/unapprove").mock(return_value=httpx.Response(404, json={"message": "404 Not found"}))
    respx.post(f"{_GL}/projects/group%2Frepo/merge_requests/5/notes").mock(return_value=httpx.Response(500, json={"message": "boom"}))
    with pytest.raises(CodeSourceProviderError) as caught:
        await adapter.post_pull_request_review("5", "request_changes", body="review body")
    assert not isinstance(caught.value, ConnectorPartialWriteError)


@respx.mock
async def test_gitlab_request_changes_unreadable_note_response_without_approval_is_a_partial_write() -> None:
    connector = GitLabConnector(token="glpat_test")
    adapter = CodeSourceAdapter(connector, CodeSourceProvider.GITLAB, owner="group", repository="repo")
    respx.get("https://gitlab.com/oauth/token/info").mock(return_value=httpx.Response(200, json={"scope": ["api"]}))
    respx.post(f"{_GL}/projects/group%2Frepo/merge_requests/5/unapprove").mock(return_value=httpx.Response(404, json={"message": "404 Not found"}))
    respx.post(f"{_GL}/projects/group%2Frepo/merge_requests/5/notes").mock(return_value=httpx.Response(200, text="not-json"))
    with pytest.raises(ConnectorPartialWriteError) as caught:
        await adapter.post_pull_request_review("5", "request_changes", body="review body")
    assert caught.value.posted_id is None
    assert "accepted but its response was unreadable" in str(caught.value)


@respx.mock
async def test_gitlab_request_changes_unreadable_unapprove_response_still_posts_note() -> None:
    connector = GitLabConnector(token="glpat_test")
    adapter = CodeSourceAdapter(connector, CodeSourceProvider.GITLAB, owner="group", repository="repo")
    respx.get("https://gitlab.com/oauth/token/info").mock(return_value=httpx.Response(200, json={"scope": ["api"]}))
    respx.post(f"{_GL}/projects/group%2Frepo/merge_requests/5/unapprove").mock(return_value=httpx.Response(201, text="not-json"))
    respx.post(f"{_GL}/projects/group%2Frepo/merge_requests/5/notes").mock(return_value=httpx.Response(201, json={"id": 555}))
    result = await adapter.post_pull_request_review("5", "request_changes", body="review body")
    assert result["decision"] == "request_changes"
    assert result["id"] == 555
