"""Unit tests for the GitHubConnector ``commit_files`` query resource.

``commit_files`` reads ``GET /repos/{owner}/{repo}/commits/{ref}`` and returns
one record per changed file with a validated, normalised ``path``. HTTP is
mocked through respx.
"""

from __future__ import annotations

import httpx
import pytest
import respx

from farna.connectors.base import ConnectorQuery
from farna.connectors.github import GitHubConnector, GitHubNotFoundError

TOKEN = "ghp_test_token"
SHA = "a" * 40
BASE_SHA = "b" * 40
MERGE_BASE_SHA = "e" * 40
MERGE_BASE_TREE = "c" * 40
HEAD_TREE = "d" * 40


@pytest.fixture
def connector() -> GitHubConnector:
    return GitHubConnector(token=TOKEN)


@respx.mock
async def test_commit_files_returns_normalised_changed_paths(connector: GitHubConnector) -> None:
    payload = {
        "sha": SHA,
        "files": [
            {"filename": "./src/a.py", "status": "modified", "additions": 3, "deletions": 1, "changes": 4},
            {"filename": "src\\b.py", "status": "added", "changes": 2},
            {"filename": "src/old.py", "status": "renamed", "previous_filename": "src/new.py"},
        ],
    }
    route = respx.get(f"https://api.github.com/repos/acme/repo/commits/{SHA}").mock(
        return_value=httpx.Response(200, json=payload),
    )

    result = await connector.query(ConnectorQuery(resource="commit_files", filters={"repo": "acme/repo", "ref": SHA}))

    assert route.called
    assert [record["path"] for record in result.records] == ["src/a.py", "src/b.py", "src/old.py"]
    assert result.records[0]["status"] == "modified"
    assert result.records[2]["previous_path"] == "src/new.py"
    assert result.total == 3
    assert result.metadata["files_truncated"] is False
    assert result.metadata["commit_sha"] == SHA


@respx.mock
async def test_commit_files_missing_repo_filter_raises(connector: GitHubConnector) -> None:
    with pytest.raises(ValueError, match="requires 'repo' filter"):
        await connector.query(ConnectorQuery(resource="commit_files", filters={"ref": SHA}))


@respx.mock
async def test_commit_files_missing_ref_filter_raises(connector: GitHubConnector) -> None:
    with pytest.raises(ValueError, match="requires 'ref' filter"):
        await connector.query(ConnectorQuery(resource="commit_files", filters={"repo": "acme/repo"}))


@respx.mock
async def test_commit_files_rejects_traversal_ref(connector: GitHubConnector) -> None:
    with pytest.raises(ValueError, match="not a safe ref path"):
        await connector.query(ConnectorQuery(resource="commit_files", filters={"repo": "acme/repo", "ref": "../main"}))


@respx.mock
async def test_commit_files_404_raises_not_found(connector: GitHubConnector) -> None:
    respx.get(f"https://api.github.com/repos/acme/repo/commits/{SHA}").mock(
        return_value=httpx.Response(404, json={"message": "Not Found"}),
    )
    with pytest.raises(GitHubNotFoundError):
        await connector.query(ConnectorQuery(resource="commit_files", filters={"repo": "acme/repo", "ref": SHA}))


@respx.mock
async def test_commit_files_rejects_traversal_filename(connector: GitHubConnector) -> None:
    payload = {"sha": SHA, "files": [{"filename": "../escape.py"}]}
    respx.get(f"https://api.github.com/repos/acme/repo/commits/{SHA}").mock(
        return_value=httpx.Response(200, json=payload),
    )
    with pytest.raises(ValueError, match="path traversal blocked"):
        await connector.query(ConnectorQuery(resource="commit_files", filters={"repo": "acme/repo", "ref": SHA}))


@respx.mock
async def test_commit_files_absent_files_array_returns_empty_result(connector: GitHubConnector) -> None:
    respx.get(f"https://api.github.com/repos/acme/repo/commits/{SHA}").mock(
        return_value=httpx.Response(200, json={"sha": SHA}),
    )
    result = await connector.query(ConnectorQuery(resource="commit_files", filters={"repo": "acme/repo", "ref": SHA}))
    assert not result.records
    assert result.total == 0
    assert result.metadata["files_truncated"] is False


@respx.mock
async def test_commit_files_non_object_file_entry_raises(connector: GitHubConnector) -> None:
    respx.get(f"https://api.github.com/repos/acme/repo/commits/{SHA}").mock(
        return_value=httpx.Response(200, json={"sha": SHA, "files": ["src/a.py"]}),
    )
    with pytest.raises(ValueError, match="entry is not an object"):
        await connector.query(ConnectorQuery(resource="commit_files", filters={"repo": "acme/repo", "ref": SHA}))


@respx.mock
async def test_commit_files_non_string_change_metadata_is_nulled(connector: GitHubConnector) -> None:
    payload = {"sha": SHA, "files": [{"filename": "src/a.py", "status": 7, "additions": "many"}]}
    respx.get(f"https://api.github.com/repos/acme/repo/commits/{SHA}").mock(
        return_value=httpx.Response(200, json=payload),
    )
    result = await connector.query(ConnectorQuery(resource="commit_files", filters={"repo": "acme/repo", "ref": SHA}))
    assert result.records[0]["status"] is None
    assert result.records[0]["additions"] is None


@respx.mock
async def test_commit_files_rejects_non_list_files(connector: GitHubConnector) -> None:
    payload = {"sha": SHA, "files": {"filename": "a.py"}}
    respx.get(f"https://api.github.com/repos/acme/repo/commits/{SHA}").mock(
        return_value=httpx.Response(200, json=payload),
    )
    with pytest.raises(ValueError, match="'files' is not a list"):
        await connector.query(ConnectorQuery(resource="commit_files", filters={"repo": "acme/repo", "ref": SHA}))


@respx.mock
async def test_commit_files_paginates_and_flags_the_response_cap(connector: GitHubConnector) -> None:
    files = [{"filename": f"src/f{i}.py", "status": "modified"} for i in range(3000)]
    respx.get(f"https://api.github.com/repos/acme/repo/commits/{SHA}").mock(
        return_value=httpx.Response(200, json={"sha": SHA, "files": files}),
    )

    result = await connector.query(
        ConnectorQuery(resource="commit_files", filters={"repo": "acme/repo", "ref": SHA}, limit=2),
    )

    assert result.metadata["files_truncated"] is True
    assert result.total == 3000
    assert len(result.records) == 2
    assert result.next_cursor is not None


def _mock_compare_trees(
    *,
    merge_base_entries: object,
    head_entries: object,
    merge_base_truncated: bool = False,
    head_truncated: bool = False,
) -> None:
    respx.get(f"https://api.github.com/repos/acme/repo/compare/{BASE_SHA}...{SHA}").mock(
        return_value=httpx.Response(200, json={"merge_base_commit": {"sha": MERGE_BASE_SHA}}),
    )
    respx.get(f"https://api.github.com/repos/acme/repo/git/commits/{MERGE_BASE_SHA}").mock(
        return_value=httpx.Response(200, json={"tree": {"sha": MERGE_BASE_TREE}}),
    )
    respx.get(f"https://api.github.com/repos/acme/repo/git/commits/{SHA}").mock(
        return_value=httpx.Response(200, json={"tree": {"sha": HEAD_TREE}}),
    )
    respx.get(f"https://api.github.com/repos/acme/repo/git/trees/{MERGE_BASE_TREE}").mock(
        return_value=httpx.Response(200, json={"tree": merge_base_entries, "truncated": merge_base_truncated}),
    )
    respx.get(f"https://api.github.com/repos/acme/repo/git/trees/{HEAD_TREE}").mock(
        return_value=httpx.Response(200, json={"tree": head_entries, "truncated": head_truncated}),
    )


@respx.mock
async def test_compare_files_returns_merge_base_to_head_changed_paths(connector: GitHubConnector) -> None:
    merge_base_entries = [
        {"path": "src", "type": "tree", "sha": "1" * 40},
        {"path": "src/same.py", "mode": "100644", "type": "blob", "sha": "2" * 40},
        {"path": "src/changed.py", "mode": "100644", "type": "blob", "sha": "3" * 40},
        {"path": "src/removed.py", "mode": "100644", "type": "blob", "sha": "4" * 40},
    ]
    head_entries = [
        {"path": "src", "type": "tree", "sha": "5" * 40},
        {"path": "src/same.py", "mode": "100644", "type": "blob", "sha": "2" * 40},
        {"path": "src/changed.py", "mode": "100644", "type": "blob", "sha": "6" * 40},
        {"path": "src/added.py", "mode": "100644", "type": "blob", "sha": "7" * 40},
        {"path": "vendor/sub", "mode": "160000", "type": "commit", "sha": "8" * 40},
    ]
    _mock_compare_trees(merge_base_entries=merge_base_entries, head_entries=head_entries)

    result = await connector.query(
        ConnectorQuery(resource="compare_files", filters={"repo": "acme/repo", "base": BASE_SHA, "head": SHA}),
    )

    assert [record["path"] for record in result.records] == [
        "src/added.py",
        "src/changed.py",
        "src/removed.py",
        "vendor/sub",
    ]
    assert result.total == 4
    assert result.metadata["files_truncated"] is False
    assert result.metadata["base_sha"] == BASE_SHA
    assert result.metadata["merge_base_sha"] == MERGE_BASE_SHA
    assert result.metadata["head_sha"] == SHA
    assert result.metadata["commit_sha"] == SHA


@respx.mock
async def test_compare_files_ignores_base_tip_changes_outside_the_pr(connector: GitHubConnector) -> None:
    respx.get(f"https://api.github.com/repos/acme/repo/compare/{BASE_SHA}...{SHA}").mock(
        return_value=httpx.Response(200, json={"merge_base_commit": {"sha": MERGE_BASE_SHA}}),
    )
    respx.get(f"https://api.github.com/repos/acme/repo/git/commits/{MERGE_BASE_SHA}").mock(
        return_value=httpx.Response(200, json={"tree": {"sha": MERGE_BASE_TREE}}),
    )
    respx.get(f"https://api.github.com/repos/acme/repo/git/commits/{BASE_SHA}").mock(
        return_value=httpx.Response(200, json={"tree": {"sha": "9" * 40}}),
    )
    respx.get(f"https://api.github.com/repos/acme/repo/git/commits/{SHA}").mock(
        return_value=httpx.Response(200, json={"tree": {"sha": HEAD_TREE}}),
    )
    respx.get(f"https://api.github.com/repos/acme/repo/git/trees/{MERGE_BASE_TREE}").mock(
        return_value=httpx.Response(200, json={"tree": [{"path": "src/a.py", "mode": "100644", "type": "blob", "sha": "1" * 40}]}),
    )
    respx.get(f"https://api.github.com/repos/acme/repo/git/trees/{HEAD_TREE}").mock(
        return_value=httpx.Response(
            200,
            json={"tree": [{"path": "src/a.py", "mode": "100644", "type": "blob", "sha": "2" * 40}]},
        ),
    )

    result = await connector.query(
        ConnectorQuery(resource="compare_files", filters={"repo": "acme/repo", "base": BASE_SHA, "head": SHA}),
    )

    assert [record["path"] for record in result.records] == ["src/a.py"]


@respx.mock
@pytest.mark.parametrize(
    ("merge_base_truncated", "head_truncated"),
    [(True, False), (False, True)],
)
async def test_compare_files_flags_either_truncated_tree(
    connector: GitHubConnector,
    merge_base_truncated: bool,
    head_truncated: bool,
) -> None:
    _mock_compare_trees(
        merge_base_entries=[],
        head_entries=[],
        merge_base_truncated=merge_base_truncated,
        head_truncated=head_truncated,
    )

    result = await connector.query(
        ConnectorQuery(resource="compare_files", filters={"repo": "acme/repo", "base": BASE_SHA, "head": SHA}),
    )

    assert not result.records
    assert result.metadata["files_truncated"] is True


@respx.mock
@pytest.mark.parametrize(
    "compare_body",
    [{}, {"merge_base_commit": "not-a-mapping"}, {"merge_base_commit": {"sha": "main"}}],
)
async def test_compare_files_rejects_missing_or_invalid_merge_base(
    connector: GitHubConnector,
    compare_body: dict[str, object],
) -> None:
    respx.get(f"https://api.github.com/repos/acme/repo/compare/{BASE_SHA}...{SHA}").mock(
        return_value=httpx.Response(200, json=compare_body),
    )

    with pytest.raises(ValueError, match="40-hex commit SHA"):
        await connector.query(
            ConnectorQuery(resource="compare_files", filters={"repo": "acme/repo", "base": BASE_SHA, "head": SHA}),
        )


@respx.mock
async def test_compare_files_treats_missing_tree_array_as_empty(connector: GitHubConnector) -> None:
    respx.get(f"https://api.github.com/repos/acme/repo/compare/{BASE_SHA}...{SHA}").mock(
        return_value=httpx.Response(200, json={"merge_base_commit": {"sha": MERGE_BASE_SHA}}),
    )
    respx.get(f"https://api.github.com/repos/acme/repo/git/commits/{MERGE_BASE_SHA}").mock(
        return_value=httpx.Response(200, json={"tree": {"sha": MERGE_BASE_TREE}}),
    )
    respx.get(f"https://api.github.com/repos/acme/repo/git/commits/{SHA}").mock(
        return_value=httpx.Response(200, json={"tree": {"sha": HEAD_TREE}}),
    )
    respx.get(f"https://api.github.com/repos/acme/repo/git/trees/{MERGE_BASE_TREE}").mock(
        return_value=httpx.Response(200, json={"tree": None}),
    )
    respx.get(f"https://api.github.com/repos/acme/repo/git/trees/{HEAD_TREE}").mock(
        return_value=httpx.Response(200, json={"tree": []}),
    )

    result = await connector.query(
        ConnectorQuery(resource="compare_files", filters={"repo": "acme/repo", "base": BASE_SHA, "head": SHA}),
    )

    assert not result.records
    assert result.metadata["files_truncated"] is False


@pytest.mark.parametrize(
    ("filters", "match"),
    [
        ({"base": BASE_SHA, "head": SHA}, "requires 'repo' filter"),
        ({"repo": "acme/repo", "head": SHA}, "requires 'base' filter"),
        ({"repo": "acme/repo", "base": BASE_SHA}, "requires 'head' filter"),
    ],
)
async def test_compare_files_requires_filters(
    connector: GitHubConnector,
    filters: dict[str, str],
    match: str,
) -> None:
    with pytest.raises(ValueError, match=match):
        await connector.query(ConnectorQuery(resource="compare_files", filters=filters))


@pytest.mark.parametrize(
    ("filters", "match"),
    [
        ({"repo": "acme/repo", "base": "main", "head": SHA}, "40-hex commit SHA"),
        ({"repo": "acme/repo", "base": 123, "head": SHA}, "must be a string"),
        ({"repo": "acme/repo", "base": BASE_SHA, "head": "abc1234"}, "40-hex commit SHA"),
    ],
)
async def test_compare_files_rejects_non_pinned_shas(
    connector: GitHubConnector,
    filters: dict[str, object],
    match: str,
) -> None:
    with pytest.raises(ValueError, match=match):
        await connector.query(ConnectorQuery(resource="compare_files", filters=filters))


@respx.mock
@pytest.mark.parametrize(
    ("commit_body", "match"),
    [
        ({"tree": {}}, "no valid tree SHA"),
        ({"tree": {"sha": "not-a-sha"}}, "no valid tree SHA"),
    ],
)
async def test_compare_files_rejects_commit_without_valid_tree_sha(
    connector: GitHubConnector,
    commit_body: dict[str, object],
    match: str,
) -> None:
    respx.get(f"https://api.github.com/repos/acme/repo/compare/{BASE_SHA}...{SHA}").mock(
        return_value=httpx.Response(200, json={"merge_base_commit": {"sha": MERGE_BASE_SHA}}),
    )
    respx.get(f"https://api.github.com/repos/acme/repo/git/commits/{MERGE_BASE_SHA}").mock(
        return_value=httpx.Response(200, json=commit_body),
    )

    with pytest.raises(ValueError, match=match):
        await connector.query(
            ConnectorQuery(resource="compare_files", filters={"repo": "acme/repo", "base": BASE_SHA, "head": SHA}),
        )


@respx.mock
@pytest.mark.parametrize(
    ("merge_base_entries", "match"),
    [
        ({"path": "src/a.py"}, "'tree' is not a list"),
        (["not-an-entry"], "tree entry is not an object"),
        ([{"path": "src/a.py", "type": "weird", "sha": "1" * 40}], "tree entry has unknown type"),
        ([{"path": "src/a.py", "type": "blob", "sha": ""}], "tree entry has no sha"),
        ([{"path": "src/a.py", "type": "blob", "sha": "1" * 40}], "tree entry has no mode"),
    ],
)
async def test_compare_files_rejects_malformed_tree_entries(
    connector: GitHubConnector,
    merge_base_entries: object,
    match: str,
) -> None:
    _mock_compare_trees(merge_base_entries=merge_base_entries, head_entries=[])

    with pytest.raises(ValueError, match=match):
        await connector.query(
            ConnectorQuery(resource="compare_files", filters={"repo": "acme/repo", "base": BASE_SHA, "head": SHA}),
        )


@respx.mock
async def test_compare_files_detects_mode_only_change(connector: GitHubConnector) -> None:
    merge_base_entries = [{"path": "scripts/tool.sh", "mode": "100644", "type": "blob", "sha": "1" * 40}]
    head_entries = [{"path": "scripts/tool.sh", "mode": "100755", "type": "blob", "sha": "1" * 40}]
    _mock_compare_trees(merge_base_entries=merge_base_entries, head_entries=head_entries)

    result = await connector.query(
        ConnectorQuery(resource="compare_files", filters={"repo": "acme/repo", "base": BASE_SHA, "head": SHA}),
    )

    assert [record["path"] for record in result.records] == ["scripts/tool.sh"]


@respx.mock
async def test_query_result_without_extra_metadata_keeps_only_rate_limit(connector: GitHubConnector) -> None:
    respx.get("https://api.github.com/repos/acme/repo/pulls/1").mock(
        return_value=httpx.Response(200, json={"number": 1}),
    )

    result = await connector.query(ConnectorQuery(resource="pull", filters={"repo": "acme/repo", "pull_number": "1"}))

    assert result.records == [{"number": 1}]
    assert set(result.metadata or {}) == {"rate_limit"}
