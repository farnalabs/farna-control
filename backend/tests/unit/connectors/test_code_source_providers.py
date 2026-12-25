"""Provider-neutral code-source operations proven against mocked forge APIs."""

from __future__ import annotations

import json
from pathlib import Path

import httpx
import pytest
import respx

from farna.connectors.azure_repos import AzureReposConnector
from farna.connectors.base import ConnectorPayload, ConnectorQuery
from farna.connectors.bitbucket import BitbucketConnector
from farna.connectors.code_source import CodeSourceAccessDeniedError, CodeSourceAdapter, CodeSourceError, CodeSourceNotFoundError, CodeSourceProvider, CodeSourceValidationError
from farna.connectors.filesystem import FilesystemConnector
from farna.connectors.gitea import GiteaConnector
from farna.connectors.github import GitHubConnector
from farna.connectors.gitlab import GitLabConnector

_GH = "https://api.github.com"
_GL = "https://gitlab.com/api/v4"
_GT = "https://codeberg.org/api/v1"
_BB = "https://api.bitbucket.org/2.0"
_AZ = "https://dev.azure.com/myorg"


@respx.mock
async def test_github_operations_and_bounded_listing() -> None:
    connector = GitHubConnector(token="ghp_test")
    adapter = CodeSourceAdapter(connector, CodeSourceProvider.GITHUB, owner="owner", repository="repo")

    branches_route = respx.get(
        f"{_GH}/repos/owner/repo/branches",
        params={"per_page": 2, "page": 2},
    ).mock(
        return_value=httpx.Response(
            200,
            json=[{"name": "main", "commit": {"sha": "sha-main"}, "protected": True}],
            headers={"Link": '<https://api.github.com/repos/owner/repo/branches?page=3>; rel="next"'},
        ),
    )
    branches = await adapter.list_branches(limit=2, cursor="2")
    assert branches.next_cursor is not None
    assert "page=3" in branches.next_cursor
    assert branches.items[0]["name"] == "main"
    assert branches.items[0]["commit_sha"] == "sha-main"
    assert branches.items[0]["protected"] is True
    assert branches_route.called

    respx.get(
        f"{_GH}/repos/owner/repo/branches",
        params={"per_page": 2, "page": 3},
    ).mock(
        return_value=httpx.Response(200, json=[{"name": "release", "commit": {"sha": "sha-release"}}]),
    )
    next_page = await adapter.list_branches(limit=2, cursor=branches.next_cursor)
    assert next_page.items[0]["name"] == "release"

    respx.get(f"{_GH}/repos/owner/repo/branches", params={"per_page": 2}).mock(
        return_value=httpx.Response(200, json=[{"name": "main", "commit": {"sha": "sha-main"}}]),
    )
    fallback = await adapter.list_branches(limit=2, cursor="not-a-page")
    assert fallback.items[0]["name"] == "main"

    respx.get(f"{_GH}/user/repos", params={"per_page": 2}).mock(
        return_value=httpx.Response(200, json=[{"id": 10, "full_name": "owner/repo", "default_branch": "main"}]),
    )
    repos = await adapter.list_repositories(limit=2)
    assert repos.items[0]["name"] == "owner/repo"

    respx.get(f"{_GH}/repos/owner/repo/pulls", params={"state": "open", "per_page": 2}).mock(
        return_value=httpx.Response(200, json=[{"number": 12, "title": "Fix", "state": "open", "head": {"ref": "feature"}, "base": {"ref": "main"}}]),
    )
    open_pulls = await adapter.list_open_pull_requests(limit=2)
    assert open_pulls.items[0]["number"] == 12
    assert open_pulls.items[0]["source_branch"] == "feature"

    respx.get(f"{_GH}/repos/owner/repo").mock(
        return_value=httpx.Response(200, json={"id": 10, "full_name": "owner/repo", "html_url": "https://github.com/owner/repo", "default_branch": "main"}),
    )
    repo = await adapter.get_repository()
    assert repo["name"] == "owner/repo"
    assert repo["default_branch"] == "main"

    respx.get(f"{_GH}/repos/owner/repo/commits/main").mock(return_value=httpx.Response(200, json={"sha": "abc123"}))
    resolved = await adapter.resolve_ref("main")
    assert resolved["name"] == "main"
    assert resolved["commit_sha"] == "abc123"

    respx.get(f"{_GH}/repos/owner/repo/contents/README.md", params={"ref": "main"}).mock(
        return_value=httpx.Response(200, json={"name": "README.md", "content": "SGVsbG8=", "encoding": "base64"}),
    )
    read = await adapter.read_file("README.md", ref="main")
    assert read["content"] == "Hello"

    respx.get(f"{_GH}/repos/owner/repo/commits/main").mock(return_value=httpx.Response(200, json={"sha": "tree-sha"}))
    respx.get(f"{_GH}/repos/owner/repo/git/trees/tree-sha", params={"recursive": "1"}).mock(
        return_value=httpx.Response(200, json={"tree": [{"path": "src/a.py", "type": "blob"}, {"path": "other.py", "type": "blob"}]}),
    )
    files = await adapter.list_files(ref="main")
    assert files.items[0]["path"] == "src/a.py"

    files = await adapter.list_files(ref="main", subfolder="src")
    assert files.items[0]["path"] == "src/a.py"

    respx.get(f"{_GH}/repos/owner/repo/pulls/12").mock(
        return_value=httpx.Response(200, json={"number": 12, "title": "Fix", "state": "open", "head": {"ref": "feature"}, "base": {"ref": "main"}, "html_url": "https://github.com/owner/repo/pull/12"}),
    )
    pr = await adapter.get_pull_request("12")
    assert pr["number"] == 12
    assert pr["title"] == "Fix"

    respx.get(f"{_GH}/repos/owner/repo/commits/main").mock(return_value=httpx.Response(200, json={"sha": "base-sha"}))
    respx.get(f"{_GH}/repos/owner/repo/git/commits/base-sha").mock(
        return_value=httpx.Response(200, json={"sha": "base-sha", "tree": {"sha": "tree-sha"}}),
    )
    respx.post(f"{_GH}/repos/owner/repo/git/commits").mock(return_value=httpx.Response(201, json={"sha": "commit-sha"}))
    respx.post(f"{_GH}/repos/owner/repo/git/refs").mock(return_value=httpx.Response(201, json={"ref": "refs/heads/feature"}))
    branch = await adapter.create_branch("feature", from_ref="main")
    assert branch["ref"] == "refs/heads/feature"

    respx.get(f"{_GH}/repos/owner/repo/commits/feature").mock(return_value=httpx.Response(200, json={"sha": "base-sha"}))
    respx.post(f"{_GH}/repos/owner/repo/git/blobs").mock(return_value=httpx.Response(201, json={"sha": "blob-sha"}))
    respx.post(f"{_GH}/repos/owner/repo/git/trees").mock(return_value=httpx.Response(201, json={"sha": "tree-sha"}))
    patch_route = respx.patch(f"{_GH}/repos/owner/repo/git/refs/refs/heads/feature").mock(return_value=httpx.Response(200, json={"ref": "refs/heads/feature"}))
    pushed = await adapter.push_branch("feature", "src/new.py", "print('hi')", message="Add file")
    assert pushed["ref"] == "refs/heads/feature"
    assert patch_route.called

    pr_route = respx.post(f"{_GH}/repos/owner/repo/pulls").mock(return_value=httpx.Response(201, json={"number": 13}))
    created = await adapter.create_pull_request("Add feature", "feature")
    assert created["number"] == 13
    assert json.loads(pr_route.calls[0].request.content)["head"] == "feature"

    review_route = respx.post(f"{_GH}/repos/owner/repo/pulls/13/reviews").mock(return_value=httpx.Response(200, json={"id": 1}))
    review = await adapter.post_pull_request_review("13", "approve", body="LGTM")
    assert review["id"] == 1

    with pytest.raises(CodeSourceValidationError):
        await adapter.post_pull_request_review("13", "reject")
    assert json.loads(review_route.calls[0].request.content)["event"] == "APPROVE"

    respx.get(f"{_GH}/repos/owner/repo/issues", params={"per_page": 1, "state": "open"}).mock(
        return_value=httpx.Response(200, json=[{"number": 1, "title": "Bug"}]),
    )
    issues = await adapter.tracker_read(limit=1)
    assert issues.items[0]["number"] == 1


@respx.mock
async def test_gitlab_operations_and_bounded_listing() -> None:
    connector = GitLabConnector(token="glpat_test")
    adapter = CodeSourceAdapter(connector, CodeSourceProvider.GITLAB, owner="group", repository="repo")
    project = "group%2Frepo"
    respx.get("https://gitlab.com/oauth/token/info").mock(return_value=httpx.Response(200, json={"scope": ["api", "write_repository"]}))

    def _mr_response(request: httpx.Request) -> httpx.Response:
        if request.url.params.get("page") == "2":
            return httpx.Response(200, json=[{"iid": 5, "title": "Second", "state": "opened", "source_branch": "b", "target_branch": "main"}])
        return httpx.Response(
            200,
            json=[{"iid": 4, "title": "Feature", "state": "opened", "source_branch": "feature", "target_branch": "main", "web_url": "https://gitlab.com/group/repo/-/merge_requests/4"}],
            headers={"X-Next-Page": "2"},
        )

    mr_route = respx.get(f"{_GL}/projects/{project}/merge_requests").mock(side_effect=_mr_response)
    mrs = await adapter.list_open_pull_requests(limit=2)
    assert mrs.next_cursor == "2"
    assert mrs.items[0]["number"] == 4
    assert mrs.items[0]["source_branch"] == "feature"
    assert mr_route.called

    next_mrs = await adapter.list_open_pull_requests(limit=2, cursor=mrs.next_cursor)
    assert next_mrs.items[0]["number"] == 5

    respx.get(f"{_GL}/projects", params={"per_page": 2}).mock(
        return_value=httpx.Response(200, json=[{"id": 1, "path_with_namespace": "group/repo", "default_branch": "main"}]),
    )
    repos = await adapter.list_repositories(limit=2)
    assert repos.items[0]["name"] == "group/repo"

    respx.get(f"{_GL}/projects/{project}/repository/branches", params={"per_page": 2}).mock(
        return_value=httpx.Response(200, json=[{"name": "main", "commit": {"id": "gl-sha"}}]),
    )
    branches = await adapter.list_branches(limit=2)
    assert branches.items[0]["name"] == "main"

    respx.get(f"{_GL}/projects/{project}").mock(
        return_value=httpx.Response(200, json={"id": 1, "path_with_namespace": "group/repo", "web_url": "https://gitlab.com/group/repo", "default_branch": "main"}),
    )
    repo = await adapter.get_repository()
    assert repo["name"] == "group/repo"
    assert repo["default_branch"] == "main"

    respx.get(f"{_GL}/projects/{project}/repository/branches/main").mock(
        return_value=httpx.Response(200, json={"name": "main", "commit": {"id": "gl-sha"}, "protected": True}),
    )
    resolved = await adapter.resolve_ref("main")
    assert resolved["commit_sha"] == "gl-sha"

    respx.get(f"{_GL}/projects/{project}/repository/files/README.md", params={"ref": "main"}).mock(
        return_value=httpx.Response(200, json={"file_name": "README.md", "content": "SGVsbG8="}),
    )
    read = await adapter.read_file("README.md", ref="main")
    assert read["content"] == "Hello"

    respx.get(f"{_GL}/projects/{project}/repository/tree", params={"per_page": 100, "ref": "main", "recursive": "true"}).mock(
        return_value=httpx.Response(200, json=[{"path": "src/app.py", "type": "blob"}]),
    )
    files = await adapter.list_files(ref="main")
    assert files.items[0]["path"] == "src/app.py"

    respx.get(f"{_GL}/projects/{project}/merge_requests/4").mock(
        return_value=httpx.Response(200, json={"iid": 4, "title": "Feature", "state": "opened", "source_branch": "feature", "target_branch": "main"}),
    )
    mr = await adapter.get_pull_request("4")
    assert mr["number"] == 4

    respx.post(f"{_GL}/projects/{project}/repository/branches").mock(return_value=httpx.Response(201, json={"name": "feature"}))
    branch = await adapter.create_branch("feature", from_ref="main")
    assert branch["name"] == "feature"

    respx.get(f"{_GL}/projects/{project}/repository/files/src%2Fnew.py", params={"ref": "feature"}).mock(return_value=httpx.Response(404, text="not found"))
    respx.post(f"{_GL}/projects/{project}/repository/files/src%2Fnew.py").mock(return_value=httpx.Response(201, json={"file_path": "src/new.py"}))
    pushed = await adapter.push_branch("feature", "src/new.py", "print('hi')")
    assert pushed["file_path"] == "src/new.py"

    respx.post(f"{_GL}/projects/{project}/merge_requests").mock(return_value=httpx.Response(201, json={"iid": 5}))
    created = await adapter.create_pull_request("Feature", "feature")
    assert created["iid"] == 5

    respx.post(f"{_GL}/projects/{project}/merge_requests/5/approve").mock(return_value=httpx.Response(201, json={"id": 99}))
    review = await adapter.post_pull_request_review("5", "approve")
    assert review["decision"] == "approve"

    note_route = respx.post(f"{_GL}/projects/{project}/merge_requests/5/notes").mock(return_value=httpx.Response(201, json={"id": 900}))
    comment = await adapter.post_pull_request_review("5", "comment", body="note")
    assert comment["id"] == 900
    assert note_route.called

    with pytest.raises(CodeSourceValidationError, match="review decision"):
        await adapter.post_pull_request_review("5", "reject")

    respx.get(f"{_GL}/projects/{project}/issues", params={"per_page": 3, "state": "opened"}).mock(
        return_value=httpx.Response(200, json=[{"iid": 8, "title": "Bug"}]),
    )
    issues = await adapter.tracker_read(limit=3)
    assert issues.items[0]["iid"] == 8


@respx.mock
async def test_gitea_operations_and_bounded_listing() -> None:
    connector = GiteaConnector(token="gitea_test")
    adapter = CodeSourceAdapter(connector, CodeSourceProvider.GITEA, owner="owner", repository="repo")

    repo_route = respx.get(f"{_GT}/user/repos", params={"limit": 2}).mock(
        return_value=httpx.Response(200, json=[{"id": 1, "name": "repo", "html_url": "https://codeberg.org/owner/repo", "default_branch": "main"}]),
    )
    repos = await adapter.list_repositories(limit=2)
    assert repos.items[0]["name"] == "repo"
    assert repo_route.called

    respx.get(f"{_GT}/user/repos", params={"limit": 1}).mock(
        return_value=httpx.Response(200, json=[{"id": 1, "name": "repo"}]),
    )
    paged = await adapter.list_repositories(limit=1)
    assert paged.next_cursor == "2"

    respx.get(f"{_GT}/repos/owner/repo/branches", params={"limit": 2, "page": 2}).mock(
        return_value=httpx.Response(200, json=[{"name": "main", "commit": {"id": "gt-sha"}, "protected": False}]),
    )
    branches = await adapter.list_branches(limit=2, cursor="2")
    assert branches.items[0]["commit_sha"] == "gt-sha"

    respx.get(f"{_GT}/repos/owner/repo/branches", params={"limit": 2}).mock(
        return_value=httpx.Response(200, json=[{"name": "main", "commit": {"id": "gt-sha"}, "protected": False}]),
    )
    first_page = await adapter.list_branches(limit=2)
    assert first_page.items[0]["name"] == "main"

    respx.get(f"{_GT}/repos/owner/repo/branches/main").mock(
        return_value=httpx.Response(200, json={"name": "main", "commit": {"id": "gt-sha"}}),
    )
    resolved = await adapter.resolve_ref("main")
    assert resolved["commit_sha"] == "gt-sha"

    respx.get(f"{_GT}/repos/owner/repo").mock(
        return_value=httpx.Response(200, json={"id": 1, "full_name": "owner/repo", "html_url": "https://codeberg.org/owner/repo", "default_branch": "main"}),
    )
    repo = await adapter.get_repository()
    assert repo["name"] == "owner/repo"

    respx.get(f"{_GT}/repos/owner/repo/contents/README.md", params={"ref": "main"}).mock(
        return_value=httpx.Response(200, json={"name": "README.md", "content": "SGVsbG8=", "encoding": "base64"}),
    )
    read = await adapter.read_file("README.md", ref="main")
    assert read["content"] == "Hello"

    respx.get(f"{_GT}/repos/owner/repo/git/trees/main", params={"ref": "main", "recursive": "true"}).mock(
        return_value=httpx.Response(200, json={"tree": [{"path": "docs/a.md"}, {"path": "src/b.py"}]}),
    )
    files = await adapter.list_files(ref="main")
    assert files.items[0]["path"] == "docs/a.md"
    docs_files = await adapter.list_files(ref="main", subfolder="docs")
    assert len(docs_files.items) == 1
    assert docs_files.items[0]["path"] == "docs/a.md"

    respx.get(f"{_GT}/repos/owner/repo/git/trees/main", params={"ref": "main"}).mock(
        return_value=httpx.Response(200, json={"tree": [{"path": "docs/a.md"}]}),
    )
    shallow = await connector.query(
        ConnectorQuery(
            resource="tree",
            filters={"repo": "owner/repo", "ref": "main"},
        ),
    )
    assert shallow.records[0]["path"] == "docs/a.md"

    respx.get(f"{_GT}/repos/owner/repo/pulls", params={"state": "open", "limit": 2}).mock(
        return_value=httpx.Response(200, json=[{"number": 5, "title": "PR", "state": "open", "head": {"ref": "feature"}, "base": {"ref": "main"}}]),
    )
    open_pulls = await adapter.list_open_pull_requests(limit=2)
    assert open_pulls.items[0]["number"] == 5

    respx.get(f"{_GT}/repos/owner/repo/pulls/5").mock(
        return_value=httpx.Response(200, json={"number": 5, "title": "PR", "state": "open", "head": {"ref": "feature"}, "base": {"ref": "main"}}),
    )
    pr = await adapter.get_pull_request("5")
    assert pr["number"] == 5

    respx.post(f"{_GT}/repos/owner/repo/branches").mock(return_value=httpx.Response(201, json={"name": "feature"}))
    branch = await adapter.create_branch("feature", from_ref="main")
    assert branch["name"] == "feature"

    push_route = respx.put(f"{_GT}/repos/owner/repo/contents/src/new.py").mock(return_value=httpx.Response(201, json={"commit": {"sha": "c1"}}))
    pushed = await adapter.push_branch("feature", "src/new.py", "print('hi')")
    assert pushed["commit"]["sha"] == "c1"
    assert json.loads(push_route.calls[0].request.content)["branch"] == "feature"

    respx.post(f"{_GT}/repos/owner/repo/pulls").mock(return_value=httpx.Response(201, json={"number": 6}))
    created = await adapter.create_pull_request("Feature", "feature")
    assert created["number"] == 6

    review_route = respx.post(f"{_GT}/repos/owner/repo/pulls/6/reviews").mock(return_value=httpx.Response(200, json={"id": 7}))
    review = await adapter.post_pull_request_review("6", "request_changes", body="Please fix")
    assert review["id"] == 7
    assert json.loads(review_route.calls[0].request.content)["event"] == "REQUEST_CHANGES"

    with pytest.raises(CodeSourceValidationError):
        await adapter.post_pull_request_review("6", "reject")

    respx.get(f"{_GT}/repos/owner/repo/issues", params={"state": "open", "limit": 2}).mock(
        return_value=httpx.Response(200, json=[{"id": 3, "title": "Bug"}]),
    )
    issues = await adapter.tracker_read(limit=2)
    assert issues.items[0]["id"] == 3


@respx.mock
async def test_bitbucket_operations_and_bounded_listing() -> None:
    connector = BitbucketConnector(token="bb_test")
    adapter = CodeSourceAdapter(connector, CodeSourceProvider.BITBUCKET, owner="team", repository="repo")

    repo_route = respx.get(f"{_BB}/repositories/team", params={"pagelen": 2}).mock(
        return_value=httpx.Response(
            200,
            json={"values": [{"uuid": "{1}", "name": "repo", "links": {"html": {"href": "https://bitbucket.org/team/repo"}}}], "size": 1},
        ),
    )
    repos = await adapter.list_repositories(limit=2)
    assert repos.items[0]["name"] == "repo"
    assert repos.items[0]["url"] == "https://bitbucket.org/team/repo"
    assert repo_route.called

    def _branches_response(request: httpx.Request) -> httpx.Response:
        if request.url.params.get("page") == "2":
            return httpx.Response(200, json={"values": [{"name": "release", "target": {"hash": "bb-rel"}}], "size": 1})
        return httpx.Response(200, json={"values": [{"name": "main", "target": {"hash": "bb-sha"}}], "size": 1})

    respx.get(f"{_BB}/repositories/team/repo/refs/branches").mock(side_effect=_branches_response)
    branches = await adapter.list_branches(limit=2)
    assert branches.items[0]["commit_sha"] == "bb-sha"

    second_branches = await adapter.list_branches(limit=2, cursor="2")
    assert second_branches.items[0]["name"] == "release"

    next_url = f"{_BB}/repositories/team/repo/pullrequests?page=2"

    def _pulls_response(request: httpx.Request) -> httpx.Response:
        if request.url.params.get("page") == "2":
            return httpx.Response(200, json={"values": [{"id": 10, "title": "Next", "state": "OPEN"}], "size": 1})
        return httpx.Response(
            200,
            json={"values": [{"id": 9, "title": "PR", "state": "OPEN", "source": {"branch": {"name": "feature"}}, "destination": {"branch": {"name": "main"}}}], "size": 2, "next": next_url},
        )

    respx.get(f"{_BB}/repositories/team/repo/pullrequests").mock(side_effect=_pulls_response)
    open_pulls = await adapter.list_open_pull_requests(limit=2)
    assert open_pulls.items[0]["id"] == 9
    assert open_pulls.next_cursor == next_url

    next_pulls = await adapter.list_open_pull_requests(limit=2, cursor=open_pulls.next_cursor)
    assert next_pulls.items[0]["id"] == 10

    respx.get(f"{_BB}/repositories/team/repo/refs/branches/main").mock(
        return_value=httpx.Response(200, json={"name": "main", "target": {"hash": "bb-sha"}}),
    )
    resolved = await adapter.resolve_ref("main")
    assert resolved["commit_sha"] == "bb-sha"

    respx.get(f"{_BB}/repositories/team/repo").mock(
        return_value=httpx.Response(200, json={"uuid": "{1}", "name": "repo", "mainbranch": {"name": "main"}}),
    )
    repo = await adapter.get_repository()
    assert repo["name"] == "repo"
    assert repo["default_branch"] == "main"

    respx.get(f"{_BB}/repositories/team/repo/src/main/README.md").mock(return_value=httpx.Response(200, text="# Hello"))
    read = await adapter.read_file("README.md", ref="main")
    assert read["content"] == "# Hello"

    respx.get(f"{_BB}/repositories/team/repo/src/main/").mock(return_value=httpx.Response(200, json={"values": ["src/app.py"], "size": 1}))
    files = await adapter.list_files(ref="main")
    assert files.items[0]["path"] == "src/app.py"

    respx.get(f"{_BB}/repositories/team/repo/refs/branches/feature%2Ftopic").mock(
        return_value=httpx.Response(200, json={"name": "feature/topic", "target": {"hash": "topic-sha"}}),
    )
    topic = await adapter.resolve_ref("feature/topic")
    assert topic["commit_sha"] == "topic-sha"

    respx.get(f"{_BB}/repositories/team/repo/src/feature%2Ftopic/src%2Fapp.py").mock(return_value=httpx.Response(200, text="topic file"))
    topic_read = await adapter.read_file("src/app.py", ref="feature/topic")
    assert topic_read["content"] == "topic file"

    respx.get(f"{_BB}/repositories/team/repo/src/feature%2Ftopic/").mock(return_value=httpx.Response(200, json={"values": ["src/app.py"], "size": 1}))
    topic_files = await adapter.list_files(ref="feature/topic")
    assert topic_files.items[0]["path"] == "src/app.py"

    respx.get(f"{_BB}/repositories/team/repo/pullrequests/9").mock(
        return_value=httpx.Response(200, json={"id": 9, "title": "PR", "state": "OPEN", "source": {"branch": {"name": "feature"}}, "destination": {"branch": {"name": "main"}}}),
    )
    pr = await adapter.get_pull_request("9")
    assert pr["number"] == 9
    assert pr["source_branch"] == "feature"

    respx.get(f"{_BB}/repositories/team/repo/refs/branches/main").mock(return_value=httpx.Response(200, json={"target": {"hash": "base-hash"}}))

    def _create_branch_response(request: httpx.Request) -> httpx.Response:
        payload = json.loads(request.content)
        return httpx.Response(201, json={"name": payload["name"]})

    create_route = respx.post(f"{_BB}/repositories/team/repo/refs/branches").mock(side_effect=_create_branch_response)
    branch = await adapter.create_branch("feature", from_ref="main")
    assert branch["name"] == "feature"
    assert json.loads(create_route.calls[0].request.content)["target"]["hash"] == "base-hash"

    respx.get(f"{_BB}/repositories/team/repo/refs/branches/feature%2Ftopic").mock(return_value=httpx.Response(200, json={"target": {"hash": "topic-hash"}}))
    topic_branch = await adapter.create_branch("feature/topic-child", from_ref="feature/topic")
    assert topic_branch["name"] == "feature/topic-child"
    assert json.loads(create_route.calls[1].request.content)["target"]["hash"] == "topic-hash"

    respx.post(f"{_BB}/repositories/team/repo/src").mock(return_value=httpx.Response(201, json={"hash": "new-commit"}))
    pushed = await adapter.push_branch("feature", "src/new.py", "print('hi')")
    assert pushed["hash"] == "new-commit"

    respx.post(f"{_BB}/repositories/team/repo/pullrequests").mock(return_value=httpx.Response(201, json={"id": 10}))
    created = await adapter.create_pull_request("Feature", "feature")
    assert created["id"] == 10

    respx.post(f"{_BB}/repositories/team/repo/pullrequests/10/approve").mock(return_value=httpx.Response(200, json={"approved": True}))
    review = await adapter.post_pull_request_review("10", "approve")
    assert review["approved"] is True

    respx.post(f"{_BB}/repositories/team/repo/pullrequests/11/comments").mock(return_value=httpx.Response(201, json={"id": 1}))
    comment_review = await adapter.post_pull_request_review("11", "comment", body="Please fix")
    assert comment_review["id"] == 1

    with pytest.raises(CodeSourceValidationError):
        await adapter.post_pull_request_review("11", "reject")
    with pytest.raises(ValueError, match="review decision"):
        await connector.write(
            ConnectorPayload(
                resource="pull_review",
                data={"workspace": "team", "repo": "repo", "pull_number": "11", "decision": "reject"},
            ),
        )

    respx.get(f"{_BB}/repositories/team/repo/issues", params={"pagelen": 2, "state": "open"}).mock(
        return_value=httpx.Response(200, json={"values": [{"id": 4, "title": "Bug"}], "size": 1}),
    )
    issues = await adapter.tracker_read(limit=2)
    assert issues.items[0]["id"] == 4


@respx.mock
async def test_bitbucket_tree_falls_back_to_file_content() -> None:
    connector = BitbucketConnector(token="bb_test")
    adapter = CodeSourceAdapter(connector, CodeSourceProvider.BITBUCKET, owner="team", repository="repo")

    respx.get(f"{_BB}/repositories/team/repo/src/plain/").mock(return_value=httpx.Response(200, text="plain file"))
    out = await adapter.list_files(ref="plain")
    assert out.items[0]["content"] == "plain file"

    respx.get(f"{_BB}/repositories/team/repo/src/obj/").mock(return_value=httpx.Response(200, json={"type": "file"}))
    out_obj = await adapter.list_files(ref="obj")
    assert "type" in out_obj.items[0]["content"]


@respx.mock
async def test_azure_repos_operations_and_bounded_listing() -> None:
    connector = AzureReposConnector(token="az_test", organization="myorg")
    adapter = CodeSourceAdapter(connector, CodeSourceProvider.AZURE_REPOS, owner="myproject", repository="myrepo")

    repo_route = respx.get(f"{_AZ}/myproject/_apis/git/repositories", params={"api-version": "7.0"}).mock(
        return_value=httpx.Response(200, json={"value": [{"id": "1", "name": "myrepo", "defaultBranch": "refs/heads/main", "webUrl": "https://dev.azure.com/myorg/myproject/_git/myrepo", "remoteUrl": "https://dev.azure.com/myorg/myproject/_git/remote"}], "count": 1}),
    )
    repos = await adapter.list_repositories(limit=2)
    assert repos.items[0]["name"] == "myrepo"
    assert repos.items[0]["url"] == "https://dev.azure.com/myorg/myproject/_git/myrepo"
    assert repo_route.called

    respx.get(f"{_AZ}/myproject/_apis/git/repositories/myrepo/refs", params={"filter": "heads/", "api-version": "7.0"}).mock(
        return_value=httpx.Response(200, json={"value": [{"name": "refs/heads/main", "objectId": "az-sha"}]}),
    )
    branches = await adapter.list_branches(limit=2)
    assert branches.items[0]["name"] == "main"
    assert branches.items[0]["commit_sha"] == "az-sha"

    respx.get(f"{_AZ}/myproject/_apis/git/repositories/myrepo/refs", params={"filter": "heads/main", "api-version": "7.0"}).mock(
        return_value=httpx.Response(200, json={"value": [{"name": "refs/heads/main", "objectId": "az-sha"}]}),
    )
    resolved = await adapter.resolve_ref("main")
    assert resolved["commit_sha"] == "az-sha"

    respx.get(f"{_AZ}/myproject/_apis/git/repositories/myrepo", params={"api-version": "7.0"}).mock(
        return_value=httpx.Response(200, json={"id": "1", "name": "myrepo", "defaultBranch": "refs/heads/main"}),
    )
    repo = await adapter.get_repository()
    assert repo["name"] == "myrepo"
    assert repo["default_branch"] == "main"

    respx.get(
        f"{_AZ}/myproject/_apis/git/repositories/myrepo/items",
        params={"path": "README.md", "versionDescriptor.version": "main", "api-version": "7.0"},
    ).mock(return_value=httpx.Response(200, text="# Hello"))
    read = await adapter.read_file("README.md", ref="main")
    assert read["content"] == "# Hello"

    respx.get(
        f"{_AZ}/myproject/_apis/git/repositories/myrepo/items",
        params={"recursionLevel": "full", "versionDescriptor.version": "main", "api-version": "7.0", "scopePath": "src"},
    ).mock(return_value=httpx.Response(200, json={"value": [{"path": "/src/a.py"}]}))
    sub = await adapter.list_files(ref="main", subfolder="src")
    assert sub.items[0]["path"] == "/src/a.py"

    respx.get(
        f"{_AZ}/myproject/_apis/git/repositories/myrepo/items",
        params={"recursionLevel": "full", "versionDescriptor.version": "main", "api-version": "7.0"},
    ).mock(return_value=httpx.Response(200, json={"value": [{"path": "/src/app.py"}]}))
    files = await adapter.list_files(ref="main")
    assert files.items[0]["path"] == "/src/app.py"

    respx.get(f"{_AZ}/myproject/_apis/git/repositories/myrepo/pullrequests/3", params={"api-version": "7.0"}).mock(
        return_value=httpx.Response(200, json={"pullRequestId": 3, "title": "PR", "status": "active", "url": "https://dev.azure.com/api/pr/3", "_links": {"html": {"href": "https://dev.azure.com/web/pr/3"}}, "sourceRefName": "refs/heads/feature", "targetRefName": "refs/heads/main"}),
    )
    pr = await adapter.get_pull_request("3")
    assert pr["number"] == 3
    assert pr["source_branch"] == "feature"
    assert pr["url"] == "https://dev.azure.com/web/pr/3"

    respx.get(f"{_AZ}/myproject/_apis/git/repositories/myrepo/refs", params={"filter": "heads/main", "api-version": "7.0"}).mock(
        return_value=httpx.Response(200, json={"value": [{"name": "refs/heads/main", "objectId": "base-object"}]}),
    )
    ref_route = respx.post(f"{_AZ}/myproject/_apis/git/repositories/myrepo/refs", params={"api-version": "7.0"}).mock(
        return_value=httpx.Response(201, json={"value": [{"name": "refs/heads/feature"}]}),
    )
    branch = await adapter.create_branch("feature", from_ref="main")
    assert branch["value"][0]["name"] == "refs/heads/feature"
    assert json.loads(ref_route.calls[0].request.content)[0]["newObjectId"] == "base-object"

    respx.get(f"{_AZ}/myproject/_apis/git/repositories/myrepo/refs", params={"filter": "heads/feature", "api-version": "7.0"}).mock(
        return_value=httpx.Response(200, json={"value": [{"name": "refs/heads/feature", "objectId": "old-object"}]}),
    )
    respx.post(f"{_AZ}/myproject/_apis/git/repositories/myrepo/pushes", params={"api-version": "7.0"}).mock(
        return_value=httpx.Response(201, json={"pushId": 1}),
    )
    pushed = await adapter.push_branch("feature", "src/new.py", "print('hi')")
    assert pushed["pushId"] == 1

    respx.post(f"{_AZ}/myproject/_apis/git/repositories/myrepo/pullrequests", params={"api-version": "7.0"}).mock(
        return_value=httpx.Response(201, json={"pullRequestId": 4}),
    )
    created = await adapter.create_pull_request("Feature", "feature")
    assert created["pullRequestId"] == 4


@respx.mock
async def test_azure_repos_ref_lookup_requires_exact_match() -> None:
    connector = AzureReposConnector(token="az_test", organization="myorg")
    adapter = CodeSourceAdapter(connector, CodeSourceProvider.AZURE_REPOS, owner="myproject", repository="myrepo")

    respx.get(f"{_AZ}/myproject/_apis/git/repositories/myrepo/refs", params={"filter": "heads/main", "api-version": "7.0"}).mock(
        return_value=httpx.Response(
            200,
            json={
                "value": [
                    {"name": "refs/heads/maintenance", "objectId": "wrong-sha"},
                    {"name": "refs/heads/main", "objectId": "right-sha"},
                ],
            },
        ),
    )
    resolved = await adapter.resolve_ref("main")
    assert resolved["commit_sha"] == "right-sha"

    respx.get(f"{_AZ}/myproject/_apis/git/repositories/myrepo/refs", params={"filter": "heads/absent", "api-version": "7.0"}).mock(
        return_value=httpx.Response(200, json={"value": [{"name": "refs/heads/absent-other", "objectId": "other-sha"}]}),
    )
    with pytest.raises(CodeSourceNotFoundError):
        await adapter.resolve_ref("absent")

    respx.get(f"{_AZ}/myproject/_apis/git/repositories/myrepo/refs", params={"filter": "heads/main", "api-version": "7.0"}).mock(
        return_value=httpx.Response(200, json={"value": [{"name": "refs/heads/maintenance", "objectId": "wrong-sha"}]}),
    )
    with pytest.raises(CodeSourceNotFoundError):
        await adapter.create_branch("feature", from_ref="main")


@respx.mock
async def test_azure_repos_branch_edge_cases() -> None:
    connector = AzureReposConnector(token="az_test", organization="myorg")
    adapter = CodeSourceAdapter(connector, CodeSourceProvider.AZURE_REPOS, owner="myproject", repository="myrepo")

    respx.get(f"{_AZ}/myproject/_apis/git/repositories/myrepo/pullrequests", params={"searchCriteria.status": "active", "api-version": "7.0"}).mock(
        return_value=httpx.Response(200, json={"value": [{"pullRequestId": 3, "title": "PR", "status": "active", "sourceRefName": "refs/heads/feature", "targetRefName": "refs/heads/main"}], "count": 1}),
    )
    open_pulls = await adapter.list_open_pull_requests(limit=2)
    assert open_pulls.items[0]["number"] == 3

    respx.get(f"{_AZ}/myproject/_apis/git/repositories/myrepo/refs", params={"filter": "heads/", "api-version": "7.0"}).mock(
        return_value=httpx.Response(
            200,
            json={
                "value": [
                    {"name": "refs/heads/main", "objectId": "sha-1"},
                    {"name": "refs/heads/next", "objectId": "sha-2"},
                    {"name": "refs/heads/third", "objectId": "sha-3"},
                ],
            },
        ),
    )
    first_branches = await adapter.list_branches(limit=2)
    assert len(first_branches.items) == 2
    assert first_branches.next_cursor == "2"
    second_branches = await adapter.list_branches(limit=2, cursor=first_branches.next_cursor)
    assert len(second_branches.items) == 1
    assert second_branches.items[0]["name"] == "third"

    without_project = CodeSourceAdapter(connector, CodeSourceProvider.AZURE_REPOS, repository="myrepo")
    with pytest.raises(CodeSourceError, match="requires a project"):
        await without_project.list_repositories()

    respx.get(f"{_AZ}/myproject/_apis/git/repositories/myrepo/refs", params={"filter": "heads/missing", "api-version": "7.0"}).mock(
        return_value=httpx.Response(200, json={"value": []}),
    )
    with pytest.raises(CodeSourceNotFoundError):
        await adapter.create_branch("feature", from_ref="missing")

    respx.get(f"{_AZ}/myproject/_apis/git/repositories/myrepo/refs", params={"filter": "heads/main", "api-version": "7.0"}).mock(
        return_value=httpx.Response(200, json={"value": [{"name": "refs/heads/main", "objectId": "base-object"}]}),
    )
    respx.post(f"{_AZ}/myproject/_apis/git/repositories/myrepo/refs", params={"api-version": "7.0"}).mock(
        return_value=httpx.Response(201, json=[{"name": "refs/heads/feature"}]),
    )
    result = await adapter.create_branch("feature", from_ref="main")
    assert result["value"][0]["name"] == "refs/heads/feature"


@respx.mock
async def test_github_cursor_and_branch_write_edges() -> None:
    connector = GitHubConnector(token="ghp_test")
    adapter = CodeSourceAdapter(connector, CodeSourceProvider.GITHUB, owner="owner", repository="repo")

    def _repos_response(request: httpx.Request) -> httpx.Response:
        if request.url.params.get("page") == "2":
            return httpx.Response(200, json=[{"id": 11, "full_name": "owner/page-two"}])
        return httpx.Response(200, json=[{"id": 10, "full_name": "owner/page-one"}])

    respx.get(f"{_GH}/user/repos").mock(side_effect=_repos_response)
    first = await adapter.list_repositories(limit=2)
    assert first.items[0]["name"] == "owner/page-one"
    second = await adapter.list_repositories(limit=2, cursor="2")
    assert second.items[0]["name"] == "owner/page-two"

    def _pulls_response(request: httpx.Request) -> httpx.Response:
        if request.url.params.get("page") == "2":
            return httpx.Response(200, json=[{"number": 13, "title": "Next", "state": "open"}])
        return httpx.Response(200, json=[{"number": 12, "title": "Fix", "state": "open"}])

    respx.get(f"{_GH}/repos/owner/repo/pulls").mock(side_effect=_pulls_response)
    await adapter.list_open_pull_requests(limit=2)
    sorted_pulls = await connector.query(
        ConnectorQuery(
            resource="pulls",
            filters={"repo": "owner/repo", "sort": "updated", "direction": "desc"},
            limit=2,
            cursor="2",
        ),
    )
    assert sorted_pulls.records[0]["number"] == 13

    with pytest.raises(ValueError, match="non-empty 'branch' name"):
        await connector.write(ConnectorPayload(resource="branch", data={"repo": "owner/repo", "branch": " "}))

    respx.get(f"{_GH}/repos/owner/repo/commits/v1.0.0").mock(return_value=httpx.Response(200, json={"sha": "tag-sha"}))
    tag = await adapter.resolve_ref("v1.0.0")
    assert tag["commit_sha"] == "tag-sha"

    def _issues_response(request: httpx.Request) -> httpx.Response:
        if request.url.params.get("page") == "2":
            return httpx.Response(200, json=[{"number": 2, "title": "Second issue"}])
        return httpx.Response(200, json=[{"number": 1, "title": "First issue"}])

    respx.get(f"{_GH}/repos/owner/repo/issues").mock(side_effect=_issues_response)
    first_issues = await adapter.tracker_read(limit=1)
    assert first_issues.items[0]["number"] == 1
    second_issues = await adapter.tracker_read(limit=1, cursor="2")
    assert second_issues.items[0]["number"] == 2


@respx.mock
async def test_gitea_listing_cursors() -> None:
    connector = GiteaConnector(token="gitea_test")
    adapter = CodeSourceAdapter(connector, CodeSourceProvider.GITEA, owner="owner", repository="repo")

    def _repos_page(request: httpx.Request) -> httpx.Response:
        if request.url.params.get("page") == "2":
            return httpx.Response(200, json=[{"id": 2, "name": "repo-two"}])
        return httpx.Response(200, json=[{"id": 1, "name": "repo"}])

    respx.get(f"{_GT}/user/repos").mock(side_effect=_repos_page)
    await adapter.list_repositories(limit=1)
    second = await adapter.list_repositories(limit=1, cursor="2")
    assert second.items[0]["name"] == "repo-two"

    def _pulls_page(request: httpx.Request) -> httpx.Response:
        if request.url.params.get("page") == "2":
            return httpx.Response(200, json=[{"number": 6, "title": "Next PR", "state": "open"}])
        return httpx.Response(200, json=[{"number": 5, "title": "PR", "state": "open"}])

    respx.get(f"{_GT}/repos/owner/repo/pulls").mock(side_effect=_pulls_page)
    await adapter.list_open_pull_requests(limit=2)
    next_pulls = await adapter.list_open_pull_requests(limit=2, cursor="2")
    assert next_pulls.items[0]["number"] == 6

    def _issues_page(request: httpx.Request) -> httpx.Response:
        if request.url.params.get("page") == "2":
            return httpx.Response(200, json=[{"id": 4, "title": "Next issue"}])
        return httpx.Response(200, json=[{"id": 3, "title": "Bug"}])

    respx.get(f"{_GT}/repos/owner/repo/issues").mock(side_effect=_issues_page)
    await adapter.tracker_read(limit=2)
    next_issues = await adapter.tracker_read(limit=2, cursor="2")
    assert next_issues.items[0]["id"] == 4

    respx.get(f"{_GT}/repos/owner/repo/branches/feature%2Ftopic").mock(
        return_value=httpx.Response(200, json={"name": "feature/topic", "commit": {"id": "topic-sha"}}),
    )
    topic = await adapter.resolve_ref("feature/topic")
    assert topic["commit_sha"] == "topic-sha"

    respx.get(f"{_GT}/repos/owner/repo/git/trees/feature%2Ftopic", params={"ref": "feature/topic", "recursive": "true"}).mock(
        return_value=httpx.Response(200, json={"tree": [{"path": "topic.py"}]}),
    )
    topic_files = await adapter.list_files(ref="feature/topic")
    assert topic_files.items[0]["path"] == "topic.py"

    respx.get(f"{_GT}/repos/owner/repo/branches/v1.0.0").mock(return_value=httpx.Response(404, text="not found"))
    with pytest.raises(CodeSourceNotFoundError):
        await adapter.resolve_ref("v1.0.0")


@respx.mock
async def test_bitbucket_cursor_edges_and_filter_guard() -> None:
    connector = BitbucketConnector(token="bb_test")
    adapter = CodeSourceAdapter(connector, CodeSourceProvider.BITBUCKET, owner="team", repository="repo")

    respx.get(f"{_BB}/repositories/team/repo/refs/branches").mock(
        return_value=httpx.Response(200, json={"values": [{"name": "main", "target": {"hash": "bb-sha"}}], "size": 1}),
    )
    branches = await adapter.list_branches(limit=2, cursor="https://example.invalid/branches")
    assert branches.items[0]["name"] == "main"

    with pytest.raises(ValueError, match="requires 'workspace' filter"):
        await connector.query(ConnectorQuery(resource="branches", filters={"repo": "repo"}))


@respx.mock
async def test_gitlab_tree_cursor_requests_next_page() -> None:
    connector = GitLabConnector(token="glpat_test")
    adapter = CodeSourceAdapter(connector, CodeSourceProvider.GITLAB, owner="group", repository="repo")
    project = "group%2Frepo"

    def _tree_page(request: httpx.Request) -> httpx.Response:
        if request.url.params.get("page") == "2":
            return httpx.Response(200, json=[{"path": "two.py"}])
        return httpx.Response(200, json=[{"path": "one.py"}], headers={"X-Next-Page": "2"})

    route = respx.get(f"{_GL}/projects/{project}/repository/tree").mock(side_effect=_tree_page)
    first_page = await adapter.list_files(ref="main", limit=1)
    assert first_page.items[0]["path"] == "one.py"
    assert first_page.next_cursor == "2"
    second_page = await adapter.list_files(ref="main", limit=1, cursor=first_page.next_cursor)
    assert second_page.items[0]["path"] == "two.py"
    assert route.calls[0].request.url.params["per_page"] == "1"
    assert route.calls[1].request.url.params["page"] == "2"


async def test_local_operations_respect_workspace_policy(tmp_path: Path) -> None:
    (tmp_path / "src").mkdir()
    (tmp_path / "src" / "app.py").write_text("print('hi')", encoding="utf-8")
    connector = FilesystemConnector(base_path=str(tmp_path))
    adapter = CodeSourceAdapter(connector, CodeSourceProvider.LOCAL, workspace=str(tmp_path))

    read = await adapter.read_file("src/app.py")
    assert read["content"] == "print('hi')"

    files = await adapter.list_files(subfolder="src")
    assert files.items[0]["name"] == "app.py"

    with pytest.raises(CodeSourceValidationError):
        await adapter.read_file("../outside.txt")

    outside = tmp_path.parent / f"{tmp_path.name}-outside.txt"
    outside.write_text("secret", encoding="utf-8")
    (tmp_path / "escape").symlink_to(outside)
    with pytest.raises(CodeSourceAccessDeniedError):
        await adapter.read_file("escape")
    outside.unlink()


@respx.mock
async def test_tree_listings_enforce_limit_and_cursor() -> None:
    gh = CodeSourceAdapter(GitHubConnector(token="ghp_test"), CodeSourceProvider.GITHUB, owner="owner", repository="repo")
    respx.get(f"{_GH}/repos/owner/repo/commits/main").mock(return_value=httpx.Response(200, json={"sha": "tree-sha"}))
    respx.get(f"{_GH}/repos/owner/repo/git/trees/tree-sha", params={"recursive": "1"}).mock(
        return_value=httpx.Response(200, json={"tree": [{"path": "a.py"}, {"path": "b.py"}, {"path": "c.py"}]}),
    )
    gh_first = await gh.list_files(ref="main", limit=2)
    assert [item["path"] for item in gh_first.items] == ["a.py", "b.py"]
    assert gh_first.next_cursor == "2"
    gh_second = await gh.list_files(ref="main", limit=2, cursor=gh_first.next_cursor)
    assert [item["path"] for item in gh_second.items] == ["c.py"]
    assert gh_second.next_cursor is None

    gt = CodeSourceAdapter(GiteaConnector(token="gitea_test"), CodeSourceProvider.GITEA, owner="owner", repository="repo")
    respx.get(f"{_GT}/repos/owner/repo/git/trees/main", params={"ref": "main", "recursive": "true"}).mock(
        return_value=httpx.Response(200, json={"tree": [{"path": "one.py"}, {"path": "two.py"}]}),
    )
    gt_first = await gt.list_files(ref="main", limit=1)
    assert [item["path"] for item in gt_first.items] == ["one.py"]
    assert gt_first.next_cursor == "1"
    gt_second = await gt.list_files(ref="main", limit=1, cursor=gt_first.next_cursor)
    assert [item["path"] for item in gt_second.items] == ["two.py"]
    assert gt_second.next_cursor is None

    bb = CodeSourceAdapter(BitbucketConnector(token="bb_test"), CodeSourceProvider.BITBUCKET, owner="team", repository="repo")
    respx.get(f"{_BB}/repositories/team/repo/src/main/").mock(
        return_value=httpx.Response(200, json={"values": ["a.py", "b.py"], "size": 2}),
    )
    bb_first = await bb.list_files(ref="main", limit=1)
    assert [item["path"] for item in bb_first.items] == ["a.py"]
    assert bb_first.next_cursor == "1"
    bb_second = await bb.list_files(ref="main", limit=1, cursor=bb_first.next_cursor)
    assert [item["path"] for item in bb_second.items] == ["b.py"]
    assert bb_second.next_cursor is None

    az = CodeSourceAdapter(AzureReposConnector(token="az_test", organization="myorg"), CodeSourceProvider.AZURE_REPOS, owner="myproject", repository="myrepo")
    respx.get(
        f"{_AZ}/myproject/_apis/git/repositories/myrepo/items",
        params={"recursionLevel": "full", "versionDescriptor.version": "main", "api-version": "7.0"},
    ).mock(return_value=httpx.Response(200, json={"value": [{"path": "/a.py"}, {"path": "/b.py"}]}))
    az_first = await az.list_files(ref="main", limit=1)
    assert [item["path"] for item in az_first.items] == ["/a.py"]
    assert az_first.next_cursor == "1"
    az_second = await az.list_files(ref="main", limit=1, cursor=az_first.next_cursor)
    assert [item["path"] for item in az_second.items] == ["/b.py"]
    assert az_second.next_cursor is None
