"""Unit tests for the Gitea/Forgejo required status check (FAR-2917).

Covers the shared enforcement vocabulary, ``query("branch_protection")`` and
``write("commit_status")`` on the Gitea connector, and the Forgejo connector
that inherits both resources. HTTP is mocked with respx; every assertion is
about the request we send or the structured dict we return.
"""

from __future__ import annotations

import inspect
import json
import re
from typing import Any

import httpx
import pytest
import respx

import farna.connectors.github as github_module
from farna.connectors.base import ConnectorPayload, ConnectorQuery, ConnectorType
from farna.connectors.code_source import CodeSourceAdapter, CodeSourceProvider, CodeSourceValidationError
from farna.connectors.forgejo import ForgejoConnector
from farna.connectors.gitea import REQUIRED_CHECK_CONTEXT as GITEA_REQUIRED_CHECK_CONTEXT
from farna.connectors.gitea import GiteaConnector
from farna.connectors.github import REQUIRED_CHECK_CONTEXT as GITHUB_REQUIRED_CHECK_CONTEXT
from farna.connectors.required_check import (
    ENFORCEMENT_STATE_ADVISORY,
    ENFORCEMENT_STATE_ENFORCED,
    ENFORCEMENT_STATE_UNKNOWN,
    REASON_BRANCH_NOT_PROTECTED,
    REASON_NOT_REQUIRED,
    REASON_PROTECTION_UNREADABLE,
    REASON_REQUIRED,
    REASON_REQUIRED_BY_APP_ONLY,
    REASON_STATUS_CHECKS_NOT_REQUIRED,
    REQUIRED_CHECK_CONTEXT,
    VERDICT_STATES,
    build_enforcement_record,
    unreadable_protection_record,
    validate_commit_sha,
    validate_owner_repo,
)

TOKEN = "gitea_test_token"
REPO = "owner/repo"
SHA = "0123456789abcdef0123456789abcdef01234567"
SHA256 = "0123456789abcdef0123456789abcdef0123456789abcdef0123456789abcdef"
_API = "https://codeberg.org/api/v1"
BRANCH_URL = f"{_API}/repos/{REPO}/branches/main"
STATUS_URL = f"{_API}/repos/{REPO}/statuses/{SHA}"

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


@pytest.fixture
def connector() -> GiteaConnector:
    return GiteaConnector(token=TOKEN)


@pytest.fixture
def forgejo() -> ForgejoConnector:
    return ForgejoConnector(token=TOKEN)


# ---------------------------------------------------------------------------
# Shared vocabulary stays in lock-step with GitHub's implementation.
# ---------------------------------------------------------------------------


def test_shared_vocabulary_matches_github_constants() -> None:
    github_source = inspect.getsource(github_module)
    # The scan catches both a plain reassignment and an annotated one such as
    # `REQUIRED_CHECK_CONTEXT: str = ...`, so the GitHub module must re-export
    # the shared constant rather than shadowing it with its own value.
    assert re.search(r"^[ \t]*REQUIRED_CHECK_CONTEXT[ \t]*(?::[^=\n]+)?=", github_source, re.MULTILINE) is None
    assert GITHUB_REQUIRED_CHECK_CONTEXT == REQUIRED_CHECK_CONTEXT
    assert REQUIRED_CHECK_CONTEXT == "farna-control/verdict"
    assert GITEA_REQUIRED_CHECK_CONTEXT == REQUIRED_CHECK_CONTEXT
    assert frozenset({"success", "failure"}) == VERDICT_STATES


@pytest.mark.parametrize(
    ("protected", "status_checks_required", "required_contexts", "satisfiable", "expected_reason", "expected_state"),
    [
        (False, False, [], [], "branch_not_protected", "advisory"),
        (True, False, [], [], "status_checks_not_required", "advisory"),
        (True, True, [REQUIRED_CHECK_CONTEXT], [REQUIRED_CHECK_CONTEXT], "required", "enforced"),
        (True, True, [REQUIRED_CHECK_CONTEXT], [], "required_by_app_only", "advisory"),
        (True, True, ["ci/test"], ["ci/test"], "not_required", "advisory"),
    ],
    ids=[
        "branch-not-protected",
        "status-checks-not-required",
        "required",
        "required-by-app-only",
        "not-required",
    ],
)
def test_shared_record_reports_every_reason_and_state(
    protected: bool,
    status_checks_required: bool,
    required_contexts: list[str],
    satisfiable: list[str],
    expected_reason: str,
    expected_state: str,
) -> None:
    shared_record = build_enforcement_record(
        context=REQUIRED_CHECK_CONTEXT,
        branch="main",
        connector_type="gitea",
        protected=protected,
        status_checks_required=status_checks_required,
        required_contexts=required_contexts,
        required_checks=[{"context": name, "app_id": None} for name in required_contexts],
        satisfiable_contexts=satisfiable,
    )
    assert tuple(shared_record) == _RECORD_KEYS
    assert shared_record["connector_type"] == "gitea"
    assert shared_record["reason"] == expected_reason
    assert shared_record["state"] == expected_state


@pytest.mark.parametrize("connector_type", ["github", "gitea", "forgejo", "gitlab"])
def test_shared_builders_carry_each_connector_type(connector_type: str) -> None:
    enforcement = build_enforcement_record(
        context=REQUIRED_CHECK_CONTEXT,
        branch="main",
        connector_type=connector_type,
        protected=False,
        status_checks_required=False,
        required_contexts=[],
    )
    unreadable = unreadable_protection_record(REQUIRED_CHECK_CONTEXT, "main", connector_type=connector_type)

    assert enforcement["connector_type"] == connector_type
    assert unreadable["connector_type"] == connector_type


def test_shared_reason_literals_are_the_documented_vocabulary() -> None:
    assert REASON_REQUIRED == "required"
    assert REASON_NOT_REQUIRED == "not_required"
    assert REASON_STATUS_CHECKS_NOT_REQUIRED == "status_checks_not_required"
    assert REASON_BRANCH_NOT_PROTECTED == "branch_not_protected"
    assert REASON_REQUIRED_BY_APP_ONLY == "required_by_app_only"
    assert REASON_PROTECTION_UNREADABLE == "protection_unreadable"
    assert ENFORCEMENT_STATE_ENFORCED == "enforced"
    assert ENFORCEMENT_STATE_ADVISORY == "advisory"
    assert ENFORCEMENT_STATE_UNKNOWN == "unknown"


def test_shared_unreadable_record_shape() -> None:
    shared_record = unreadable_protection_record(REQUIRED_CHECK_CONTEXT, "main", connector_type="gitea")
    assert tuple(shared_record) == _RECORD_KEYS
    assert shared_record["connector_type"] == "gitea"
    assert shared_record["protected"] is True
    assert shared_record["status_checks_required"] is None
    assert shared_record["enforced"] is False
    assert not shared_record["required_contexts"]
    assert not shared_record["required_checks"]
    assert shared_record["state"] == "unknown"
    assert shared_record["reason"] == "protection_unreadable"


def test_shared_builder_defaults_required_checks_entries() -> None:
    record = build_enforcement_record(
        context=REQUIRED_CHECK_CONTEXT,
        branch="main",
        connector_type="gitea",
        protected=True,
        status_checks_required=True,
        required_contexts=[REQUIRED_CHECK_CONTEXT, "ci/test"],
    )
    assert record["required_checks"] == [
        {"context": REQUIRED_CHECK_CONTEXT, "app_id": None},
        {"context": "ci/test", "app_id": None},
    ]
    assert record["enforced"] is True


# ---------------------------------------------------------------------------
# Shared validation helpers.
# ---------------------------------------------------------------------------


def test_validate_commit_sha_accepts_full_sha1_and_sha256() -> None:
    assert validate_commit_sha(SHA, forge="Gitea", resource="commit_status") == SHA
    assert validate_commit_sha(SHA256, forge="Gitea", resource="commit_status") == SHA256


@pytest.mark.parametrize("bad", ["abc123def456", "../../heads/main", "g" * 40, SHA + "a"])
def test_validate_commit_sha_rejects_bad_values(bad: str) -> None:
    with pytest.raises(ValueError, match="'sha' must be a full 40- or 64-character hex object id"):
        validate_commit_sha(bad, forge="Gitea", resource="commit_status")


def test_validate_owner_repo_accepts_safe_owner_slash_name() -> None:
    assert validate_owner_repo("owner/repo.name-1_x", forge="Gitea", resource="branch_protection") == "owner/repo.name-1_x"


@pytest.mark.parametrize("bad", ["owner", "owner/", "/repo", "owner/repo/extra", "../repo", "owner/../repo"])
def test_validate_owner_repo_rejects_non_owner_slash_name(bad: str) -> None:
    with pytest.raises(ValueError, match="'repo' must be exactly 'owner/name' with no traversal segments"):
        validate_owner_repo(bad, forge="Gitea", resource="branch_protection")


def test_validate_owner_repo_rejects_whitespace() -> None:
    with pytest.raises(ValueError, match="'repo' must not contain whitespace"):
        validate_owner_repo("owner /repo", forge="Gitea", resource="branch_protection")


def test_validate_owner_repo_rejects_unsafe_characters() -> None:
    with pytest.raises(ValueError, match="'repo' must be exactly 'owner/name' with safe characters"):
        validate_owner_repo("owner/repo?x=1", forge="Gitea", resource="branch_protection")


# ---------------------------------------------------------------------------
# Gitea query("branch_protection") — enforced versus advisory versus unknown.
# ---------------------------------------------------------------------------


@respx.mock
async def test_branch_protection_reports_enforced_when_context_required(connector: GiteaConnector) -> None:
    route = respx.get(BRANCH_URL).mock(
        return_value=httpx.Response(
            200,
            json={
                "name": "main",
                "protected": True,
                "enable_status_check": True,
                "status_check_contexts": [REQUIRED_CHECK_CONTEXT, REQUIRED_CHECK_CONTEXT],
            },
        ),
    )
    result = await connector.query(ConnectorQuery(resource="branch_protection", filters={"repo": REPO, "branch": "main"}))

    enforcement = result.records[0]
    assert route.called
    assert result.total == 1
    assert enforcement["context"] == REQUIRED_CHECK_CONTEXT
    assert enforcement["branch"] == "main"
    assert enforcement["connector_type"] == "gitea"
    assert enforcement["protected"] is True
    assert enforcement["status_checks_required"] is True
    assert enforcement["enforced"] is True
    assert enforcement["state"] == "enforced"
    assert enforcement["reason"] == "required"
    assert enforcement["required_contexts"] == [REQUIRED_CHECK_CONTEXT]
    assert enforcement["required_checks"] == [{"context": REQUIRED_CHECK_CONTEXT, "app_id": None}]


@respx.mock
async def test_branch_protection_reports_not_required_when_context_absent(connector: GiteaConnector) -> None:
    respx.get(BRANCH_URL).mock(
        return_value=httpx.Response(
            200,
            json={"protected": True, "enable_status_check": True, "status_check_contexts": ["ci/test"]},
        ),
    )
    result = await connector.query(ConnectorQuery(resource="branch_protection", filters={"repo": REPO, "branch": "main"}))

    enforcement = result.records[0]
    assert enforcement["protected"] is True
    assert enforcement["status_checks_required"] is True
    assert enforcement["enforced"] is False
    assert enforcement["state"] == "advisory"
    assert enforcement["reason"] == "not_required"
    assert enforcement["required_contexts"] == ["ci/test"]
    assert enforcement["required_checks"] == [{"context": "ci/test", "app_id": None}]


@respx.mock
async def test_branch_protection_reports_status_checks_not_required(connector: GiteaConnector) -> None:
    respx.get(BRANCH_URL).mock(
        return_value=httpx.Response(
            200,
            json={"protected": True, "enable_status_check": False, "status_check_contexts": None},
        ),
    )
    result = await connector.query(ConnectorQuery(resource="branch_protection", filters={"repo": REPO, "branch": "main"}))

    enforcement = result.records[0]
    assert enforcement["protected"] is True
    assert enforcement["status_checks_required"] is False
    assert enforcement["enforced"] is False
    assert enforcement["state"] == "advisory"
    assert enforcement["reason"] == "status_checks_not_required"
    assert not enforcement["required_contexts"]
    assert not enforcement["required_checks"]


@respx.mock
@pytest.mark.parametrize(
    "contexts",
    ["not-a-list", "nope", 7, {"a": 1}],
    ids=["string-contexts", "non-list", "integer-contexts", "object-contexts"],
)
async def test_branch_protection_disabled_status_checks_ignores_any_contexts_shape(
    connector: GiteaConnector,
    contexts: Any,
) -> None:
    """Gitea stores a nil contexts slice when checks are disabled; any shape is ignored."""
    respx.get(BRANCH_URL).mock(
        return_value=httpx.Response(
            200,
            json={"protected": True, "enable_status_check": False, "status_check_contexts": contexts},
        ),
    )
    result = await connector.query(ConnectorQuery(resource="branch_protection", filters={"repo": REPO, "branch": "main"}))

    enforcement = result.records[0]
    assert enforcement["protected"] is True
    assert enforcement["status_checks_required"] is False
    assert enforcement["enforced"] is False
    assert enforcement["state"] == "advisory"
    assert enforcement["reason"] == "status_checks_not_required"
    assert not enforcement["required_contexts"]
    assert not enforcement["required_checks"]


@respx.mock
async def test_branch_protection_unprotected_branch_is_advisory_not_error(connector: GiteaConnector) -> None:
    respx.get(BRANCH_URL).mock(return_value=httpx.Response(200, json={"protected": False}))
    result = await connector.query(ConnectorQuery(resource="branch_protection", filters={"repo": REPO, "branch": "main"}))

    enforcement = result.records[0]
    assert enforcement["protected"] is False
    assert enforcement["status_checks_required"] is False
    assert enforcement["enforced"] is False
    assert enforcement["state"] == "advisory"
    assert enforcement["reason"] == "branch_not_protected"
    assert not enforcement["required_contexts"]
    assert not enforcement["required_checks"]


@respx.mock
async def test_branch_protection_missing_repo_or_branch_404_propagates(connector: GiteaConnector) -> None:
    respx.get(BRANCH_URL).mock(return_value=httpx.Response(404, json={"message": "Not Found"}))
    query = ConnectorQuery(resource="branch_protection", filters={"repo": REPO, "branch": "main"})
    with pytest.raises(httpx.HTTPStatusError) as exc_info:
        await connector.query(query)
    assert exc_info.value.response.status_code == 404


@respx.mock
async def test_branch_protection_reads_branch_fields_not_admin_rule_endpoint(connector: GiteaConnector) -> None:
    branch_route = respx.get(BRANCH_URL).mock(
        return_value=httpx.Response(
            200,
            json={
                "protected": True,
                "effective_branch_protection_name": "main/rule-1",
                "enable_status_check": True,
                "status_check_contexts": [REQUIRED_CHECK_CONTEXT],
            },
        ),
    )
    result = await connector.query(ConnectorQuery(resource="branch_protection", filters={"repo": REPO, "branch": "main"}))

    assert branch_route.call_count == 1
    assert result.records[0]["enforced"] is True
    assert result.records[0]["reason"] == "required"
    assert result.records[0]["connector_type"] == "gitea"


@respx.mock
async def test_branch_protection_enabled_with_no_contexts_reports_not_required(connector: GiteaConnector) -> None:
    route = respx.get(BRANCH_URL).mock(
        return_value=httpx.Response(
            200,
            json={
                "protected": True,
                "enable_status_check": True,
                "status_check_contexts": [],
            },
        ),
    )
    result = await connector.query(ConnectorQuery(resource="branch_protection", filters={"repo": REPO, "branch": "main"}))

    assert route.call_count == 1
    enforcement = result.records[0]
    assert enforcement["protected"] is True
    assert enforcement["status_checks_required"] is True
    assert enforcement["enforced"] is False
    assert enforcement["state"] == "advisory"
    assert enforcement["reason"] == "not_required"
    assert not enforcement["required_contexts"]


@respx.mock
async def test_branch_protection_non_bool_enable_status_check_is_unreadable(connector: GiteaConnector) -> None:
    route = respx.get(BRANCH_URL).mock(
        return_value=httpx.Response(
            200,
            json={
                "protected": True,
                "enable_status_check": "yes",
                "status_check_contexts": [REQUIRED_CHECK_CONTEXT],
            },
        ),
    )
    result = await connector.query(ConnectorQuery(resource="branch_protection", filters={"repo": REPO, "branch": "main"}))

    assert route.call_count == 1
    enforcement = result.records[0]
    assert enforcement == unreadable_protection_record(REQUIRED_CHECK_CONTEXT, "main", connector_type="gitea")
    assert enforcement["state"] == "unknown"
    assert enforcement["reason"] == "protection_unreadable"


@respx.mock
async def test_branch_protection_missing_protected_field_is_unreadable(connector: GiteaConnector) -> None:
    branch_route = respx.get(BRANCH_URL).mock(
        return_value=httpx.Response(
            200,
            json={"enable_status_check": True, "status_check_contexts": [REQUIRED_CHECK_CONTEXT]},
        ),
    )
    result = await connector.query(ConnectorQuery(resource="branch_protection", filters={"repo": REPO, "branch": "main"}))

    assert branch_route.call_count == 1
    enforcement = result.records[0]
    assert enforcement == unreadable_protection_record(REQUIRED_CHECK_CONTEXT, "main", connector_type="gitea")
    assert enforcement["state"] == "unknown"
    assert enforcement["reason"] == "protection_unreadable"
    assert enforcement["status_checks_required"] is None
    assert enforcement["enforced"] is False
    assert enforcement["connector_type"] == "gitea"


@respx.mock
async def test_branch_protection_malformed_status_check_contexts_is_unreadable(connector: GiteaConnector) -> None:
    respx.get(BRANCH_URL).mock(
        return_value=httpx.Response(
            200,
            json={
                "protected": True,
                "enable_status_check": True,
                "status_check_contexts": "farna-control/verdict",
            },
        ),
    )
    result = await connector.query(ConnectorQuery(resource="branch_protection", filters={"repo": REPO, "branch": "main"}))

    enforcement = result.records[0]
    assert enforcement == unreadable_protection_record(REQUIRED_CHECK_CONTEXT, "main", connector_type="gitea")
    assert enforcement["state"] == "unknown"
    assert enforcement["reason"] == "protection_unreadable"


@respx.mock
async def test_branch_protection_branch_read_server_error_propagates(connector: GiteaConnector) -> None:
    respx.get(BRANCH_URL).mock(return_value=httpx.Response(500, text="boom"))
    query = ConnectorQuery(resource="branch_protection", filters={"repo": REPO, "branch": "main"})
    with pytest.raises(httpx.HTTPStatusError) as exc_info:
        await connector.query(query)
    assert exc_info.value.response.status_code == 500


@respx.mock
@pytest.mark.parametrize(
    "body",
    [
        {"protected": True, "status_check_contexts": []},
        {"protected": True, "enable_status_check": True, "status_check_contexts": [123]},
        {"protected": True, "enable_status_check": True, "status_check_contexts": [""]},
    ],
    ids=[
        "missing-enable-status-check",
        "contexts-non-string-entry",
        "contexts-empty-string-entry",
    ],
)
async def test_branch_protection_malformed_status_check_fields_are_unknown(
    connector: GiteaConnector,
    body: dict[str, Any],
) -> None:
    respx.get(BRANCH_URL).mock(return_value=httpx.Response(200, json=body))
    result = await connector.query(ConnectorQuery(resource="branch_protection", filters={"repo": REPO, "branch": "main"}))

    enforcement = result.records[0]
    assert enforcement == unreadable_protection_record(REQUIRED_CHECK_CONTEXT, "main", connector_type="gitea")


@respx.mock
@pytest.mark.parametrize(
    "body",
    [
        {"protected": True, "enable_status_check": True, "status_check_contexts": None},
        {"protected": True, "enable_status_check": True},
    ],
    ids=["null-contexts", "missing-contexts"],
)
async def test_branch_protection_enabled_with_null_or_missing_contexts_is_not_required(
    connector: GiteaConnector,
    body: dict[str, Any],
) -> None:
    respx.get(BRANCH_URL).mock(return_value=httpx.Response(200, json=body))
    result = await connector.query(ConnectorQuery(resource="branch_protection", filters={"repo": REPO, "branch": "main"}))

    enforcement = result.records[0]
    assert enforcement["protected"] is True
    assert enforcement["status_checks_required"] is True
    assert enforcement["enforced"] is False
    assert enforcement["state"] == "advisory"
    assert enforcement["reason"] == "not_required"
    assert not enforcement["required_contexts"]
    assert not enforcement["required_checks"]


@respx.mock
@pytest.mark.parametrize(
    "body",
    [[], {"protected": "yes"}, {"protected": None}],
    ids=["non-object-body", "non-bool-protected", "null-protected"],
)
async def test_branch_protection_unreadable_branch_shape_is_unknown(
    connector: GiteaConnector,
    body: Any,
) -> None:
    respx.get(BRANCH_URL).mock(return_value=httpx.Response(200, json=body))
    result = await connector.query(ConnectorQuery(resource="branch_protection", filters={"repo": REPO, "branch": "main"}))

    enforcement = result.records[0]
    assert enforcement["state"] == "unknown"
    assert enforcement["reason"] == "protection_unreadable"


@respx.mock
async def test_branch_protection_invalid_json_branch_response_is_unknown(connector: GiteaConnector) -> None:
    respx.get(BRANCH_URL).mock(return_value=httpx.Response(200, text="not-json"))
    result = await connector.query(ConnectorQuery(resource="branch_protection", filters={"repo": REPO, "branch": "main"}))

    assert result.records[0]["state"] == "unknown"
    assert result.records[0]["reason"] == "protection_unreadable"


@respx.mock
async def test_branch_protection_unprotected_branch_is_not_protected_regardless_of_extra_keys(
    connector: GiteaConnector,
) -> None:
    respx.get(BRANCH_URL).mock(
        return_value=httpx.Response(
            200,
            json={
                "protected": False,
                "effective_branch_protection_name": "main",
                "enable_status_check": "yes",
                "status_check_contexts": "not-a-list",
            },
        ),
    )
    result = await connector.query(ConnectorQuery(resource="branch_protection", filters={"repo": REPO, "branch": "main"}))

    enforcement = result.records[0]
    assert enforcement["protected"] is False
    assert enforcement["status_checks_required"] is False
    assert enforcement["enforced"] is False
    assert enforcement["state"] == "advisory"
    assert enforcement["reason"] == "branch_not_protected"


@respx.mock
async def test_branch_protection_ignores_non_string_extra_branch_fields(connector: GiteaConnector) -> None:
    respx.get(BRANCH_URL).mock(
        return_value=httpx.Response(
            200,
            json={
                "protected": True,
                "effective_branch_protection_name": 5,
                "enable_status_check": True,
                "status_check_contexts": [REQUIRED_CHECK_CONTEXT],
            },
        ),
    )
    result = await connector.query(ConnectorQuery(resource="branch_protection", filters={"repo": REPO, "branch": "main"}))

    assert result.records[0]["enforced"] is True
    assert result.records[0]["reason"] == "required"


@respx.mock
async def test_branch_protection_accepts_an_explicit_context(connector: GiteaConnector) -> None:
    respx.get(BRANCH_URL).mock(
        return_value=httpx.Response(
            200,
            json={"protected": True, "enable_status_check": True, "status_check_contexts": ["acme/delivery"]},
        ),
    )
    query = ConnectorQuery(
        resource="branch_protection",
        filters={"repo": REPO, "branch": "main", "context": "acme/delivery"},
    )
    result = await connector.query(query)

    assert result.records[0]["context"] == "acme/delivery"
    assert result.records[0]["enforced"] is True


@respx.mock
@pytest.mark.parametrize(
    ("pattern", "context", "expected_enforced"),
    [
        (REQUIRED_CHECK_CONTEXT, REQUIRED_CHECK_CONTEXT, True),
        ("farna-control/*", REQUIRED_CHECK_CONTEXT, True),
        ("farna-control/*", "other/verdict", False),
        ("other/*", REQUIRED_CHECK_CONTEXT, False),
        ("farna-control/verdi?t", REQUIRED_CHECK_CONTEXT, True),
        ("farna-control/verdi?t", "farna-control/verdicts", False),
        ("farna-control/{verdict,status}", REQUIRED_CHECK_CONTEXT, True),
        ("{other/thing,farna-control/verdict}", REQUIRED_CHECK_CONTEXT, True),
        ("farna-control/verdi[c]t", REQUIRED_CHECK_CONTEXT, True),
        ("farna-control/verdi[!c]t", REQUIRED_CHECK_CONTEXT, False),
        ("farna-control/verdi[a-z]t", REQUIRED_CHECK_CONTEXT, True),
        ("farna-control/verdi[\\c]t", REQUIRED_CHECK_CONTEXT, True),
        ("farna*verdict", REQUIRED_CHECK_CONTEXT, True),
        ("farna**verdict", REQUIRED_CHECK_CONTEXT, True),
        ("farna.control/verdict", "farna.control/verdict", True),
        ("farna.control/verdict", "farnaXcontrol/verdict", False),
        ("farna\\-control/verdict", REQUIRED_CHECK_CONTEXT, True),
        ("farna-control/{verdict,{status,other}}", REQUIRED_CHECK_CONTEXT, True),
        ("farna-control/verdi[!x]t", REQUIRED_CHECK_CONTEXT, True),
        ("farna-control/\\*", "farna-control/*", True),
        ("farna-control/\\{verdict\\}", "farna-control/{verdict}", True),
        ("farna-control/verdict", "farna-control/other", False),
    ],
    ids=[
        "exact",
        "star-pattern",
        "star-pattern-non-match",
        "other-star-pattern",
        "question-wildcard",
        "question-wildcard-non-match",
        "brace-alternation",
        "brace-alternation-reordered",
        "class-match",
        "negated-class-non-match",
        "class-range",
        "class-escaped-char",
        "star-crosses-slash",
        "double-star-same-as-star",
        "literal-dot-match",
        "literal-dot-is-not-any-char",
        "escaped-hyphen",
        "nested-brace-alternation",
        "negated-class-match",
        "escaped-star-is-literal",
        "escaped-braces-are-literal",
        "literal-pattern-non-match",
    ],
)
async def test_branch_protection_matches_gitea_glob_context_patterns(
    connector: GiteaConnector,
    pattern: str,
    context: str,
    expected_enforced: bool,
) -> None:
    respx.get(BRANCH_URL).mock(
        return_value=httpx.Response(
            200,
            json={"protected": True, "enable_status_check": True, "status_check_contexts": [pattern]},
        ),
    )
    query = ConnectorQuery(
        resource="branch_protection",
        filters={"repo": REPO, "branch": "main", "context": context},
    )
    result = await connector.query(query)

    enforcement = result.records[0]
    assert enforcement["context"] == context
    assert enforcement["protected"] is True
    assert enforcement["status_checks_required"] is True
    assert enforcement["required_contexts"] == [pattern]
    assert enforcement["required_checks"] == [{"context": pattern, "app_id": None}]
    assert enforcement["enforced"] is expected_enforced
    if expected_enforced:
        assert enforcement["state"] == "enforced"
        assert enforcement["reason"] == "required"
    else:
        assert enforcement["state"] == "advisory"
        assert enforcement["reason"] == "not_required"


@respx.mock
@pytest.mark.parametrize(
    "patterns",
    [
        ["["],
        ["{a"],
        ["farna\\"],
        ["[]"],
        ["[\\"],
        ["[a-\\"],
        ["farna-control/[z-a]"],
        [REQUIRED_CHECK_CONTEXT, "["],
        ["{a,}"],
        ["{}"],
        ["{,a}"],
        ["farna-control/verdict}"],
    ],
    ids=[
        "unclosed-class",
        "unclosed-brace",
        "trailing-backslash",
        "empty-class",
        "trailing-backslash-in-class",
        "trailing-backslash-in-range",
        "reversed-range",
        "one-invalid-among-valid",
        "empty-trailing-alternation",
        "empty-group",
        "empty-leading-alternation",
        "top-level-close-brace",
    ],
)
async def test_branch_protection_invalid_glob_context_pattern_is_unreadable(
    connector: GiteaConnector,
    patterns: list[str],
) -> None:
    respx.get(BRANCH_URL).mock(
        return_value=httpx.Response(
            200,
            json={"protected": True, "enable_status_check": True, "status_check_contexts": patterns},
        ),
    )
    result = await connector.query(ConnectorQuery(resource="branch_protection", filters={"repo": REPO, "branch": "main"}))

    enforcement = result.records[0]
    assert enforcement == unreadable_protection_record(REQUIRED_CHECK_CONTEXT, "main", connector_type="gitea")
    assert enforcement["state"] == "unknown"
    assert enforcement["reason"] == "protection_unreadable"


@respx.mock
async def test_branch_protection_url_encodes_a_slash_in_the_branch(connector: GiteaConnector) -> None:
    encoded_url = f"{_API}/repos/{REPO}/branches/release%2F1.0"
    route = respx.get(encoded_url).mock(return_value=httpx.Response(200, json={"protected": False}))
    query = ConnectorQuery(resource="branch_protection", filters={"repo": REPO, "branch": "release/1.0"})
    result = await connector.query(query)

    assert route.called
    assert result.records[0]["branch"] == "release/1.0"


@pytest.mark.parametrize(
    ("filters", "match"),
    [
        ({"branch": "main"}, "query requires 'repo' filter"),
        ({"repo": 7, "branch": "main"}, "query filter 'repo' must be a string"),
        ({"repo": "", "branch": "main"}, "'repo' must be exactly 'owner/name'"),
        ({"repo": "owner", "branch": "main"}, "'repo' must be exactly 'owner/name'"),
        ({"repo": "../repo", "branch": "main"}, "'repo' must be exactly 'owner/name'"),
        ({"repo": "owner /repo", "branch": "main"}, "'repo' must not contain whitespace"),
        ({"repo": "owner/repo?x=1", "branch": "main"}, "with safe characters"),
        ({"repo": REPO}, "query requires 'branch' filter"),
        ({"repo": REPO, "branch": 5}, "query filter 'branch' must be a string"),
        ({"repo": REPO, "branch": ""}, "requires a non-empty 'branch' filter"),
        ({"repo": REPO, "branch": "   "}, "requires a non-empty 'branch' filter"),
        ({"repo": REPO, "branch": "release?x=1"}, "ref must"),
        ({"repo": REPO, "branch": "a/../b"}, "ref must"),
        ({"repo": REPO, "branch": "main", "context": ""}, "'context' must be a non-empty string"),
        ({"repo": REPO, "branch": "main", "context": 123}, "'context' must be a non-empty string"),
    ],
    ids=[
        "missing-repo",
        "non-string-repo",
        "blank-repo",
        "owner-only-repo",
        "traversal-repo",
        "whitespace-repo",
        "unsafe-repo",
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
    connector: GiteaConnector,
    filters: dict[str, Any],
    match: str,
) -> None:
    with respx.mock(assert_all_mocked=True) as router:
        with pytest.raises(ValueError, match=match):
            await connector.query(ConnectorQuery(resource="branch_protection", filters=filters))
        assert router.calls.call_count == 0


# ---------------------------------------------------------------------------
# Gitea write("commit_status") — publish the verdict.
# ---------------------------------------------------------------------------


@respx.mock
async def test_commit_status_publishes_success_verdict(connector: GiteaConnector) -> None:
    route = respx.post(STATUS_URL).mock(
        return_value=httpx.Response(201, json={"id": 7, "url": "https://codeberg.org/owner/repo/statuses/7"}),
    )
    payload = ConnectorPayload(
        resource="commit_status",
        data={"repo": REPO, "sha": SHA, "state": "success", "description": "Farna Control verdict: all checks passed"},
    )
    result = await connector.write(payload)

    request = route.calls.last.request
    assert request.headers["Authorization"] == f"token {TOKEN}"
    sent = json.loads(request.content)
    assert sent == {
        "state": "success",
        "context": REQUIRED_CHECK_CONTEXT,
        "description": "Farna Control verdict: all checks passed",
    }
    assert result == {
        "check": {
            "context": REQUIRED_CHECK_CONTEXT,
            "state": "success",
            "description": "Farna Control verdict: all checks passed",
            "sha": SHA,
            "target_url": None,
            "status_id": 7,
            "url": "https://codeberg.org/owner/repo/statuses/7",
        },
    }


@respx.mock
async def test_commit_status_publishes_failure_with_target_url_and_context(connector: GiteaConnector) -> None:
    route = respx.post(STATUS_URL).mock(return_value=httpx.Response(201, json={"id": 8}))
    payload = ConnectorPayload(
        resource="commit_status",
        data={
            "repo": REPO,
            "sha": SHA,
            "state": "failure",
            "context": "acme/delivery",
            "target_url": "https://control.example/runs/1",
        },
    )
    result = await connector.write(payload)

    sent = json.loads(route.calls.last.request.content)
    assert sent == {
        "state": "failure",
        "context": "acme/delivery",
        "target_url": "https://control.example/runs/1",
    }
    assert result["check"]["context"] == "acme/delivery"
    assert result["check"]["target_url"] == "https://control.example/runs/1"
    assert not result["check"]["description"]
    assert result["check"]["status_id"] == 8
    assert result["check"]["url"] is None
    assert "enforcement" not in result


@respx.mock
async def test_commit_status_accepts_a_64_char_sha(connector: GiteaConnector) -> None:
    sha256_status_url = f"{_API}/repos/{REPO}/statuses/{SHA256}"
    route = respx.post(sha256_status_url).mock(return_value=httpx.Response(201, json={"id": 9}))
    payload = ConnectorPayload(resource="commit_status", data={"repo": REPO, "sha": SHA256, "state": "success"})
    result = await connector.write(payload)

    assert route.call_count == 1
    assert result["check"]["sha"] == SHA256


@respx.mock
async def test_commit_status_returns_enforcement_when_branch_supplied(connector: GiteaConnector) -> None:
    branch_route = respx.get(BRANCH_URL).mock(
        return_value=httpx.Response(
            200,
            json={"protected": True, "enable_status_check": True, "status_check_contexts": [REQUIRED_CHECK_CONTEXT]},
        ),
    )
    post_route = respx.post(STATUS_URL).mock(return_value=httpx.Response(201, json={"id": 11}))
    payload = ConnectorPayload(
        resource="commit_status",
        data={"repo": REPO, "sha": SHA, "state": "success", "branch": "main"},
    )
    result = await connector.write(payload)

    assert branch_route.called
    assert post_route.called
    assert result["check"]["status_id"] == 11
    assert result["enforcement"]["enforced"] is True
    assert result["enforcement"]["state"] == "enforced"


@respx.mock
async def test_commit_status_reads_protection_before_publishing(connector: GiteaConnector) -> None:
    order: list[str] = []

    def _read(_request: httpx.Request) -> httpx.Response:
        order.append("read")
        return httpx.Response(
            200,
            json={"protected": True, "enable_status_check": True, "status_check_contexts": [REQUIRED_CHECK_CONTEXT]},
        )

    def _publish(_request: httpx.Request) -> httpx.Response:
        order.append("publish")
        return httpx.Response(201, json={"id": 12})

    respx.get(BRANCH_URL).mock(side_effect=_read)
    respx.post(STATUS_URL).mock(side_effect=_publish)

    payload = ConnectorPayload(
        resource="commit_status",
        data={"repo": REPO, "sha": SHA, "state": "success", "branch": "main"},
    )
    result = await connector.write(payload)

    assert order == ["read", "publish"]
    assert result["check"]["status_id"] == 12


async def test_commit_status_read_failure_leaves_status_unpublished(connector: GiteaConnector) -> None:
    with respx.mock(assert_all_mocked=True) as router:
        router.get(BRANCH_URL).mock(return_value=httpx.Response(403, text="Forbidden"))
        payload = ConnectorPayload(
            resource="commit_status",
            data={"repo": REPO, "sha": SHA, "state": "success", "branch": "main"},
        )
        with pytest.raises(httpx.HTTPStatusError) as exc_info:
            await connector.write(payload)
        assert exc_info.value.response.status_code == 403
        status_calls = [call for call in router.calls if call.request.url.path.endswith(f"/statuses/{SHA}")]
        assert not status_calls
        assert router.calls.call_count == 1


@respx.mock
async def test_commit_status_unreadable_protection_still_publishes_with_unknown_record(
    connector: GiteaConnector,
) -> None:
    branch_route = respx.get(BRANCH_URL).mock(
        return_value=httpx.Response(
            200,
            json={"protected": True, "enable_status_check": "yes", "status_check_contexts": []},
        ),
    )
    post_route = respx.post(STATUS_URL).mock(return_value=httpx.Response(201, json={"id": 14}))
    payload = ConnectorPayload(
        resource="commit_status",
        data={
            "repo": REPO,
            "sha": SHA,
            "state": "success",
            "description": "Farna Control verdict: all checks passed",
            "branch": "main",
        },
    )

    result = await connector.write(payload)

    assert branch_route.call_count == 1
    assert post_route.call_count == 1
    sent = json.loads(post_route.calls.last.request.content)
    assert sent == {
        "state": "success",
        "context": REQUIRED_CHECK_CONTEXT,
        "description": "Farna Control verdict: all checks passed",
    }
    assert tuple(result) == ("check", "enforcement")
    assert result["check"]["status_id"] == 14
    assert result["check"]["state"] == "success"
    assert result["check"]["context"] == REQUIRED_CHECK_CONTEXT
    assert result["check"]["sha"] == SHA
    enforcement = result["enforcement"]
    assert enforcement == unreadable_protection_record(REQUIRED_CHECK_CONTEXT, "main", connector_type="gitea")
    assert enforcement["state"] == "unknown"
    assert enforcement["reason"] == "protection_unreadable"
    assert enforcement["enforced"] is False
    assert enforcement["status_checks_required"] is None
    assert enforcement["connector_type"] == "gitea"
    assert enforcement["context"] == REQUIRED_CHECK_CONTEXT
    assert enforcement["branch"] == "main"


@respx.mock
async def test_commit_status_non_object_publish_body_still_returns_check(connector: GiteaConnector) -> None:
    respx.post(STATUS_URL).mock(return_value=httpx.Response(201, json=[]))
    payload = ConnectorPayload(resource="commit_status", data={"repo": REPO, "sha": SHA, "state": "success"})
    result = await connector.write(payload)

    assert result["check"]["status_id"] is None
    assert result["check"]["url"] is None


@respx.mock
async def test_commit_status_non_json_publish_body_still_returns_check(connector: GiteaConnector) -> None:
    respx.post(STATUS_URL).mock(return_value=httpx.Response(201, text="not-json"))
    payload = ConnectorPayload(resource="commit_status", data={"repo": REPO, "sha": SHA, "state": "success"})
    result = await connector.write(payload)

    assert result["check"]["status_id"] is None
    assert result["check"]["url"] is None


@respx.mock
async def test_commit_status_strips_branch_before_protection_read(connector: GiteaConnector) -> None:
    branch_route = respx.get(BRANCH_URL).mock(
        return_value=httpx.Response(
            200,
            json={"protected": True, "enable_status_check": True, "status_check_contexts": [REQUIRED_CHECK_CONTEXT]},
        ),
    )
    respx.post(STATUS_URL).mock(return_value=httpx.Response(201, json={"id": 31}))
    payload = ConnectorPayload(
        resource="commit_status",
        data={"repo": REPO, "sha": SHA, "state": "success", "branch": "  main  "},
    )

    result = await connector.write(payload)

    assert branch_route.call_count == 1
    assert result["enforcement"]["branch"] == "main"
    assert result["enforcement"]["enforced"] is True
    assert result["check"]["status_id"] == 31


@pytest.mark.parametrize(
    ("data", "match"),
    [
        ({"sha": SHA, "state": "success"}, "write requires 'repo' in data"),
        ({"repo": 7, "sha": SHA, "state": "success"}, "write field 'repo' must be a string"),
        ({"repo": "", "sha": SHA, "state": "success"}, "'repo' must be exactly 'owner/name'"),
        ({"repo": "owner", "sha": SHA, "state": "success"}, "'repo' must be exactly 'owner/name'"),
        ({"repo": "owner/repo/../../other", "sha": SHA, "state": "success"}, "'repo' must be exactly 'owner/name'"),
        ({"repo": "owner /repo", "sha": SHA, "state": "success"}, "'repo' must not contain whitespace"),
        ({"repo": "owner/repo?x=1", "sha": SHA, "state": "success"}, "with safe characters"),
        ({"repo": REPO, "state": "success"}, "requires 'sha' in data"),
        ({"repo": REPO, "sha": 123, "state": "success"}, "write field 'sha' must be a string"),
        ({"repo": REPO, "sha": "abc123def456", "state": "success"}, "'sha' must be a full 40- or 64-character hex object id"),
        ({"repo": REPO, "sha": "../../heads/main", "state": "success"}, "'sha' must be a full 40- or 64-character hex object id"),
        ({"repo": REPO, "sha": SHA}, "requires 'state' in data"),
        ({"repo": REPO, "sha": SHA, "state": 1}, "write field 'state' must be a string"),
        ({"repo": REPO, "sha": SHA, "state": "pending"}, "'state' must be one of"),
        ({"repo": REPO, "sha": SHA, "state": "success", "context": ""}, "'context' must be a non-empty string"),
        ({"repo": REPO, "sha": SHA, "state": "success", "context": 9}, "'context' must be a non-empty string"),
        ({"repo": REPO, "sha": SHA, "state": "success", "branch": ""}, "'branch' must be a non-empty string"),
        ({"repo": REPO, "sha": SHA, "state": "success", "branch": "   "}, "'branch' must be a non-empty string"),
        ({"repo": REPO, "sha": SHA, "state": "success", "branch": 5}, "'branch' must be a non-empty string"),
        ({"repo": REPO, "sha": SHA, "state": "success", "branch": "release?x=1"}, "ref must"),
        ({"repo": REPO, "sha": SHA, "state": "success", "description": 42}, "'description' must be a string"),
        ({"repo": REPO, "sha": SHA, "state": "success", "target_url": 42}, "'target_url' must be a string"),
    ],
    ids=[
        "missing-repo",
        "non-string-repo",
        "blank-repo",
        "owner-only-repo",
        "traversal-repo",
        "whitespace-repo",
        "unsafe-repo",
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
        "non-string-description",
        "non-string-target-url",
    ],
)
async def test_commit_status_rejects_bad_input_without_a_request(
    connector: GiteaConnector,
    data: dict[str, Any],
    match: str,
) -> None:
    with respx.mock(assert_all_mocked=True) as router:
        with pytest.raises(ValueError, match=match):
            await connector.write(ConnectorPayload(resource="commit_status", data=data))
        assert router.calls.call_count == 0


# ---------------------------------------------------------------------------
# Forgejo connector: same capabilities and inherited resources.
# ---------------------------------------------------------------------------


def test_forgejo_connector_type_and_capabilities() -> None:
    forgejo = ForgejoConnector(token=TOKEN)
    assert forgejo.connector_type == ConnectorType.FORGEJO
    assert ConnectorType.FORGEJO.value == "forgejo"
    assert ConnectorType.FORGEJO.capabilities == ConnectorType.GITEA.capabilities
    assert forgejo._base_url == "https://codeberg.org"


def test_forgejo_uses_its_own_label(forgejo: ForgejoConnector) -> None:
    assert forgejo._forge_label == "Forgejo"


async def test_forgejo_unsupported_resources_name_forgejo(forgejo: ForgejoConnector) -> None:
    with pytest.raises(ValueError, match="Unsupported Forgejo resource"):
        await forgejo.query(ConnectorQuery(resource="unknown"))
    with pytest.raises(ValueError, match="Unsupported Forgejo write resource"):
        await forgejo.write(ConnectorPayload(resource="unknown", data={}))


def test_forgejo_code_source_provider_mapping() -> None:
    from farna.connectors.code_source import (
        CodeSourceProvider,
        capabilities_for_connector,
        list_query_resource,
        native_terminology,
        provider_for_connector,
    )

    assert provider_for_connector("forgejo") is CodeSourceProvider.FORGEJO
    assert capabilities_for_connector("forgejo") == capabilities_for_connector("gitea")
    assert list_query_resource(CodeSourceProvider.FORGEJO, "repositories") == "repos"
    assert list_query_resource(CodeSourceProvider.FORGEJO, "branches") == "branches"
    assert list_query_resource(CodeSourceProvider.FORGEJO, "pull_requests") == "pulls"
    assert native_terminology(CodeSourceProvider.FORGEJO) == native_terminology(CodeSourceProvider.GITEA)


@respx.mock
async def test_shared_code_source_adapter_handles_forgejo_branches() -> None:
    """Pin the shared FORGEJO code-source arms.

    ``CodeSourceAdapter`` routes FORGEJO through the same repository-filter,
    pull-request and review arms as GITEA.
    """
    connector = ForgejoConnector(token=TOKEN)
    adapter = CodeSourceAdapter(connector, CodeSourceProvider.FORGEJO, owner="owner", repository="repo")

    respx.get("https://codeberg.org/api/v1/repos/owner/repo/branches", params={"limit": 2}).mock(
        return_value=httpx.Response(200, json=[{"name": "main", "commit": {"id": "gt-sha"}, "protected": False}]),
    )
    branches = await adapter.list_branches(limit=2)
    assert branches.items[0]["name"] == "main"

    create_route = respx.post("https://codeberg.org/api/v1/repos/owner/repo/pulls").mock(
        return_value=httpx.Response(201, json={"number": 6}),
    )
    created = await adapter.create_pull_request("Feature", "feature")
    assert created["number"] == 6
    assert create_route.called

    review_route = respx.post("https://codeberg.org/api/v1/repos/owner/repo/pulls/6/reviews").mock(
        return_value=httpx.Response(200, json={"id": 7}),
    )
    review = await adapter.post_pull_request_review("6", "request_changes", body="Please fix")
    assert review["id"] == 7
    assert json.loads(review_route.calls[0].request.content)["event"] == "REQUEST_CHANGES"

    with pytest.raises(CodeSourceValidationError, match="forgejo review decision must be one of"):
        await adapter.post_pull_request_review("6", "reject")


def test_hub_builds_forgejo_connector() -> None:
    from farna.core.connector_hub import _build_connector, buildable_connector_type_ids

    assert "forgejo" in buildable_connector_type_ids()
    built = _build_connector("forgejo", {}, {"token": TOKEN})
    assert isinstance(built, ForgejoConnector)
    assert built.connector_type == ConnectorType.FORGEJO
    assert built._base_url == "https://codeberg.org"
    custom = _build_connector("forgejo", {"base_url": "https://forgejo.example.com"}, {"token": TOKEN})
    assert isinstance(custom, ForgejoConnector)
    assert custom._base_url == "https://forgejo.example.com"


@respx.mock
async def test_forgejo_inherits_branch_protection_query(forgejo: ForgejoConnector) -> None:
    respx.get(BRANCH_URL).mock(
        return_value=httpx.Response(
            200,
            json={"protected": True, "enable_status_check": True, "status_check_contexts": [REQUIRED_CHECK_CONTEXT]},
        ),
    )
    result = await forgejo.query(ConnectorQuery(resource="branch_protection", filters={"repo": REPO, "branch": "main"}))

    assert result.records[0]["enforced"] is True
    assert result.records[0]["context"] == GITEA_REQUIRED_CHECK_CONTEXT
    assert result.records[0]["reason"] == "required"
    assert result.records[0]["connector_type"] == "forgejo"


@respx.mock
async def test_forgejo_inherits_glob_context_matching(forgejo: ForgejoConnector) -> None:
    respx.get(BRANCH_URL).mock(
        return_value=httpx.Response(
            200,
            json={"protected": True, "enable_status_check": True, "status_check_contexts": ["farna-control/*"]},
        ),
    )
    result = await forgejo.query(ConnectorQuery(resource="branch_protection", filters={"repo": REPO, "branch": "main"}))

    enforcement = result.records[0]
    assert enforcement["connector_type"] == "forgejo"
    assert enforcement["required_contexts"] == ["farna-control/*"]
    assert enforcement["enforced"] is True
    assert enforcement["state"] == "enforced"
    assert enforcement["reason"] == "required"


@respx.mock
async def test_forgejo_inherits_commit_status_write(forgejo: ForgejoConnector) -> None:
    route = respx.post(STATUS_URL).mock(return_value=httpx.Response(201, json={"id": 21}))
    payload = ConnectorPayload(
        resource="commit_status",
        data={"repo": REPO, "sha": SHA, "state": "failure", "description": "Farna Control verdict: failed"},
    )
    result = await forgejo.write(payload)

    sent = json.loads(route.calls.last.request.content)
    assert sent["state"] == "failure"
    assert sent["context"] == REQUIRED_CHECK_CONTEXT
    assert result["check"]["status_id"] == 21


async def test_forgejo_validation_error_names_forgejo(forgejo: ForgejoConnector) -> None:
    payload = ConnectorPayload(resource="commit_status", data={"repo": REPO, "sha": SHA, "state": "success", "context": ""})
    with pytest.raises(ValueError, match="Forgejo commit_status 'context' must be a non-empty string"):
        await forgejo.write(payload)
