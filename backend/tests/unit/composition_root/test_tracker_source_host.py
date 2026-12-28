"""Unit tests for the tracker and source-host adapters and composition root."""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any

import pytest

from farna.adapters.source_host import (
    SourceHostAdapter,
    SourceHostAdapterError,
    SourceHostConnectorUnboundError,
    SourceHostInputError,
)
from farna.adapters.tracker import (
    TrackerAdapter,
    TrackerAdapterError,
    TrackerConnectorUnboundError,
    TrackerInputError,
)
from farna.composition_root import (
    build_source_host_adapter,
    build_source_host_adapter_for_connector_type,
    build_tracker_adapter,
    build_tracker_adapter_for_connector_type,
    register_source_host_adapter,
    register_tracker_adapter,
    require_source_host_binding,
    require_tracker_binding,
    source_host_binding_manifest_payload,
    source_host_capability_manifest,
    tracker_binding_manifest_payload,
    tracker_capability_manifest,
)
from farna.connectors.github import GitHubConnector
from farna.connectors.linear import LinearConnector
from farna.core.capability_manifest import Port
from farna.core.conformance_kit import ConformanceKitRegistry
from farna.core.conformance_kit.errors import AdapterRegistrationBlockedError
from farna.ports import (
    DELTA_REASON_NOT_DECLARED,
    REFUSAL_MISSING_REQUIRED_CAPABILITY,
    REFUSAL_PROBE_FAILED,
    BindingRefusedError,
)
from farna.ports.source_host import (
    CAPABILITY_BRANCH_CREATE,
    CAPABILITY_COMMIT_CREATE,
    CAPABILITY_PULL_REQUEST_CREATE,
    CAPABILITY_PULL_REQUEST_READ,
    CAPABILITY_REPO_READ,
    CAPABILITY_REPO_WRITE,
)
from farna.ports.tracker import (
    CAPABILITY_TICKET_LINK,
    CAPABILITY_TICKET_READ,
    CAPABILITY_TICKET_WRITE,
    CAPABILITY_WORK_ITEM_LIST,
)
from farna.reference_bindings import (
    BETA_SOURCE_HOST_BINDING,
    BETA_TRACKER_BINDING,
    ReferenceBindingError,
    reference_adapter_digest,
    reference_adapter_identifier,
    reference_binding_payload,
    reference_capability_declarations,
    reference_degraded_modes,
)


class _FakeTrackerConnector:
    async def resolve(self, issue_ref: str) -> dict[str, Any]:
        return {"id": issue_ref, "identifier": issue_ref, "title": "Test", "status": "open", "assignee": "Dana"}

    async def update_status(self, issue_ref: str, status: str) -> dict[str, Any]:
        return {"issue_id": issue_ref, "status": status}

    async def comment(self, issue_ref: str, body: str) -> dict[str, Any]:
        return {"issue_id": issue_ref, "comment_id": "cm-1", "body": body}

    async def get_comments(self, issue_ref: str) -> list[dict[str, Any]]:
        del issue_ref
        return []

    async def list_tickets(self) -> list[dict[str, Any]]:
        return [{"id": "1"}, {"id": "2"}, {"id": "3"}]


class _GetTicketOnlyConnector:
    async def get_ticket(self, ticket_id: str) -> Any:
        return SimpleNamespace(
            id=ticket_id,
            title="Get ticket",
            status="open",
            assignee="Sam",
            url="https://example.test/t/1",
            updated_at="2026-12-21",
        )


class _EmptyConnector:
    pass


class _FaultingTrackerConnector:
    def __init__(self, exception_factory: Any) -> None:
        self._exception_factory = exception_factory

    async def resolve(self, issue_ref: str) -> dict[str, Any]:
        raise self._exception_factory()


class _FakeSourceHostConnector:
    def __init__(self, *, records: list[dict[str, Any]] | None = None, write_result: Any | None = None) -> None:
        self._records = records if records is not None else [{"id": 1, "name": "repo"}]
        self._write_result = write_result if write_result is not None else {"ok": True}
        self.calls: list[tuple[str, Any]] = []

    async def query(self, query: Any) -> Any:
        self.calls.append(("query", query))
        return SimpleNamespace(records=list(self._records), total=len(self._records))

    async def write(self, payload: Any) -> Any:
        self.calls.append(("write", payload))
        return self._write_result

    async def create_branch(self, repo: str, branch: str, *, from_ref: str = "main") -> dict[str, Any]:
        self.calls.append(("create_branch", (repo, branch, from_ref)))
        return {"ref": f"refs/heads/{branch}", "sha": "abc123"}

    async def get_repository(self, repo: str) -> dict[str, Any]:
        self.calls.append(("get_repository", repo))
        return {"full_name": repo, "default_branch": "main"}

    async def get_branch(self, repo: str, branch: str) -> dict[str, Any]:
        self.calls.append(("get_branch", (repo, branch)))
        return {"ref": f"refs/heads/{branch}"}

    async def _write_commit(self, payload: Any) -> dict[str, Any]:
        return await self.write(payload)

    async def _write_pr(self, payload: Any) -> dict[str, Any]:
        return await self.write(payload)

    async def _query_pull(self, query: Any) -> Any:
        return await self.query(query)

    async def _query_file(self, query: Any) -> Any:
        return await self.query(query)

    async def _write_file(self, payload: Any) -> dict[str, Any]:
        return await self.write(payload)


class _NoBranchMethodConnector(_FakeSourceHostConnector):
    create_branch = None  # type: ignore[assignment] - intentional missing-method stub


class _FaultingSourceHostConnector(_FakeSourceHostConnector):
    def __init__(self, exception_factory: Any) -> None:
        super().__init__()
        self._exception_factory = exception_factory

    async def query(self, query: Any) -> Any:
        raise self._exception_factory()


def test_tracker_adapter_manifest_and_probe_follow_the_bound_connector() -> None:
    adapter = build_tracker_adapter(_FakeTrackerConnector())
    manifest = adapter.manifest()
    probe = adapter.probe()
    assert adapter.adapter_identity == BETA_TRACKER_BINDING
    assert manifest.port is Port.TRACKER
    assert manifest.adapter.identifier == BETA_TRACKER_BINDING
    assert manifest.adapter.digest == reference_adapter_digest(Port.TRACKER)
    assert manifest.required_capabilities == (CAPABILITY_TICKET_LINK, CAPABILITY_TICKET_READ, CAPABILITY_TICKET_WRITE)
    assert probe.succeeded is True
    assert probe.observed_capabilities == frozenset(
        {CAPABILITY_TICKET_LINK, CAPABILITY_TICKET_READ, CAPABILITY_TICKET_WRITE},
    )


def test_tracker_adapter_probe_observes_optional_work_item_list_when_declared() -> None:
    adapter = TrackerAdapter(
        _FakeTrackerConnector(),
        optional_capabilities=(CAPABILITY_WORK_ITEM_LIST,),
    )
    manifest = adapter.manifest()
    probe = adapter.probe()
    assert CAPABILITY_WORK_ITEM_LIST in manifest.supported_capabilities
    assert CAPABILITY_WORK_ITEM_LIST in probe.observed_capabilities
    assert not manifest.degraded_modes


def test_tracker_adapter_probe_fails_closed_without_connector_or_methods() -> None:
    unbound = build_tracker_adapter(None)
    assert unbound.probe().succeeded is False
    assert "no tracker connector" in unbound.probe().detail
    empty = build_tracker_adapter(_EmptyConnector())
    probe = empty.probe()
    assert probe.succeeded is False
    assert not probe.observed_capabilities
    assert "no tracker capability method" in probe.detail


def test_tracker_adapter_probe_catches_raising_capability_check(monkeypatch: pytest.MonkeyPatch) -> None:
    def _explode(connector: Any, capability: str) -> bool:
        raise RuntimeError("tracker probe exploded")

    monkeypatch.setattr("farna.tracker_source_host_bindings._tracker_capability_available", _explode)
    adapter = build_tracker_adapter(_FakeTrackerConnector())
    probe = adapter.probe()
    assert probe.succeeded is False
    assert "RuntimeError: tracker probe exploded" in probe.detail


async def test_tracker_adapter_operations_delegate_to_the_bound_connector() -> None:
    connector = _FakeTrackerConnector()
    adapter = build_tracker_adapter(connector)
    fact = await adapter.read_ticket("FAR-1")
    assert fact["identifier"] == "FAR-1"
    written = await adapter.write_ticket("FAR-1", status="Done", comment="Finished")
    assert written["status_update"] == {"issue_id": "FAR-1", "status": "Done"}
    assert written["comment"]["body"] == "Finished"
    linked = await adapter.link_ticket("FAR-1", "https://example.test/pr/1")
    assert linked["pull_request_url"] == "https://example.test/pr/1"
    assert linked["comment_id"] == "cm-1"
    status_only = await adapter.write_ticket("FAR-1", status="In Progress")
    assert status_only == {"status_update": {"issue_id": "FAR-1", "status": "In Progress"}}
    comment_only = await adapter.write_ticket("FAR-1", comment="Note")
    assert comment_only["comment"]["body"] == "Note"


async def test_tracker_adapter_reads_get_ticket_connector_shape() -> None:
    adapter = build_tracker_adapter(_GetTicketOnlyConnector())
    fact = await adapter.read_ticket("FAR-2")
    assert fact["identifier"] == "FAR-2"
    assert fact["title"] == "Get ticket"
    assert fact["link"] == "https://example.test/t/1"


async def test_tracker_adapter_handles_non_mapping_comment_result_and_listing() -> None:
    class _ListConnector:
        async def comment(self, issue_ref: str, body: str) -> list[str]:
            return [issue_ref, body]

        async def list_tickets(self) -> list[dict[str, Any]]:
            return [{"id": "1"}, {"id": "2"}, {"id": "3"}]

    adapter = build_tracker_adapter(_ListConnector())
    linked = await adapter.link_ticket("FAR-1", "https://example.test/pr/1")
    assert linked["result"] == ["FAR-1", "Linked pull request: https://example.test/pr/1"]
    limited = await adapter.list_work_items(limit=2)
    assert limited == [{"id": "1"}, {"id": "2"}]


async def test_tracker_adapter_input_and_capability_refusals_are_named() -> None:
    adapter = build_tracker_adapter(_EmptyConnector())
    with pytest.raises(TrackerInputError):
        await adapter.read_ticket(" ")
    with pytest.raises(TrackerInputError):
        await adapter.write_ticket("")
    with pytest.raises(TrackerInputError):
        await adapter.write_ticket("FAR-1")
    with pytest.raises(TrackerInputError):
        await adapter.write_ticket("FAR-1", status=" ")
    with pytest.raises(TrackerInputError):
        await adapter.write_ticket("FAR-1", comment=" ")
    with pytest.raises(TrackerInputError):
        await adapter.link_ticket("", "https://example.test/pr/1")
    with pytest.raises(TrackerInputError):
        await adapter.link_ticket("FAR-1", " ")
    with pytest.raises(TrackerInputError):
        await adapter.list_work_items(0)
    with pytest.raises(TrackerAdapterError) as read_error:
        await adapter.read_ticket("FAR-1")
    assert read_error.value.error_code == "tracker.capability_unavailable"
    with pytest.raises(TrackerAdapterError) as write_error:
        await adapter.write_ticket("FAR-1", status="Done")
    assert write_error.value.error_code == "tracker.capability_unavailable"
    with pytest.raises(TrackerAdapterError) as comment_error:
        await adapter.write_ticket("FAR-1", comment="note")
    assert comment_error.value.error_code == "tracker.capability_unavailable"
    with pytest.raises(TrackerAdapterError) as link_error:
        await adapter.link_ticket("FAR-1", "https://example.test/pr/1")
    assert link_error.value.error_code == "tracker.capability_unavailable"
    with pytest.raises(TrackerAdapterError) as list_error:
        await adapter.list_work_items()
    assert list_error.value.error_code == "tracker.capability_unavailable"


async def test_tracker_adapter_operations_fail_closed_when_connector_is_unbound() -> None:
    adapter = build_tracker_adapter(None)
    with pytest.raises(TrackerConnectorUnboundError):
        await adapter.read_ticket("FAR-1")
    with pytest.raises(TrackerConnectorUnboundError):
        await adapter.write_ticket("FAR-1", status="Done")
    with pytest.raises(TrackerConnectorUnboundError):
        await adapter.link_ticket("FAR-1", "https://example.test/pr/1")
    with pytest.raises(TrackerConnectorUnboundError):
        await adapter.list_work_items()


@pytest.mark.parametrize(
    ("exception_factory", "expected_code"),
    [
        (lambda: TimeoutError("slow"), "tracker.operation_timeout"),
        (lambda: ConnectionError("down"), "tracker.unavailable_mediator"),
        (lambda: RuntimeError("boom"), "tracker.adapter_exception"),
    ],
)
async def test_tracker_adapter_wraps_connector_failures_in_named_errors(exception_factory: Any, expected_code: str) -> None:
    adapter = build_tracker_adapter(_FaultingTrackerConnector(exception_factory))
    with pytest.raises(TrackerAdapterError) as exc_info:
        await adapter.read_ticket("FAR-1")
    assert exc_info.value.error_code == expected_code


def test_tracker_adapter_propagates_its_own_operation_error() -> None:
    class _RaisingInputConnector:
        async def resolve(self, issue_ref: str) -> dict[str, Any]:
            raise TrackerInputError("injected input refusal")

    adapter = build_tracker_adapter(_RaisingInputConnector())

    async def _run() -> None:
        await adapter.read_ticket("FAR-1")

    with pytest.raises(TrackerInputError):
        asyncio_run(_run())


def asyncio_run(coro: Any) -> Any:
    import asyncio

    return asyncio.run(coro)


def test_source_host_adapter_manifest_and_probe_follow_the_bound_connector() -> None:
    adapter = build_source_host_adapter(_FakeSourceHostConnector())
    manifest = adapter.manifest()
    probe = adapter.probe()
    assert adapter.adapter_identity == BETA_SOURCE_HOST_BINDING
    assert manifest.port is Port.SOURCE_HOST
    assert manifest.adapter.identifier == BETA_SOURCE_HOST_BINDING
    assert manifest.adapter.digest == reference_adapter_digest(Port.SOURCE_HOST)
    assert manifest.supported_capabilities == frozenset(
        {
            CAPABILITY_BRANCH_CREATE,
            CAPABILITY_COMMIT_CREATE,
            CAPABILITY_PULL_REQUEST_CREATE,
            CAPABILITY_PULL_REQUEST_READ,
            CAPABILITY_REPO_READ,
            CAPABILITY_REPO_WRITE,
        },
    )
    assert probe.succeeded is True
    assert probe.observed_capabilities == manifest.supported_capabilities


def test_source_host_adapter_probe_fails_closed_without_connector_or_methods() -> None:
    unbound = build_source_host_adapter(None)
    assert unbound.probe().succeeded is False
    assert "no source-host connector" in unbound.probe().detail
    empty = build_source_host_adapter(_EmptyConnector())
    probe = empty.probe()
    assert probe.succeeded is False
    assert not probe.observed_capabilities
    assert "no source-host capability method" in probe.detail


def test_source_host_adapter_probe_catches_raising_capability_check(monkeypatch: pytest.MonkeyPatch) -> None:
    def _explode(connector: Any, capability: str) -> bool:
        raise RuntimeError("source-host probe exploded")

    monkeypatch.setattr("farna.tracker_source_host_bindings._source_host_capability_available", _explode)
    adapter = build_source_host_adapter(_FakeSourceHostConnector())
    probe = adapter.probe()
    assert probe.succeeded is False
    assert "RuntimeError: source-host probe exploded" in probe.detail


async def test_source_host_adapter_reads_repository_and_pull_requests() -> None:
    connector = _FakeSourceHostConnector(records=[{"name": "README.md", "path": "README.md"}])
    adapter = build_source_host_adapter(connector)
    repo_record = await adapter.read_repository("farnalabs/farna-control")
    assert repo_record["full_name"] == "farnalabs/farna-control"
    file_record = await adapter.read_repository("farnalabs/farna-control", path="README.md", ref="main")
    assert file_record["path"] == "README.md"
    pull = await adapter.read_pull_request("farnalabs/farna-control", 12)
    assert pull["name"] == "README.md"
    non_mapping = _FakeSourceHostConnector(records=["plain-record"])
    adapter = build_source_host_adapter(non_mapping)
    assert await adapter.read_repository("farnalabs/farna-control", path="README.md") == {"value": "plain-record"}

    class _NonMappingRepoConnector(_FakeSourceHostConnector):
        async def get_repository(self, repo: str) -> Any:
            return ["not", "a", "mapping"]

    with pytest.raises(SourceHostAdapterError) as repo_error:
        await build_source_host_adapter(_NonMappingRepoConnector()).read_repository("farnalabs/farna-control")
    assert repo_error.value.error_code == "source_host.empty_result"


async def test_source_host_adapter_write_operations_delegate_to_the_connector() -> None:
    connector = _FakeSourceHostConnector()
    adapter = build_source_host_adapter(connector)
    assert await adapter.write_repository_file("farnalabs/farna-control", "README.md", "content") == {"ok": True}
    with_sha = await adapter.write_repository_file("farnalabs/farna-control", "README.md", "content", sha="old-sha")
    assert with_sha == {"ok": True}
    branch = await adapter.create_branch("farnalabs/farna-control", "feature/test", from_ref="main")
    assert branch["ref"] == "refs/heads/feature/test"
    commit = await adapter.create_commit(
        "farnalabs/farna-control",
        [{"action": "create", "path": "a.txt", "content": "a"}],
    )
    assert commit == {"ok": True}
    pr = await adapter.create_pull_request(
        "farnalabs/farna-control",
        "Title",
        head="feature/test",
        base="main",
        body="Body",
        draft=False,
    )
    assert pr == {"ok": True}
    non_mapping_connector = _FakeSourceHostConnector(write_result=["raw"])
    non_mapping_adapter = build_source_host_adapter(non_mapping_connector)
    assert await non_mapping_adapter.create_commit("farnalabs/farna-control", [{"action": "create", "path": "a.txt", "content": "a"}]) == {"result": ["raw"]}
    assert await non_mapping_adapter.create_pull_request("farnalabs/farna-control", "Title", head="h", base="b") == {"result": ["raw"]}


async def test_source_host_adapter_refuses_empty_query_results() -> None:
    adapter = build_source_host_adapter(_FakeSourceHostConnector(records=[]))
    with pytest.raises(SourceHostAdapterError) as repo_error:
        await adapter.read_repository("farnalabs/farna-control", path="README.md")
    assert repo_error.value.error_code == "source_host.empty_result"
    with pytest.raises(SourceHostAdapterError) as pull_error:
        await adapter.read_pull_request("farnalabs/farna-control", 1)
    assert pull_error.value.error_code == "source_host.empty_result"


async def test_source_host_adapter_input_and_capability_refusals_are_named() -> None:
    adapter = build_source_host_adapter(_EmptyConnector())
    with pytest.raises(SourceHostInputError):
        await adapter.read_repository(" ")
    with pytest.raises(SourceHostInputError):
        await adapter.read_repository("farnalabs/farna-control", path=" ")
    with pytest.raises(SourceHostInputError):
        await adapter.read_pull_request("", 1)
    with pytest.raises(SourceHostInputError):
        await adapter.read_pull_request("farnalabs/farna-control", " ")
    with pytest.raises(SourceHostInputError):
        await adapter.write_repository_file("", "a.txt", "content")
    with pytest.raises(SourceHostInputError):
        await adapter.write_repository_file("farnalabs/farna-control", "", "content")
    with pytest.raises(SourceHostInputError):
        await adapter.create_branch("", "feature/test")
    with pytest.raises(SourceHostInputError):
        await adapter.create_branch("farnalabs/farna-control", " ")
    with pytest.raises(SourceHostInputError):
        await adapter.create_commit("farnalabs/farna-control", [])
    with pytest.raises(SourceHostInputError):
        await adapter.create_pull_request("", "Title", head="h", base="b")
    with pytest.raises(SourceHostInputError):
        await adapter.create_pull_request("farnalabs/farna-control", " ", head="h", base="b")
    with pytest.raises(SourceHostInputError):
        await adapter.create_pull_request("farnalabs/farna-control", "Title", head=" ", base="b")
    with pytest.raises(SourceHostInputError):
        await adapter.create_pull_request("farnalabs/farna-control", "Title", head="h", base=" ")
    with pytest.raises(SourceHostAdapterError) as branch_error:
        await adapter.create_branch("farnalabs/farna-control", "feature/test")
    assert branch_error.value.error_code == "source_host.capability_unavailable"
    with pytest.raises(SourceHostAdapterError) as repo_error:
        await adapter.read_repository("farnalabs/farna-control")
    assert repo_error.value.error_code == "source_host.capability_unavailable"


async def test_source_host_adapter_operations_fail_closed_when_connector_is_unbound() -> None:
    adapter = build_source_host_adapter(None)
    with pytest.raises(SourceHostConnectorUnboundError):
        await adapter.read_repository("farnalabs/farna-control")
    with pytest.raises(SourceHostConnectorUnboundError):
        await adapter.read_pull_request("farnalabs/farna-control", 1)
    with pytest.raises(SourceHostConnectorUnboundError):
        await adapter.write_repository_file("farnalabs/farna-control", "a.txt", "content")
    with pytest.raises(SourceHostConnectorUnboundError):
        await adapter.create_branch("farnalabs/farna-control", "feature/test")
    with pytest.raises(SourceHostConnectorUnboundError):
        await adapter.create_commit("farnalabs/farna-control", [{"action": "create", "path": "a.txt", "content": "a"}])
    with pytest.raises(SourceHostConnectorUnboundError):
        await adapter.create_pull_request("farnalabs/farna-control", "Title", head="h", base="b")


async def test_source_host_adapter_refuses_connector_without_create_branch() -> None:
    adapter = build_source_host_adapter(_NoBranchMethodConnector())
    with pytest.raises(SourceHostAdapterError) as exc_info:
        await adapter.create_branch("farnalabs/farna-control", "feature/test")
    assert exc_info.value.error_code == "source_host.capability_unavailable"


@pytest.mark.parametrize(
    ("exception_factory", "expected_code"),
    [
        (lambda: TimeoutError("slow"), "source_host.operation_timeout"),
        (lambda: ConnectionError("down"), "source_host.unavailable_mediator"),
        (lambda: RuntimeError("boom"), "source_host.adapter_exception"),
    ],
)
async def test_source_host_adapter_wraps_connector_failures_in_named_errors(exception_factory: Any, expected_code: str) -> None:
    adapter = build_source_host_adapter(_FaultingSourceHostConnector(exception_factory))
    with pytest.raises(SourceHostAdapterError) as exc_info:
        await adapter.read_pull_request("farnalabs/farna-control", 1)
    assert exc_info.value.error_code == expected_code


def test_configured_binding_builders_resolve_only_matching_connector_types() -> None:
    from farna.tracker_source_host_bindings import build_configured_source_host_binding, build_configured_tracker_binding

    tracker = build_configured_tracker_binding("linear")
    assert tracker is not None
    assert tracker.manifest().adapter.identifier == BETA_TRACKER_BINDING
    assert tracker.probe().succeeded is True
    assert build_configured_tracker_binding("github") is None
    assert build_configured_tracker_binding(" ") is None
    source_host = build_configured_source_host_binding("github")
    assert source_host is not None
    assert source_host.manifest().adapter.identifier == BETA_SOURCE_HOST_BINDING
    assert source_host.probe().succeeded is True
    assert build_configured_source_host_binding("linear") is None
    assert build_configured_source_host_binding("") is None


def test_api_binding_resolution_uses_composition_root_adapters() -> None:
    from farna.api.services.run_binding_resolution import resolve_configured_tracker_source_host_adapters

    surfaces = (
        {"connector_instance_id": "linear-1", "present": True, "status": "active", "connector_type_id": "linear"},
        {"connector_instance_id": "github-1", "present": True, "status": "active", "connector_type_id": "github"},
    )
    tracker, source_host = resolve_configured_tracker_source_host_adapters(surfaces)
    assert tracker is not None
    assert source_host is not None
    assert isinstance(tracker, TrackerAdapter)
    assert isinstance(source_host, SourceHostAdapter)
    assert tracker.adapter_identity == BETA_TRACKER_BINDING
    assert source_host.adapter_identity == BETA_SOURCE_HOST_BINDING
    assert tracker.probe().succeeded is True
    assert source_host.probe().succeeded is True
    assert resolve_configured_tracker_source_host_adapters(()) == (None, None)


def test_composition_root_builds_adapters_for_configured_connector_types_only() -> None:
    tracker = build_tracker_adapter_for_connector_type("linear")
    assert tracker is not None
    assert tracker.adapter_identity == BETA_TRACKER_BINDING
    assert tracker.probe().succeeded is True
    assert build_tracker_adapter_for_connector_type("github") is None
    assert build_tracker_adapter_for_connector_type(" ") is None
    source_host = build_source_host_adapter_for_connector_type("github")
    assert source_host is not None
    assert source_host.adapter_identity == BETA_SOURCE_HOST_BINDING
    assert source_host.probe().succeeded is True
    assert build_source_host_adapter_for_connector_type("linear") is None
    assert build_source_host_adapter_for_connector_type("") is None


def test_connector_type_adapters_normalize_and_fail_closed_on_visibility() -> None:
    tracker_unexpected = build_tracker_adapter_for_connector_type("linear", {"visibility": "unexpected"})
    assert tracker_unexpected is not None
    assert tracker_unexpected._acl.visibility == "team"
    source_host_unexpected = build_source_host_adapter_for_connector_type("github", {"visibility": "unexpected"})
    assert source_host_unexpected is not None
    assert source_host_unexpected._acl.visibility == "team"
    tracker_team = build_tracker_adapter_for_connector_type("linear", {"visibility": " Team "})
    assert tracker_team is not None
    assert tracker_team._acl.visibility == "team"
    source_host_org = build_source_host_adapter_for_connector_type("github", {"visibility": " ORG "})
    assert source_host_org is not None
    assert source_host_org._acl.visibility == "org"


def test_configured_surface_acl_limits_probe_and_gates_adapter_operations() -> None:
    from farna.connectors.base import ConnectorPermissionError

    assert build_tracker_adapter_for_connector_type("linear", {"allowed_operations": ["read"], "visibility": "org"}) is None
    assert build_source_host_adapter_for_connector_type("github", {"allowed_operations": ["read"], "visibility": "org"}) is None
    from farna.tracker_source_host_bindings import connector_acl_for_surface, probe_tracker_connector

    acl = connector_acl_for_surface("linear", {"allowed_operations": ["read"], "visibility": "unexpected"})
    assert acl.visibility == "team"
    unrestricted_probe = probe_tracker_connector(_FakeTrackerConnector(), {"ticket.link", "ticket.read", "ticket.write"})
    assert unrestricted_probe.succeeded is True
    read_only_tracker = build_tracker_adapter(_FakeTrackerConnector(), allowed_operations=["read"])
    assert read_only_tracker.probe().observed_capabilities == frozenset({CAPABILITY_TICKET_READ})
    with pytest.raises(ConnectorPermissionError):
        asyncio_run(read_only_tracker.write_ticket("FAR-1", status="Done"))
    read_only_source_host = build_source_host_adapter(_FakeSourceHostConnector(), allowed_operations=["read"])
    assert read_only_source_host.probe().observed_capabilities == frozenset({CAPABILITY_PULL_REQUEST_READ, CAPABILITY_REPO_READ})
    with pytest.raises(ConnectorPermissionError):
        asyncio_run(read_only_source_host.create_branch("farnalabs/farna-control", "feature/test"))
    with pytest.raises(BindingRefusedError) as exc_info:
        require_source_host_binding(read_only_source_host)
    assert exc_info.value.code == REFUSAL_MISSING_REQUIRED_CAPABILITY


def test_restricted_connector_adapter_fails_closed_at_minted_binding() -> None:
    from farna.tracker_source_host_bindings import build_configured_source_host_binding, build_configured_tracker_binding

    assert build_configured_tracker_binding("linear", {"allowed_operations": ["read"], "visibility": "org"}) is None
    assert build_configured_source_host_binding("github", {"allowed_operations": ["read"], "visibility": "org"}) is None
    from farna.binding_snapshot import build_slot_snapshots

    restricted = build_tracker_adapter(_FakeTrackerConnector(), allowed_operations=["read"])
    assert restricted.probe().observed_capabilities == frozenset({CAPABILITY_TICKET_READ})
    with pytest.raises(BindingRefusedError) as exc_info:
        build_slot_snapshots(tracker_binding=restricted)
    assert exc_info.value.code == REFUSAL_MISSING_REQUIRED_CAPABILITY


def test_composition_root_builds_and_registers_both_reference_bindings() -> None:
    tracker_connector = _FakeTrackerConnector()
    source_host_connector = _FakeSourceHostConnector()
    tracker_adapter = build_tracker_adapter(tracker_connector)
    source_host_adapter = build_source_host_adapter(source_host_connector)
    assert tracker_adapter.manifest() == tracker_capability_manifest(tracker_connector)
    assert source_host_adapter.manifest() == source_host_capability_manifest(source_host_connector)
    assert tracker_binding_manifest_payload() == reference_binding_payload(Port.TRACKER)
    assert source_host_binding_manifest_payload() == reference_binding_payload(Port.SOURCE_HOST)
    registry = ConformanceKitRegistry()
    with pytest.raises(AdapterRegistrationBlockedError):
        register_tracker_adapter(tracker_connector, registry)
    with pytest.raises(AdapterRegistrationBlockedError):
        register_source_host_adapter(source_host_connector, registry)


def test_composition_root_requires_eligible_bindings_and_records_optional_deltas() -> None:
    tracker_decision = require_tracker_binding(_FakeTrackerConnector())
    assert tracker_decision.eligible is True
    assert tracker_decision.refusal_code is None
    assert {delta.capability for delta in tracker_decision.capability_deltas} == {CAPABILITY_WORK_ITEM_LIST}
    declared_mode = reference_degraded_modes(Port.TRACKER)[0]
    assert tracker_decision.capability_deltas[0].reason == declared_mode["reason"]
    assert tracker_decision.capability_deltas[0].effect == declared_mode["effect"]
    source_adapter = SourceHostAdapter(_FakeSourceHostConnector(), optional_capabilities=())
    source_decision = require_source_host_binding(source_adapter)
    assert source_decision.eligible is True
    assert source_decision.refusal_code is None
    assert {delta.capability for delta in source_decision.capability_deltas} == {CAPABILITY_REPO_WRITE}
    assert source_decision.capability_deltas[0].reason == DELTA_REASON_NOT_DECLARED


def test_composition_root_fails_closed_with_named_errors_for_unbindable_bindings() -> None:
    with pytest.raises(BindingRefusedError) as tracker_error:
        require_tracker_binding(None)
    assert tracker_error.value.code == REFUSAL_PROBE_FAILED
    assert tracker_error.value.adapter_identity == BETA_TRACKER_BINDING
    with pytest.raises(BindingRefusedError) as source_error:
        require_source_host_binding(None)
    assert source_error.value.code == REFUSAL_PROBE_FAILED
    assert source_error.value.adapter_identity == BETA_SOURCE_HOST_BINDING
    global_tracker_connector = LinearConnector(token="lin_unit_key")
    fake_github_connector = GitHubConnector(token="ghp_unit_key")
    assert require_tracker_binding(global_tracker_connector).eligible is True
    assert require_source_host_binding(fake_github_connector).eligible is True
    with pytest.raises(BindingRefusedError) as missing_required:
        require_tracker_binding(_FakeTrackerConnector(), required_capabilities=(CAPABILITY_TICKET_LINK, CAPABILITY_WORK_ITEM_LIST))
    assert missing_required.value.code == REFUSAL_MISSING_REQUIRED_CAPABILITY
    assert missing_required.value.decision.missing_required == (CAPABILITY_WORK_ITEM_LIST,)


def test_reference_binding_helpers_reject_ports_without_a_named_binding() -> None:
    assert reference_adapter_identifier(Port.AGENT_RUNTIME) == "local-process-runtime"
    assert reference_capability_declarations(Port.AGENT_RUNTIME)[0]
    assert reference_binding_payload(Port.MODEL_ENDPOINT)["adapter"]["identifier"] == "loopback-http-model-endpoint"
    with pytest.raises(ReferenceBindingError):
        reference_adapter_identifier(Port.POLICY_DECISION)
    with pytest.raises(ReferenceBindingError):
        reference_capability_declarations(Port.POLICY_ENFORCEMENT)
    with pytest.raises(ReferenceBindingError):
        reference_binding_payload(Port.POLICY_DECISION)


def test_tracker_probe_does_not_claim_capabilities_the_adapter_does_not_use() -> None:
    class _UnrelatedMethodConnector:
        async def query(self, issue_ref: str) -> dict[str, Any]:
            return {"id": issue_ref}

        async def write(self, issue_ref: str) -> dict[str, Any]:
            return {"id": issue_ref}

        async def create_ticket(self, issue_ref: str) -> dict[str, Any]:
            return {"id": issue_ref}

        async def link_ticket(self, issue_ref: str) -> dict[str, Any]:
            return {"id": issue_ref}

    probe = build_tracker_adapter(_UnrelatedMethodConnector()).probe()
    assert probe.succeeded is False
    assert not probe.observed_capabilities


def test_tracker_probe_refuses_connector_without_comment_capability() -> None:
    class _ReadOnlyConnector:
        async def get_ticket(self, ticket_id: str) -> Any:
            return SimpleNamespace(id=ticket_id, title="Read", status="open", assignee=None, url=None, updated_at=None)

    probe = build_tracker_adapter(_ReadOnlyConnector()).probe()
    assert probe.observed_capabilities == frozenset({CAPABILITY_TICKET_READ})


def test_tracker_binding_refuses_github_ticket_tracker_missing_required_write_and_link() -> None:
    from farna.connectors.ticket_tracker.github import GitHubTicketTracker

    connector = GitHubTicketTracker(config={"repo": "owner/repo"}, creds={"token": "ghp_unit_key"})
    probe = build_tracker_adapter(connector).probe()
    assert CAPABILITY_TICKET_READ in probe.observed_capabilities
    assert CAPABILITY_TICKET_WRITE not in probe.observed_capabilities
    assert CAPABILITY_TICKET_LINK not in probe.observed_capabilities
    with pytest.raises(BindingRefusedError) as exc_info:
        require_tracker_binding(connector)
    assert exc_info.value.code == REFUSAL_MISSING_REQUIRED_CAPABILITY


def test_composition_root_default_digest_tracks_the_requested_adapter_version() -> None:
    version_two = build_tracker_adapter(_FakeTrackerConnector(), adapter_version="2")
    direct = TrackerAdapter(_FakeTrackerConnector(), adapter_version="2")
    assert version_two.manifest().adapter.version == "2"
    assert version_two.manifest().adapter.digest == direct.manifest().adapter.digest
    source_version_two = build_source_host_adapter(_FakeSourceHostConnector(), adapter_version="2")
    source_direct = SourceHostAdapter(_FakeSourceHostConnector(), adapter_version="2")
    assert source_version_two.manifest().adapter.digest == source_direct.manifest().adapter.digest


def test_tracker_probe_ignores_non_callable_comment_attribute() -> None:
    class _NullCommentConnector:
        comment = None

        async def resolve(self, issue_ref: str) -> dict[str, Any]:
            return {"id": issue_ref}

    probe = build_tracker_adapter(_NullCommentConnector()).probe()
    assert probe.observed_capabilities == frozenset({CAPABILITY_TICKET_READ})
    with pytest.raises(BindingRefusedError) as exc_info:
        require_tracker_binding(_NullCommentConnector())
    assert exc_info.value.code == REFUSAL_MISSING_REQUIRED_CAPABILITY


def test_source_host_probe_ignores_non_callable_create_branch_and_private_only_handlers() -> None:
    class _PrivateOnlyConnector:
        create_branch = None

        async def _write_commit(self, payload: Any) -> dict[str, Any]:
            return {"ok": True}

        async def _write_pr(self, payload: Any) -> dict[str, Any]:
            return {"ok": True}

        async def _query_pull(self, query: Any) -> Any:
            return SimpleNamespace(records=[])

        async def _query_file(self, query: Any) -> Any:
            return SimpleNamespace(records=[])

        async def _write_file(self, payload: Any) -> dict[str, Any]:
            return {"ok": True}

    probe = build_source_host_adapter(_PrivateOnlyConnector()).probe()
    assert probe.succeeded is False
    assert not probe.observed_capabilities
    with pytest.raises(BindingRefusedError) as exc_info:
        require_source_host_binding(_PrivateOnlyConnector())
    assert exc_info.value.code == REFUSAL_PROBE_FAILED


async def test_source_host_adapter_reads_a_branch_or_reports_absence() -> None:
    class _BranchConnector(_FakeSourceHostConnector):
        def __init__(self, result: Any) -> None:
            super().__init__()
            self._branch_result = result

        async def get_branch(self, repo: str, branch: str) -> Any:
            self.calls.append(("get_branch", (repo, branch)))
            return self._branch_result

    found = await build_source_host_adapter(_BranchConnector({"ref": "refs/heads/main"})).read_branch("farnalabs/farna-control", "main")
    assert found == {"ref": "refs/heads/main"}
    assert await build_source_host_adapter(_BranchConnector(None)).read_branch("farnalabs/farna-control", "missing") is None
    with pytest.raises(SourceHostAdapterError) as malformed:
        await build_source_host_adapter(_BranchConnector(["not-a-mapping"])).read_branch("farnalabs/farna-control", "main")
    assert malformed.value.error_code == "source_host.empty_result"
    with pytest.raises(SourceHostAdapterError) as missing_method:
        await build_source_host_adapter(_EmptyConnector()).read_branch("farnalabs/farna-control", "main")
    assert missing_method.value.error_code == "source_host.capability_unavailable"
    with pytest.raises(SourceHostInputError):
        await build_source_host_adapter(_BranchConnector({"ref": "x"})).read_branch("", "main")
    with pytest.raises(SourceHostInputError):
        await build_source_host_adapter(_BranchConnector({"ref": "x"})).read_branch("farnalabs/farna-control", " ")


async def test_source_host_adapter_finds_an_open_pull_request_by_head_and_base() -> None:
    records = [
        "not-a-mapping",
        {"head": "not-a-mapping", "base": {"ref": "main"}},
        {"head": {"ref": "other"}, "base": {"ref": "main"}},
        {"head": {"ref": "feature"}, "base": {"ref": "develop"}},
        {
            "number": 11,
            "html_url": "https://example.test/pr/11",
            "head": {"ref": "feature", "repo": {"full_name": "forker/farna-control"}},
            "base": {"ref": "main", "repo": {"full_name": "farnalabs/farna-control"}},
        },
        {
            "number": 12,
            "html_url": "https://example.test/pr/12",
            "head": {"ref": "feature", "repo": {"full_name": "farnalabs/farna-control"}},
            "base": {"ref": "main", "repo": {"full_name": "farnalabs/farna-control"}},
        },
        {
            "number": 13,
            "html_url": "https://example.test/pr/13",
            "head": {"ref": "feature", "repo": {"full_name": "farnalabs/farna-control"}},
            "base": {"ref": "main", "repo": {"full_name": "other/farna-control"}},
        },
    ]
    connector = _FakeSourceHostConnector(records=records)
    adapter = build_source_host_adapter(connector)
    found = await adapter.find_pull_request("farnalabs/farna-control", head="feature", base="main")
    assert found is not None
    assert found["number"] == 12
    assert connector.calls[-1][0] == "query"
    assert connector.calls[-1][1].filters == {
        "repo": "farnalabs/farna-control",
        "state": "open",
        "base": "main",
        "head": "farnalabs:feature",
    }
    assert (
        await build_source_host_adapter(_FakeSourceHostConnector(records=[])).find_pull_request(
            "farnalabs/farna-control",
            head="feature",
            base="main",
        )
        is None
    )
    with pytest.raises(SourceHostAdapterError) as no_query:
        await build_source_host_adapter(_EmptyConnector()).find_pull_request("farnalabs/farna-control", head="feature")
    assert no_query.value.error_code == "source_host.capability_unavailable"
    with pytest.raises(SourceHostInputError):
        await adapter.find_pull_request("", head="feature")
    with pytest.raises(SourceHostInputError):
        await adapter.find_pull_request("farnalabs/farna-control", head=" ")
    with pytest.raises(SourceHostInputError):
        await adapter.find_pull_request("farnalabs/farna-control", head="feature", base=" ")


async def test_tracker_adapter_finds_an_existing_ticket_link_comment() -> None:
    class _CommentsConnector(_FakeTrackerConnector):
        def __init__(self, comments: Any) -> None:
            self._comments = comments

        async def get_comments(self, issue_ref: str) -> Any:
            del issue_ref
            return self._comments

    url = "https://example.test/pr/7"
    adapter = build_tracker_adapter(
        _CommentsConnector(
            [
                "not-a-mapping",
                {"id": "c0", "body": "unrelated"},
                {"id": "c-prefix", "body": f"Linked pull request: {url}0"},
                {"id": "c-suffix", "body": f"Linked pull request: {url}/files"},
                {"id": "c1", "body": f"Linked pull request: {url}"},
            ],
        ),
    )
    found = await adapter.find_ticket_link("FAR-1", url)
    assert found is not None
    assert found["comment_id"] == "c1"
    assert found["id"] == "c1"
    assert found["pull_request_url"] == url

    class _PrefixedCommentsConnector(_FakeTrackerConnector):
        COMMENT_PREFIX = "[Farna Control] "

        async def get_comments(self, issue_ref: str) -> list[dict[str, Any]]:
            del issue_ref
            return [{"id": "c2", "body": f"[Farna Control] Linked pull request: {url}"}]

    prefixed = await build_tracker_adapter(_PrefixedCommentsConnector()).find_ticket_link("FAR-1", url)
    assert prefixed is not None
    assert prefixed["comment_id"] == "c2"
    assert await build_tracker_adapter(_CommentsConnector(None)).find_ticket_link("FAR-1", url) is None
    with pytest.raises(TrackerAdapterError) as missing_method:
        await build_tracker_adapter(_EmptyConnector()).find_ticket_link("FAR-1", url)
    assert missing_method.value.error_code == "tracker.capability_unavailable"
    with pytest.raises(TrackerInputError):
        await adapter.find_ticket_link(" ", url)
    with pytest.raises(TrackerInputError):
        await adapter.find_ticket_link("FAR-1", " ")
    with pytest.raises(TrackerConnectorUnboundError):
        await build_tracker_adapter(None).find_ticket_link("FAR-1", url)
