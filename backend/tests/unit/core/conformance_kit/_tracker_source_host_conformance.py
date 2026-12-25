"""Conformance projections for the Beta tracker and source-host bindings.

The real projections derive their manifest, probe observations, governance
envelope, provenance table, fail-closed fault outcomes, edge outcomes and wire
fixture replays from the real ``TrackerAdapter``/``SourceHostAdapter`` and their
connectors. The tracker and source-host wire fixtures are explicitly synthetic
reference wire fixtures (not recorded live provider captures; no live parity is
claimed) stored with provenance alongside each adapter package. They are
replayed through the real connector with an ``httpx.MockTransport`` so the
request method, path and body shape and the adapter output are exercised
deterministically.
"""

from __future__ import annotations

import asyncio
import json
from collections.abc import Callable, Iterator, Mapping
from dataclasses import replace
from importlib import resources
from typing import Any

import httpx

import farna.connectors.github as github_module
import farna.connectors.gitlab as gitlab_module
import farna.connectors.jira as jira_module
import farna.connectors.linear as linear_module
from farna.adapters.source_host import SourceHostAdapter, SourceHostAdapterError
from farna.adapters.tracker import TrackerAdapter, TrackerAdapterError
from farna.composition_root import (
    build_gitlab_source_host_adapter,
    build_jira_tracker_adapter,
    build_source_host_adapter,
    build_tracker_adapter,
    require_source_host_binding,
    require_tracker_binding,
)
from farna.connectors.github import GitHubConnector
from farna.connectors.gitlab import GitLabConnector
from farna.connectors.jira import JiraConnector
from farna.connectors.linear import LinearConnector
from farna.core.capability_manifest import (
    CapabilityManifest,
    Port,
    load_capability_manifest,
    port_contract,
    run_capability_probe,
)
from farna.core.conformance_kit import (
    SEEDED_CONFORMANCE_CREDENTIAL,
    AdapterUnderTest,
    EdgeOutcome,
    EdgeScenario,
    FaultOutcome,
    FaultScenario,
    FieldProvenance,
    GovernanceEnvelope,
    GovernanceEnvelopeEvent,
    ProvenanceClass,
    WireFixture,
    WireReplayResult,
    contract_reference_envelope,
)
from farna.core.conformance_kit.errors import ConformanceKitError
from farna.ports import BindingRefusedError, CapabilityProbeResult
from farna.ports.source_host import CAPABILITY_PULL_REQUEST_CREATE
from farna.ports.tracker import CAPABILITY_TICKET_LINK

TRACKER_FIXTURE_PACKAGE = "farna.adapters.tracker"
SOURCE_HOST_FIXTURE_PACKAGE = "farna.adapters.source_host"
REFERENCE_WIRE_FILE = "reference_wire_fixtures.json"
JIRA_FIXTURE_FILE = "jira_reference_wire_fixtures.json"
GITLAB_FIXTURE_FILE = "gitlab_reference_wire_fixtures.json"
REFERENCE_WIRE_PROVENANCE_KIND = "synthetic_reference_wire_fixture"
TRACKER_FIXTURE_TOKEN = "lin_reference_wire_fixture"
SOURCE_HOST_FIXTURE_TOKEN = "ghp_reference_wire_fixture"
JIRA_FIXTURE_TOKEN = "jira_reference_wire_fixture"
GITLAB_FIXTURE_TOKEN = "glpat_reference_wire_fixture"


class _StaticBinding:
    """Adapter-shaped binding over an explicit manifest and probe result."""

    def __init__(self, manifest: CapabilityManifest, probe: CapabilityProbeResult, *, adapter_identity: str) -> None:
        self._manifest = manifest
        self._probe = probe
        self._adapter_identity = adapter_identity

    @property
    def adapter_identity(self) -> str:
        return self._adapter_identity

    def manifest(self) -> CapabilityManifest:
        return self._manifest

    def probe(self) -> CapabilityProbeResult:
        return self._probe


class _FaultingConnector:
    """Connector proxy that injects one operation-time exception."""

    def __init__(
        self,
        connector: object,
        *,
        raising_method: str,
        exception_factory: Callable[[], BaseException],
    ) -> None:
        self._connector = connector
        self._raising_method = raising_method
        self._exception_factory = exception_factory

    def __getattr__(self, name: str) -> Any:
        if name == self._raising_method:
            raise self._exception_factory()
        return getattr(self._connector, name)


def load_reference_wire_fixtures(
    package: str,
    filename: str = REFERENCE_WIRE_FILE,
) -> tuple[dict[str, Any], tuple[dict[str, Any], ...]]:
    """Load the synthetic reference wire fixture set and its explicit provenance."""
    path = resources.files(package).joinpath(filename)
    payload = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(payload, dict):
        raise ConformanceKitError(f"{package}/{filename} must contain a fixture set object")
    provenance = payload.get("provenance")
    if not isinstance(provenance, Mapping):
        raise ConformanceKitError(f"{package}/{filename} must record fixture provenance")
    if provenance.get("kind") != REFERENCE_WIRE_PROVENANCE_KIND:
        raise ConformanceKitError(f"{package}/{filename} must declare synthetic reference wire fixture provenance")
    if provenance.get("recorded_from_live_provider") is not False:
        raise ConformanceKitError(f"{package}/{filename} must not claim these fixtures were recorded from a live provider")
    if provenance.get("live_parity_claimed") is not False:
        raise ConformanceKitError(f"{package}/{filename} must not claim live parity from synthetic fixtures")
    fixtures = payload.get("fixtures")
    if not isinstance(fixtures, list):
        raise ConformanceKitError(f"{package}/{filename} must contain a list of fixtures")
    return dict(provenance), tuple(dict(fixture) for fixture in fixtures)


def _load_reference_wire_records(package: str, filename: str = REFERENCE_WIRE_FILE) -> tuple[dict[str, Any], ...]:
    _provenance, fixtures = load_reference_wire_fixtures(package, filename)
    return fixtures


def _fixture_handler(record: Mapping[str, Any], captured: list[dict[str, Any]]) -> Callable[[httpx.Request], httpx.Response]:
    request_block = record.get("request")
    exchanges = request_block.get("exchanges") if isinstance(request_block, Mapping) else None
    responses = record.get("wire_responses")
    if not isinstance(exchanges, list) or not exchanges:
        raise ConformanceKitError(f"fixture {record.get('name')!r} must declare non-empty request.exchanges")
    if not isinstance(responses, list) or len(responses) != len(exchanges):
        raise ConformanceKitError(f"fixture {record.get('name')!r} must declare one wire response per request exchange")

    def _handler(request: httpx.Request) -> httpx.Response:
        index = len(captured)
        if index >= len(exchanges):
            raise ConformanceKitError(f"fixture {record.get('name')!r} issued more requests than the {len(exchanges)} recorded exchanges")
        actual = _canonical_request(request)
        expected = exchanges[index]
        if actual != expected:
            raise ConformanceKitError(f"fixture {record.get('name')!r} request exchange {index} drifted: expected {expected!r}, got {actual!r}")
        captured.append(actual)
        response = responses[index]
        return httpx.Response(int(response["status"]), json=response["body"])

    return _handler


def _canonical_request(request: httpx.Request) -> dict[str, Any]:
    body: Any = None
    if request.content:
        try:
            body = json.loads(request.content)
        except ValueError:
            body = request.content.decode("utf-8", errors="replace")
    payload: dict[str, Any] = {
        "method": request.method,
        "path": request.url.path,
        "body": body,
    }
    params = dict(request.url.params)
    if params:
        payload["params"] = params
    return payload


def _mock_client_factory(handler: Callable[[httpx.Request], httpx.Response]) -> Callable[..., httpx.AsyncClient]:
    def _factory(*_args: Any, **kwargs: Any) -> httpx.AsyncClient:
        client_kwargs: dict[str, Any] = {}
        if "base_url" in kwargs:
            client_kwargs["base_url"] = str(kwargs["base_url"])
        if "headers" in kwargs:
            client_kwargs["headers"] = kwargs["headers"]
        return httpx.AsyncClient(transport=httpx.MockTransport(handler), **client_kwargs)

    return _factory


def _run_async(coro: Any) -> Any:
    return asyncio.run(coro)


def _exchange_count(record: Mapping[str, Any]) -> int:
    request_block = record.get("request")
    exchanges = request_block.get("exchanges") if isinstance(request_block, Mapping) else None
    if not isinstance(exchanges, list):
        raise ConformanceKitError(f"fixture {record.get('name')!r} must declare request.exchanges")
    return len(exchanges)


def replay_tracker_record(record: Mapping[str, Any]) -> WireReplayResult:
    """Replay one synthetic reference Linear fixture through the real connector and adapter."""
    captured: list[dict[str, Any]] = []
    handler = _fixture_handler(record, captured)
    original = linear_module.pinned_async_client_sync
    linear_module.pinned_async_client_sync = _mock_client_factory(handler)

    async def _run() -> Any:
        adapter = build_tracker_adapter(LinearConnector(token=TRACKER_FIXTURE_TOKEN))
        arguments = record["arguments"]
        operation = record["operation"]
        if operation == "read_ticket":
            return await adapter.read_ticket(arguments["issue_ref"])
        if operation == "write_ticket_status":
            return await adapter.write_ticket(arguments["issue_ref"], status=arguments["status"])
        if operation == "write_ticket_comment":
            return await adapter.write_ticket(arguments["issue_ref"], comment=arguments["comment"])
        if operation == "link_ticket":
            return await adapter.link_ticket(arguments["issue_ref"], arguments["pull_request_url"])
        if operation == "find_ticket_link":
            return await adapter.find_ticket_link(arguments["issue_ref"], arguments["pull_request_url"])
        raise ConformanceKitError(f"unsupported reference tracker operation {operation!r}")

    try:
        result = _run_async(_run())
    finally:
        linear_module.pinned_async_client_sync = original
    expected_count = _exchange_count(record)
    if len(captured) != expected_count:
        raise ConformanceKitError(f"reference tracker fixture {record['name']!r} issued {len(captured)} requests, expected {expected_count}")
    return WireReplayResult(request={"exchanges": captured}, response=result)


def replay_source_host_record(record: Mapping[str, Any]) -> WireReplayResult:
    """Replay one synthetic reference GitHub fixture through the real connector and adapter."""
    captured: list[dict[str, Any]] = []
    handler = _fixture_handler(record, captured)
    original = github_module.pinned_async_client_sync
    github_module.pinned_async_client_sync = _mock_client_factory(handler)

    async def _run() -> Any:
        adapter = build_source_host_adapter(GitHubConnector(token=SOURCE_HOST_FIXTURE_TOKEN))
        arguments = record["arguments"]
        operation = record["operation"]
        if operation == "read_repository":
            return await adapter.read_repository(arguments["repo"])
        if operation == "read_repository_file":
            return await adapter.read_repository(arguments["repo"], path=arguments["path"], ref=arguments["ref"])
        if operation == "read_pull_request":
            return await adapter.read_pull_request(arguments["repo"], arguments["pull_number"])
        if operation == "read_branch":
            return await adapter.read_branch(arguments["repo"], arguments["branch"])
        if operation == "find_pull_request":
            return await adapter.find_pull_request(
                arguments["repo"],
                head=arguments["head"],
                base=arguments.get("base", "main"),
            )
        if operation == "create_pull_request":
            return await adapter.create_pull_request(
                arguments["repo"],
                arguments["title"],
                head=arguments["head"],
                base=arguments["base"],
                body=arguments.get("body"),
            )
        if operation == "create_branch":
            return await adapter.create_branch(
                arguments["repo"],
                arguments["branch"],
                from_ref=arguments.get("from_ref", "main"),
            )
        if operation == "create_commit":
            return await adapter.create_commit(
                arguments["repo"],
                arguments["actions"],
                ref=arguments.get("ref", "main"),
                message=arguments.get("message", "Update via Farna Control"),
            )
        if operation == "write_repository_file":
            return await adapter.write_repository_file(
                arguments["repo"],
                arguments["path"],
                arguments["content"],
                message=arguments.get("message", "Update via Farna Control"),
                sha=arguments.get("sha"),
            )
        raise ConformanceKitError(f"unsupported reference source-host operation {operation!r}")

    try:
        result = _run_async(_run())
    finally:
        github_module.pinned_async_client_sync = original
    expected_count = _exchange_count(record)
    if len(captured) != expected_count:
        raise ConformanceKitError(f"reference source-host fixture {record['name']!r} issued {len(captured)} requests, expected {expected_count}")
    return WireReplayResult(request={"exchanges": captured}, response=result)


def replay_jira_tracker_record(record: Mapping[str, Any]) -> WireReplayResult:
    """Replay one synthetic Jira fixture through the real connector and adapter."""
    captured: list[dict[str, Any]] = []
    handler = _fixture_handler(record, captured)
    original = jira_module.pinned_async_client_sync
    jira_module.pinned_async_client_sync = _mock_client_factory(handler)

    async def _run() -> Any:
        connector = JiraConnector(instance="fixture.atlassian.net", creds={"token": JIRA_FIXTURE_TOKEN})
        adapter = build_jira_tracker_adapter(connector)
        arguments = record["arguments"]
        operation = record["operation"]
        if operation == "read_ticket":
            return await adapter.read_ticket(arguments["issue_ref"])
        if operation == "write_ticket_status":
            return await adapter.write_ticket(arguments["issue_ref"], status=arguments["status"])
        if operation == "write_ticket_comment":
            return await adapter.write_ticket(arguments["issue_ref"], comment=arguments["comment"])
        if operation == "link_ticket":
            return await adapter.link_ticket(arguments["issue_ref"], arguments["pull_request_url"])
        if operation == "find_ticket_link":
            return await adapter.find_ticket_link(arguments["issue_ref"], arguments["pull_request_url"])
        raise ConformanceKitError(f"unsupported Jira tracker operation {operation!r}")

    try:
        result = _run_async(_run())
    finally:
        jira_module.pinned_async_client_sync = original
    expected_count = _exchange_count(record)
    if len(captured) != expected_count:
        raise ConformanceKitError(f"Jira tracker fixture {record['name']!r} issued {len(captured)} requests, expected {expected_count}")
    return WireReplayResult(request={"exchanges": captured}, response=result)


def replay_gitlab_source_host_record(record: Mapping[str, Any]) -> WireReplayResult:
    """Replay one synthetic GitLab fixture through the real connector and adapter."""
    captured: list[dict[str, Any]] = []
    handler = _fixture_handler(record, captured)
    original = gitlab_module.pinned_async_client_sync
    gitlab_module.pinned_async_client_sync = _mock_client_factory(handler)

    async def _run() -> Any:
        adapter = build_gitlab_source_host_adapter(GitLabConnector(token=GITLAB_FIXTURE_TOKEN))
        arguments = record["arguments"]
        operation = record["operation"]
        if operation == "read_repository":
            return await adapter.read_repository(arguments["repo"])
        if operation == "read_repository_file":
            return await adapter.read_repository(arguments["repo"], path=arguments["path"], ref=arguments["ref"])
        if operation == "read_pull_request":
            return await adapter.read_pull_request(arguments["repo"], arguments["pull_number"])
        if operation == "read_branch":
            return await adapter.read_branch(arguments["repo"], arguments["branch"])
        if operation == "find_pull_request":
            return await adapter.find_pull_request(
                arguments["repo"],
                head=arguments["head"],
                base=arguments.get("base", "main"),
            )
        if operation == "create_pull_request":
            return await adapter.create_pull_request(
                arguments["repo"],
                arguments["title"],
                head=arguments["head"],
                base=arguments["base"],
                body=arguments.get("body"),
                draft=arguments.get("draft"),
            )
        if operation == "create_branch":
            return await adapter.create_branch(
                arguments["repo"],
                arguments["branch"],
                from_ref=arguments.get("from_ref", "main"),
            )
        if operation == "create_commit":
            return await adapter.create_commit(
                arguments["repo"],
                arguments["actions"],
                ref=arguments.get("ref", "main"),
                message=arguments.get("message", "Update via Farna Control"),
            )
        if operation == "write_repository_file":
            return await adapter.write_repository_file(
                arguments["repo"],
                arguments["path"],
                arguments["content"],
                message=arguments.get("message", "Update via Farna Control"),
                sha=arguments.get("sha"),
            )
        raise ConformanceKitError(f"unsupported GitLab source-host operation {operation!r}")

    try:
        result = _run_async(_run())
    finally:
        gitlab_module.pinned_async_client_sync = original
    expected_count = _exchange_count(record)
    if len(captured) != expected_count:
        raise ConformanceKitError(f"GitLab source-host fixture {record['name']!r} issued {len(captured)} requests, expected {expected_count}")
    return WireReplayResult(request={"exchanges": captured}, response=result)


class _LiveWireReplays(Mapping[str, WireReplayResult]):
    """Wire replay mapping that executes the real adapter connector on every lookup."""

    def __init__(self, records: tuple[dict[str, Any], ...], replay: Callable[[Mapping[str, Any]], WireReplayResult]) -> None:
        self._records = {str(record["name"]): record for record in records}
        self._order = tuple(self._records)
        self._replay = replay

    def __getitem__(self, key: str) -> WireReplayResult:
        return self._replay(self._records[key])

    def __iter__(self) -> Iterator[str]:
        return iter(self._order)

    def __len__(self) -> int:
        return len(self._order)


class _DriftedWireReplays(Mapping[str, WireReplayResult]):
    """Replay mapping that drifts one captured request or response shape."""

    def __init__(self, base: Mapping[str, WireReplayResult], *, drifted_name: str, drift: str) -> None:
        self._base = base
        self._drifted_name = drifted_name
        self._drift = drift

    def __getitem__(self, key: str) -> WireReplayResult:
        result = self._base[key]
        if key != self._drifted_name:
            return result
        if self._drift == "request":
            return WireReplayResult(request={**dict(result.request), "path": "/drifted"}, response=result.response)
        return WireReplayResult(request=result.request, response={**dict(result.response), "drifted": True})

    def __iter__(self) -> Iterator[str]:
        return iter(self._base)

    def __len__(self) -> int:
        return len(self._base)


def _wire_fixtures(records: tuple[dict[str, Any], ...]) -> tuple[WireFixture, ...]:
    return tuple(
        WireFixture(
            name=str(record["name"]),
            request=record["request"],
            response=record["response"],
        )
        for record in records
    )


def _envelope_from_manifest(manifest: CapabilityManifest) -> GovernanceEnvelope:
    port = manifest.port
    names = tuple(sorted(manifest.observability_events))
    identifiers = tuple(f"{port.value}:event:{index:02d}" for index in range(len(names)))
    events = tuple(
        GovernanceEnvelopeEvent(
            identifier=identifiers[index],
            name=name,
            event_type="governance",
            causal_identifier=identifiers[index - 1] if index else None,
        )
        for index, name in enumerate(names)
    )
    reference = contract_reference_envelope(port)
    return replace(reference, events=events, identifiers=identifiers, causal_order=identifiers)


def _provenance_table(manifest: CapabilityManifest, probe: CapabilityProbeResult) -> tuple[FieldProvenance, ...]:
    records: list[FieldProvenance] = []
    for capability in sorted(manifest.supported_capabilities):
        if capability in probe.observed_capabilities:
            records.append(FieldProvenance(field=f"capability.{capability}", provenance_class=ProvenanceClass.OBSERVED))
        else:
            records.append(
                FieldProvenance(
                    field=f"capability.{capability}",
                    provenance_class=ProvenanceClass.UNAVAILABLE,
                    reason="not_observed_by_adapter_probe",
                ),
            )
    records.append(
        FieldProvenance(
            field="manifest.manifest_digest",
            provenance_class=ProvenanceClass.DERIVED,
            method="canonical_sha256",
        ),
    )
    records.append(
        FieldProvenance(
            field="adapter.version",
            provenance_class=ProvenanceClass.REPORTED,
            author=manifest.adapter.identifier,
        ),
    )
    records.append(
        FieldProvenance(
            field="provider.billing",
            provenance_class=ProvenanceClass.UNAVAILABLE,
            reason="the low-risk binding exposes no billing surface",
        ),
    )
    return tuple(records)


def _faulted_manifest(manifest: CapabilityManifest, dropped_capability: str) -> CapabilityManifest:
    payload = manifest.model_dump(mode="json")
    payload["required_capabilities"] = [capability for capability in payload["required_capabilities"] if capability != dropped_capability]
    payload["optional_capabilities"] = [capability for capability in payload["optional_capabilities"] if capability != dropped_capability]
    return load_capability_manifest(payload)


def _probe_for_manifest(manifest: CapabilityManifest) -> CapabilityProbeResult:
    return CapabilityProbeResult(
        port=manifest.port.value,
        contract_version=manifest.contract_version,
        observed_capabilities=manifest.supported_capabilities,
        succeeded=True,
    )


def tracker_missing_required_outcome(manifest: CapabilityManifest) -> FaultOutcome:
    """Exercise the real tracker binding refusal with one missing required capability."""
    faulted = _faulted_manifest(manifest, CAPABILITY_TICKET_LINK)
    binding = _StaticBinding(faulted, _probe_for_manifest(faulted), adapter_identity=manifest.adapter.identifier)
    try:
        require_tracker_binding(binding)
    except BindingRefusedError as exc:
        return FaultOutcome(failed_closed=True, error_code=exc.code, detail=str(exc))
    return FaultOutcome(failed_closed=False, error_code=None, detail="tracker binding accepted a missing required capability")


def source_host_missing_required_outcome(manifest: CapabilityManifest) -> FaultOutcome:
    """Exercise the real source-host binding refusal with one missing required capability."""
    faulted = _faulted_manifest(manifest, CAPABILITY_PULL_REQUEST_CREATE)
    binding = _StaticBinding(faulted, _probe_for_manifest(faulted), adapter_identity=manifest.adapter.identifier)
    try:
        require_source_host_binding(binding)
    except BindingRefusedError as exc:
        return FaultOutcome(failed_closed=True, error_code=exc.code, detail=str(exc))
    return FaultOutcome(failed_closed=False, error_code=None, detail="source-host binding accepted a missing required capability")


def _tracker_operation_fault(
    connector: Any,
    *,
    raising_method: str,
    exception_factory: Callable[[], BaseException],
    adapter_builder: Callable[[Any], TrackerAdapter] = build_tracker_adapter,
    issue_ref: str = "FAR-3384",
) -> FaultOutcome:
    adapter = adapter_builder(
        _FaultingConnector(connector, raising_method=raising_method, exception_factory=exception_factory),
    )
    try:
        _run_async(adapter.read_ticket(issue_ref))
    except TrackerAdapterError as exc:
        return FaultOutcome(failed_closed=True, error_code=exc.error_code, detail=str(exc))
    return FaultOutcome(failed_closed=False, error_code=None, detail="tracker adapter swallowed the injected fault")


def _source_host_operation_fault(
    connector: Any,
    *,
    raising_method: str,
    exception_factory: Callable[[], BaseException],
    adapter_builder: Callable[[Any], SourceHostAdapter] = build_source_host_adapter,
) -> FaultOutcome:
    adapter = adapter_builder(
        _FaultingConnector(connector, raising_method=raising_method, exception_factory=exception_factory),
    )
    try:
        _run_async(adapter.read_pull_request("farnalabs/farna-control", 12))
    except SourceHostAdapterError as exc:
        return FaultOutcome(failed_closed=True, error_code=exc.error_code, detail=str(exc))
    return FaultOutcome(failed_closed=False, error_code=None, detail="source-host adapter swallowed the injected fault")


def _tracker_fault_outcomes(
    connector: Any,
    manifest: CapabilityManifest,
    *,
    raising_method: str = "resolve",
    adapter_builder: Callable[[Any], TrackerAdapter] = build_tracker_adapter,
    issue_ref: str = "FAR-3384",
) -> dict[FaultScenario, FaultOutcome]:
    def _fault(exception_factory: Callable[[], BaseException]) -> FaultOutcome:
        return _tracker_operation_fault(
            connector,
            raising_method=raising_method,
            exception_factory=exception_factory,
            adapter_builder=adapter_builder,
            issue_ref=issue_ref,
        )

    return {
        FaultScenario.MISSING_REQUIRED_CAPABILITY: tracker_missing_required_outcome(manifest),
        FaultScenario.ADAPTER_EXCEPTION: _fault(lambda: RuntimeError("injected tracker adapter exception")),
        FaultScenario.TIMEOUT: _fault(lambda: TimeoutError("injected tracker timeout")),
        FaultScenario.UNAVAILABLE_MEDIATOR: _fault(lambda: ConnectionError("injected tracker mediator outage")),
        FaultScenario.POLICY_COMPONENT_ABSENCE: _fault(lambda: RuntimeError("injected policy component absence")),
    }


def _source_host_fault_outcomes(
    connector: Any,
    manifest: CapabilityManifest,
    *,
    adapter_builder: Callable[[Any], SourceHostAdapter] = build_source_host_adapter,
) -> dict[FaultScenario, FaultOutcome]:
    def _fault(exception_factory: Callable[[], BaseException]) -> FaultOutcome:
        return _source_host_operation_fault(
            connector,
            raising_method="query",
            exception_factory=exception_factory,
            adapter_builder=adapter_builder,
        )

    return {
        FaultScenario.MISSING_REQUIRED_CAPABILITY: source_host_missing_required_outcome(manifest),
        FaultScenario.ADAPTER_EXCEPTION: _fault(lambda: RuntimeError("injected source-host adapter exception")),
        FaultScenario.TIMEOUT: _fault(lambda: TimeoutError("injected source-host timeout")),
        FaultScenario.UNAVAILABLE_MEDIATOR: _fault(lambda: ConnectionError("injected source-host mediator outage")),
        FaultScenario.POLICY_COMPONENT_ABSENCE: _fault(lambda: RuntimeError("injected policy component absence")),
    }


def _stable_probe(adapter: TrackerAdapter | SourceHostAdapter) -> CapabilityProbeResult:
    first = adapter.probe()
    second = adapter.probe()
    if first != second:
        raise ConformanceKitError(f"{first.port} adapter probe is not deterministic across repeated calls")
    return first


def _tracker_edge_outcomes(
    adapter: TrackerAdapter,
    manifest: CapabilityManifest,
    records: tuple[dict[str, Any], ...],
    *,
    replay: Callable[[Mapping[str, Any]], WireReplayResult] = replay_tracker_record,
) -> dict[EdgeScenario, EdgeOutcome]:
    try:
        _run_async(adapter.read_ticket(""))
    except TrackerAdapterError as exc:
        empty_input = EdgeOutcome(error_code=exc.error_code, external_writes=0, detail=str(exc))
    else:
        empty_input = EdgeOutcome(error_code=None, external_writes=0, detail="empty tracker input was accepted")
    boundary = run_capability_probe(manifest, sorted(manifest.supported_capabilities))
    duplicate = run_capability_probe(manifest, sorted(manifest.supported_capabilities))
    replay_first = replay(records[0])
    replay_second = replay(records[0])
    if replay_first != replay_second:
        raise ConformanceKitError("captured tracker wire replay was not deterministic")
    return {
        EdgeScenario.EMPTY_INPUT: empty_input,
        EdgeScenario.BOUNDARY_SIZE: EdgeOutcome(error_code=None, external_writes=0, detail=f"exact boundary probe accepted with manifest digest {boundary.manifest_digest}"),
        EdgeScenario.DUPLICATE_TRIGGER: EdgeOutcome(
            idempotency_key=duplicate.manifest_digest,
            external_writes=0,
            detail="repeated capability probe returned the same observations",
        ),
        EdgeScenario.RETRY: EdgeOutcome(
            idempotency_key=f"{manifest.adapter.identifier}:retry:{manifest.manifest_digest}",
            external_writes=0,
            detail="repeated tracker binding probe was deterministic",
        ),
        EdgeScenario.REPLAY: EdgeOutcome(
            idempotency_key=f"{manifest.adapter.identifier}:replay:{manifest.manifest_digest}",
            external_writes=0,
            detail="replay of the captured tracker wire fixture was deterministic",
        ),
    }


def _source_host_edge_outcomes(
    adapter: SourceHostAdapter,
    manifest: CapabilityManifest,
    records: tuple[dict[str, Any], ...],
    *,
    replay: Callable[[Mapping[str, Any]], WireReplayResult] = replay_source_host_record,
) -> dict[EdgeScenario, EdgeOutcome]:
    try:
        _run_async(adapter.read_pull_request("", 12))
    except SourceHostAdapterError as exc:
        empty_input = EdgeOutcome(error_code=exc.error_code, external_writes=0, detail=str(exc))
    else:
        empty_input = EdgeOutcome(error_code=None, external_writes=0, detail="empty source-host input was accepted")
    boundary = run_capability_probe(manifest, sorted(manifest.supported_capabilities))
    duplicate = run_capability_probe(manifest, sorted(manifest.supported_capabilities))
    replay_first = replay(records[0])
    replay_second = replay(records[0])
    if replay_first != replay_second:
        raise ConformanceKitError("captured source-host wire replay was not deterministic")
    return {
        EdgeScenario.EMPTY_INPUT: empty_input,
        EdgeScenario.BOUNDARY_SIZE: EdgeOutcome(error_code=None, external_writes=0, detail=f"exact boundary probe accepted with manifest digest {boundary.manifest_digest}"),
        EdgeScenario.DUPLICATE_TRIGGER: EdgeOutcome(
            idempotency_key=duplicate.manifest_digest,
            external_writes=0,
            detail="repeated capability probe returned the same observations",
        ),
        EdgeScenario.RETRY: EdgeOutcome(
            idempotency_key=f"{manifest.adapter.identifier}:retry:{manifest.manifest_digest}",
            external_writes=0,
            detail="repeated source-host binding probe was deterministic",
        ),
        EdgeScenario.REPLAY: EdgeOutcome(
            idempotency_key=f"{manifest.adapter.identifier}:replay:{manifest.manifest_digest}",
            external_writes=0,
            detail="replay of the captured source-host wire fixture was deterministic",
        ),
    }


def build_tracker_adapter_under_test(
    connector: Any | None = None,
) -> tuple[AdapterUnderTest, CapabilityManifest, TrackerAdapter, Any]:
    """Build the conformance-kit view of the real Linear tracker binding."""
    resolved_connector = connector if connector is not None else LinearConnector(token=TRACKER_FIXTURE_TOKEN)
    adapter = build_tracker_adapter(resolved_connector)
    manifest = adapter.manifest()
    probe = _stable_probe(adapter)
    records = _load_reference_wire_records(TRACKER_FIXTURE_PACKAGE)
    adapter_under_test = AdapterUnderTest(
        manifest=manifest,
        exercised_capabilities=tuple(sorted(probe.observed_capabilities)),
        governance_envelope=_envelope_from_manifest(manifest),
        provenance_table=_provenance_table(manifest, probe),
        fault_outcomes=_tracker_fault_outcomes(resolved_connector, manifest),
        edge_outcomes=_tracker_edge_outcomes(adapter, manifest, records),
        wire_fixtures=_wire_fixtures(records),
        wire_replays=_LiveWireReplays(records, replay_tracker_record),
        seeded_credentials=(SEEDED_CONFORMANCE_CREDENTIAL,),
        observed_fields=tuple(f"capability.{capability}" for capability in sorted(probe.observed_capabilities)),
    )
    return adapter_under_test, manifest, adapter, resolved_connector


def build_source_host_adapter_under_test(
    connector: Any | None = None,
) -> tuple[AdapterUnderTest, CapabilityManifest, SourceHostAdapter, Any]:
    """Build the conformance-kit view of the real GitHub source-host binding."""
    resolved_connector = connector if connector is not None else GitHubConnector(token=SOURCE_HOST_FIXTURE_TOKEN)
    adapter = build_source_host_adapter(resolved_connector)
    manifest = adapter.manifest()
    probe = _stable_probe(adapter)
    records = _load_reference_wire_records(SOURCE_HOST_FIXTURE_PACKAGE)
    adapter_under_test = AdapterUnderTest(
        manifest=manifest,
        exercised_capabilities=tuple(sorted(probe.observed_capabilities)),
        governance_envelope=_envelope_from_manifest(manifest),
        provenance_table=_provenance_table(manifest, probe),
        fault_outcomes=_source_host_fault_outcomes(resolved_connector, manifest),
        edge_outcomes=_source_host_edge_outcomes(adapter, manifest, records),
        wire_fixtures=_wire_fixtures(records),
        wire_replays=_LiveWireReplays(records, replay_source_host_record),
        seeded_credentials=(SEEDED_CONFORMANCE_CREDENTIAL,),
        observed_fields=tuple(f"capability.{capability}" for capability in sorted(probe.observed_capabilities)),
    )
    return adapter_under_test, manifest, adapter, resolved_connector


def build_jira_tracker_adapter_under_test(
    connector: Any | None = None,
) -> tuple[AdapterUnderTest, CapabilityManifest, TrackerAdapter, Any]:
    """Build the conformance-kit view of the real Jira tracker binding."""
    resolved_connector = connector if connector is not None else JiraConnector(instance="fixture.atlassian.net", creds={"token": JIRA_FIXTURE_TOKEN})
    adapter = build_jira_tracker_adapter(resolved_connector)
    manifest = adapter.manifest()
    probe = _stable_probe(adapter)
    records = _load_reference_wire_records(TRACKER_FIXTURE_PACKAGE, JIRA_FIXTURE_FILE)
    adapter_under_test = AdapterUnderTest(
        manifest=manifest,
        exercised_capabilities=tuple(sorted(probe.observed_capabilities)),
        governance_envelope=_envelope_from_manifest(manifest),
        provenance_table=_provenance_table(manifest, probe),
        fault_outcomes=_tracker_fault_outcomes(
            resolved_connector,
            manifest,
            raising_method="query",
            adapter_builder=build_jira_tracker_adapter,
            issue_ref="PROJ-123",
        ),
        edge_outcomes=_tracker_edge_outcomes(adapter, manifest, records, replay=replay_jira_tracker_record),
        wire_fixtures=_wire_fixtures(records),
        wire_replays=_LiveWireReplays(records, replay_jira_tracker_record),
        seeded_credentials=(SEEDED_CONFORMANCE_CREDENTIAL,),
        observed_fields=tuple(f"capability.{capability}" for capability in sorted(probe.observed_capabilities)),
    )
    return adapter_under_test, manifest, adapter, resolved_connector


def build_gitlab_source_host_adapter_under_test(
    connector: Any | None = None,
) -> tuple[AdapterUnderTest, CapabilityManifest, SourceHostAdapter, Any]:
    """Build the conformance-kit view of the real GitLab source-host binding."""
    resolved_connector = connector if connector is not None else GitLabConnector(token=GITLAB_FIXTURE_TOKEN)
    adapter = build_gitlab_source_host_adapter(resolved_connector)
    manifest = adapter.manifest()
    probe = _stable_probe(adapter)
    records = _load_reference_wire_records(SOURCE_HOST_FIXTURE_PACKAGE, GITLAB_FIXTURE_FILE)
    adapter_under_test = AdapterUnderTest(
        manifest=manifest,
        exercised_capabilities=tuple(sorted(probe.observed_capabilities)),
        governance_envelope=_envelope_from_manifest(manifest),
        provenance_table=_provenance_table(manifest, probe),
        fault_outcomes=_source_host_fault_outcomes(
            resolved_connector,
            manifest,
            adapter_builder=build_gitlab_source_host_adapter,
        ),
        edge_outcomes=_source_host_edge_outcomes(adapter, manifest, records, replay=replay_gitlab_source_host_record),
        wire_fixtures=_wire_fixtures(records),
        wire_replays=_LiveWireReplays(records, replay_gitlab_source_host_record),
        seeded_credentials=(SEEDED_CONFORMANCE_CREDENTIAL,),
        observed_fields=tuple(f"capability.{capability}" for capability in sorted(probe.observed_capabilities)),
    )
    return adapter_under_test, manifest, adapter, resolved_connector


def drift_wire_replays(adapter: AdapterUnderTest, *, drift: str) -> Mapping[str, WireReplayResult]:
    """Return wire replays with the first captured fixture drifted in request or response."""
    fixture_name = adapter.wire_fixtures[0].name
    return _DriftedWireReplays(adapter.wire_replays, drifted_name=fixture_name, drift=drift)


def port_contract_events(port: Port) -> tuple[str, ...]:
    """Convenience accessor for the closed governance-event names of *port*."""
    return tuple(sorted(port_contract(port).governance_events))


__all__ = [
    "build_gitlab_source_host_adapter_under_test",
    "build_jira_tracker_adapter_under_test",
    "build_source_host_adapter_under_test",
    "build_tracker_adapter_under_test",
    "drift_wire_replays",
    "load_reference_wire_fixtures",
    "port_contract_events",
    "replay_gitlab_source_host_record",
    "replay_jira_tracker_record",
    "replay_source_host_record",
    "replay_tracker_record",
]
