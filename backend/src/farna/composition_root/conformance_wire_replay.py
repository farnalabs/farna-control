from __future__ import annotations

import asyncio
import json
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from importlib import resources
from typing import Any, Final

import httpx

from farna.adapters.rules_projection import (
    CompiledRuleArtefact,
    DriftReport,
    RuleSource,
    compiled_artefact_from_dict,
    compiled_artefact_to_dict,
    drift_report_to_dict,
    pinned_digest_to_dict,
    projected_rules_to_dict,
)
from farna.canonical_json import canonical_json_bytes
from farna.composition_root.rules_projection import build_rules_projection_adapter
from farna.composition_root.source_host import build_gitlab_source_host_adapter, build_source_host_adapter
from farna.composition_root.tracker import build_jira_tracker_adapter, build_tracker_adapter
from farna.connectors.github import GitHubConnector
from farna.connectors.gitlab import GitLabConnector
from farna.connectors.jira import JiraConnector
from farna.connectors.linear import LinearConnector
from farna.core.conformance_kit import WireReplayResult
from farna.core.ssrf import mock_async_client_sync
from farna.reference_bindings import (
    BETA_RULES_PROJECTION_BINDING,
    BETA_SOURCE_HOST_BINDING,
    BETA_TRACKER_BINDING,
    GITLAB_SOURCE_HOST_BINDING,
    JIRA_TRACKER_BINDING,
    RULES_PROJECTION_SUPPORTED_STACK_TUPLE,
    low_risk_binding_identifiers,
)

SYNTHETIC_FIXTURE_PROVENANCE_KIND: Final[str] = "synthetic_reference_wire_fixture"
RULES_FIXTURE_PACKAGE: Final[str] = "farna.adapters.rules_projection"
TRACKER_FIXTURE_PACKAGE: Final[str] = "farna.adapters.tracker"
SOURCE_HOST_FIXTURE_PACKAGE: Final[str] = "farna.adapters.source_host"
REFERENCE_WIRE_FILE: Final[str] = "reference_wire_fixtures.json"
JIRA_FIXTURE_FILE: Final[str] = "jira_reference_wire_fixtures.json"
GITLAB_FIXTURE_FILE: Final[str] = "gitlab_reference_wire_fixtures.json"
_TRACKER_FIXTURE_TOKEN: Final[str] = "lin_reference_wire_fixture"
_JIRA_FIXTURE_TOKEN: Final[str] = "jira_reference_wire_fixture"
_SOURCE_HOST_FIXTURE_TOKEN: Final[str] = "ghp_reference_wire_fixture"
_GITLAB_FIXTURE_TOKEN: Final[str] = "glpat_reference_wire_fixture"


class WireReplayError(RuntimeError):
    pass


@dataclass(frozen=True, slots=True)
class FixtureReplayObservation:
    name: str
    request: Mapping[str, Any]
    response: Mapping[str, Any]


@dataclass(frozen=True, slots=True)
class BindingFixtureReplay:
    port: str
    binding: str
    fixture_file: str
    provenance_kind: str
    live_parity_claimed: bool
    fixture_count: int
    replayed: int
    matched: int
    deterministic: bool
    observations: tuple[FixtureReplayObservation, ...]


def load_fixture_set(package: str, filename: str) -> tuple[dict[str, Any], tuple[dict[str, Any], ...]]:
    path = resources.files(package).joinpath(filename)
    try:
        raw = path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError) as exc:
        raise WireReplayError(f"cannot read fixture set {package}/{filename}: {exc}") from exc
    try:
        payload = json.loads(raw)
    except ValueError as exc:
        raise WireReplayError(f"{package}/{filename} is not valid JSON: {exc}") from exc
    if not isinstance(payload, dict):
        raise WireReplayError(f"{package}/{filename} must contain a fixture set object")
    provenance = payload.get("provenance")
    if not isinstance(provenance, Mapping):
        raise WireReplayError(f"{package}/{filename} must record fixture provenance")
    if provenance.get("kind") != SYNTHETIC_FIXTURE_PROVENANCE_KIND:
        raise WireReplayError(f"{package}/{filename} must declare synthetic reference wire fixture provenance")
    if provenance.get("recorded_from_live_provider") is not False:
        raise WireReplayError(f"{package}/{filename} must not claim these fixtures were recorded from a live provider")
    if provenance.get("live_parity_claimed") is not False:
        raise WireReplayError(f"{package}/{filename} must not claim live parity from synthetic fixtures")
    fixtures = payload.get("fixtures")
    if not isinstance(fixtures, list):
        raise WireReplayError(f"{package}/{filename} must contain a list of fixtures")
    if not fixtures:
        raise WireReplayError(f"{package}/{filename} must contain at least one fixture")
    records: list[dict[str, Any]] = []
    for index, fixture in enumerate(fixtures):
        if not isinstance(fixture, Mapping):
            raise WireReplayError(f"{package}/{filename} fixture {index} must be a fixture mapping")
        records.append(dict(fixture))
    return dict(provenance), tuple(records)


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


def _fixture_handler(
    record: Mapping[str, Any],
    captured: list[dict[str, Any]],
    failures: list[str],
) -> Callable[[httpx.Request], httpx.Response]:
    request_block = record.get("request")
    exchanges = request_block.get("exchanges") if isinstance(request_block, Mapping) else None
    responses = record.get("wire_responses")
    if not isinstance(exchanges, list) or not exchanges:
        raise WireReplayError(f"fixture {record.get('name')!r} must declare non-empty request.exchanges")
    if not isinstance(responses, list) or len(responses) != len(exchanges):
        raise WireReplayError(f"fixture {record.get('name')!r} must declare one wire response per request exchange")
    for index, exchange in enumerate(exchanges):
        if not isinstance(exchange, Mapping):
            raise WireReplayError(f"fixture {record.get('name')!r} request exchange {index} must be a mapping")
    for index, response in enumerate(responses):
        if not isinstance(response, Mapping) or "status" not in response or "body" not in response:
            raise WireReplayError(f"fixture {record.get('name')!r} wire response {index} must declare status and body")

    def _handler(request: httpx.Request) -> httpx.Response:
        index = len(captured)
        if index >= len(exchanges):
            message = f"fixture {record.get('name')!r} issued more requests than the {len(exchanges)} recorded exchanges"
            failures.append(message)
            raise WireReplayError(message)
        actual = _canonical_request(request)
        expected = exchanges[index]
        if canonical_json_bytes(actual) != canonical_json_bytes(expected):
            message = f"fixture {record.get('name')!r} request exchange {index} drifted: expected {expected!r}, got {actual!r}"
            failures.append(message)
            raise WireReplayError(message)
        captured.append(actual)
        response = responses[index]
        try:
            status = int(response["status"])
        except (TypeError, ValueError) as exc:
            message = f"fixture {record.get('name')!r} wire response {index} has an invalid status"
            failures.append(message)
            raise WireReplayError(message) from exc
        return httpx.Response(status, json=response["body"], request=request)

    return _handler


def _mock_client_factory(handler: Callable[[httpx.Request], httpx.Response]) -> Callable[..., httpx.AsyncClient]:
    def _factory(*_args: Any, **kwargs: Any) -> httpx.AsyncClient:
        raw_base_url = kwargs.pop("base_url", None)
        headers = kwargs.pop("headers", None)
        kwargs.pop("verify", None)
        return mock_async_client_sync(
            handler,
            base_url=str(raw_base_url) if raw_base_url is not None else None,
            headers=headers if isinstance(headers, Mapping) else None,
            **kwargs,
        )

    return _factory


def _run_async(coro: Any) -> Any:
    return asyncio.run(coro)


def _exchange_count(record: Mapping[str, Any]) -> int:
    request_block = record.get("request")
    exchanges = request_block.get("exchanges") if isinstance(request_block, Mapping) else None
    if not isinstance(exchanges, list):
        raise WireReplayError(f"fixture {record.get('name')!r} must declare request.exchanges")
    return len(exchanges)


def _mapping_response(record: Mapping[str, Any], result: Any) -> Mapping[str, Any]:
    if not isinstance(result, Mapping):
        raise WireReplayError(f"fixture {record.get('name')!r} replay returned {type(result).__name__}, expected a mapping")
    return dict(result)


async def _dispatch_tracker_operation(adapter: Any, record: Mapping[str, Any]) -> Any:
    arguments = record.get("arguments")
    if not isinstance(arguments, Mapping):
        raise WireReplayError(f"tracker fixture {record.get('name')!r} must declare arguments")
    operation = record.get("operation")
    try:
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
    except KeyError as exc:
        raise WireReplayError(f"tracker fixture {record.get('name')!r} is missing argument {exc}") from exc
    raise WireReplayError(f"unsupported tracker fixture operation {operation!r}")


def _tracker_adapter(binding: str, handler: Callable[[httpx.Request], httpx.Response] | None = None) -> Any:
    if binding == BETA_TRACKER_BINDING:
        connector: Any = LinearConnector(token=_TRACKER_FIXTURE_TOKEN)
        if handler is not None:
            factory = _mock_client_factory(handler)
            connector._client = lambda: factory(headers=connector._headers())
        return build_tracker_adapter(connector)
    if binding == JIRA_TRACKER_BINDING:
        jira_connector: Any = JiraConnector(instance="fixture.atlassian.net", creds={"token": _JIRA_FIXTURE_TOKEN})
        if handler is not None:
            jira_factory = _mock_client_factory(handler)
            jira_connector._client = lambda: jira_factory(
                base_url=jira_connector._base_url,
                headers=jira_connector._headers(),
                auth=jira_connector._auth,
            )
        return build_jira_tracker_adapter(jira_connector)
    raise WireReplayError(f"unknown tracker fixture binding {binding!r}")


def replay_tracker_record(record: Mapping[str, Any], *, binding: str = BETA_TRACKER_BINDING) -> WireReplayResult:
    captured: list[dict[str, Any]] = []
    failures: list[str] = []
    handler = _fixture_handler(record, captured, failures)
    dispatch_error: Exception | None = None
    result: Any = None
    try:
        result = _run_async(_dispatch_tracker_operation(_tracker_adapter(binding, handler), record))
    except Exception as exc:
        dispatch_error = exc
    if failures:
        raise WireReplayError(failures[0]) from dispatch_error
    if dispatch_error is not None:
        raise WireReplayError(f"tracker fixture {record.get('name')!r} replay raised {type(dispatch_error).__name__}: {dispatch_error}") from dispatch_error
    expected_count = _exchange_count(record)
    if len(captured) != expected_count:
        raise WireReplayError(f"tracker fixture {record.get('name')!r} issued {len(captured)} requests, expected {expected_count}")
    return WireReplayResult(request={"exchanges": captured}, response=_mapping_response(record, result))


async def _dispatch_source_host_operation(adapter: Any, record: Mapping[str, Any]) -> Any:
    arguments = record.get("arguments")
    if not isinstance(arguments, Mapping):
        raise WireReplayError(f"source-host fixture {record.get('name')!r} must declare arguments")
    operation = record.get("operation")
    try:
        if operation == "read_repository":
            return await adapter.read_repository(arguments["repo"])
        if operation == "read_repository_file":
            return await adapter.read_repository(arguments["repo"], path=arguments["path"], ref=arguments["ref"])
        if operation == "read_pull_request":
            return await adapter.read_pull_request(arguments["repo"], arguments["pull_number"])
        if operation == "read_branch":
            return await adapter.read_branch(arguments["repo"], arguments["branch"])
        if operation == "find_pull_request":
            return await adapter.find_pull_request(arguments["repo"], head=arguments["head"], base=arguments.get("base", "main"))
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
            return await adapter.create_branch(arguments["repo"], arguments["branch"], from_ref=arguments.get("from_ref", "main"))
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
    except KeyError as exc:
        raise WireReplayError(f"source-host fixture {record.get('name')!r} is missing argument {exc}") from exc
    raise WireReplayError(f"unsupported source-host fixture operation {operation!r}")


def _source_host_adapter(binding: str, handler: Callable[[httpx.Request], httpx.Response] | None = None) -> Any:
    if binding == BETA_SOURCE_HOST_BINDING:
        github_connector: Any = GitHubConnector(token=_SOURCE_HOST_FIXTURE_TOKEN)
        if handler is not None:
            github_factory = _mock_client_factory(handler)
            github_connector._client = lambda: github_factory(
                base_url=github_connector._base_url,
                headers=github_connector._headers(),
            )
        return build_source_host_adapter(github_connector)
    if binding == GITLAB_SOURCE_HOST_BINDING:
        gitlab_connector: Any = GitLabConnector(token=_GITLAB_FIXTURE_TOKEN)
        if handler is not None:
            gitlab_factory = _mock_client_factory(handler)
            gitlab_connector._client = lambda: gitlab_factory(
                base_url=gitlab_connector._base_url,
                headers=gitlab_connector._headers(),
            )
        return build_gitlab_source_host_adapter(gitlab_connector)
    raise WireReplayError(f"unknown source-host fixture binding {binding!r}")


def replay_source_host_record(record: Mapping[str, Any], *, binding: str = BETA_SOURCE_HOST_BINDING) -> WireReplayResult:
    captured: list[dict[str, Any]] = []
    failures: list[str] = []
    handler = _fixture_handler(record, captured, failures)
    dispatch_error: Exception | None = None
    result: Any = None
    try:
        result = _run_async(_dispatch_source_host_operation(_source_host_adapter(binding, handler), record))
    except Exception as exc:
        dispatch_error = exc
    if failures:
        raise WireReplayError(failures[0]) from dispatch_error
    if dispatch_error is not None:
        raise WireReplayError(f"source-host fixture {record.get('name')!r} replay raised {type(dispatch_error).__name__}: {dispatch_error}") from dispatch_error
    expected_count = _exchange_count(record)
    if len(captured) != expected_count:
        raise WireReplayError(f"source-host fixture {record.get('name')!r} issued {len(captured)} requests, expected {expected_count}")
    return WireReplayResult(request={"exchanges": captured}, response=_mapping_response(record, result))


def _rule_source(record: Mapping[str, Any]) -> dict[str, str]:
    arguments = record.get("arguments")
    source = arguments.get("source") if isinstance(arguments, Mapping) else None
    if not isinstance(source, Mapping):
        raise WireReplayError(f"rules-projection fixture {record.get('name')!r} must declare an arguments.source mapping")
    return {str(path): str(content) for path, content in source.items()}


def _rule_artefact(record: Mapping[str, Any]) -> CompiledRuleArtefact:
    arguments = record.get("arguments")
    artefact = arguments.get("artefact") if isinstance(arguments, Mapping) else None
    if not isinstance(artefact, Mapping):
        raise WireReplayError(f"rules-projection fixture {record.get('name')!r} must declare an arguments.artefact mapping")
    return compiled_artefact_from_dict(artefact)


def _replay_rules_compile(record: Mapping[str, Any], stack_tuple: str) -> WireReplayResult:
    adapter = build_rules_projection_adapter(stack_tuple=stack_tuple)
    source = _rule_source(record)
    result = adapter.compile_rules(RuleSource.from_mapping(source), stack_tuple=stack_tuple)
    request = {"operation": "compile_rules", "stack_tuple": stack_tuple, "source_paths": sorted(source)}
    return WireReplayResult(request=request, response=compiled_artefact_to_dict(result))


def _replay_rules_pin(record: Mapping[str, Any]) -> WireReplayResult:
    adapter = build_rules_projection_adapter()
    artefact = _rule_artefact(record)
    result = adapter.pin_compiled_digest(artefact)
    request = {"operation": "pin_digest", "stack_tuple": result.stack_tuple, "artefact_digest": result.artefact_digest}
    return WireReplayResult(request=request, response=pinned_digest_to_dict(result))


def _replay_rules_drift(record: Mapping[str, Any], stack_tuple: str) -> WireReplayResult:
    adapter = build_rules_projection_adapter(stack_tuple=stack_tuple)
    arguments = record.get("arguments")
    if not isinstance(arguments, Mapping):
        raise WireReplayError(f"rules-projection fixture {record.get('name')!r} must declare arguments")
    raw_source = arguments.get("source")
    if raw_source is not None and not isinstance(raw_source, Mapping):
        raise WireReplayError(f"rules-projection fixture {record.get('name')!r} arguments.source must be a mapping")
    source = {str(path): str(content) for path, content in raw_source.items()} if raw_source is not None else None
    raw_compiled = arguments.get("compiled")
    if raw_compiled is not None and not isinstance(raw_compiled, Mapping):
        raise WireReplayError(f"rules-projection fixture {record.get('name')!r} arguments.compiled must be a mapping")
    compiled = compiled_artefact_from_dict(raw_compiled) if raw_compiled is not None else None
    raw_pinned = arguments.get("pinned_digest")
    if raw_pinned is not None and not isinstance(raw_pinned, str):
        raise WireReplayError(f"rules-projection fixture {record.get('name')!r} arguments.pinned_digest must be a string")
    result: DriftReport = adapter.detect_drift(source, compiled, pinned_digest=raw_pinned)
    request = {
        "operation": "detect_drift",
        "stack_tuple": stack_tuple,
        "source_paths": sorted(source) if source is not None else [],
        "compiled_digest": compiled.digest if compiled is not None else None,
        "pinned_digest": raw_pinned,
    }
    return WireReplayResult(request=request, response=drift_report_to_dict(result))


def _replay_rules_project(record: Mapping[str, Any], stack_tuple: str) -> WireReplayResult:
    adapter = build_rules_projection_adapter(stack_tuple=stack_tuple)
    artefact = _rule_artefact(record)
    result = adapter.project_rules(artefact, stack_tuple=stack_tuple)
    request = {"operation": "project_rules", "stack_tuple": result.stack_tuple, "artefact_digest": artefact.digest}
    return WireReplayResult(request=request, response=projected_rules_to_dict(result))


def replay_rules_record(record: Mapping[str, Any]) -> WireReplayResult:
    try:
        return _replay_rules_record(record)
    except WireReplayError:
        raise
    except Exception as exc:
        raise WireReplayError(f"rules-projection fixture {record.get('name')!r} replay raised {type(exc).__name__}: {exc}") from exc


def _replay_rules_record(record: Mapping[str, Any]) -> WireReplayResult:
    arguments = record.get("arguments")
    if not isinstance(arguments, Mapping):
        raise WireReplayError(f"rules-projection fixture {record.get('name')!r} must declare arguments")
    stack_tuple = arguments.get("stack_tuple", RULES_PROJECTION_SUPPORTED_STACK_TUPLE)
    if not isinstance(stack_tuple, str):
        raise WireReplayError(f"rules-projection fixture {record.get('name')!r} stack_tuple must be a string")
    operation = record.get("operation")
    if operation == "compile_rules":
        return _replay_rules_compile(record, stack_tuple)
    if operation == "pin_digest":
        return _replay_rules_pin(record)
    if operation == "detect_drift":
        return _replay_rules_drift(record, stack_tuple)
    if operation == "project_rules":
        return _replay_rules_project(record, stack_tuple)
    raise WireReplayError(f"unsupported rules-projection fixture operation {operation!r}")


def _replay_fixture_set(
    *,
    port: str,
    binding: str,
    package: str,
    filename: str,
    replay: Callable[[Mapping[str, Any]], WireReplayResult],
) -> BindingFixtureReplay:
    provenance, records = load_fixture_set(package, filename)
    observations: list[FixtureReplayObservation] = []
    matched = 0
    deterministic = True
    for record in records:
        name = str(record.get("name", ""))
        first = replay(record)
        second = replay(record)
        expected_request = record.get("request")
        expected_response = record.get("response")
        if not isinstance(expected_request, Mapping) or not isinstance(expected_response, Mapping):
            raise WireReplayError(f"fixture {name!r} must declare request and response mappings")
        if canonical_json_bytes(first.request) != canonical_json_bytes(expected_request):
            raise WireReplayError(f"fixture {name!r} replayed request drifted from the recorded synthetic fixture")
        if canonical_json_bytes(first.response) != canonical_json_bytes(expected_response):
            raise WireReplayError(f"fixture {name!r} replayed response drifted from the recorded synthetic fixture")
        if canonical_json_bytes(first.request) != canonical_json_bytes(second.request) or canonical_json_bytes(first.response) != canonical_json_bytes(second.response):
            deterministic = False
        matched += 1
        observations.append(FixtureReplayObservation(name=name, request=dict(first.request), response=dict(first.response)))
    return BindingFixtureReplay(
        port=port,
        binding=binding,
        fixture_file=f"{package}/{filename}",
        provenance_kind=str(provenance.get("kind", "")),
        live_parity_claimed=bool(provenance.get("live_parity_claimed", False)),
        fixture_count=len(records),
        replayed=len(observations),
        matched=matched,
        deterministic=deterministic,
        observations=tuple(observations),
    )


_REPLAY_SPECS: dict[tuple[str, str], tuple[str, str, Callable[[Mapping[str, Any]], WireReplayResult]]] = {
    ("rules_projection", BETA_RULES_PROJECTION_BINDING): (RULES_FIXTURE_PACKAGE, REFERENCE_WIRE_FILE, replay_rules_record),
    ("tracker", BETA_TRACKER_BINDING): (TRACKER_FIXTURE_PACKAGE, REFERENCE_WIRE_FILE, replay_tracker_record),
    ("tracker", JIRA_TRACKER_BINDING): (TRACKER_FIXTURE_PACKAGE, JIRA_FIXTURE_FILE, lambda record: replay_tracker_record(record, binding=JIRA_TRACKER_BINDING)),
    ("source_host", BETA_SOURCE_HOST_BINDING): (SOURCE_HOST_FIXTURE_PACKAGE, REFERENCE_WIRE_FILE, replay_source_host_record),
    ("source_host", GITLAB_SOURCE_HOST_BINDING): (SOURCE_HOST_FIXTURE_PACKAGE, GITLAB_FIXTURE_FILE, lambda record: replay_source_host_record(record, binding=GITLAB_SOURCE_HOST_BINDING)),
}


def low_risk_fixture_spec(port: str, binding: str) -> tuple[str, str] | None:
    """Return the committed fixture package and file for a low-risk binding."""
    spec = _REPLAY_SPECS.get((port, binding))
    if spec is None:
        return None
    return spec[0], spec[1]


def replay_low_risk_bindings() -> tuple[BindingFixtureReplay, ...]:
    results: list[BindingFixtureReplay] = []
    for port, bindings in low_risk_binding_identifiers().items():
        for binding in bindings:
            spec = _REPLAY_SPECS.get((port, binding))
            if spec is None:
                raise WireReplayError(f"no replay fixture spec declared for low-risk binding {port!r}/{binding!r}")
            package, filename, replay = spec
            results.append(_replay_fixture_set(port=port, binding=binding, package=package, filename=filename, replay=replay))
    return tuple(results)


__all__ = [
    "GITLAB_FIXTURE_FILE",
    "JIRA_FIXTURE_FILE",
    "REFERENCE_WIRE_FILE",
    "RULES_FIXTURE_PACKAGE",
    "SOURCE_HOST_FIXTURE_PACKAGE",
    "SYNTHETIC_FIXTURE_PROVENANCE_KIND",
    "TRACKER_FIXTURE_PACKAGE",
    "BindingFixtureReplay",
    "FixtureReplayObservation",
    "WireReplayError",
    "load_fixture_set",
    "low_risk_fixture_spec",
    "replay_low_risk_bindings",
    "replay_rules_record",
    "replay_source_host_record",
    "replay_tracker_record",
]
