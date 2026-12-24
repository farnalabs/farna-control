"""Code-source capability matrix, contract validation and negative capabilities."""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any

import pytest

from farna.connectors.base import (
    ConnectorBase,
    ConnectorPayload,
    ConnectorQuery,
    ConnectorResult,
    ConnectorType,
    HealthResult,
    validate_code_source_number,
    validate_code_source_ref,
    validate_code_source_segment,
)
from farna.connectors.code_source import (
    CODE_SOURCE_CAPABILITIES,
    CodeSource,
    CodeSourceAdapter,
    CodeSourceCapability,
    CodeSourceError,
    CodeSourceNotFoundError,
    CodeSourceProvider,
    CodeSourceValidationError,
    UnsupportedCodeSourceCapabilityError,
    capabilities_for_connector,
    list_query_resource,
    native_terminology,
    provider_for_connector,
    require_capability,
)

_MATRIX_PATH = Path(__file__).resolve().parents[4] / "docs" / "code-source-capability-matrix.md"


def _parse_matrix() -> dict[str, tuple[set[str], set[str]]]:
    rows: dict[str, tuple[set[str], set[str]]] = {}
    for line in _MATRIX_PATH.read_text(encoding="utf-8").splitlines():
        if not line.startswith("| `"):
            continue
        columns = [column.strip() for column in line.strip("|").split("|")]
        if len(columns) != 3:
            continue
        provider = columns[0].strip("`")
        declared = set(re.findall(r"`([a-z_]+)`", columns[1]))
        unsupported = set(re.findall(r"`([a-z_]+)`", columns[2]))
        rows[provider] = (declared, unsupported)
    return rows


def test_matrix_doc_matches_declared_capabilities() -> None:
    rows = _parse_matrix()
    assert set(rows) == {provider.value for provider in CODE_SOURCE_CAPABILITIES}

    all_capabilities = {capability.value for capability in CodeSourceCapability}
    for provider, capabilities in CODE_SOURCE_CAPABILITIES.items():
        declared, unsupported = rows[provider.value]
        assert declared == {capability.value for capability in capabilities}
        assert unsupported == all_capabilities - declared


def test_matrix_documents_resolve_ref_branch_semantics() -> None:
    matrix_doc = " ".join(_MATRIX_PATH.read_text(encoding="utf-8").lower().split())
    assert "`resolve_ref` resolves branches" in matrix_doc
    assert "gitlab, gitea, bitbucket and azure repos resolve" in matrix_doc


def test_matrix_exposes_unsupported_operations_for_azure_and_local() -> None:
    rows = _parse_matrix()
    azure_declared, azure_unsupported = rows[CodeSourceProvider.AZURE_REPOS.value]
    assert "post_pull_request_review" in azure_unsupported
    assert "tracker_read" in azure_unsupported
    assert "create_pull_request" in azure_declared

    local_declared, local_unsupported = rows[CodeSourceProvider.LOCAL.value]
    assert local_declared == {"read_file", "list_files"}
    assert "create_branch" in local_unsupported


def test_provider_for_connector_maps_forge_types_and_fails_closed() -> None:
    assert provider_for_connector(ConnectorType.GITHUB) is CodeSourceProvider.GITHUB
    assert provider_for_connector("gitlab") is CodeSourceProvider.GITLAB
    assert provider_for_connector(ConnectorType.GITEA) is CodeSourceProvider.GITEA
    assert provider_for_connector(ConnectorType.BITBUCKET) is CodeSourceProvider.BITBUCKET
    assert provider_for_connector(ConnectorType.AZURE_REPOS) is CodeSourceProvider.AZURE_REPOS
    assert provider_for_connector(ConnectorType.FILESYSTEM) is CodeSourceProvider.LOCAL

    with pytest.raises(CodeSourceError):
        provider_for_connector(ConnectorType.SLACK)
    with pytest.raises(CodeSourceError):
        provider_for_connector("not-a-connector")


def test_capabilities_for_connector_reads_the_matrix() -> None:
    assert capabilities_for_connector(ConnectorType.FILESYSTEM) == frozenset({CodeSourceCapability.READ_FILE, CodeSourceCapability.LIST_FILES})
    assert CodeSourceCapability.CREATE_BRANCH in capabilities_for_connector("github")


def test_code_source_requires_provider_specific_location() -> None:
    with pytest.raises(ValueError, match="workspace"):
        CodeSource(provider=CodeSourceProvider.LOCAL)
    with pytest.raises(ValueError, match="owner/repository"):
        CodeSource(provider=CodeSourceProvider.LOCAL, workspace="/srv/repo", owner="owner")
    with pytest.raises(ValueError, match="require a repository"):
        CodeSource(provider=CodeSourceProvider.GITHUB, owner="owner")
    with pytest.raises(ValueError, match="require owner"):
        CodeSource(provider=CodeSourceProvider.GITHUB, repository="repo")
    with pytest.raises(ValueError, match="owner"):
        CodeSource(provider=CodeSourceProvider.BITBUCKET, repository="repo")
    with pytest.raises(ValueError, match="project"):
        CodeSource(provider=CodeSourceProvider.AZURE_REPOS, repository="repo")
    with pytest.raises(ValueError, match="ref"):
        CodeSource(provider=CodeSourceProvider.GITHUB, owner="owner", repository="repo", ref=" ")


def test_code_source_accepts_gitlab_namespace_without_owner() -> None:
    source = CodeSource(provider=CodeSourceProvider.GITLAB, repository="group/project")
    assert source.location == "group/project"
    assert source.ref == "main"


def test_code_source_path_segment_validators() -> None:
    assert validate_code_source_ref("feature/topic") == "feature/topic"
    assert validate_code_source_number("42") == "42"
    for bad_ref in ("", " ", "/absolute", "a?b", "a#b", "a\\b", "../x", "a/../b", "a//b", "a/./b", "%2e%2e/secret", "a%2fb", "a\nb"):
        with pytest.raises(ValueError, match="ref must"):
            validate_code_source_ref(bad_ref)
    for bad_number in ("abc", "", "1/2", "../../1", "²"):
        with pytest.raises(ValueError, match="number"):
            validate_code_source_number(bad_number)
    assert validate_code_source_segment("group/subgroup", allow_slash=True) == "group/subgroup"
    for bad_segment in ("a?b", "a#b", "../x", "a/../b", "a/b", "%2e%2e", "a%2fb", "a/./b", "a//b"):
        with pytest.raises(ValueError, match="must not"):
            validate_code_source_segment(bad_segment)
    with pytest.raises(ValueError, match="non-empty"):
        validate_code_source_segment("")


def test_code_source_location_branches() -> None:
    local = CodeSource(provider=CodeSourceProvider.LOCAL, workspace="/srv/repo")
    assert local.location == "/srv/repo"
    owned = CodeSource(provider=CodeSourceProvider.GITHUB, owner="owner", repository="repo")
    assert owned.location == "owner/repo"


def test_code_source_rejects_undeclared_capability_in_declaration() -> None:
    with pytest.raises(UnsupportedCodeSourceCapabilityError) as exc_info:
        CodeSource(
            provider=CodeSourceProvider.LOCAL,
            workspace="/srv/repo",
            capabilities=frozenset({CodeSourceCapability.CREATE_BRANCH}),
        )
    assert exc_info.value.error_code == "unsupported_capability"
    assert exc_info.value.capability is CodeSourceCapability.CREATE_BRANCH


def test_require_capability_refuses_unsupported_operation() -> None:
    with pytest.raises(UnsupportedCodeSourceCapabilityError):
        require_capability(CodeSourceProvider.AZURE_REPOS, CodeSourceCapability.TRACKER_READ)
    require_capability(CodeSourceProvider.GITHUB, CodeSourceCapability.CREATE_BRANCH)


def test_list_query_resource_refuses_local_and_unknown_kind() -> None:
    with pytest.raises(UnsupportedCodeSourceCapabilityError):
        list_query_resource(CodeSourceProvider.LOCAL, "repositories")
    with pytest.raises(ValueError, match="unsupported code-source listing kind"):
        list_query_resource(CodeSourceProvider.GITHUB, "tags")


def test_native_terminology_preserves_gitlab_words() -> None:
    assert native_terminology(CodeSourceProvider.GITLAB) == {
        "repository": "project",
        "pull_request": "merge request",
        "review": "approval",
    }
    assert native_terminology(CodeSourceProvider.AZURE_REPOS)["review"] == "approval"
    assert native_terminology(CodeSourceProvider.GITHUB)["pull_request"] == "pull request"


class _RecordingConnector(ConnectorBase):
    def __init__(self, connector_type: ConnectorType) -> None:
        self._type = connector_type
        self.query_calls = 0
        self.write_calls = 0

    @property
    def connector_type(self) -> ConnectorType:
        return self._type

    async def health_check(self) -> HealthResult:
        return HealthResult(ok=True)

    async def query(self, q: ConnectorQuery) -> ConnectorResult:
        self.query_calls += 1
        return ConnectorResult(records=[])

    async def write(self, payload: ConnectorPayload) -> dict[str, Any]:
        self.write_calls += 1
        return {}


async def test_unsupported_capability_fails_closed_without_calling_connector() -> None:
    local_connector = _RecordingConnector(ConnectorType.FILESYSTEM)
    local = CodeSourceAdapter(local_connector, CodeSourceProvider.LOCAL, workspace="/srv/repo")
    with pytest.raises(UnsupportedCodeSourceCapabilityError):
        await local.create_branch("feature/test")
    with pytest.raises(UnsupportedCodeSourceCapabilityError):
        await local.list_repositories()
    with pytest.raises(UnsupportedCodeSourceCapabilityError):
        await local.tracker_read()
    assert local_connector.query_calls == 0
    assert local_connector.write_calls == 0

    azure_connector = _RecordingConnector(ConnectorType.AZURE_REPOS)
    azure = CodeSourceAdapter(azure_connector, CodeSourceProvider.AZURE_REPOS, owner="project", repository="repo")
    with pytest.raises(UnsupportedCodeSourceCapabilityError):
        await azure.post_pull_request_review("7", "approve")
    with pytest.raises(UnsupportedCodeSourceCapabilityError):
        await azure.tracker_read()
    assert azure_connector.write_calls == 0
    assert azure_connector.query_calls == 0


async def test_limit_bounds_are_enforced_before_query() -> None:
    connector = _RecordingConnector(ConnectorType.GITHUB)
    adapter = CodeSourceAdapter(connector, CodeSourceProvider.GITHUB, owner="owner", repository="repo")
    with pytest.raises(ValueError, match="between 1 and 100"):
        await adapter.list_branches(limit=0)
    with pytest.raises(ValueError, match="between 1 and 100"):
        await adapter.list_branches(limit=101)
    assert connector.query_calls == 0


async def test_bitbucket_repository_listing_requires_workspace() -> None:
    connector = _RecordingConnector(ConnectorType.BITBUCKET)
    adapter = CodeSourceAdapter(connector, CodeSourceProvider.BITBUCKET, repository="repo")
    with pytest.raises(CodeSourceError, match="requires a workspace"):
        await adapter.list_repositories()
    assert connector.query_calls == 0


async def test_adapter_location_requires_repository_and_owner() -> None:
    connector = _RecordingConnector(ConnectorType.GITHUB)
    no_repo = CodeSourceAdapter(connector, CodeSourceProvider.GITHUB, owner="owner")
    with pytest.raises(CodeSourceError, match="requires a repository"):
        await no_repo.list_branches()
    no_owner = CodeSourceAdapter(connector, CodeSourceProvider.GITHUB, repository="repo")
    with pytest.raises(CodeSourceError, match="requires an owner"):
        await no_owner.list_branches()
    assert connector.query_calls == 0


async def test_local_adapter_refuses_non_local_operations() -> None:
    connector = _RecordingConnector(ConnectorType.FILESYSTEM)
    adapter = CodeSourceAdapter(connector, CodeSourceProvider.LOCAL, workspace="/srv/repo")
    with pytest.raises(UnsupportedCodeSourceCapabilityError):
        await adapter.get_repository()
    with pytest.raises(UnsupportedCodeSourceCapabilityError):
        await adapter.push_branch("feature", "a.py", "x")


def test_normalise_item_keeps_unknown_kind_shape() -> None:
    from farna.connectors.code_source import _normalise_item

    assert _normalise_item(CodeSourceProvider.GITHUB, "other", {"a": 1}) == {"a": 1}


async def test_adapter_rejects_traversal_refs_numbers_and_paths() -> None:
    connector = _RecordingConnector(ConnectorType.GITHUB)
    adapter = CodeSourceAdapter(connector, CodeSourceProvider.GITHUB, owner="owner", repository="repo")
    with pytest.raises(CodeSourceValidationError):
        await adapter.resolve_ref("../../user")
    with pytest.raises(CodeSourceValidationError):
        await adapter.get_pull_request("../../1")
    with pytest.raises(CodeSourceValidationError):
        await adapter.read_file("../secret.txt")
    with pytest.raises(CodeSourceValidationError):
        await adapter.create_branch("../evil")
    with pytest.raises(CodeSourceValidationError):
        await adapter.push_branch("feature", "../evil.py", "x")
    assert connector.query_calls == 0
    assert connector.write_calls == 0


async def test_adapter_rejects_provider_location_injection() -> None:
    cases = [
        (CodeSourceProvider.GITHUB, ConnectorType.GITHUB, "owner?x=1", "repo"),
        (CodeSourceProvider.GITHUB, ConnectorType.GITHUB, "owner", "repo/../other"),
        (CodeSourceProvider.GITLAB, ConnectorType.GITLAB, "group", "repo#fragment"),
        (CodeSourceProvider.GITEA, ConnectorType.GITEA, "owner", "repo/extra"),
        (CodeSourceProvider.BITBUCKET, ConnectorType.BITBUCKET, "team/extra", "repo"),
        (CodeSourceProvider.AZURE_REPOS, ConnectorType.AZURE_REPOS, "project?x=1", "repo"),
    ]
    for provider, connector_type, owner, repository in cases:
        connector = _RecordingConnector(connector_type)
        adapter = CodeSourceAdapter(connector, provider, owner=owner, repository=repository)
        with pytest.raises(CodeSourceValidationError):
            await adapter.list_branches()
        assert connector.query_calls == 0
    connector = _RecordingConnector(ConnectorType.BITBUCKET)
    adapter = CodeSourceAdapter(connector, CodeSourceProvider.BITBUCKET, repository="repo")
    with pytest.raises(CodeSourceValidationError):
        await adapter.list_repositories(owner="team?x=1")


async def test_single_record_operations_fail_closed_when_connector_returns_nothing() -> None:
    connector = _RecordingConnector(ConnectorType.GITHUB)
    adapter = CodeSourceAdapter(connector, CodeSourceProvider.GITHUB, owner="owner", repository="repo")
    with pytest.raises(CodeSourceNotFoundError):
        await adapter.get_repository()
    with pytest.raises(CodeSourceNotFoundError):
        await adapter.resolve_ref("main")
    with pytest.raises(CodeSourceNotFoundError):
        await adapter.read_file("README.md")
    with pytest.raises(CodeSourceNotFoundError):
        await adapter.get_pull_request("7")
