"""Unit tests for the added named Jira and GitLab tracker/source-host bindings."""

from __future__ import annotations

from typing import Any

import pytest

from farna.adapters.source_host import GitLabSourceHostAdapter, SourceHostAdapterError, SourceHostConnectorUnboundError, SourceHostInputError
from farna.adapters.tracker import JiraTrackerAdapter, TrackerAdapterError, TrackerConnectorUnboundError, TrackerInputError
from farna.composition_root import (
    build_gitlab_source_host_adapter,
    build_jira_tracker_adapter,
    build_source_host_adapter_for_connector_type,
    build_tracker_adapter_for_connector_type,
    register_source_host_adapter,
    register_tracker_adapter,
    source_host_binding_manifest_payload,
    source_host_capability_manifest,
    tracker_binding_manifest_payload,
    tracker_capability_manifest,
)
from farna.connectors.base import ConnectorPayload, ConnectorQuery, ConnectorResult, ConnectorType
from farna.connectors.ticket_tracker.base import TicketTrackerBase
from farna.core.capability_manifest import Port
from farna.core.conformance_kit import ConformanceKitRegistry
from farna.core.conformance_kit.errors import AdapterRegistrationBlockedError
from farna.ports.source_host import (
    CAPABILITY_BRANCH_CREATE,
    CAPABILITY_COMMIT_CREATE,
    CAPABILITY_PULL_REQUEST_CREATE,
    CAPABILITY_PULL_REQUEST_READ,
    CAPABILITY_REPO_READ,
    CAPABILITY_REPO_WRITE,
    SOURCE_HOST_REQUIRED_CAPABILITIES,
)
from farna.ports.tracker import (
    CAPABILITY_TICKET_READ,
    CAPABILITY_WORK_ITEM_LIST,
    TRACKER_REQUIRED_CAPABILITIES,
)
from farna.reference_bindings import (
    GITLAB_SOURCE_HOST_BINDING,
    JIRA_TRACKER_BINDING,
    ReferenceBindingError,
    named_binding_adapter_digest,
    named_binding_degraded_modes,
    named_binding_identifiers,
    named_binding_payload,
    reference_adapter_identifier,
    reference_capability_declarations,
    reference_degraded_modes,
)
from farna.tracker_source_host_bindings import (
    build_configured_source_host_binding,
    build_configured_tracker_binding,
    probe_gitlab_source_host_connector,
    probe_jira_tracker_connector,
)


class _FakeJiraConnector:
    connector_type = ConnectorType.JIRA

    def __init__(
        self,
        *,
        records: list[Any] | None = None,
        write_result: Any = None,
        query_error: BaseException | None = None,
        write_error: BaseException | None = None,
    ) -> None:
        self.records = records if records is not None else [{"id": "1", "key": "PROJ-1", "fields": {"summary": "Task"}}]
        self.write_result = write_result if write_result is not None else {"id": "c-1", "body": "note"}
        self.query_error = query_error
        self.write_error = write_error
        self.authentication = ["PROJ-1"]
        self.queries: list[ConnectorQuery] = []
        self.writes: list[ConnectorPayload] = []

    async def query(self, query: ConnectorQuery) -> ConnectorResult:
        self.queries.append(query)
        if self.query_error is not None:
            raise self.query_error
        return ConnectorResult(records=list(self.records))

    async def write(self, payload: ConnectorPayload) -> Any:
        self.writes.append(payload)
        if self.write_error is not None:
            raise self.write_error
        return self.write_result


class _FakeGitLabConnector:
    connector_type = ConnectorType.GITLAB

    def __init__(
        self,
        *,
        records: list[Any] | None = None,
        write_result: Any = None,
        query_error: BaseException | None = None,
        write_error: BaseException | None = None,
    ) -> None:
        self.records = records if records is not None else [{"id": 1, "path_with_namespace": "group/project"}]
        self.write_result = write_result if write_result is not None else {"id": 12}
        self.query_error = query_error
        self.write_error = write_error
        self.queries: list[ConnectorQuery] = []
        self.writes: list[ConnectorPayload] = []

    async def query(self, query: ConnectorQuery) -> ConnectorResult:
        self.queries.append(query)
        if self.query_error is not None:
            raise self.query_error
        return ConnectorResult(records=list(self.records))

    async def write(self, payload: ConnectorPayload) -> Any:
        self.writes.append(payload)
        if self.write_error is not None:
            raise self.write_error
        return self.write_result


class _RaisingTypeConnector:
    @property
    def connector_type(self) -> ConnectorType:
        raise RuntimeError("connector type unavailable")

    async def query(self, query: ConnectorQuery) -> ConnectorResult:
        del query
        return ConnectorResult()

    async def write(self, payload: ConnectorPayload) -> dict[str, Any]:
        del payload
        return {}


class _WrongTypeConnector:
    connector_type = ConnectorType.GITHUB

    async def query(self, query: ConnectorQuery) -> ConnectorResult:
        del query
        return ConnectorResult()

    async def write(self, payload: ConnectorPayload) -> dict[str, Any]:
        del payload
        return {}


class _PagedJiraConnector:
    connector_type = ConnectorType.JIRA

    def __init__(self, pages: dict[str | None, ConnectorResult]) -> None:
        self._pages = pages
        self.queries: list[ConnectorQuery] = []

    async def query(self, query: ConnectorQuery) -> ConnectorResult:
        self.queries.append(query)
        return self._pages[query.cursor]


class _PagedGitLabConnector:
    connector_type = ConnectorType.GITLAB

    def __init__(self, pages: dict[str | None, ConnectorResult]) -> None:
        self._pages = pages
        self.queries: list[ConnectorQuery] = []

    async def query(self, query: ConnectorQuery) -> ConnectorResult:
        self.queries.append(query)
        return self._pages[query.cursor]


class _ResourceScriptedGitLabConnector:
    connector_type = ConnectorType.GITLAB

    def __init__(
        self,
        *,
        branch_outcome: ConnectorResult | BaseException,
        project_outcome: ConnectorResult | BaseException | None = None,
    ) -> None:
        self.branch_outcome = branch_outcome
        self.project_outcome = project_outcome if project_outcome is not None else ConnectorResult(records=[{"id": 1}])
        self.queries: list[ConnectorQuery] = []

    async def query(self, query: ConnectorQuery) -> ConnectorResult:
        self.queries.append(query)
        outcome = self.branch_outcome if query.resource == "branch" else self.project_outcome
        if isinstance(outcome, BaseException):
            raise outcome
        return outcome


def test_jira_adapter_manifest_probe_and_configuration_identity() -> None:
    connector = _FakeJiraConnector()
    adapter = build_jira_tracker_adapter(connector)
    manifest = adapter.manifest()
    probe = adapter.probe()
    assert manifest.adapter.identifier == JIRA_TRACKER_BINDING
    assert manifest.adapter.digest == named_binding_adapter_digest(Port.TRACKER, JIRA_TRACKER_BINDING)
    assert manifest.supported_capabilities == TRACKER_REQUIRED_CAPABILITIES
    assert manifest.degraded_modes[0].capability == CAPABILITY_WORK_ITEM_LIST
    assert manifest.degraded_modes[0].reason == reference_degraded_modes(Port.TRACKER)[0]["reason"]
    assert probe.succeeded is True
    assert probe.observed_capabilities == TRACKER_REQUIRED_CAPABILITIES
    assert adapter.adapter_identity == JIRA_TRACKER_BINDING


def test_jira_probe_refuses_unbound_wrong_type_raising_and_acl_restricted_connectors() -> None:
    unbound = probe_jira_tracker_connector(None, TRACKER_REQUIRED_CAPABILITIES)
    assert unbound.succeeded is False
    assert not unbound.observed_capabilities
    assert "Jira tracker connector" in unbound.detail
    wrong_type = probe_jira_tracker_connector(_WrongTypeConnector(), TRACKER_REQUIRED_CAPABILITIES)
    assert wrong_type.succeeded is False
    raising = probe_jira_tracker_connector(_RaisingTypeConnector(), TRACKER_REQUIRED_CAPABILITIES)
    assert raising.succeeded is False
    assert "RuntimeError: connector type unavailable" in raising.detail
    read_only = build_jira_tracker_adapter(_FakeJiraConnector(), allowed_operations=["read"])
    assert read_only.probe().observed_capabilities == frozenset({CAPABILITY_TICKET_READ})


async def test_jira_adapter_reads_issue_and_reports_empty_or_malformed_records() -> None:
    connector = _FakeJiraConnector()
    adapter = build_jira_tracker_adapter(connector)
    fact = await adapter.read_ticket("PROJ-1")
    assert fact["identifier"] == "PROJ-1"
    assert fact["title"] == "Task"
    assert connector.queries[0].resource == "issue"
    assert connector.queries[0].filters == {"issue_key": "PROJ-1"}
    empty = build_jira_tracker_adapter(_FakeJiraConnector(records=[]))
    with pytest.raises(TrackerAdapterError) as empty_error:
        await empty.read_ticket("PROJ-1")
    assert empty_error.value.error_code == "tracker.empty_result"
    malformed = build_jira_tracker_adapter(_FakeJiraConnector(records=["not-a-mapping"]))
    with pytest.raises(TrackerAdapterError) as malformed_error:
        await malformed.read_ticket("PROJ-1")
    assert malformed_error.value.error_code == "tracker.empty_result"
    no_fields = build_jira_tracker_adapter(_FakeJiraConnector(records=[{"id": "2", "key": "PROJ-2", "fields": {}}]))
    minimal = await no_fields.read_ticket("PROJ-2")
    assert minimal["assignee"] is None
    assert minimal["status"] is None
    fallback_assignee = build_jira_tracker_adapter(
        _FakeJiraConnector(records=[{"id": "3", "key": "PROJ-3", "fields": {"assignee": {"emailAddress": "dana@example.com"}}}]),
    )
    fallback_fact = await fallback_assignee.read_ticket("PROJ-3")
    assert fallback_fact["assignee"] == "dana@example.com"
    unmatched_assignee = build_jira_tracker_adapter(
        _FakeJiraConnector(records=[{"id": "4", "key": "PROJ-4", "fields": {"assignee": {"unexpected": "value"}}}]),
    )
    unmatched_fact = await unmatched_assignee.read_ticket("PROJ-4")
    assert unmatched_fact["assignee"] is None


async def test_jira_adapter_write_status_transition_selection_and_errors() -> None:
    connector = _FakeJiraConnector(
        records=["not-a-mapping", {"id": "31", "to": {"name": "Done"}}],
        write_result={"issue_key": "PROJ-1", "transitioned": True},
    )
    adapter = build_jira_tracker_adapter(connector)
    written = await adapter.write_ticket("PROJ-1", status="done")
    assert written["status_update"]["transition_id"] == "31"
    assert written["status_update"]["status"] == "done"
    assert written["status_update"]["transitioned"] is True
    assert connector.writes[0].resource == "transition"
    assert connector.writes[0].data == {"issue_key": "PROJ-1", "transition_id": "31"}
    missing_transition = build_jira_tracker_adapter(_FakeJiraConnector(records=[{"id": "31", "name": "Other"}]))
    with pytest.raises(TrackerAdapterError) as no_transition_error:
        await missing_transition.write_ticket("PROJ-1", status="Done")
    assert no_transition_error.value.error_code == "tracker.transition_not_found"
    invalid_transition = build_jira_tracker_adapter(_FakeJiraConnector(records=[{"name": "Done"}]))
    with pytest.raises(TrackerAdapterError) as invalid_transition_error:
        await invalid_transition.write_ticket("PROJ-1", status="Done")
    assert invalid_transition_error.value.error_code == "tracker.transition_invalid"
    blank_id_transition = build_jira_tracker_adapter(_FakeJiraConnector(records=[{"id": " ", "name": "Done"}]))
    with pytest.raises(TrackerAdapterError) as blank_id_error:
        await blank_id_transition.write_ticket("PROJ-1", status="Done")
    assert blank_id_error.value.error_code == "tracker.transition_invalid"
    non_mapping_write = build_jira_tracker_adapter(
        _FakeJiraConnector(records=[{"id": "31", "name": "Done"}], write_result=["raw-result"]),
    )
    non_mapping_written = await non_mapping_write.write_ticket("PROJ-1", status="Done")
    assert non_mapping_written["status_update"]["transitioned"] is None


async def test_jira_adapter_comment_link_find_and_non_mapping_write_results() -> None:
    marker = TicketTrackerBase.COMMENT_PREFIX
    connector = _FakeJiraConnector(write_result=["raw-result"])
    adapter = build_jira_tracker_adapter(connector)
    commented = await adapter.write_ticket("PROJ-1", comment="Note")
    assert commented["comment"] == {"result": ["raw-result"]}
    assert connector.writes[0].data["body"] == f"{marker}Note"
    linked = await adapter.link_ticket("PROJ-1", "https://example.test/pr/1")
    assert linked["result"] == ["raw-result"]
    assert linked["pull_request_url"] == "https://example.test/pr/1"
    assert connector.writes[1].data["body"] == f"{marker}Linked pull request: https://example.test/pr/1"

    comments = [
        {"id": "c-1", "body": f"{marker}Linked pull request: https://example.test/pr/1"},
    ]
    found = await build_jira_tracker_adapter(_FakeJiraConnector(records=comments)).find_ticket_link(
        "PROJ-1",
        "https://example.test/pr/1",
    )
    assert found is not None
    assert found["comment_id"] == "c-1"
    none_found = await build_jira_tracker_adapter(_FakeJiraConnector(records=[])).find_ticket_link(
        "PROJ-1",
        "https://example.test/pr/1",
    )
    assert none_found is None


async def test_jira_adapter_uses_the_canonical_ticket_tracker_comment_marker() -> None:
    marker = TicketTrackerBase.COMMENT_PREFIX
    connector = _FakeJiraConnector()
    adapter = build_jira_tracker_adapter(connector)
    await adapter.write_ticket("PROJ-1", comment=f"{marker}Already prefixed")
    assert connector.writes[0].data["body"] == f"{marker}Already prefixed"
    await adapter.link_ticket("PROJ-1", "https://example.test/pr/2")
    assert connector.writes[1].data["body"] == f"{marker}Linked pull request: https://example.test/pr/2"
    link_body = connector.writes[1].data["body"]
    found = await build_jira_tracker_adapter(_FakeJiraConnector(records=[{"id": "c-7", "body": link_body}])).find_ticket_link(
        "PROJ-1",
        "https://example.test/pr/2",
    )
    assert found is not None
    assert found["comment_id"] == "c-7"


async def test_jira_find_ticket_link_paginates_all_comment_pages() -> None:
    link_url = "https://example.test/pr/7"
    link_body = f"{TicketTrackerBase.COMMENT_PREFIX}Linked pull request: {link_url}"
    paged = _PagedJiraConnector(
        {
            None: ConnectorResult(records=[{"id": "c-1", "body": "first"}], next_cursor="50", total=120),
            "50": ConnectorResult(records=[{"id": "c-2", "body": "second"}], next_cursor="100", total=120),
            "100": ConnectorResult(records=[{"id": "c-3", "body": link_body}], next_cursor=None, total=120),
        },
    )
    found = await build_jira_tracker_adapter(paged).find_ticket_link("PROJ-1", link_url)
    assert found is not None
    assert found["comment_id"] == "c-3"
    assert [query.cursor for query in paged.queries] == [None, "50", "100"]
    assert [query.filters for query in paged.queries] == [{"issue_key": "PROJ-1"}] * 3

    exhausted = _PagedJiraConnector(
        {
            None: ConnectorResult(records=[], next_cursor="50"),
            "50": ConnectorResult(records=[], next_cursor=None),
        },
    )
    assert await build_jira_tracker_adapter(exhausted).find_ticket_link("PROJ-1", link_url) is None
    assert [query.cursor for query in exhausted.queries] == [None, "50"]

    stalled = _PagedJiraConnector(
        {
            None: ConnectorResult(records=[], next_cursor="50"),
            "50": ConnectorResult(records=[], next_cursor="50"),
        },
    )
    with pytest.raises(TrackerAdapterError) as stalled_error:
        await build_jira_tracker_adapter(stalled).find_ticket_link("PROJ-1", link_url)
    assert stalled_error.value.error_code == "tracker.pagination_stalled"


async def test_jira_adapter_input_and_unbound_refusals_are_named() -> None:
    adapter = build_jira_tracker_adapter(_FakeJiraConnector())
    with pytest.raises(TrackerInputError):
        await adapter.read_ticket(" ")
    with pytest.raises(TrackerInputError):
        await adapter.write_ticket("")
    with pytest.raises(TrackerInputError):
        await adapter.write_ticket("PROJ-1")
    with pytest.raises(TrackerInputError):
        await adapter.write_ticket("PROJ-1", status=" ")
    with pytest.raises(TrackerInputError):
        await adapter.write_ticket("PROJ-1", comment=" ")
    with pytest.raises(TrackerInputError):
        await adapter.link_ticket("", "https://example.test/pr/1")
    with pytest.raises(TrackerInputError):
        await adapter.link_ticket("PROJ-1", " ")
    with pytest.raises(TrackerInputError):
        await adapter.find_ticket_link(" ", "https://example.test/pr/1")
    with pytest.raises(TrackerInputError):
        await adapter.find_ticket_link("PROJ-1", " ")
    unbound = build_jira_tracker_adapter(None)
    with pytest.raises(TrackerConnectorUnboundError):
        await unbound.read_ticket("PROJ-1")
    with pytest.raises(TrackerConnectorUnboundError):
        await unbound.write_ticket("PROJ-1", comment="Note")
    with pytest.raises(TrackerConnectorUnboundError):
        await unbound.link_ticket("PROJ-1", "https://example.test/pr/1")
    with pytest.raises(TrackerConnectorUnboundError):
        await unbound.find_ticket_link("PROJ-1", "https://example.test/pr/1")


@pytest.mark.parametrize(
    ("error", "expected_code"),
    [
        (TimeoutError("slow"), "tracker.operation_timeout"),
        (ConnectionError("down"), "tracker.unavailable_mediator"),
        (RuntimeError("boom"), "tracker.adapter_exception"),
    ],
)
async def test_jira_adapter_wraps_connector_errors_in_named_codes(error: BaseException, expected_code: str) -> None:
    adapter = build_jira_tracker_adapter(_FakeJiraConnector(query_error=error))
    with pytest.raises(TrackerAdapterError) as exc_info:
        await adapter.read_ticket("PROJ-1")
    assert exc_info.value.error_code == expected_code


def test_gitlab_adapter_manifest_probe_and_configuration_identity() -> None:
    connector = _FakeGitLabConnector()
    adapter = build_gitlab_source_host_adapter(connector)
    manifest = adapter.manifest()
    probe = adapter.probe()
    assert isinstance(adapter, GitLabSourceHostAdapter)
    assert manifest.adapter.identifier == GITLAB_SOURCE_HOST_BINDING
    assert manifest.adapter.digest == named_binding_adapter_digest(Port.SOURCE_HOST, GITLAB_SOURCE_HOST_BINDING)
    expected_capabilities = frozenset(
        {
            CAPABILITY_BRANCH_CREATE,
            CAPABILITY_COMMIT_CREATE,
            CAPABILITY_PULL_REQUEST_CREATE,
            CAPABILITY_PULL_REQUEST_READ,
            CAPABILITY_REPO_READ,
            CAPABILITY_REPO_WRITE,
        },
    )
    assert manifest.supported_capabilities == expected_capabilities
    assert probe.succeeded is True
    assert probe.observed_capabilities == expected_capabilities
    assert adapter.adapter_identity == GITLAB_SOURCE_HOST_BINDING


def test_gitlab_probe_refuses_unbound_wrong_type_raising_and_acl_restricted_connectors() -> None:
    unbound = probe_gitlab_source_host_connector(None, SOURCE_HOST_REQUIRED_CAPABILITIES)
    assert unbound.succeeded is False
    assert not unbound.observed_capabilities
    assert "GitLab source-host connector" in unbound.detail
    wrong_type = probe_gitlab_source_host_connector(_WrongTypeConnector(), SOURCE_HOST_REQUIRED_CAPABILITIES)
    assert wrong_type.succeeded is False
    raising = probe_gitlab_source_host_connector(_RaisingTypeConnector(), SOURCE_HOST_REQUIRED_CAPABILITIES)
    assert raising.succeeded is False
    assert "RuntimeError: connector type unavailable" in raising.detail
    read_only = build_gitlab_source_host_adapter(_FakeGitLabConnector(), allowed_operations=["read"])
    assert read_only.probe().observed_capabilities == frozenset({CAPABILITY_PULL_REQUEST_READ, CAPABILITY_REPO_READ})


async def test_gitlab_adapter_reads_repository_pull_request_branch_and_detects_absence() -> None:
    connector = _FakeGitLabConnector(records=[{"id": 1, "path_with_namespace": "group/project"}])
    adapter = build_gitlab_source_host_adapter(connector)
    project = await adapter.read_repository("group/project")
    assert project["path_with_namespace"] == "group/project"
    assert connector.queries[0].resource == "project"
    assert connector.queries[0].filters == {"project": "group/project"}
    file_connector = _FakeGitLabConnector(records=[{"file_path": "README.md", "content": "hello"}])
    file_read = await build_gitlab_source_host_adapter(file_connector).read_repository(
        "group/project",
        path="README.md",
        ref="main",
    )
    assert file_read["content"] == "hello"
    assert file_connector.queries[0].resource == "file"
    mr_connector = _FakeGitLabConnector(records=[{"iid": 12, "source_branch": "feature/test", "target_branch": "main"}])
    merge_request = await build_gitlab_source_host_adapter(mr_connector).read_pull_request("group/project", "12")
    assert merge_request["iid"] == 12
    branch_connector = _FakeGitLabConnector(records=[{"name": "feature/test"}])
    branch = await build_gitlab_source_host_adapter(branch_connector).read_branch("group/project", "feature/test")
    assert branch == {"name": "feature/test"}
    missing_branch_connector = _ResourceScriptedGitLabConnector(
        branch_outcome=ValueError("GitLab API HTTP 404: 404 Branch Not Found"),
    )
    missing_branch = build_gitlab_source_host_adapter(missing_branch_connector)
    assert await missing_branch.read_branch("group/project", "feature/test") is None
    assert [query.resource for query in missing_branch_connector.queries] == ["branch", "project"]
    failed_branch = build_gitlab_source_host_adapter(_FakeGitLabConnector(query_error=ValueError("GitLab API HTTP 500: bad")))
    with pytest.raises(SourceHostAdapterError) as branch_error:
        await failed_branch.read_branch("group/project", "feature/test")
    assert branch_error.value.error_code == "source_host.adapter_exception"
    empty_branch = build_gitlab_source_host_adapter(_FakeGitLabConnector(records=[]))
    assert await empty_branch.read_branch("group/project", "feature/test") is None


async def test_gitlab_read_branch_verifies_project_access_and_fails_closed() -> None:
    project_missing = _ResourceScriptedGitLabConnector(
        branch_outcome=ValueError("GitLab API HTTP 404: 404 Branch Not Found"),
        project_outcome=ValueError("GitLab API HTTP 404: 404 Project Not Found"),
    )
    with pytest.raises(SourceHostAdapterError) as missing_error:
        await build_gitlab_source_host_adapter(project_missing).read_branch("group/project", "feature/test")
    assert missing_error.value.error_code == "source_host.adapter_exception"
    assert "404 Project Not Found" in str(missing_error.value)
    assert [query.resource for query in project_missing.queries] == ["branch", "project"]

    project_unauthorised = _ResourceScriptedGitLabConnector(
        branch_outcome=ValueError("GitLab API HTTP 404: 404 Branch Not Found"),
        project_outcome=ValueError("GitLab API HTTP 401: Invalid token"),
    )
    with pytest.raises(SourceHostAdapterError) as unauthorised_error:
        await build_gitlab_source_host_adapter(project_unauthorised).read_branch("group/project", "feature/test")
    assert unauthorised_error.value.error_code == "source_host.adapter_exception"
    assert "HTTP 401" in str(unauthorised_error.value)
    assert [query.resource for query in project_unauthorised.queries] == ["branch", "project"]

    non_404_body = _ResourceScriptedGitLabConnector(
        branch_outcome=ValueError("GitLab API HTTP 500: upstream replied HTTP 404"),
    )
    with pytest.raises(SourceHostAdapterError) as body_error:
        await build_gitlab_source_host_adapter(non_404_body).read_branch("group/project", "feature/test")
    assert body_error.value.error_code == "source_host.adapter_exception"
    assert [query.resource for query in non_404_body.queries] == ["branch"]


async def test_gitlab_adapter_finds_pull_request_and_reports_empty_records() -> None:
    records = [
        "not-a-mapping",
        {"iid": 13, "source_branch": "other", "target_branch": "main"},
        {"iid": 12, "source_branch": "feature/test", "target_branch": "main"},
    ]
    connector = _FakeGitLabConnector(records=records)
    adapter = build_gitlab_source_host_adapter(connector)
    found = await adapter.find_pull_request("group/project", head="feature/test", base="main")
    assert found is not None
    assert found["iid"] == 12
    assert connector.queries[0].resource == "merge_requests"
    assert connector.queries[0].filters == {
        "project": "group/project",
        "state": "opened",
        "source_branch": "feature/test",
        "target_branch": "main",
    }
    none_found = await build_gitlab_source_host_adapter(_FakeGitLabConnector(records=[])).find_pull_request(
        "group/project",
        head="feature/test",
    )
    assert none_found is None
    for call in (
        lambda a: a.read_repository("group/project"),
        lambda a: a.read_repository("group/project", path="README.md"),
        lambda a: a.read_pull_request("group/project", 12),
    ):
        with pytest.raises(SourceHostAdapterError) as empty_error:
            await call(build_gitlab_source_host_adapter(_FakeGitLabConnector(records=[])))
        assert empty_error.value.error_code == "source_host.empty_result"
    non_mapping = build_gitlab_source_host_adapter(_FakeGitLabConnector(records=["plain"]))
    with pytest.raises(SourceHostAdapterError) as non_mapping_error:
        await non_mapping.read_repository("group/project")
    assert non_mapping_error.value.error_code == "source_host.empty_result"


async def test_gitlab_find_pull_request_paginates_and_matches_later_pages() -> None:
    match = {
        "id": 99,
        "iid": 21,
        "state": "opened",
        "source_branch": "feature/test",
        "target_branch": "main",
        "web_url": "https://gitlab.example.test/group/project/-/merge_requests/21",
    }
    paged = _PagedGitLabConnector(
        {
            None: ConnectorResult(
                records=[{"id": 1, "iid": 11, "source_branch": "other", "target_branch": "main"}],
                next_cursor="2",
            ),
            "2": ConnectorResult(records=[match], next_cursor="3"),
        },
    )
    adapter = build_gitlab_source_host_adapter(paged)
    found = await adapter.find_pull_request("group/project", head="feature/test", base="main")
    assert found is not None
    assert found["iid"] == 21
    assert found["number"] == 21
    assert found["html_url"] == match["web_url"]
    assert found["head"] == {"ref": "feature/test"}
    assert found["base"] == {"ref": "main"}
    assert [query.cursor for query in paged.queries] == [None, "2"]
    assert paged.queries[0].filters == {
        "project": "group/project",
        "state": "opened",
        "source_branch": "feature/test",
        "target_branch": "main",
    }

    exhausted = _PagedGitLabConnector(
        {
            None: ConnectorResult(records=[], next_cursor="2"),
            "2": ConnectorResult(records=[], next_cursor=None),
        },
    )
    assert (
        await build_gitlab_source_host_adapter(exhausted).find_pull_request(
            "group/project",
            head="feature/test",
            base="main",
        )
        is None
    )
    assert [query.cursor for query in exhausted.queries] == [None, "2"]

    stalled = _PagedGitLabConnector(
        {
            None: ConnectorResult(records=[], next_cursor="2"),
            "2": ConnectorResult(records=[], next_cursor="2"),
        },
    )
    with pytest.raises(SourceHostAdapterError) as stalled_error:
        await build_gitlab_source_host_adapter(stalled).find_pull_request(
            "group/project",
            head="feature/test",
            base="main",
        )
    assert stalled_error.value.error_code == "source_host.pagination_stalled"


async def test_gitlab_adapter_writes_branches_commits_files_and_merge_requests() -> None:
    connector = _FakeGitLabConnector(write_result={"ok": True})
    adapter = build_gitlab_source_host_adapter(connector)
    branch = await adapter.create_branch("group/project", "feature/test", from_ref="main")
    assert branch == {"ok": True}
    assert connector.writes[-1].resource == "branch"
    assert connector.writes[-1].data == {"project": "group/project", "branch": "feature/test", "ref": "main"}
    commit = await adapter.create_commit(
        "group/project",
        [{"action": "create", "path": "a.txt", "content": "a"}, {"action": "update", "file_path": "b.txt", "content": "b"}],
        ref="feature/test",
        message="Add files",
    )
    assert commit == {"ok": True}
    assert connector.writes[-1].resource == "commit"
    assert connector.writes[-1].data["actions"] == [
        {"action": "create", "file_path": "a.txt", "content": "a"},
        {"action": "update", "file_path": "b.txt", "content": "b"},
    ]
    written_file = await adapter.write_repository_file(
        "group/project",
        "a.txt",
        "content",
        message="Update file",
        sha="abc123",
    )
    assert written_file == {"ok": True}
    assert connector.writes[-1].resource == "file"
    assert connector.writes[-1].data["sha"] == "abc123"
    merge_request = await adapter.create_pull_request(
        "group/project",
        "Tracker bindings",
        head="feature/test",
        base="main",
        body="Adds bindings",
        draft=True,
    )
    assert merge_request == {"ok": True}
    assert connector.writes[-1].resource == "merge_request"
    assert connector.writes[-1].data["title"] == "Draft: Tracker bindings"
    assert connector.writes[-1].data["source_branch"] == "feature/test"
    assert connector.writes[-1].data["target_branch"] == "main"
    assert connector.writes[-1].data["description"] == "Adds bindings"
    plain = await adapter.create_pull_request("group/project", "Plain", head="feature/test", base="main")
    assert plain == {"ok": True}
    assert "description" not in connector.writes[-1].data
    no_path_commit = await adapter.create_commit(
        "group/project",
        [{"action": "delete", "file_path": "obsolete.txt"}],
    )
    assert no_path_commit == {"ok": True}
    assert connector.writes[-1].data["actions"] == [{"action": "delete", "file_path": "obsolete.txt"}]


async def test_gitlab_adapter_input_unbound_and_error_refusals_are_named() -> None:
    adapter = build_gitlab_source_host_adapter(_FakeGitLabConnector())
    with pytest.raises(SourceHostInputError):
        await adapter.read_repository(" ")
    with pytest.raises(SourceHostInputError):
        await adapter.read_repository("group/project", path=" ")
    with pytest.raises(SourceHostInputError):
        await adapter.read_pull_request("", 12)
    with pytest.raises(SourceHostInputError):
        await adapter.read_pull_request("group/project", " ")
    with pytest.raises(SourceHostInputError):
        await adapter.read_branch("", "main")
    with pytest.raises(SourceHostInputError):
        await adapter.read_branch("group/project", " ")
    with pytest.raises(SourceHostInputError):
        await adapter.find_pull_request("", head="feature/test")
    with pytest.raises(SourceHostInputError):
        await adapter.find_pull_request("group/project", head=" ")
    with pytest.raises(SourceHostInputError):
        await adapter.find_pull_request("group/project", head="feature/test", base=" ")
    with pytest.raises(SourceHostInputError):
        await adapter.write_repository_file("", "a.txt", "content")
    with pytest.raises(SourceHostInputError):
        await adapter.write_repository_file("group/project", " ", "content")
    with pytest.raises(SourceHostInputError):
        await adapter.create_branch("", "feature/test")
    with pytest.raises(SourceHostInputError):
        await adapter.create_branch("group/project", " ")
    with pytest.raises(SourceHostInputError):
        await adapter.create_commit("group/project", [])
    with pytest.raises(SourceHostInputError):
        await adapter.create_commit("group/project", ["not-a-mapping"])  # type: ignore[list-item]
    with pytest.raises(SourceHostInputError):
        await adapter.create_pull_request("", "Title", head="h", base="b")
    with pytest.raises(SourceHostInputError):
        await adapter.create_pull_request("group/project", " ", head="h", base="b")
    with pytest.raises(SourceHostInputError):
        await adapter.create_pull_request("group/project", "Title", head=" ", base="b")
    with pytest.raises(SourceHostInputError):
        await adapter.create_pull_request("group/project", "Title", head="h", base=" ")
    unbound = build_gitlab_source_host_adapter(None)
    with pytest.raises(SourceHostConnectorUnboundError):
        await unbound.read_repository("group/project")
    with pytest.raises(SourceHostConnectorUnboundError):
        await unbound.write_repository_file("group/project", "a.txt", "content")


@pytest.mark.parametrize(
    ("error", "expected_code"),
    [
        (TimeoutError("slow"), "source_host.operation_timeout"),
        (ConnectionError("down"), "source_host.unavailable_mediator"),
        (RuntimeError("boom"), "source_host.adapter_exception"),
    ],
)
async def test_gitlab_adapter_wraps_connector_errors_in_named_codes(error: BaseException, expected_code: str) -> None:
    adapter = build_gitlab_source_host_adapter(_FakeGitLabConnector(query_error=error))
    with pytest.raises(SourceHostAdapterError) as exc_info:
        await adapter.read_pull_request("group/project", 12)
    assert exc_info.value.error_code == expected_code


def test_composition_root_builds_and_registers_added_named_bindings() -> None:
    jira_connector = _FakeJiraConnector()
    gitlab_connector = _FakeGitLabConnector()
    jira_adapter = build_jira_tracker_adapter(jira_connector)
    gitlab_adapter = build_gitlab_source_host_adapter(gitlab_connector)
    assert isinstance(jira_adapter, JiraTrackerAdapter)
    assert jira_adapter.manifest() == tracker_capability_manifest(jira_connector, adapter_identifier=JIRA_TRACKER_BINDING)
    assert gitlab_adapter.manifest() == source_host_capability_manifest(gitlab_connector, adapter_identifier=GITLAB_SOURCE_HOST_BINDING)
    assert tracker_binding_manifest_payload(JIRA_TRACKER_BINDING) == named_binding_payload(Port.TRACKER, JIRA_TRACKER_BINDING)
    assert source_host_binding_manifest_payload(GITLAB_SOURCE_HOST_BINDING) == named_binding_payload(Port.SOURCE_HOST, GITLAB_SOURCE_HOST_BINDING)
    registry = ConformanceKitRegistry()
    with pytest.raises(AdapterRegistrationBlockedError):
        register_tracker_adapter(jira_connector, registry, adapter_identifier=JIRA_TRACKER_BINDING)
    with pytest.raises(AdapterRegistrationBlockedError):
        register_source_host_adapter(gitlab_connector, registry, adapter_identifier=GITLAB_SOURCE_HOST_BINDING)
    with pytest.raises(ReferenceBindingError):
        tracker_binding_manifest_payload("unknown-tracker")
    with pytest.raises(ReferenceBindingError):
        source_host_binding_manifest_payload("unknown-source-host")
    with pytest.raises(ReferenceBindingError):
        tracker_capability_manifest(jira_connector, adapter_identifier="unknown-tracker")
    with pytest.raises(ReferenceBindingError):
        source_host_capability_manifest(gitlab_connector, adapter_identifier="unknown-source-host")


def test_composition_root_selects_added_bindings_by_connector_type() -> None:
    jira = build_tracker_adapter_for_connector_type(" JIRA ")
    assert jira is not None
    assert jira.adapter_identity == JIRA_TRACKER_BINDING
    assert jira.probe().succeeded is True
    assert build_tracker_adapter_for_connector_type("gitlab") is None
    assert build_tracker_adapter_for_connector_type(" ") is None
    gitlab = build_source_host_adapter_for_connector_type("GitLab")
    assert gitlab is not None
    assert gitlab.adapter_identity == GITLAB_SOURCE_HOST_BINDING
    assert gitlab.probe().succeeded is True
    assert build_source_host_adapter_for_connector_type("linear") is None
    assert build_source_host_adapter_for_connector_type("") is None
    read_only_jira = build_tracker_adapter_for_connector_type("jira", {"allowed_operations": ["read"]})
    assert read_only_jira is None
    read_only_gitlab = build_source_host_adapter_for_connector_type("gitlab", {"allowed_operations": ["read"]})
    assert read_only_gitlab is None
    team_jira = build_tracker_adapter_for_connector_type("jira", {"visibility": "unexpected"})
    assert team_jira is not None
    assert team_jira._acl.visibility == "team"
    team_gitlab = build_source_host_adapter_for_connector_type("gitlab", {"visibility": " Team "})
    assert team_gitlab is not None
    assert team_gitlab._acl.visibility == "team"


def test_configured_binding_builders_select_added_bindings_and_respect_acl() -> None:
    jira = build_configured_tracker_binding("jira")
    assert jira is not None
    assert jira.manifest().adapter.identifier == JIRA_TRACKER_BINDING
    assert jira.probe().succeeded is True
    assert build_configured_tracker_binding("jira", {"allowed_operations": ["read"]}) is None
    assert build_configured_tracker_binding("gitlab") is None
    gitlab = build_configured_source_host_binding("Jira")
    assert gitlab is None, "a tracker connector type must not satisfy the source-host slot"
    gitlab = build_configured_source_host_binding("gitlab")
    assert gitlab is not None
    assert gitlab.manifest().adapter.identifier == GITLAB_SOURCE_HOST_BINDING
    assert gitlab.probe().succeeded is True
    assert build_configured_source_host_binding("gitlab", {"allowed_operations": ["read"]}) is None
    assert build_configured_source_host_binding("linear") is None


def test_api_binding_resolution_selects_added_configured_connectors() -> None:
    from farna.api.services.run_binding_resolution import resolve_configured_tracker_source_host_adapters

    surfaces = (
        {"connector_instance_id": "jira-1", "present": True, "status": "active", "connector_type_id": "jira"},
        {"connector_instance_id": "gitlab-1", "present": True, "status": "active", "connector_type_id": "gitlab"},
    )
    tracker, source_host = resolve_configured_tracker_source_host_adapters(surfaces)
    assert tracker is not None
    assert source_host is not None
    assert isinstance(tracker, JiraTrackerAdapter)
    assert isinstance(source_host, GitLabSourceHostAdapter)
    assert tracker.adapter_identity == JIRA_TRACKER_BINDING
    assert source_host.adapter_identity == GITLAB_SOURCE_HOST_BINDING
    assert tracker.probe().succeeded is True
    assert source_host.probe().succeeded is True


def test_named_binding_helpers_cover_rules_projection_and_reject_unknown_identifiers() -> None:
    assert named_binding_identifiers(Port.RULES_PROJECTION) == ("python-workspace-rules",)
    assert reference_adapter_identifier(Port.RULES_PROJECTION) == "python-workspace-rules"
    required, optional = reference_capability_declarations(Port.RULES_PROJECTION)
    assert required
    assert not optional
    assert named_binding_identifiers(Port.AGENT_RUNTIME) == ("local-process-runtime",)
    assert named_binding_identifiers(Port.MODEL_ENDPOINT) == (
        "loopback-http-model-endpoint",
        "direct-provider-endpoint",
        "external-gateway-endpoint",
    )
    assert reference_adapter_identifier(Port.AGENT_RUNTIME) == "local-process-runtime"
    assert reference_adapter_identifier(Port.MODEL_ENDPOINT) == "loopback-http-model-endpoint"
    with pytest.raises(ReferenceBindingError):
        named_binding_identifiers(Port.POLICY_DECISION)
    with pytest.raises(ReferenceBindingError):
        named_binding_degraded_modes(Port.TRACKER, "unknown-tracker")


def test_configured_binding_builders_reject_non_string_and_accept_configured_ids() -> None:
    assert build_configured_tracker_binding(None) is None  # type: ignore[arg-type]
    assert build_configured_source_host_binding(None) is None  # type: ignore[arg-type]
    from farna.binding_snapshot.mint import resolve_configured_slot_binding

    surfaces = ({"present": True, "status": "active", "connector_type_id": "jira"},)
    sentinel = object()
    assert resolve_configured_slot_binding(surfaces, connector_type_ids=["JIRA"], build_adapter=lambda _type, _surface: sentinel) is sentinel
    assert resolve_configured_slot_binding(surfaces, build_adapter=lambda _type, _surface: sentinel) is None
