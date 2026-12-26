from __future__ import annotations

import contextlib
import json
from collections.abc import Mapping
from types import SimpleNamespace
from typing import Any

import httpx
import pytest

import farna.connectors.github as github_module
import farna.connectors.linear as linear_module
from farna.composition_root import conformance_wire_replay as replay_module
from farna.composition_root.conformance_wire_replay import (
    REFERENCE_WIRE_FILE,
    SOURCE_HOST_FIXTURE_PACKAGE,
    SYNTHETIC_FIXTURE_PROVENANCE_KIND,
    TRACKER_FIXTURE_PACKAGE,
    BindingFixtureReplay,
    WireReplayError,
    load_fixture_set,
    replay_low_risk_bindings,
    replay_rules_record,
    replay_source_host_record,
    replay_tracker_record,
)
from farna.connectors._egress import egress_ssl_context
from farna.core.conformance_kit import WireReplayResult
from farna.core.ssrf import overridden_pinned_async_client, pinned_async_client_sync


def _tracker_record(name: str, operation: str, *, arguments: Any = None) -> dict[str, Any]:
    return {
        "name": name,
        "operation": operation,
        "arguments": {} if arguments is None else arguments,
        "request": {"exchanges": [{"method": "POST", "path": "/graphql", "body": None}]},
        "wire_responses": [{"status": 200, "body": {"ok": True}}],
    }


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
        assert result.provenance_kind == SYNTHETIC_FIXTURE_PROVENANCE_KIND
        assert result.live_parity_claimed is False
        assert result.deterministic is True
        assert result.replayed == result.fixture_count
        assert result.matched == result.fixture_count
        assert [observation.name for observation in result.observations]
        assert result.fixture_file.startswith("farna.adapters.")


def test_load_fixture_set_reports_unreadable_and_unprovenanced_files() -> None:
    provenance, fixtures = load_fixture_set("farna.adapters.rules_projection", "reference_wire_fixtures.json")
    assert provenance["kind"] == SYNTHETIC_FIXTURE_PROVENANCE_KIND
    assert len(fixtures) == 5

    with pytest.raises(WireReplayError, match="cannot read fixture set"):
        load_fixture_set("farna.adapters.rules_projection", "missing.json")
    with pytest.raises(WireReplayError, match="is not valid JSON"):
        load_fixture_set("farna.ci_cell_matrix", "matrix.yaml")


def test_load_fixture_set_rejects_invalid_provenance_and_fixture_shapes(monkeypatch: pytest.MonkeyPatch) -> None:
    class _FakePath:
        def __init__(self, text: str) -> None:
            self._text = text

        def read_text(self, encoding: str = "utf-8") -> str:
            if encoding == "raise":
                raise UnicodeDecodeError("utf-8", b"\xff", 0, 1, "invalid")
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
        (
            {"provenance": {"kind": SYNTHETIC_FIXTURE_PROVENANCE_KIND, "recorded_from_live_provider": True}},
            "must not claim these fixtures were recorded from a live provider",
        ),
        (
            {"provenance": {"kind": SYNTHETIC_FIXTURE_PROVENANCE_KIND, "recorded_from_live_provider": False, "live_parity_claimed": True}},
            "must not claim live parity from synthetic fixtures",
        ),
        (
            {"provenance": {"kind": SYNTHETIC_FIXTURE_PROVENANCE_KIND, "recorded_from_live_provider": False, "live_parity_claimed": False}, "fixtures": "not-a-list"},
            "must contain a list of fixtures",
        ),
        (
            {"provenance": {"kind": SYNTHETIC_FIXTURE_PROVENANCE_KIND, "recorded_from_live_provider": False, "live_parity_claimed": False}, "fixtures": ["not-a-mapping"]},
            "fixture 0 must be a fixture mapping",
        ),
        (
            {"provenance": {"kind": SYNTHETIC_FIXTURE_PROVENANCE_KIND, "recorded_from_live_provider": False, "live_parity_claimed": False}, "fixtures": []},
            "must contain at least one fixture",
        ),
    )
    for payload, match in cases:
        _install(payload)
        with pytest.raises(WireReplayError, match=match):
            load_fixture_set("farna.adapters.rules_projection", "reference_wire_fixtures.json")

    monkeypatch.setattr(
        replay_module,
        "resources",
        SimpleNamespace(
            files=lambda _package: SimpleNamespace(
                joinpath=lambda _filename: SimpleNamespace(read_text=lambda encoding="utf-8": (_ for _ in ()).throw(UnicodeDecodeError("utf-8", b"\xff", 0, 1, "invalid"))),
            ),
        ),
    )
    with pytest.raises(WireReplayError, match="cannot read fixture set"):
        load_fixture_set("farna.adapters.rules_projection", "reference_wire_fixtures.json")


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
    with pytest.raises(WireReplayError, match=r"arguments\.source must be a mapping"):
        replay_rules_record({"name": "bad", "operation": "detect_drift", "arguments": {"source": "not-a-mapping"}})
    with pytest.raises(WireReplayError, match=r"arguments\.compiled must be a mapping"):
        replay_rules_record({"name": "bad", "operation": "detect_drift", "arguments": {"compiled": "not-a-mapping"}})
    with pytest.raises(WireReplayError, match=r"arguments\.pinned_digest must be a string"):
        replay_rules_record({"name": "bad", "operation": "detect_drift", "arguments": {"pinned_digest": 1}})
    with pytest.raises(WireReplayError, match="unsupported rules-projection fixture operation"):
        replay_rules_record({"name": "bad", "operation": "mystery", "arguments": {"stack_tuple": "python-uv-pytest"}})
    with pytest.raises(WireReplayError, match="replay raised"):
        replay_rules_record({"name": "bad", "operation": "pin_digest", "arguments": {"artefact": {"bogus": 1}}})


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
    with pytest.raises(WireReplayError, match="request exchange 0 must be a mapping"):
        replay_tracker_record(
            {
                "name": "bad",
                "operation": "read_ticket",
                "arguments": {},
                "request": {"exchanges": ["bad"]},
                "wire_responses": [{"status": 200, "body": {}}],
            },
        )
    with pytest.raises(WireReplayError, match="wire response 0 must declare status and body"):
        replay_tracker_record(
            {
                "name": "bad",
                "operation": "read_ticket",
                "arguments": {},
                "request": {"exchanges": [{"method": "POST", "path": "/graphql", "body": None}]},
                "wire_responses": [{}],
            },
        )
    with pytest.raises(WireReplayError, match="must declare arguments"):
        replay_tracker_record(_tracker_record("bad", "read_ticket", arguments="not-a-mapping"))
    with pytest.raises(WireReplayError, match="unsupported tracker fixture operation"):
        replay_tracker_record(_tracker_record("bad", "mystery", arguments={}))
    with pytest.raises(WireReplayError, match="unknown tracker fixture binding"):
        replay_module._tracker_adapter("unknown")

    valid_linear = _tracker_record("bad", "read_ticket", arguments={})
    with pytest.raises(WireReplayError, match="is missing argument"):
        replay_tracker_record(valid_linear)


def test_replay_tracker_record_reports_exchange_count_mismatch() -> None:
    _provenance, records = load_fixture_set(TRACKER_FIXTURE_PACKAGE, REFERENCE_WIRE_FILE)
    record = dict(records[0])
    request_block = dict(record["request"])
    exchanges = list(request_block["exchanges"])
    request_block["exchanges"] = [*exchanges, exchanges[0]]
    record["request"] = request_block
    responses = list(record["wire_responses"])
    record["wire_responses"] = [*responses, responses[0]]
    with pytest.raises(WireReplayError, match=r"issued 1 requests, expected 2"):
        replay_tracker_record(record)


def test_replay_tracker_record_fails_when_connector_swallows_drift_failure(monkeypatch: pytest.MonkeyPatch) -> None:
    _provenance, records = load_fixture_set(TRACKER_FIXTURE_PACKAGE, REFERENCE_WIRE_FILE)
    record = dict(records[0])

    async def _swallowing_dispatch(_adapter: Any, _record: Mapping[str, Any]) -> Mapping[str, Any]:
        async with linear_module.pinned_async_client_sync("http://fixture.invalid/graphql") as client:
            with contextlib.suppress(Exception):
                await client.post("http://fixture.invalid/drifted", json={})
        return {"data": {"swallowed": True}}

    monkeypatch.setattr(replay_module, "_dispatch_tracker_operation", _swallowing_dispatch)
    with pytest.raises(WireReplayError, match="drifted"):
        replay_tracker_record(record)


def test_replay_source_host_record_rejects_malformed_and_unknown_records() -> None:
    with pytest.raises(WireReplayError, match="must declare arguments"):
        replay_source_host_record(_tracker_record("bad", "read_repository", arguments="not-a-mapping"))
    with pytest.raises(WireReplayError, match="unsupported source-host fixture operation"):
        replay_source_host_record(_tracker_record("bad", "mystery", arguments={}))
    with pytest.raises(WireReplayError, match="unknown source-host fixture binding"):
        replay_source_host_record(_tracker_record("bad", "read_repository", arguments={"repo": "a/b"}), binding="unknown")
    with pytest.raises(WireReplayError, match="unknown source-host fixture binding"):
        replay_module._source_host_adapter("unknown")
    with pytest.raises(WireReplayError, match="is missing argument"):
        replay_source_host_record(_tracker_record("bad", "read_repository", arguments={}))


def test_replay_source_host_record_reports_exchange_count_mismatch() -> None:
    _provenance, records = load_fixture_set(SOURCE_HOST_FIXTURE_PACKAGE, REFERENCE_WIRE_FILE)
    record = dict(next(entry for entry in records if entry["operation"] == "read_repository"))
    request_block = dict(record["request"])
    exchanges = list(request_block["exchanges"])
    request_block["exchanges"] = [*exchanges, exchanges[0]]
    record["request"] = request_block
    responses = list(record["wire_responses"])
    record["wire_responses"] = [*responses, responses[0]]
    with pytest.raises(WireReplayError, match=r"issued 1 requests, expected 2"):
        replay_source_host_record(record)


def test_replay_records_reject_non_mapping_adapter_results(monkeypatch: pytest.MonkeyPatch) -> None:
    tracker_record = _tracker_record("fixture", "read_ticket", arguments={"issue_ref": "FAR-1"})

    class _NoneTracker:
        async def read_ticket(self, _issue_ref: str) -> Any:
            async with linear_module.pinned_async_client_sync("http://fixture.invalid/graphql") as client:
                await client.post("http://fixture.invalid/graphql")
            return None

    monkeypatch.setattr(replay_module, "_tracker_adapter", lambda _binding: _NoneTracker())
    with pytest.raises(WireReplayError, match="expected a mapping"):
        replay_tracker_record(tracker_record)

    class _NoneSourceHost:
        async def read_repository(self, _repo: str) -> Any:
            async with github_module.pinned_async_client_sync("http://fixture.invalid/graphql") as client:
                await client.post("http://fixture.invalid/graphql")
            return None

    source_record = _tracker_record("fixture", "read_repository", arguments={"repo": "farnalabs/farna-control"})
    monkeypatch.setattr(replay_module, "_source_host_adapter", lambda _binding: _NoneSourceHost())
    with pytest.raises(WireReplayError, match="expected a mapping"):
        replay_source_host_record(source_record)


def test_replay_tracker_and_source_host_wrap_dispatch_errors(monkeypatch: pytest.MonkeyPatch) -> None:
    record = _tracker_record("fixture", "read_ticket", arguments={"issue_ref": "FAR-1"})

    async def _boom(_adapter: Any, _record: Mapping[str, Any]) -> Any:
        raise RuntimeError("dispatch exploded")

    monkeypatch.setattr(replay_module, "_dispatch_tracker_operation", _boom)
    with pytest.raises(WireReplayError, match="replay raised RuntimeError: dispatch exploded"):
        replay_tracker_record(record)

    source_record = _tracker_record("fixture", "read_repository", arguments={"repo": "farnalabs/farna-control"})
    monkeypatch.setattr(replay_module, "_dispatch_source_host_operation", _boom)
    with pytest.raises(WireReplayError, match="replay raised RuntimeError: dispatch exploded"):
        replay_source_host_record(source_record)


def test_canonical_request_and_client_factory_cover_body_and_header_branches() -> None:
    request = httpx.Request("POST", "http://example.test/graphql", content=b"not-json")
    canonical = replay_module._canonical_request(request)
    assert canonical["body"] == "not-json"
    with_params = httpx.Request("GET", "http://example.test/graphql?x=1&y=2")
    assert replay_module._canonical_request(with_params)["params"] == {"x": "1", "y": "2"}

    def _handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"ok": True}, request=request)

    factory = replay_module._mock_client_factory(_handler)
    with_base = factory(base_url="http://example.test", headers={"Authorization": "token"})
    without_base = factory(timeout=1)
    assert isinstance(with_base._transport, httpx.MockTransport)
    assert isinstance(without_base._transport, httpx.MockTransport)
    response = replay_module._run_async(factory(base_url="http://example.test").get("http://example.test/path"))
    assert response.status_code == 200
    assert response.json() == {"ok": True}

    with replay_module._replay_http_transport(_handler):
        override_client = pinned_async_client_sync("http://example.test")
        assert isinstance(override_client, httpx.AsyncClient)
        assert egress_ssl_context(SimpleNamespace(_egress_ssl_context="prebuilt")) is True
    assert egress_ssl_context(SimpleNamespace(_egress_ssl_context="prebuilt")) == "prebuilt"


def test_fixture_handler_rejects_extra_requests_and_request_drift() -> None:
    record = {
        "name": "fixture-1",
        "request": {"exchanges": [{"method": "POST", "path": "/graphql", "body": None}]},
        "wire_responses": [{"status": 200, "body": {"ok": True}}],
    }
    captured: list[dict[str, Any]] = []
    failures: list[str] = []
    handler = replay_module._fixture_handler(record, captured, failures)
    matching = httpx.Request("POST", "http://example.test/graphql")
    response = handler(matching)
    assert response.status_code == 200
    assert response.json() == {"ok": True}
    with pytest.raises(WireReplayError, match="issued more requests than the 1 recorded exchanges"):
        handler(matching)
    assert len(captured) == 1
    assert failures

    drift_failures: list[str] = []
    drift_handler = replay_module._fixture_handler(record, [], drift_failures)
    drifted = httpx.Request("POST", "http://example.test/other")
    with pytest.raises(WireReplayError, match="request exchange 0 drifted"):
        drift_handler(drifted)
    assert drift_failures

    invalid_status_failures: list[str] = []
    invalid_record = {**record, "wire_responses": [{"status": "not-a-number", "body": {}}]}
    invalid_handler = replay_module._fixture_handler(invalid_record, [], invalid_status_failures)
    with pytest.raises(WireReplayError, match="wire response 0 has an invalid status"):
        invalid_handler(matching)
    assert invalid_status_failures


def test_exchange_count_and_mapping_response_reject_malformed_inputs() -> None:
    with pytest.raises(WireReplayError, match=r"must declare request\.exchanges"):
        replay_module._exchange_count({"name": "bad", "request": {}})
    with pytest.raises(WireReplayError, match=r"must declare request\.exchanges"):
        replay_module._exchange_count({"name": "bad"})
    with pytest.raises(WireReplayError, match=r"must declare request\.exchanges"):
        replay_module._exchange_count({"name": "bad", "request": "not-a-mapping"})
    with pytest.raises(WireReplayError, match="expected a mapping"):
        replay_module._mapping_response({"name": "bad"}, None)


def test_replay_fixture_set_detects_request_and_response_drift(monkeypatch: pytest.MonkeyPatch) -> None:
    provenance = {
        "kind": SYNTHETIC_FIXTURE_PROVENANCE_KIND,
        "recorded_from_live_provider": False,
        "live_parity_claimed": False,
    }
    record = {"name": "fixture-1", "request": {"path": "/a"}, "response": {"status": 200}}

    def _request_drift(_record: Mapping[str, Any]) -> WireReplayResult:
        return WireReplayResult(request={"path": "/drifted"}, response=record["response"])

    def _response_drift(_record: Mapping[str, Any]) -> WireReplayResult:
        return WireReplayResult(request=record["request"], response={"status": 500})

    monkeypatch.setattr(replay_module, "load_fixture_set", lambda _package, _filename: (dict(provenance), (dict(record),)))
    with pytest.raises(WireReplayError, match="replayed request drifted"):
        replay_module._replay_fixture_set(port="rules_projection", binding="x", package="pkg", filename="file", replay=_request_drift)
    with pytest.raises(WireReplayError, match="replayed response drifted"):
        replay_module._replay_fixture_set(port="rules_projection", binding="x", package="pkg", filename="file", replay=_response_drift)

    calls = {"count": 0}

    def _alternating(_record: Mapping[str, Any]) -> WireReplayResult:
        calls["count"] += 1
        response = {"status": 200} if calls["count"] % 2 else {"status": 201}
        return WireReplayResult(request=record["request"], response=response)

    deterministic_result = replay_module._replay_fixture_set(
        port="rules_projection",
        binding="x",
        package="pkg",
        filename="file",
        replay=_alternating,
    )
    assert isinstance(deterministic_result, BindingFixtureReplay)
    assert deterministic_result.deterministic is False
    assert deterministic_result.matched == 1

    matched_result = replay_module._replay_fixture_set(
        port="rules_projection",
        binding="x",
        package="pkg",
        filename="file",
        replay=lambda rec: WireReplayResult(request=rec["request"], response=rec["response"]),
    )
    assert matched_result.deterministic is True


def test_source_host_replay_fails_when_connector_swallows_drift_failure(monkeypatch: pytest.MonkeyPatch) -> None:
    _provenance, records = load_fixture_set(SOURCE_HOST_FIXTURE_PACKAGE, REFERENCE_WIRE_FILE)
    record = dict(next(entry for entry in records if entry["operation"] == "read_repository"))

    async def _swallowing_dispatch(_adapter: Any, _record: Mapping[str, Any]) -> Mapping[str, Any]:
        async with github_module.pinned_async_client_sync("http://fixture.invalid/") as client:
            with contextlib.suppress(Exception):
                await client.post("http://fixture.invalid/drifted", json={})
        return {"ok": True}

    monkeypatch.setattr(replay_module, "_dispatch_source_host_operation", _swallowing_dispatch)
    with pytest.raises(WireReplayError, match="drifted"):
        replay_source_host_record(record)


def test_rules_drift_rejects_non_mapping_arguments() -> None:
    with pytest.raises(WireReplayError, match="must declare arguments"):
        replay_module._replay_rules_drift({"name": "bad", "arguments": "not-a-mapping"}, "python-pytest")


def test_overridden_client_context_still_rejects_a_supplied_transport() -> None:
    def _factory(*_args: Any, **_kwargs: Any) -> Any:
        return "factory"

    def _handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"ok": True})

    with overridden_pinned_async_client(_factory), pytest.raises(ValueError, match="must not be passed"):
        pinned_async_client_sync("http://example.test", transport=httpx.MockTransport(_handler))


def test_replay_fixture_set_rejects_non_mapping_request_and_response(monkeypatch: pytest.MonkeyPatch) -> None:
    provenance = {
        "kind": SYNTHETIC_FIXTURE_PROVENANCE_KIND,
        "recorded_from_live_provider": False,
        "live_parity_claimed": False,
    }
    bad_request = {"name": "fixture-1", "request": "not-a-mapping", "response": {"status": 200}}
    bad_response = {"name": "fixture-1", "request": {"path": "/a"}, "response": "not-a-mapping"}
    monkeypatch.setattr(replay_module, "load_fixture_set", lambda _package, _filename: (dict(provenance), (dict(bad_request),)))
    with pytest.raises(WireReplayError, match="must declare request and response mappings"):
        replay_module._replay_fixture_set(port="rules_projection", binding="x", package="pkg", filename="file", replay=lambda record: WireReplayResult(request=record["request"], response=record["response"]))
    monkeypatch.setattr(replay_module, "load_fixture_set", lambda _package, _filename: (dict(provenance), (dict(bad_response),)))
    with pytest.raises(WireReplayError, match="must declare request and response mappings"):
        replay_module._replay_fixture_set(port="rules_projection", binding="x", package="pkg", filename="file", replay=lambda record: WireReplayResult(request=record["request"], response=record["response"]))


def test_overridden_client_contexts_nest_and_restore() -> None:
    first = SimpleNamespace(transport="first")
    second = SimpleNamespace(transport="second")

    def _factory_first(*_args: Any, **_kwargs: Any) -> Any:
        return first

    def _factory_second(*_args: Any, **_kwargs: Any) -> Any:
        return second

    with overridden_pinned_async_client(_factory_first):
        assert pinned_async_client_sync("http://example.test") is first
        with overridden_pinned_async_client(_factory_second):
            assert pinned_async_client_sync("http://example.test") is second
        assert pinned_async_client_sync("http://example.test") is first
