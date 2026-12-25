"""Tests for the production captured-wire fixture replay of low-risk bindings."""

from __future__ import annotations

import json
from collections.abc import Callable, Mapping
from types import SimpleNamespace
from typing import Any

import httpx
import pytest

from farna.composition_root import conformance_wire_replay as replay_module
from farna.composition_root.conformance_wire_replay import (
    BindingFixtureReplay,
    WireReplayError,
    load_fixture_set,
    replay_low_risk_bindings,
    replay_rules_record,
    replay_source_host_record,
    replay_tracker_record,
)
from farna.core.conformance_kit import WireReplayResult


def _tracker_record(name: str, operation: str, *, arguments: Any = None) -> dict[str, Any]:
    record: dict[str, Any] = {
        "name": name,
        "operation": operation,
        "arguments": {} if arguments is None else arguments,
        "request": {"exchanges": [{"method": "POST", "path": "/graphql", "body": None}]},
        "wire_responses": [{"status": 200, "body": {"ok": True}}],
    }
    return record


def test_replay_low_risk_bindings_replays_every_fixture_set_deterministically() -> None:
    results = replay_low_risk_bindings()

    assert [(result.port, result.binding) for result in results] == [
        ("rules_projection", "python-workspace-rules"),
        ("tracker", "linear"),
        ("tracker", "jira"),
        ("source_host", "github"),
        ("source_host", "gitlab"),
    ]
    assert [result.fixture_count for result in results] == [5, 5, 5, 9, 9]
    for result in results:
        assert result.provenance_kind == "synthetic_reference_wire_fixture"
        assert result.live_parity_claimed is False
        assert result.deterministic is True
        assert result.replayed == result.fixture_count
        assert result.matched == result.fixture_count
        assert [observation.name for observation in result.observations]
        assert result.fixture_file.startswith("farna.adapters.")


def test_load_fixture_set_reports_unreadable_and_unprovenanced_files() -> None:
    provenance, fixtures = load_fixture_set("farna.adapters.rules_projection", "reference_wire_fixtures.json")
    assert provenance["kind"] == "synthetic_reference_wire_fixture"
    assert len(fixtures) == 5

    with pytest.raises(WireReplayError, match="cannot read fixture set"):
        load_fixture_set("farna.adapters.rules_projection", "missing.json")
    with pytest.raises(WireReplayError, match="is not valid JSON"):
        load_fixture_set("farna.ci_cell_matrix", "matrix.yaml")


def test_replay_rules_record_rejects_malformed_records() -> None:
    with pytest.raises(WireReplayError, match="must declare arguments"):
        replay_rules_record({"name": "bad", "operation": "compile_rules"})
    with pytest.raises(WireReplayError, match="stack_tuple must be a string"):
        replay_rules_record({"name": "bad", "operation": "compile_rules", "arguments": {"stack_tuple": 1}})
    with pytest.raises(WireReplayError, match=r"must declare an arguments\.source mapping"):
        replay_rules_record({"name": "bad", "operation": "compile_rules", "arguments": {"stack_tuple": "python-uv-pytest"}})
    with pytest.raises(WireReplayError, match=r"must declare an arguments\.artefact mapping"):
        replay_rules_record({"name": "bad", "operation": "pin_digest", "arguments": {"stack_tuple": "python-uv-pytest"}})
    with pytest.raises(WireReplayError, match="must declare arguments"):
        replay_rules_record({"name": "bad", "operation": "detect_drift", "arguments": "not-a-mapping"})
    with pytest.raises(WireReplayError, match="unsupported rules-projection fixture operation"):
        replay_rules_record({"name": "bad", "operation": "mystery", "arguments": {"stack_tuple": "python-uv-pytest"}})


def test_replay_tracker_record_rejects_malformed_and_unknown_records() -> None:
    with pytest.raises(WireReplayError, match=r"must declare non-empty request\.exchanges"):
        replay_tracker_record({"name": "bad", "operation": "read_ticket", "arguments": {}})
    with pytest.raises(WireReplayError, match="must declare one wire response per request exchange"):
        replay_tracker_record(
            {
                "name": "bad",
                "operation": "read_ticket",
                "arguments": {},
                "request": {"exchanges": [{"method": "POST", "path": "/graphql", "body": None}]},
                "wire_responses": [],
            },
        )
    missing_arguments = _tracker_record("bad", "read_ticket", arguments="not-a-mapping")
    with pytest.raises(WireReplayError, match="must declare arguments"):
        replay_tracker_record(missing_arguments)
    with pytest.raises(WireReplayError, match="unsupported tracker fixture operation"):
        replay_tracker_record(_tracker_record("bad", "mystery", arguments={}))
    with pytest.raises(WireReplayError, match="unknown tracker fixture binding"):
        replay_module._tracker_adapter("unknown")

    valid_linear = _tracker_record("bad", "read_ticket", arguments={})
    with pytest.raises(KeyError):
        replay_tracker_record(valid_linear)


def test_replay_source_host_record_rejects_malformed_and_unknown_records() -> None:
    with pytest.raises(WireReplayError, match="must declare arguments"):
        replay_source_host_record(_tracker_record("bad", "read_repository", arguments="not-a-mapping"))
    with pytest.raises(WireReplayError, match="unsupported source-host fixture operation"):
        replay_source_host_record(_tracker_record("bad", "mystery", arguments={}))
    with pytest.raises(WireReplayError, match="unknown source-host fixture binding"):
        replay_source_host_record(_tracker_record("bad", "read_repository", arguments={"repo": "a/b"}), binding="unknown")
    with pytest.raises(WireReplayError, match="unknown source-host fixture binding"):
        replay_module._source_host_adapter("unknown")


def _alternating_rules_replay(calls: dict[str, int]) -> Callable[[Mapping[str, Any]], WireReplayResult]:
    def _replay(record: Mapping[str, Any]) -> WireReplayResult:
        name = str(record["name"])
        calls[name] = calls.get(name, 0) + 1
        if calls[name] == 1:
            return WireReplayResult(request=record["request"], response=record["response"])
        return WireReplayResult(request=record["request"], response={**dict(record["response"]), "drifted": True})

    return _replay


def test_replay_low_risk_bindings_reports_nondeterministic_low_risk_replay(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(replay_module, "replay_rules_record", _alternating_rules_replay({}))

    results = replay_low_risk_bindings()

    rules_result = next(result for result in results if result.port == "rules_projection")
    assert rules_result.deterministic is False
    assert rules_result.matched == rules_result.fixture_count


def test_replay_fixture_set_detects_request_and_response_drift() -> None:
    provenance = {
        "kind": "synthetic_reference_wire_fixture",
        "recorded_from_live_provider": False,
        "live_parity_claimed": False,
    }
    record = {"name": "fixture-1", "request": {"path": "/a"}, "response": {"status": 200}}

    def _request_drift(_record: Mapping[str, Any]) -> WireReplayResult:
        return WireReplayResult(request={"path": "/drifted"}, response=record["response"])

    def _response_drift(_record: Mapping[str, Any]) -> WireReplayResult:
        return WireReplayResult(request=record["request"], response={"status": 500})

    original_loader = replay_module.load_fixture_set
    try:
        replay_module.load_fixture_set = lambda _package, _filename: (dict(provenance), (dict(record),))
        with pytest.raises(WireReplayError, match="replayed request drifted"):
            replay_module._replay_fixture_set(port="rules_projection", binding="x", package="pkg", filename="file", replay=_request_drift)
        with pytest.raises(WireReplayError, match="replayed response drifted"):
            replay_module._replay_fixture_set(port="rules_projection", binding="x", package="pkg", filename="file", replay=_response_drift)
        deterministic = replay_module._replay_fixture_set(
            port="rules_projection",
            binding="x",
            package="pkg",
            filename="file",
            replay=lambda rec: WireReplayResult(request=rec["request"], response=rec["response"]),
        )
        assert isinstance(deterministic, BindingFixtureReplay)
        assert deterministic.deterministic is True
    finally:
        replay_module.load_fixture_set = original_loader


def test_load_fixture_set_rejects_invalid_provenance_and_fixture_shapes(monkeypatch: pytest.MonkeyPatch) -> None:
    class _FakePath:
        def __init__(self, text: str) -> None:
            self._text = text

        def read_text(self, encoding: str = "utf-8") -> str:
            return self._text

    def _install(payload: Any) -> None:
        fake = SimpleNamespace(
            files=lambda _package: SimpleNamespace(joinpath=lambda _filename: _FakePath(json.dumps(payload))),
        )
        monkeypatch.setattr(replay_module, "resources", fake)

    cases = (
        ([], "must contain a fixture set object"),
        ({}, "must record fixture provenance"),
        ({"provenance": {"kind": "wrong"}}, "must declare synthetic reference wire fixture provenance"),
        ({"provenance": {"kind": "synthetic_reference_wire_fixture", "recorded_from_live_provider": True}}, "must not claim these fixtures were recorded from a live provider"),
        (
            {"provenance": {"kind": "synthetic_reference_wire_fixture", "recorded_from_live_provider": False, "live_parity_claimed": True}},
            "must not claim live parity from synthetic fixtures",
        ),
        (
            {"provenance": {"kind": "synthetic_reference_wire_fixture", "recorded_from_live_provider": False, "live_parity_claimed": False}, "fixtures": "not-a-list"},
            "must contain a list of fixtures",
        ),
    )
    for payload, match in cases:
        _install(payload)
        with pytest.raises(WireReplayError, match=match):
            load_fixture_set("farna.adapters.rules_projection", "reference_wire_fixtures.json")


def test_canonical_request_and_client_factory_cover_body_and_header_branches() -> None:
    request = httpx.Request("POST", "http://example.test/graphql", content=b"not-json")
    canonical = replay_module._canonical_request(request)
    assert canonical["body"] == "not-json"

    def _handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"ok": True})

    factory = replay_module._mock_client_factory(_handler)
    with_base = factory(base_url="http://example.test", headers={"Authorization": "token"})
    without_base = factory(timeout=1)
    assert with_base.base_url == "http://example.test"
    assert with_base.headers == {"Authorization": "token"}
    assert without_base.base_url is None


def test_fixture_handler_rejects_extra_requests_and_request_drift() -> None:
    record = {
        "name": "fixture-1",
        "request": {"exchanges": [{"method": "POST", "path": "/graphql", "body": None}]},
        "wire_responses": [{"status": 200, "body": {"ok": True}}],
    }
    captured: list[dict[str, Any]] = []
    handler = replay_module._fixture_handler(record, captured)
    matching = httpx.Request("POST", "http://example.test/graphql")
    response = handler(matching)
    assert response.status_code == 200
    with pytest.raises(WireReplayError, match="issued more requests than the 1 recorded exchanges"):
        handler(matching)

    drift_handler = replay_module._fixture_handler(record, [])
    drifted = httpx.Request("POST", "http://example.test/other")
    with pytest.raises(WireReplayError, match="request exchange 0 drifted"):
        drift_handler(drifted)


def test_exchange_count_and_mapping_response_reject_malformed_inputs() -> None:
    with pytest.raises(WireReplayError, match=r"must declare request\.exchanges"):
        replay_module._exchange_count({"name": "bad", "request": {}})
    with pytest.raises(WireReplayError, match=r"must declare request\.exchanges"):
        replay_module._exchange_count({"name": "bad"})
    with pytest.raises(WireReplayError, match=r"must declare request\.exchanges"):
        replay_module._exchange_count({"name": "bad", "request": "not-a-mapping"})
    with pytest.raises(WireReplayError, match="expected a mapping"):
        replay_module._mapping_response({"name": "bad"}, None)


def test_replay_tracker_and_source_host_records_reject_exchange_count_mismatch() -> None:
    _tracker_provenance, tracker_records = load_fixture_set("farna.adapters.tracker", "reference_wire_fixtures.json")
    tracker_record = dict(tracker_records[0])
    tracker_request = dict(tracker_record["request"])
    tracker_exchanges = list(tracker_request["exchanges"])
    tracker_request["exchanges"] = [*tracker_exchanges, tracker_exchanges[0]]
    tracker_record["request"] = tracker_request
    tracker_responses = list(tracker_record["wire_responses"])
    tracker_record["wire_responses"] = [*tracker_responses, tracker_responses[0]]
    with pytest.raises(WireReplayError, match="issued 1 requests, expected 2"):
        replay_tracker_record(tracker_record)

    _source_provenance, source_records = load_fixture_set("farna.adapters.source_host", "reference_wire_fixtures.json")
    source_record = dict(next(record for record in source_records if record["operation"] == "read_repository"))
    source_request = dict(source_record["request"])
    source_exchanges = list(source_request["exchanges"])
    source_request["exchanges"] = [*source_exchanges, source_exchanges[0]]
    source_record["request"] = source_request
    source_responses = list(source_record["wire_responses"])
    source_record["wire_responses"] = [*source_responses, source_responses[0]]
    with pytest.raises(WireReplayError, match="issued 1 requests, expected 2"):
        replay_source_host_record(source_record)


def test_replay_records_reject_non_mapping_adapter_results_and_missing_arguments(monkeypatch: pytest.MonkeyPatch) -> None:
    tracker_record = _tracker_record("fixture", "read_ticket", arguments={"issue_ref": "FAR-1"})

    class _NoneTracker:
        async def read_ticket(self, _issue_ref: str) -> Any:
            return None

    monkeypatch.setattr(replay_module, "_tracker_adapter", lambda _binding: _NoneTracker())
    with pytest.raises(WireReplayError, match="expected a mapping"):
        replay_tracker_record(tracker_record)

    class _NoneSourceHost:
        async def read_repository(self, _repo: str) -> Any:
            return None

    source_record = _tracker_record("fixture", "read_repository", arguments={"repo": "farnalabs/farna-control"})
    monkeypatch.setattr(replay_module, "_source_host_adapter", lambda _binding: _NoneSourceHost())
    with pytest.raises(WireReplayError, match="expected a mapping"):
        replay_source_host_record(source_record)

    with pytest.raises(WireReplayError, match=r"must declare arguments"):
        replay_module._replay_rules_drift({"name": "bad", "arguments": "not-a-mapping"}, "python-uv-pytest")


def test_fixture_async_client_request_without_headers_still_replays() -> None:
    def _handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"path": request.url.path}, request=request)

    client = replay_module._FixtureAsyncClient(_handler, base_url="http://example.test/api", headers=None)
    response = replay_module._run_async(client.request("GET", "/health"))

    assert response.status_code == 200
    assert response.json() == {"path": "/api/health"}
