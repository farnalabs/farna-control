"""Unit tests for the GitLab required status check (FAR-2917).

Covers ``query("branch_protection")`` and ``write("commit_status")`` on the
GitLab connector: the shared enforcement record shape and reason vocabulary,
the fail-closed reads around GitLab's External Status Checks model (which a
plain commit status can never satisfy), exact request paths and bodies,
validation before any network call, and the read-before-publish invariant.
HTTP is mocked with respx.
"""

from __future__ import annotations

import json
from typing import Any
from urllib.parse import quote

import httpx
import pytest
import respx

from farna.connectors.base import Capability, ConnectorPayload, ConnectorQuery, ConnectorType
from farna.connectors.gitlab import (
    _PROTECTED_BRANCHES_MAX_PAGES,
    REQUIRED_CHECK_CONTEXT,
    GitLabConnector,
    _project_path,
    _resolve_project_ref,
    _rule_matches_branch,
)
from farna.connectors.gitlab import (
    _WRITE_SCOPE_REQUIREMENTS as GITLAB_WRITE_SCOPE_REQUIREMENTS,
)
from farna.connectors.required_check import (
    ENFORCEMENT_STATE_ADVISORY,
    ENFORCEMENT_STATE_UNKNOWN,
    REASON_BRANCH_NOT_PROTECTED,
    REASON_NOT_REQUIRED,
    REASON_PROTECTION_UNREADABLE,
    REASON_REQUIRED_BY_APP_ONLY,
    REASON_STATUS_CHECKS_NOT_REQUIRED,
    unreadable_protection_record,
)

TOKEN = "glpat_test_token"
_API = "https://gitlab.com/api/v4"
_TOKEN_INFO = "https://gitlab.com/oauth/token/info"
_FULL_SCOPES = {"scope": ["api"]}
PROJECT = "group/sub/project"
ENCODED = "group%2Fsub%2Fproject"
SHA = "0123456789abcdef0123456789abcdef01234567"
SHA256 = "0123456789abcdef0123456789abcdef0123456789abcdef0123456789abcdef"
PROJECT_URL = f"{_API}/projects/{ENCODED}"
BRANCH_URL = f"{PROJECT_URL}/repository/branches/main"
PROTECTED_LIST_URL = f"{PROJECT_URL}/protected_branches"
EXTERNAL_CHECKS_URL = f"{PROJECT_URL}/external_status_checks"
STATUS_URL = f"{PROJECT_URL}/statuses/{SHA}"

_RECORD_KEYS = (
    "context",
    "branch",
    "connector_type",
    "protected",
    "status_checks_required",
    "enforced",
    "state",
    "required_contexts",
    "required_checks",
    "reason",
)

_CHECK_KEYS = (
    "context",
    "state",
    "description",
    "sha",
    "target_url",
    "status_id",
    "url",
)


@pytest.fixture
def connector() -> GitLabConnector:
    return GitLabConnector(token=TOKEN)


def _mock_scope() -> None:
    respx.get(_TOKEN_INFO).mock(return_value=httpx.Response(200, json=_FULL_SCOPES))


def _mock_branch_and_protection(
    branch: str = "main",
    rules: list[dict[str, Any]] | None = None,
) -> None:
    branch_url = f"{PROJECT_URL}/repository/branches/{quote(branch, safe='')}"
    respx.get(branch_url).mock(return_value=httpx.Response(200, json={"name": branch}))
    respx.get(PROTECTED_LIST_URL).mock(
        return_value=httpx.Response(200, json=[{"name": "main"}] if rules is None else rules),
    )


def _mock_project(body: Any) -> None:
    respx.get(PROJECT_URL).mock(return_value=httpx.Response(200, json=body))


async def _query_protection(
    connector: GitLabConnector,
    *,
    branch: str = "main",
    **extra_filters: Any,
) -> Any:
    return await connector.query(
        ConnectorQuery(
            resource="branch_protection",
            filters={"project": PROJECT, "branch": branch, **extra_filters},
        )
    )


# ---------------------------------------------------------------------------
# Shared vocabulary, record shape and scope registration.
# ---------------------------------------------------------------------------


def test_gitlab_required_check_context_is_the_shared_constant() -> None:
    assert REQUIRED_CHECK_CONTEXT == "farna-control/verdict"


def test_gitlab_reason_vocabulary_literals_match_the_shared_vocabulary() -> None:
    assert REASON_BRANCH_NOT_PROTECTED == "branch_not_protected"
    assert REASON_STATUS_CHECKS_NOT_REQUIRED == "status_checks_not_required"
    assert REASON_REQUIRED_BY_APP_ONLY == "required_by_app_only"
    assert REASON_NOT_REQUIRED == "not_required"
    assert REASON_PROTECTION_UNREADABLE == "protection_unreadable"
    assert ENFORCEMENT_STATE_ADVISORY == "advisory"
    assert ENFORCEMENT_STATE_UNKNOWN == "unknown"


def test_gitlab_commit_status_requires_the_api_scope() -> None:
    assert GITLAB_WRITE_SCOPE_REQUIREMENTS["commit_status"] == "api"


def test_gitlab_connector_declares_code_source_capabilities() -> None:
    capabilities = ConnectorType.GITLAB.capabilities
    assert Capability.READ in capabilities
    assert Capability.CREATE_PR in capabilities


@pytest.mark.parametrize(
    ("rule_name", "branch", "expected"),
    [
        ("main", "main", True),
        ("release/*", "release/1.0", True),
        ("release/*", "release/feature/1.0", True),
        ("release/?", "release/1", False),
        ("release/[abc]", "release/a", False),
        ("release/[abc]", "release/[abc]", True),
    ],
    ids=[
        "exact",
        "star-wildcard",
        "star-wildcard-matches-slash",
        "question-mark-is-literal",
        "brackets-are-literal",
        "literal-branch-name",
    ],
)
def test_rule_matches_branch_uses_gitlab_star_only_wildcard(rule_name: str, branch: str, expected: bool) -> None:
    assert _rule_matches_branch(rule_name, branch) is expected


@pytest.mark.parametrize(
    ("project", "match"),
    [
        ("..", "path segments"),
        (".", "path segments"),
        ("a/../b", "path segments"),
        ("a//b", "path segments"),
        ("/a", "path segments"),
        ("a/", "path segments"),
        (" a ", "whitespace"),
        ("a b", "whitespace"),
        ("a\\b", "backslash"),
        ("group/proj?x=1", "safe path characters"),
    ],
    ids=[
        "dot-dot",
        "dot",
        "embedded-traversal",
        "double-slash",
        "leading-slash",
        "trailing-slash",
        "padded-whitespace",
        "inner-whitespace",
        "backslash",
        "unsafe-character",
    ],
)
def test_resolve_project_ref_rejects_unsafe_project_paths(project: str, match: str) -> None:
    with pytest.raises(ValueError, match=match) as exc_info:
        _resolve_project_ref({"project": project}, "branch_protection")
    assert "project filter" in str(exc_info.value)


@pytest.mark.parametrize(
    "project",
    ["..", ".", "a/../b", "a//b", "/a", "a/", " a ", "a b", "a\\b"],
    ids=[
        "dot-dot",
        "dot",
        "embedded-traversal",
        "double-slash",
        "leading-slash",
        "trailing-slash",
        "padded-whitespace",
        "inner-whitespace",
        "backslash",
    ],
)
def test_project_path_rejects_unsafe_project_values(project: str) -> None:
    with pytest.raises(ValueError, match="GitLab 'project' filter"):
        _project_path(project)


def test_resolve_project_ref_accepts_nested_group_path_and_numeric_id() -> None:
    assert _resolve_project_ref({"project": "group/sub/project"}, "branch_protection") == "group/sub/project"
    assert _resolve_project_ref({"repo": "group/sub/project"}, "branch_protection") == "group/sub/project"
    assert _resolve_project_ref({"project": "123"}, "branch_protection") == "123"
    assert _project_path("group/sub/project") == "group%2Fsub%2Fproject"
    assert _project_path("123") == "123"
    assert _project_path(123) == "123"


@pytest.mark.parametrize("project", [[], {}, ["group/proj"]], ids=["list", "object", "list-path"])
def test_project_path_rejects_non_scalar_project_values(project: Any) -> None:
    with pytest.raises(ValueError, match="GitLab 'project' filter must be a project ID or path"):
        _project_path(project)


# ---------------------------------------------------------------------------
# query("branch_protection") — GitLab's fail-closed reads.
# ---------------------------------------------------------------------------


@respx.mock
async def test_branch_protection_not_protected_is_advisory(connector: GitLabConnector) -> None:
    branch_route = respx.get(BRANCH_URL).mock(return_value=httpx.Response(200, json={"name": "main"}))
    protected_route = respx.get(PROTECTED_LIST_URL).mock(return_value=httpx.Response(200, json=[]))

    result = await _query_protection(connector)

    assert branch_route.called
    assert protected_route.called
    assert result.total == 1
    record = result.records[0]
    assert tuple(record) == _RECORD_KEYS
    assert record["context"] == REQUIRED_CHECK_CONTEXT
    assert record["branch"] == "main"
    assert record["connector_type"] == "gitlab"
    assert record["protected"] is False
    assert record["status_checks_required"] is False
    assert record["enforced"] is False
    assert record["state"] == "advisory"
    assert record["reason"] == "branch_not_protected"
    assert not record["required_contexts"]
    assert not record["required_checks"]


@respx.mock
async def test_branch_protection_wildcard_rule_protects_matching_branch(connector: GitLabConnector) -> None:
    _mock_branch_and_protection(branch="release/1.0", rules=[{"name": "release/*"}])
    _mock_project({"id": 1, "only_allow_merge_if_all_status_checks_passed": False})

    result = await _query_protection(connector, branch="release/1.0")

    record = result.records[0]
    assert record["protected"] is True
    assert record["status_checks_required"] is False
    assert record["reason"] == "status_checks_not_required"


@respx.mock
async def test_branch_protection_non_matching_rule_is_not_protected(connector: GitLabConnector) -> None:
    _mock_branch_and_protection(rules=[{"name": "release/*"}])

    result = await _query_protection(connector)

    record = result.records[0]
    assert record["protected"] is False
    assert record["status_checks_required"] is False
    assert record["reason"] == "branch_not_protected"
    assert not record["required_contexts"]
    assert not record["required_checks"]


@respx.mock
async def test_branch_protection_question_mark_rule_is_literal(connector: GitLabConnector) -> None:
    _mock_branch_and_protection(rules=[{"name": "ma?n"}])

    result = await _query_protection(connector)

    record = result.records[0]
    assert record["protected"] is False
    assert record["reason"] == "branch_not_protected"


@respx.mock
@pytest.mark.parametrize(
    "response_kwargs",
    [
        {"json": {"message": "not a list"}},
        {"json": ["main"]},
        {"json": [{}]},
        {"json": [{"name": 5}]},
        {"json": [{"name": ""}]},
        {"text": "not-json"},
    ],
    ids=[
        "non-list-body",
        "entry-not-an-object",
        "entry-missing-name",
        "entry-non-string-name",
        "entry-empty-name",
        "invalid-json",
    ],
)
async def test_branch_protection_malformed_protected_branch_list_is_unknown(
    connector: GitLabConnector,
    response_kwargs: dict[str, Any],
) -> None:
    respx.get(BRANCH_URL).mock(return_value=httpx.Response(200, json={"name": "main"}))
    respx.get(PROTECTED_LIST_URL).mock(return_value=httpx.Response(200, **response_kwargs))

    result = await _query_protection(connector)

    record = result.records[0]
    assert record == unreadable_protection_record(REQUIRED_CHECK_CONTEXT, "main", connector_type="gitlab")
    assert record["state"] == "unknown"
    assert record["reason"] == "protection_unreadable"


@respx.mock
async def test_branch_protection_follows_protected_branch_pagination(connector: GitLabConnector) -> None:
    branch_url = f"{PROJECT_URL}/repository/branches/release%2F1.0"
    respx.get(branch_url).mock(return_value=httpx.Response(200, json={"name": "release/1.0"}))
    pages_seen: list[str] = []

    def _list_pages(request: httpx.Request) -> httpx.Response:
        page = request.url.params.get("page", "1")
        pages_seen.append(page)
        if page == "1":
            return httpx.Response(200, json=[{"name": "other"}], headers={"X-Next-Page": "2"})
        return httpx.Response(200, json=[{"name": "release/*"}], headers={"X-Next-Page": ""})

    respx.get(PROTECTED_LIST_URL).mock(side_effect=_list_pages)
    _mock_project({"id": 1, "only_allow_merge_if_all_status_checks_passed": False})

    result = await _query_protection(connector, branch="release/1.0")

    assert pages_seen == ["1", "2"]
    record = result.records[0]
    assert record["protected"] is True
    assert record["reason"] == "status_checks_not_required"


@respx.mock
@pytest.mark.parametrize(
    "header",
    ["abc", "-1", "1.5", "2x"],
    ids=["letters", "negative", "decimal", "trailing-garbage"],
)
async def test_branch_protection_malformed_next_page_on_protected_branches_is_unknown(
    connector: GitLabConnector,
    header: str,
) -> None:
    respx.get(BRANCH_URL).mock(return_value=httpx.Response(200, json={"name": "main"}))
    respx.get(PROTECTED_LIST_URL).mock(
        return_value=httpx.Response(200, json=[{"name": "main"}], headers={"X-Next-Page": header}),
    )

    result = await _query_protection(connector)

    record = result.records[0]
    assert record == unreadable_protection_record(REQUIRED_CHECK_CONTEXT, "main", connector_type="gitlab")
    assert record["state"] == "unknown"
    assert record["reason"] == "protection_unreadable"


@respx.mock
async def test_branch_protection_next_page_zero_on_protected_branches_is_last_page(
    connector: GitLabConnector,
) -> None:
    respx.get(BRANCH_URL).mock(return_value=httpx.Response(200, json={"name": "main"}))
    list_route = respx.get(PROTECTED_LIST_URL).mock(
        return_value=httpx.Response(200, json=[{"name": "main"}], headers={"X-Next-Page": "0"}),
    )
    _mock_project({"id": 1, "only_allow_merge_if_all_status_checks_passed": False})

    result = await _query_protection(connector)

    assert list_route.call_count == 1
    record = result.records[0]
    assert record["protected"] is True
    assert record["reason"] == "status_checks_not_required"


@respx.mock
async def test_branch_protection_exceeding_page_bound_is_unknown(connector: GitLabConnector) -> None:
    respx.get(BRANCH_URL).mock(return_value=httpx.Response(200, json={"name": "main"}))
    list_route = respx.get(PROTECTED_LIST_URL).mock(
        return_value=httpx.Response(200, json=[{"name": "other"}], headers={"X-Next-Page": "2"}),
    )

    result = await _query_protection(connector)

    assert list_route.call_count == _PROTECTED_BRANCHES_MAX_PAGES
    record = result.records[0]
    assert record == unreadable_protection_record(REQUIRED_CHECK_CONTEXT, "main", connector_type="gitlab")
    assert record["state"] == "unknown"


async def test_branch_protection_missing_branch_404_raises(connector: GitLabConnector) -> None:
    with respx.mock(assert_all_mocked=True) as router:
        router.get(BRANCH_URL).mock(return_value=httpx.Response(404, json={"message": "404 Branch Not Found"}))
        with pytest.raises(ValueError, match="GitLab API HTTP 404"):
            await _query_protection(connector)
        assert router.calls.call_count == 1


@respx.mock
async def test_branch_protection_status_checks_not_required(connector: GitLabConnector) -> None:
    _mock_branch_and_protection()
    project_route = respx.get(PROJECT_URL).mock(
        return_value=httpx.Response(200, json={"id": 1, "only_allow_merge_if_all_status_checks_passed": False}),
    )

    result = await _query_protection(connector)

    assert project_route.called
    record = result.records[0]
    assert record["context"] == REQUIRED_CHECK_CONTEXT
    assert record["branch"] == "main"
    assert record["protected"] is True
    assert record["status_checks_required"] is False
    assert record["enforced"] is False
    assert record["state"] == "advisory"
    assert record["reason"] == "status_checks_not_required"
    assert not record["required_contexts"]
    assert not record["required_checks"]


@respx.mock
@pytest.mark.parametrize(
    "project_body",
    [
        {"id": 1},
        {"id": 1, "only_allow_merge_if_all_status_checks_passed": "true"},
        {"id": 1, "only_allow_merge_if_all_status_checks_passed": 1},
        {"id": 1, "only_allow_merge_if_all_status_checks_passed": None},
    ],
    ids=["missing-setting", "string-setting", "int-setting", "null-setting"],
)
async def test_branch_protection_unreadable_project_setting_is_unknown(
    connector: GitLabConnector,
    project_body: dict[str, Any],
) -> None:
    _mock_branch_and_protection()
    _mock_project(project_body)

    result = await _query_protection(connector)

    record = result.records[0]
    assert record == unreadable_protection_record(REQUIRED_CHECK_CONTEXT, "main", connector_type="gitlab")
    assert tuple(record) == _RECORD_KEYS
    assert record["state"] == "unknown"
    assert record["reason"] == "protection_unreadable"
    assert record["status_checks_required"] is None
    assert record["enforced"] is False


@respx.mock
@pytest.mark.parametrize(
    "response_kwargs",
    [
        {"json": []},
        {"json": "yes"},
        {"text": "not-json"},
    ],
    ids=["non-object-body", "string-body", "invalid-json"],
)
async def test_branch_protection_malformed_project_body_is_unknown(
    connector: GitLabConnector,
    response_kwargs: dict[str, Any],
) -> None:
    _mock_branch_and_protection()
    respx.get(PROJECT_URL).mock(return_value=httpx.Response(200, **response_kwargs))

    result = await _query_protection(connector)

    record = result.records[0]
    assert record == unreadable_protection_record(REQUIRED_CHECK_CONTEXT, "main", connector_type="gitlab")
    assert record["state"] == "unknown"
    assert record["reason"] == "protection_unreadable"


@respx.mock
@pytest.mark.parametrize(
    "external_check",
    [
        {"id": 3, "name": REQUIRED_CHECK_CONTEXT, "external_url": "https://example.test/checks"},
        {"id": 3, "name": REQUIRED_CHECK_CONTEXT, "external_url": "https://example.test/checks", "protected_branches": []},
    ],
    ids=["missing-protected-branches", "empty-protected-branches"],
)
async def test_branch_protection_required_by_app_only_when_check_applies_to_all_branches(
    connector: GitLabConnector,
    external_check: dict[str, Any],
) -> None:
    _mock_branch_and_protection()
    _mock_project({"id": 1, "only_allow_merge_if_all_status_checks_passed": True})
    checks_route = respx.get(EXTERNAL_CHECKS_URL).mock(return_value=httpx.Response(200, json=[external_check]))

    result = await _query_protection(connector)

    assert checks_route.called
    record = result.records[0]
    assert tuple(record) == _RECORD_KEYS
    assert record["protected"] is True
    assert record["status_checks_required"] is True
    assert record["enforced"] is False
    assert record["state"] == "advisory"
    assert record["reason"] == "required_by_app_only"
    assert record["required_contexts"] == [REQUIRED_CHECK_CONTEXT]
    assert record["required_checks"] == [{"context": REQUIRED_CHECK_CONTEXT, "app_id": None}]


@respx.mock
async def test_branch_protection_required_by_app_only_when_check_scoped_to_branch(connector: GitLabConnector) -> None:
    _mock_branch_and_protection()
    _mock_project({"id": 1, "only_allow_merge_if_all_status_checks_passed": True})
    respx.get(EXTERNAL_CHECKS_URL).mock(
        return_value=httpx.Response(
            200,
            json=[
                {
                    "id": 3,
                    "name": REQUIRED_CHECK_CONTEXT,
                    "protected_branches": [{"name": "other"}, {"name": "main"}],
                }
            ],
        ),
    )

    result = await _query_protection(connector)

    record = result.records[0]
    assert record["enforced"] is False
    assert record["state"] == "advisory"
    assert record["reason"] == "required_by_app_only"
    assert record["required_contexts"] == [REQUIRED_CHECK_CONTEXT]
    assert record["required_checks"] == [{"context": REQUIRED_CHECK_CONTEXT, "app_id": None}]


@respx.mock
async def test_branch_protection_wildcard_external_status_check_matches_branch(connector: GitLabConnector) -> None:
    _mock_branch_and_protection(branch="release/1.0", rules=[{"name": "release/*"}])
    _mock_project({"id": 1, "only_allow_merge_if_all_status_checks_passed": True})
    respx.get(EXTERNAL_CHECKS_URL).mock(
        return_value=httpx.Response(
            200,
            json=[
                {
                    "id": 3,
                    "name": REQUIRED_CHECK_CONTEXT,
                    "protected_branches": [{"name": "release/*"}],
                }
            ],
        ),
    )

    result = await _query_protection(connector, branch="release/1.0")

    record = result.records[0]
    assert record["protected"] is True
    assert record["reason"] == "required_by_app_only"
    assert record["required_contexts"] == [REQUIRED_CHECK_CONTEXT]


@respx.mock
async def test_branch_protection_check_scoped_to_other_branch_is_not_required(connector: GitLabConnector) -> None:
    _mock_branch_and_protection()
    _mock_project({"id": 1, "only_allow_merge_if_all_status_checks_passed": True})
    respx.get(EXTERNAL_CHECKS_URL).mock(
        return_value=httpx.Response(
            200,
            json=[{"id": 3, "name": REQUIRED_CHECK_CONTEXT, "protected_branches": [{"name": "release/1.0"}]}],
        ),
    )

    result = await _query_protection(connector)

    record = result.records[0]
    assert record["protected"] is True
    assert record["status_checks_required"] is True
    assert record["enforced"] is False
    assert record["state"] == "advisory"
    assert record["reason"] == "not_required"
    assert not record["required_contexts"]
    assert not record["required_checks"]


@respx.mock
async def test_branch_protection_bracket_rule_on_external_check_is_literal(connector: GitLabConnector) -> None:
    _mock_branch_and_protection()
    _mock_project({"id": 1, "only_allow_merge_if_all_status_checks_passed": True})
    respx.get(EXTERNAL_CHECKS_URL).mock(
        return_value=httpx.Response(
            200,
            json=[{"id": 3, "name": REQUIRED_CHECK_CONTEXT, "protected_branches": [{"name": "ma[abc]n"}]}],
        ),
    )

    result = await _query_protection(connector)

    record = result.records[0]
    assert record["protected"] is True
    assert record["status_checks_required"] is True
    assert record["enforced"] is False
    assert record["state"] == "advisory"
    assert record["reason"] == "not_required"
    assert not record["required_contexts"]
    assert not record["required_checks"]


@respx.mock
async def test_branch_protection_follows_external_status_checks_pagination(connector: GitLabConnector) -> None:
    _mock_branch_and_protection()
    _mock_project({"id": 1, "only_allow_merge_if_all_status_checks_passed": True})
    pages_seen: list[tuple[str, str]] = []

    def _list_pages(request: httpx.Request) -> httpx.Response:
        page = request.url.params.get("page", "1")
        per_page = request.url.params.get("per_page", "")
        pages_seen.append((page, per_page))
        if page == "1":
            return httpx.Response(
                200,
                json=[{"id": 1, "name": "ci/other", "protected_branches": []}],
                headers={"X-Next-Page": "2"},
            )
        return httpx.Response(
            200,
            json=[{"id": 2, "name": REQUIRED_CHECK_CONTEXT, "protected_branches": []}],
            headers={"X-Next-Page": ""},
        )

    checks_route = respx.get(EXTERNAL_CHECKS_URL).mock(side_effect=_list_pages)

    result = await _query_protection(connector)

    assert pages_seen == [("1", "100"), ("2", "100")]
    assert checks_route.call_count == 2
    record = result.records[0]
    assert record["protected"] is True
    assert record["status_checks_required"] is True
    assert record["required_contexts"] == ["ci/other", REQUIRED_CHECK_CONTEXT]
    assert record["reason"] == "required_by_app_only"
    assert record["enforced"] is False


@respx.mock
@pytest.mark.parametrize(
    "header",
    ["abc", "-1", "1.5", "2x"],
    ids=["letters", "negative", "decimal", "trailing-garbage"],
)
async def test_branch_protection_malformed_next_page_on_external_status_checks_is_unknown(
    connector: GitLabConnector,
    header: str,
) -> None:
    _mock_branch_and_protection()
    _mock_project({"id": 1, "only_allow_merge_if_all_status_checks_passed": True})
    respx.get(EXTERNAL_CHECKS_URL).mock(
        return_value=httpx.Response(
            200,
            json=[{"id": 1, "name": "ci/other", "protected_branches": []}],
            headers={"X-Next-Page": header},
        ),
    )

    result = await _query_protection(connector)

    record = result.records[0]
    assert record == unreadable_protection_record(REQUIRED_CHECK_CONTEXT, "main", connector_type="gitlab")
    assert record["state"] == "unknown"
    assert record["reason"] == "protection_unreadable"


@respx.mock
async def test_branch_protection_next_page_zero_on_external_status_checks_is_last_page(
    connector: GitLabConnector,
) -> None:
    _mock_branch_and_protection()
    _mock_project({"id": 1, "only_allow_merge_if_all_status_checks_passed": True})
    checks_route = respx.get(EXTERNAL_CHECKS_URL).mock(
        return_value=httpx.Response(
            200,
            json=[{"id": 1, "name": REQUIRED_CHECK_CONTEXT, "protected_branches": []}],
            headers={"X-Next-Page": "0"},
        ),
    )

    result = await _query_protection(connector)

    assert checks_route.call_count == 1
    record = result.records[0]
    assert record["status_checks_required"] is True
    assert record["required_contexts"] == [REQUIRED_CHECK_CONTEXT]
    assert record["reason"] == "required_by_app_only"


@respx.mock
async def test_branch_protection_strips_whitespace_around_next_page(connector: GitLabConnector) -> None:
    _mock_branch_and_protection()
    _mock_project({"id": 1, "only_allow_merge_if_all_status_checks_passed": True})
    pages_seen: list[str] = []

    def _list_pages(request: httpx.Request) -> httpx.Response:
        page = request.url.params.get("page", "1")
        pages_seen.append(page)
        if page == "1":
            return httpx.Response(
                200,
                json=[{"id": 1, "name": "ci/other", "protected_branches": []}],
                headers={"X-Next-Page": " 2 "},
            )
        return httpx.Response(
            200,
            json=[{"id": 2, "name": REQUIRED_CHECK_CONTEXT, "protected_branches": []}],
            headers={"X-Next-Page": " 0 "},
        )

    respx.get(EXTERNAL_CHECKS_URL).mock(side_effect=_list_pages)

    result = await _query_protection(connector)

    assert pages_seen == ["1", "2"]
    record = result.records[0]
    assert record["required_contexts"] == ["ci/other", REQUIRED_CHECK_CONTEXT]
    assert record["reason"] == "required_by_app_only"


@respx.mock
@pytest.mark.parametrize(
    "second_page",
    [
        {"json": {"message": "not a list"}},
        {"text": "not-json"},
    ],
    ids=["non-list-page", "invalid-json-page"],
)
async def test_branch_protection_malformed_external_status_checks_page_is_unknown(
    connector: GitLabConnector,
    second_page: dict[str, Any],
) -> None:
    _mock_branch_and_protection()
    _mock_project({"id": 1, "only_allow_merge_if_all_status_checks_passed": True})

    def _list_pages(request: httpx.Request) -> httpx.Response:
        if request.url.params.get("page", "1") == "1":
            return httpx.Response(
                200,
                json=[{"id": 1, "name": "ci/other", "protected_branches": []}],
                headers={"X-Next-Page": "2"},
            )
        return httpx.Response(200, **second_page)

    respx.get(EXTERNAL_CHECKS_URL).mock(side_effect=_list_pages)

    result = await _query_protection(connector)

    record = result.records[0]
    assert record == unreadable_protection_record(REQUIRED_CHECK_CONTEXT, "main", connector_type="gitlab")
    assert record["state"] == "unknown"
    assert record["reason"] == "protection_unreadable"


@respx.mock
async def test_branch_protection_external_status_checks_exceeding_page_bound_is_unknown(
    connector: GitLabConnector,
) -> None:
    _mock_branch_and_protection()
    _mock_project({"id": 1, "only_allow_merge_if_all_status_checks_passed": True})
    checks_route = respx.get(EXTERNAL_CHECKS_URL).mock(
        return_value=httpx.Response(
            200,
            json=[{"id": 1, "name": "ci/other", "protected_branches": []}],
            headers={"X-Next-Page": "2"},
        ),
    )

    result = await _query_protection(connector)

    assert checks_route.call_count == _PROTECTED_BRANCHES_MAX_PAGES
    record = result.records[0]
    assert record == unreadable_protection_record(REQUIRED_CHECK_CONTEXT, "main", connector_type="gitlab")
    assert record["state"] == "unknown"


@respx.mock
async def test_branch_protection_non_matching_check_name_is_not_required(connector: GitLabConnector) -> None:
    _mock_branch_and_protection()
    _mock_project({"id": 1, "only_allow_merge_if_all_status_checks_passed": True})
    respx.get(EXTERNAL_CHECKS_URL).mock(
        return_value=httpx.Response(
            200,
            json=[{"id": 3, "name": "ci/other", "protected_branches": []}],
        ),
    )

    result = await _query_protection(connector)

    record = result.records[0]
    assert record["enforced"] is False
    assert record["state"] == "advisory"
    assert record["reason"] == "not_required"
    assert record["required_contexts"] == ["ci/other"]
    assert record["required_checks"] == [{"context": "ci/other", "app_id": None}]


@respx.mock
async def test_branch_protection_lists_every_applicable_check_deduplicated(connector: GitLabConnector) -> None:
    _mock_branch_and_protection()
    _mock_project({"id": 1, "only_allow_merge_if_all_status_checks_passed": True})
    respx.get(EXTERNAL_CHECKS_URL).mock(
        return_value=httpx.Response(
            200,
            json=[
                {"id": 1, "name": "ci/all", "protected_branches": []},
                {"id": 2, "name": "ci/main", "protected_branches": [{"name": "main"}]},
                {"id": 3, "name": "ci/main", "protected_branches": []},
                {"id": 4, "name": "ci/release", "protected_branches": [{"name": "release/1.0"}]},
            ],
        ),
    )

    result = await _query_protection(connector)

    record = result.records[0]
    assert record["required_contexts"] == ["ci/all", "ci/main"]
    assert record["required_checks"] == [
        {"context": "ci/all", "app_id": None},
        {"context": "ci/main", "app_id": None},
    ]
    assert record["reason"] == "not_required"
    assert record["enforced"] is False


@respx.mock
@pytest.mark.parametrize(
    "body",
    [
        {"message": "not a list"},
        ["not-an-object"],
        [{}],
        [{"name": 5}],
        [{"name": ""}],
        [{"name": "ci/test", "protected_branches": "main"}],
        [{"name": "ci/test", "protected_branches": ["main"]}],
        [{"name": "ci/test", "protected_branches": [{}]}],
        [{"name": "ci/test", "protected_branches": [{"name": 5}]}],
    ],
    ids=[
        "non-list-body",
        "entry-not-an-object",
        "entry-missing-name",
        "entry-non-string-name",
        "entry-empty-name",
        "protected-branches-not-a-list",
        "protected-branch-entry-not-an-object",
        "protected-branch-entry-missing-name",
        "protected-branch-entry-non-string-name",
    ],
)
async def test_branch_protection_malformed_external_status_checks_is_unknown(
    connector: GitLabConnector,
    body: Any,
) -> None:
    with respx.mock(assert_all_mocked=True):
        _mock_branch_and_protection()
        _mock_project({"id": 1, "only_allow_merge_if_all_status_checks_passed": True})
        respx.get(EXTERNAL_CHECKS_URL).mock(return_value=httpx.Response(200, json=body))

        result = await _query_protection(connector)

    record = result.records[0]
    assert record == unreadable_protection_record(REQUIRED_CHECK_CONTEXT, "main", connector_type="gitlab")
    assert record["state"] == "unknown"
    assert record["reason"] == "protection_unreadable"


@respx.mock
async def test_branch_protection_invalid_json_external_status_checks_is_unknown(connector: GitLabConnector) -> None:
    _mock_branch_and_protection()
    _mock_project({"id": 1, "only_allow_merge_if_all_status_checks_passed": True})
    respx.get(EXTERNAL_CHECKS_URL).mock(return_value=httpx.Response(200, text="not-json"))

    result = await _query_protection(connector)

    record = result.records[0]
    assert record == unreadable_protection_record(REQUIRED_CHECK_CONTEXT, "main", connector_type="gitlab")
    assert record["state"] == "unknown"
    assert record["reason"] == "protection_unreadable"


@respx.mock
async def test_branch_protection_protected_branches_non_404_error_propagates(connector: GitLabConnector) -> None:
    respx.get(BRANCH_URL).mock(return_value=httpx.Response(200, json={"name": "main"}))
    respx.get(PROTECTED_LIST_URL).mock(return_value=httpx.Response(403, json={"message": "403 Forbidden"}))

    with pytest.raises(ValueError, match="GitLab API HTTP 403"):
        await _query_protection(connector)


@respx.mock
async def test_branch_protection_external_status_checks_auth_failure_propagates(connector: GitLabConnector) -> None:
    _mock_branch_and_protection()
    _mock_project({"id": 1, "only_allow_merge_if_all_status_checks_passed": True})
    respx.get(EXTERNAL_CHECKS_URL).mock(return_value=httpx.Response(403, json={"message": "403 Forbidden"}))

    with pytest.raises(ValueError, match="GitLab API HTTP 403"):
        await _query_protection(connector)


@respx.mock
async def test_branch_protection_encoded_project_read_failure_propagates(connector: GitLabConnector) -> None:
    _mock_branch_and_protection()
    respx.get(PROJECT_URL).mock(return_value=httpx.Response(403, json={"message": "403 Forbidden"}))

    with pytest.raises(ValueError, match="GitLab API HTTP 403"):
        await _query_protection(connector)


@respx.mock
async def test_branch_protection_accepts_an_explicit_context(connector: GitLabConnector) -> None:
    _mock_branch_and_protection()
    _mock_project({"id": 1, "only_allow_merge_if_all_status_checks_passed": True})
    respx.get(EXTERNAL_CHECKS_URL).mock(
        return_value=httpx.Response(200, json=[{"id": 3, "name": "acme/delivery", "protected_branches": []}]),
    )

    result = await _query_protection(connector, context="acme/delivery")

    record = result.records[0]
    assert record["context"] == "acme/delivery"
    assert record["reason"] == "required_by_app_only"
    assert record["enforced"] is False
    assert record["state"] == "advisory"


@respx.mock
async def test_branch_protection_url_encodes_project_and_slash_branch(connector: GitLabConnector) -> None:
    branch_url = f"{PROJECT_URL}/repository/branches/release%2F1.0"
    branch_route = respx.get(branch_url).mock(return_value=httpx.Response(200, json={"name": "release/1.0"}))
    protected_route = respx.get(PROTECTED_LIST_URL).mock(return_value=httpx.Response(200, json=[]))

    result = await connector.query(
        ConnectorQuery(
            resource="branch_protection",
            filters={"project": PROJECT, "branch": "release/1.0"},
        )
    )

    assert branch_route.called
    assert protected_route.called
    assert result.records[0]["branch"] == "release/1.0"
    assert result.records[0]["reason"] == "branch_not_protected"


@respx.mock
async def test_branch_protection_accepts_repo_filter_alias(connector: GitLabConnector) -> None:
    branch_route = respx.get(BRANCH_URL).mock(return_value=httpx.Response(200, json={"name": "main"}))
    protected_route = respx.get(PROTECTED_LIST_URL).mock(return_value=httpx.Response(200, json=[]))

    result = await connector.query(
        ConnectorQuery(
            resource="branch_protection",
            filters={"repo": PROJECT, "branch": "main"},
        )
    )

    assert branch_route.called
    assert protected_route.called
    assert result.records[0]["reason"] == "branch_not_protected"


@pytest.mark.parametrize(
    ("filters", "match"),
    [
        ({"branch": "main"}, "Missing required filter 'project'"),
        ({"project": 7, "branch": "main"}, "GitLab branch_protection filter 'project' must be a non-empty string"),
        ({"project": "", "branch": "main"}, "must be a non-empty string"),
        ({"project": "   ", "branch": "main"}, "must be a non-empty string"),
        ({"repo": 7, "branch": "main"}, "GitLab branch_protection filter 'repo' must be a non-empty string"),
        ({"project": "a/b", "repo": "c/d", "branch": "main"}, "accepts only one of 'project' or 'repo'"),
        ({"project": "group/proj"}, "Missing required filter 'branch'"),
        ({"project": "group/proj", "branch": 5}, "GitLab branch_protection query filter 'branch' must be a string"),
        ({"project": "group/proj", "branch": ""}, "requires a non-empty 'branch' filter"),
        ({"project": "group/proj", "branch": "   "}, "requires a non-empty 'branch' filter"),
        ({"project": "group/proj", "branch": "release?x=1"}, "ref must"),
        ({"project": "group/proj", "branch": "a/../b"}, "ref must"),
        ({"project": "group/proj", "branch": "main", "context": ""}, "'context' must be a non-empty string"),
        ({"project": "group/proj", "branch": "main", "context": 123}, "'context' must be a non-empty string"),
    ],
    ids=[
        "missing-project",
        "non-string-project",
        "blank-project",
        "whitespace-project",
        "non-string-repo",
        "both-project-and-repo",
        "missing-branch",
        "non-string-branch",
        "blank-branch",
        "whitespace-branch",
        "query-char-branch",
        "traversal-branch",
        "blank-context",
        "non-string-context",
    ],
)
async def test_branch_protection_rejects_bad_input_without_a_request(
    connector: GitLabConnector,
    filters: dict[str, Any],
    match: str,
) -> None:
    with respx.mock(assert_all_mocked=True) as router:
        with pytest.raises(ValueError, match=match):
            await connector.query(ConnectorQuery(resource="branch_protection", filters=filters))
        assert router.calls.call_count == 0


# ---------------------------------------------------------------------------
# write("commit_status") — publish the verdict.
# ---------------------------------------------------------------------------


@respx.mock
async def test_commit_status_publishes_success_verdict(connector: GitLabConnector) -> None:
    _mock_scope()
    route = respx.post(STATUS_URL).mock(
        return_value=httpx.Response(
            201,
            json={
                "id": 71,
                "sha": SHA,
                "status": "success",
                "name": REQUIRED_CHECK_CONTEXT,
                "ref": "main",
            },
        ),
    )
    payload = ConnectorPayload(
        resource="commit_status",
        data={
            "project": PROJECT,
            "sha": SHA,
            "state": "success",
            "description": "Farna Control verdict: all checks passed",
        },
    )

    result = await connector.write(payload)

    request = route.calls.last.request
    assert request.headers["Authorization"] == f"Bearer {TOKEN}"
    sent = json.loads(request.content)
    assert sent == {
        "name": REQUIRED_CHECK_CONTEXT,
        "state": "success",
        "description": "Farna Control verdict: all checks passed",
    }
    assert tuple(result) == ("check",)
    check = result["check"]
    assert tuple(check) == _CHECK_KEYS
    assert check == {
        "context": REQUIRED_CHECK_CONTEXT,
        "state": "success",
        "description": "Farna Control verdict: all checks passed",
        "sha": SHA,
        "target_url": None,
        "status_id": 71,
        "url": None,
    }


@respx.mock
async def test_commit_status_failure_maps_to_failed_and_reports_farna_state(connector: GitLabConnector) -> None:
    _mock_scope()
    route = respx.post(STATUS_URL).mock(return_value=httpx.Response(201, json={"id": 72}))
    payload = ConnectorPayload(
        resource="commit_status",
        data={
            "project": PROJECT,
            "sha": SHA,
            "state": "failure",
            "context": "acme/delivery",
            "target_url": "https://control.example/runs/1",
        },
    )

    result = await connector.write(payload)

    sent = json.loads(route.calls.last.request.content)
    assert sent == {
        "name": "acme/delivery",
        "state": "failed",
        "target_url": "https://control.example/runs/1",
    }
    check = result["check"]
    assert tuple(check) == _CHECK_KEYS
    assert check["context"] == "acme/delivery"
    assert check["state"] == "failure"
    assert check["target_url"] == "https://control.example/runs/1"
    assert not check["description"]
    assert check["status_id"] == 72
    assert check["url"] is None
    assert tuple(result) == ("check",)


@respx.mock
async def test_commit_status_uses_url_field_when_web_url_absent(connector: GitLabConnector) -> None:
    _mock_scope()
    respx.post(STATUS_URL).mock(
        return_value=httpx.Response(201, json={"id": 73, "url": "https://gitlab.example/statuses/73"}),
    )

    result = await connector.write(ConnectorPayload(resource="commit_status", data={"project": PROJECT, "sha": SHA, "state": "success"}))

    assert result["check"]["url"] == "https://gitlab.example/statuses/73"


@respx.mock
async def test_commit_status_non_object_publish_body_still_returns_check(connector: GitLabConnector) -> None:
    _mock_scope()
    respx.post(STATUS_URL).mock(return_value=httpx.Response(201, json=[]))

    result = await connector.write(ConnectorPayload(resource="commit_status", data={"project": PROJECT, "sha": SHA, "state": "success"}))

    assert result["check"]["status_id"] is None
    assert result["check"]["url"] is None


@respx.mock
async def test_commit_status_accepts_a_64_char_sha(connector: GitLabConnector) -> None:
    _mock_scope()
    sha256_status_url = f"{PROJECT_URL}/statuses/{SHA256}"
    route = respx.post(sha256_status_url).mock(return_value=httpx.Response(201, json={"id": 74}))

    result = await connector.write(ConnectorPayload(resource="commit_status", data={"project": PROJECT, "sha": SHA256, "state": "success"}))

    assert route.call_count == 1
    assert result["check"]["sha"] == SHA256


@respx.mock
async def test_commit_status_accepts_repo_filter_alias(connector: GitLabConnector) -> None:
    _mock_scope()
    route = respx.post(STATUS_URL).mock(return_value=httpx.Response(201, json={"id": 75}))

    result = await connector.write(ConnectorPayload(resource="commit_status", data={"repo": PROJECT, "sha": SHA, "state": "success"}))

    assert route.called
    assert result["check"]["status_id"] == 75


@respx.mock
async def test_commit_status_returns_enforcement_when_branch_supplied(connector: GitLabConnector) -> None:
    _mock_scope()
    _mock_branch_and_protection()
    _mock_project({"id": 1, "only_allow_merge_if_all_status_checks_passed": True})
    respx.get(EXTERNAL_CHECKS_URL).mock(
        return_value=httpx.Response(200, json=[{"id": 3, "name": REQUIRED_CHECK_CONTEXT, "protected_branches": []}]),
    )
    post_route = respx.post(STATUS_URL).mock(return_value=httpx.Response(201, json={"id": 11}))
    payload = ConnectorPayload(
        resource="commit_status",
        data={"project": PROJECT, "sha": SHA, "state": "success", "branch": "main"},
    )

    result = await connector.write(payload)

    assert post_route.called
    assert tuple(result) == ("check", "enforcement")
    assert result["check"]["status_id"] == 11
    enforcement = result["enforcement"]
    assert tuple(enforcement) == _RECORD_KEYS
    assert enforcement["connector_type"] == "gitlab"
    assert enforcement["enforced"] is False
    assert enforcement["state"] == "advisory"
    assert enforcement["reason"] == "required_by_app_only"
    assert enforcement["required_contexts"] == [REQUIRED_CHECK_CONTEXT]


@respx.mock
async def test_commit_status_enforcement_unprotected_branch_is_advisory(connector: GitLabConnector) -> None:
    _mock_scope()
    respx.get(BRANCH_URL).mock(return_value=httpx.Response(200, json={"name": "main"}))
    respx.get(PROTECTED_LIST_URL).mock(return_value=httpx.Response(200, json=[]))
    respx.post(STATUS_URL).mock(return_value=httpx.Response(201, json={"id": 12}))
    payload = ConnectorPayload(
        resource="commit_status",
        data={"project": PROJECT, "sha": SHA, "state": "success", "branch": "main"},
    )

    result = await connector.write(payload)

    assert result["enforcement"]["reason"] == "branch_not_protected"
    assert result["enforcement"]["state"] == "advisory"


@respx.mock
async def test_commit_status_reads_protection_before_publishing(connector: GitLabConnector) -> None:
    _mock_scope()
    order: list[str] = []

    def _read_branch(_request: httpx.Request) -> httpx.Response:
        order.append("read")
        return httpx.Response(200, json={"name": "main"})

    def _read_protection(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json=[])

    def _publish(_request: httpx.Request) -> httpx.Response:
        order.append("publish")
        return httpx.Response(201, json={"id": 13})

    respx.get(BRANCH_URL).mock(side_effect=_read_branch)
    respx.get(PROTECTED_LIST_URL).mock(side_effect=_read_protection)
    respx.post(STATUS_URL).mock(side_effect=_publish)
    payload = ConnectorPayload(
        resource="commit_status",
        data={"project": PROJECT, "sha": SHA, "state": "success", "branch": "main"},
    )

    result = await connector.write(payload)

    assert order == ["read", "publish"]
    assert result["check"]["status_id"] == 13


@respx.mock
async def test_commit_status_read_failure_leaves_status_unpublished(connector: GitLabConnector) -> None:
    _mock_scope()
    branch_route = respx.get(BRANCH_URL).mock(return_value=httpx.Response(403, text="Forbidden"))
    post_route = respx.post(STATUS_URL).mock(return_value=httpx.Response(201, json={"id": 99}))
    payload = ConnectorPayload(
        resource="commit_status",
        data={"project": PROJECT, "sha": SHA, "state": "success", "branch": "main"},
    )

    with pytest.raises(ValueError, match="GitLab API HTTP 403"):
        await connector.write(payload)

    assert branch_route.call_count == 1
    assert not post_route.called


@respx.mock
async def test_commit_status_unreadable_protection_still_publishes_with_unknown_record(
    connector: GitLabConnector,
) -> None:
    _mock_scope()
    respx.get(BRANCH_URL).mock(return_value=httpx.Response(200, json={"name": "main"}))
    respx.get(PROTECTED_LIST_URL).mock(return_value=httpx.Response(200, json={"message": "not a list"}))
    post_route = respx.post(STATUS_URL).mock(return_value=httpx.Response(201, json={"id": 15}))
    payload = ConnectorPayload(
        resource="commit_status",
        data={
            "project": PROJECT,
            "sha": SHA,
            "state": "success",
            "description": "Farna Control verdict: all checks passed",
            "branch": "main",
        },
    )

    result = await connector.write(payload)

    assert post_route.call_count == 1
    sent = json.loads(post_route.calls.last.request.content)
    assert sent == {
        "name": REQUIRED_CHECK_CONTEXT,
        "state": "success",
        "description": "Farna Control verdict: all checks passed",
    }
    assert tuple(result) == ("check", "enforcement")
    assert result["check"]["status_id"] == 15
    assert result["check"]["state"] == "success"
    assert result["check"]["context"] == REQUIRED_CHECK_CONTEXT
    assert result["check"]["sha"] == SHA
    enforcement = result["enforcement"]
    assert tuple(enforcement) == _RECORD_KEYS
    assert enforcement == unreadable_protection_record(REQUIRED_CHECK_CONTEXT, "main", connector_type="gitlab")
    assert enforcement["state"] == "unknown"
    assert enforcement["reason"] == "protection_unreadable"
    assert enforcement["enforced"] is False
    assert enforcement["status_checks_required"] is None
    assert enforcement["connector_type"] == "gitlab"
    assert enforcement["context"] == REQUIRED_CHECK_CONTEXT
    assert enforcement["branch"] == "main"


@respx.mock
async def test_commit_status_blocked_without_api_scope(connector: GitLabConnector) -> None:
    respx.get(_TOKEN_INFO).mock(return_value=httpx.Response(200, json={"scope": ["read_api"]}))
    payload = ConnectorPayload(
        resource="commit_status",
        data={"project": PROJECT, "sha": SHA, "state": "success"},
    )

    with pytest.raises(ValueError, match="requires scope 'api'"):
        await connector.write(payload)


@pytest.mark.parametrize(
    ("data", "match"),
    [
        ({"sha": SHA, "state": "success"}, "GitLab commit_status write requires 'project' in data"),
        ({"project": 7, "sha": SHA, "state": "success"}, "GitLab commit_status write field 'project' must be a non-empty string"),
        ({"project": "", "sha": SHA, "state": "success"}, "must be a non-empty string"),
        ({"project": "   ", "sha": SHA, "state": "success"}, "must be a non-empty string"),
        ({"project": "..", "sha": SHA, "state": "success"}, "path segments"),
        ({"project": "a/../b", "sha": SHA, "state": "success"}, "path segments"),
        ({"project": "a//b", "sha": SHA, "state": "success"}, "path segments"),
        ({"project": "/a", "sha": SHA, "state": "success"}, "path segments"),
        ({"project": "a/", "sha": SHA, "state": "success"}, "path segments"),
        ({"project": " a ", "sha": SHA, "state": "success"}, "write field 'project' must not contain whitespace"),
        ({"project": "a b", "sha": SHA, "state": "success"}, "write field 'project' must not contain whitespace"),
        ({"project": "a\\b", "sha": SHA, "state": "success"}, "write field 'project' must not contain a backslash"),
        ({"project": "group/proj?x=1", "sha": SHA, "state": "success"}, "safe path characters"),
        ({"repo": 7, "sha": SHA, "state": "success"}, "write field 'repo' must be a non-empty string"),
        ({"project": "a/b", "repo": "c/d", "sha": SHA, "state": "success"}, "accepts only one of 'project' or 'repo'"),
        ({"project": PROJECT, "state": "success"}, "GitLab commit_status write requires 'sha' in data"),
        ({"project": PROJECT, "sha": 123, "state": "success"}, "GitLab commit_status write field 'sha' must be a string"),
        ({"project": PROJECT, "sha": "abc123def456", "state": "success"}, "'sha' must be a full 40- or 64-character hex object id"),
        ({"project": PROJECT, "sha": "../../heads/main", "state": "success"}, "'sha' must be a full 40- or 64-character hex object id"),
        ({"project": PROJECT, "sha": SHA}, "GitLab commit_status write requires 'state' in data"),
        ({"project": PROJECT, "sha": SHA, "state": 1}, "GitLab commit_status write field 'state' must be a string"),
        ({"project": PROJECT, "sha": SHA, "state": "pending"}, "'state' must be one of"),
        ({"project": PROJECT, "sha": SHA, "state": "success", "context": ""}, "'context' must be a non-empty string"),
        ({"project": PROJECT, "sha": SHA, "state": "success", "context": 9}, "'context' must be a non-empty string"),
        ({"project": PROJECT, "sha": SHA, "state": "success", "branch": ""}, "'branch' must be a non-empty string when supplied"),
        ({"project": PROJECT, "sha": SHA, "state": "success", "branch": "   "}, "'branch' must be a non-empty string when supplied"),
        ({"project": PROJECT, "sha": SHA, "state": "success", "branch": 5}, "'branch' must be a non-empty string when supplied"),
        ({"project": PROJECT, "sha": SHA, "state": "success", "branch": "release?x=1"}, "ref must"),
        ({"project": PROJECT, "sha": SHA, "state": "success", "branch": "a/../b"}, "ref must"),
        ({"project": PROJECT, "sha": SHA, "state": "success", "description": 42}, "'description' must be a string"),
        ({"project": PROJECT, "sha": SHA, "state": "success", "target_url": 42}, "'target_url' must be a string"),
    ],
    ids=[
        "missing-project",
        "non-string-project",
        "blank-project",
        "whitespace-project",
        "dot-dot-project",
        "traversal-project",
        "double-slash-project",
        "leading-slash-project",
        "trailing-slash-project",
        "padded-whitespace-project",
        "inner-whitespace-project",
        "backslash-project",
        "unsafe-character-project",
        "non-string-repo",
        "both-project-and-repo",
        "missing-sha",
        "non-string-sha",
        "short-sha",
        "traversal-sha",
        "missing-state",
        "non-string-state",
        "non-verdict-state",
        "blank-context",
        "non-string-context",
        "blank-branch",
        "whitespace-branch",
        "non-string-branch",
        "query-char-branch",
        "traversal-branch",
        "non-string-description",
        "non-string-target-url",
    ],
)
async def test_commit_status_rejects_bad_input_without_publishing(
    connector: GitLabConnector,
    data: dict[str, Any],
    match: str,
) -> None:
    with respx.mock(assert_all_mocked=True) as router:
        token_route = router.get(_TOKEN_INFO).mock(return_value=httpx.Response(200, json=_FULL_SCOPES))
        with pytest.raises(ValueError, match=match):
            await connector.write(ConnectorPayload(resource="commit_status", data=data))
        assert token_route.call_count == 1
        status_calls = [call for call in router.calls if call.request.url.path.endswith(f"/statuses/{SHA}")]
        assert not status_calls
        post_calls = [call for call in router.calls if call.request.method == "POST"]
        assert not post_calls
        assert router.calls.call_count == 1
        assert router.calls[0].request.url.path == "/oauth/token/info"
