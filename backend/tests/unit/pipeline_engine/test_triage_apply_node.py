"""Unit tests for the triage apply node (FAR-2938).

Proves the shipped apply step with a stub connector: at/above the threshold it
posts labels + a comment; below the threshold it writes nothing and leaves the
classification to the human gate; assignment/priority are never written.
"""

from __future__ import annotations

import asyncio
from typing import Any, cast
from unittest.mock import AsyncMock

import pytest

from farna.core.pipeline_engine import node_runner
from farna.core.pipeline_engine import triage_apply_node as tan
from farna.core.triage import TRIAGE_HUMAN_FIELDS, evaluate_triage

_REPORT: dict[str, Any] = {
    "category": "bug",
    "priority": "P2",
    "confidence": 0.9,
    "suggested_labels": ["bug", "needs-triage"],
    "summary": "Login fails on Safari.",
}


def _node_def(*, threshold: float | None = None, target: bool = True) -> dict[str, Any]:
    triage: dict[str, Any] = {}
    if threshold is not None:
        triage["confidence_threshold"] = threshold
    if target:
        triage["target"] = {"repo": "o/r", "issue_number": 7}
    return {
        "id": "apply",
        "node_type": "connector",
        "connector_binding": {
            "type": "github",
            "instance_id": "00000000-0000-0000-0000-000000000001",
            "operation": "write",
            "resource": "issue_label",
            "data": {"triage": triage},
        },
    }


class _FakeConnector:
    def __init__(self, exc: Exception | None = None) -> None:
        self.calls: list[Any] = []
        self._exc = exc

    async def write(self, payload: Any) -> dict[str, Any]:
        self.calls.append(payload)
        if self._exc is not None:
            raise self._exc
        return {"ok": True}


def _patch_connector(monkeypatch: pytest.MonkeyPatch, connector: _FakeConnector) -> None:
    monkeypatch.setattr(node_runner, "_connector_resolve_or_error", lambda *a, **k: (connector, None))


def _state(report: dict[str, Any] | None = None, **run_input: Any) -> dict[str, Any]:
    return {
        "run_context": {"input": run_input},
        "output": _REPORT if report is None else report,
    }


async def _run(monkeypatch: pytest.MonkeyPatch, node: dict[str, Any], state: dict[str, Any], connector: _FakeConnector | None = None) -> dict[str, Any]:
    _patch_connector(monkeypatch, connector or _FakeConnector())
    binding = node["connector_binding"]
    return await tan._run_triage_apply_node(
        state,
        node_id="apply",
        binding=binding,
        connector_type="github",
        allowed_connectors=None,
    )


# ---------------------------------------------------------------------------
# binding detection
# ---------------------------------------------------------------------------


def test_is_triage_apply_binding_true() -> None:
    assert tan.is_triage_apply_binding(_node_def())


def test_is_triage_apply_binding_false_without_marker() -> None:
    node = _node_def()
    node["connector_binding"]["data"].pop("triage")
    assert not tan.is_triage_apply_binding(node)


def test_is_triage_apply_binding_false_for_query() -> None:
    node = _node_def()
    node["connector_binding"]["operation"] = "query"
    assert not tan.is_triage_apply_binding(node)


def test_is_triage_apply_binding_false_for_non_github_connector() -> None:
    """The node hardcodes GitHub resources, so a non-GitHub binding must not route here."""
    node = _node_def()
    node["connector_binding"]["type"] = "linear"
    assert not tan.is_triage_apply_binding(node)


def test_is_triage_apply_binding_false_for_non_dict_node_def() -> None:
    assert tan.is_triage_apply_binding(cast(Any, None)) is False
    assert tan.is_triage_apply_binding(cast(Any, "not-a-node")) is False


@pytest.mark.parametrize("binding", [None, {}, "not-a-binding"])
def test_is_triage_apply_binding_false_without_a_usable_binding(binding: object) -> None:
    assert tan.is_triage_apply_binding({"connector_binding": binding}) is False


def test_is_triage_apply_binding_false_when_data_is_not_a_dict() -> None:
    node = _node_def()
    node["connector_binding"]["data"] = "not-a-dict"
    assert tan.is_triage_apply_binding(node) is False


# ---------------------------------------------------------------------------
# above threshold: apply labels + comment
# ---------------------------------------------------------------------------


async def test_above_threshold_applies_labels_and_comment(monkeypatch: pytest.MonkeyPatch) -> None:
    connector = _FakeConnector()
    result = await _run(monkeypatch, _node_def(), _state(repo="o/r", issue_number=7), connector)

    assert result["artifacts"][0]["status"] == "completed"
    assert result["triage_applied"] == ["issue_label", "issue_comment"]
    assert [call.resource for call in connector.calls] == ["issue_label", "issue_comment"]
    assert connector.calls[0].data["labels"] == ["bug", "needs-triage"]
    assert connector.calls[0].data["repo"] == "o/r"
    assert "Login fails on Safari." in connector.calls[1].data["body"]
    record = result["triage_record"]
    assert record["auto_applied"] is True
    assert record["requires_human"] is False
    assert list(record["human_fields"]) == list(TRIAGE_HUMAN_FIELDS)


async def test_above_threshold_record_is_on_the_output(monkeypatch: pytest.MonkeyPatch) -> None:
    result = await _run(monkeypatch, _node_def(), _state(repo="o/r", issue_number=7))
    assert result["output"]["triage"] == result["triage_record"]
    # The raw upstream report fields survive, so the run record stays readable.
    assert result["output"]["category"] == "bug"


# ---------------------------------------------------------------------------
# below threshold: apply nothing, keep human fallback
# ---------------------------------------------------------------------------


async def test_below_threshold_writes_nothing(monkeypatch: pytest.MonkeyPatch) -> None:
    connector = _FakeConnector()
    result = await _run(monkeypatch, _node_def(), _state({**_REPORT, "confidence": 0.2}, repo="o/r", issue_number=7), connector)

    assert not connector.calls
    assert not result["triage_applied"]
    record = result["triage_record"]
    assert record["auto_applied"] is False
    assert record["requires_human"] is True
    assert record["reason"] == "below_threshold"
    assert not record["labels"]


async def test_below_threshold_does_not_need_a_connector(monkeypatch: pytest.MonkeyPatch) -> None:
    def _boom(*_a: Any, **_k: Any) -> Any:
        raise AssertionError("connector must not be resolved for a below-threshold run")

    monkeypatch.setattr(node_runner, "_connector_resolve_or_error", _boom)
    result = await _run(monkeypatch, _node_def(target=False), _state({**_REPORT, "confidence": 0.1}))
    assert result["artifacts"][0]["status"] == "completed"
    assert not result["triage_applied"]


async def test_missing_confidence_falls_back_for_everything(monkeypatch: pytest.MonkeyPatch) -> None:
    connector = _FakeConnector()
    report = {key: value for key, value in _REPORT.items() if key != "confidence"}
    result = await _run(monkeypatch, _node_def(), _state(report, repo="o/r", issue_number=7), connector)
    assert not connector.calls
    assert result["triage_record"]["reason"] == "missing_confidence"
    assert result["triage_record"]["requires_human"] is True


# ---------------------------------------------------------------------------
# threshold resolution precedence
# ---------------------------------------------------------------------------


async def test_node_config_threshold_is_honoured(monkeypatch: pytest.MonkeyPatch) -> None:
    connector = _FakeConnector()
    # 0.9 is at/above the 0.7 default but below the node's 0.95 config.
    result = await _run(monkeypatch, _node_def(threshold=0.95), _state(repo="o/r", issue_number=7), connector)
    assert not connector.calls
    assert result["triage_record"]["threshold"] == pytest.approx(0.95)
    assert result["triage_record"]["threshold_source"] == "node_config"


async def test_run_input_threshold_overrides_node_config(monkeypatch: pytest.MonkeyPatch) -> None:
    connector = _FakeConnector()
    result = await _run(
        monkeypatch,
        _node_def(threshold=0.1),
        _state(repo="o/r", issue_number=7, confidence_threshold=0.95),
        connector,
    )
    assert not connector.calls
    assert result["triage_record"]["threshold"] == pytest.approx(0.95)
    assert result["triage_record"]["threshold_source"] == "run_input"


async def test_invalid_run_input_threshold_fails_loud(monkeypatch: pytest.MonkeyPatch) -> None:
    result = await _run(monkeypatch, _node_def(), _state(repo="o/r", issue_number=7, confidence_threshold="nonsense"))
    assert result["artifacts"][0]["status"] == "failed"
    assert "confidence_threshold" in result["artifacts"][0]["error"]


# ---------------------------------------------------------------------------
# failure paths
# ---------------------------------------------------------------------------


async def test_missing_upstream_report_fails(monkeypatch: pytest.MonkeyPatch) -> None:
    _patch_connector(monkeypatch, _FakeConnector())
    result = await tan._run_triage_apply_node(
        {"run_context": {"input": {}}},
        node_id="apply",
        binding=_node_def()["connector_binding"],
        connector_type="github",
        allowed_connectors=None,
    )
    assert result["artifacts"][0]["status"] == "failed"
    assert "upstream triage report" in result["artifacts"][0]["error"]


async def test_missing_target_above_threshold_fails(monkeypatch: pytest.MonkeyPatch) -> None:
    result = await _run(monkeypatch, _node_def(target=False), _state())
    assert result["artifacts"][0]["status"] == "failed"
    assert "issue target" in result["artifacts"][0]["error"]


async def test_connector_error_is_a_failed_artifact(monkeypatch: pytest.MonkeyPatch) -> None:
    connector = _FakeConnector(exc=RuntimeError("403 missing scope"))
    result = await _run(monkeypatch, _node_def(), _state(repo="o/r", issue_number=7), connector)
    assert result["artifacts"][0]["status"] == "failed"
    assert "403 missing scope" in result["artifacts"][0]["error"]


def test_make_triage_apply_fn_carries_prefixed_name(monkeypatch: pytest.MonkeyPatch) -> None:
    _patch_connector(monkeypatch, _FakeConnector())
    fn = tan.make_triage_apply_fn(_node_def())
    assert fn.__name__ == "triage_apply_apply"


async def test_make_triage_apply_fn_runs_the_node(monkeypatch: pytest.MonkeyPatch) -> None:
    connector = _FakeConnector()
    _patch_connector(monkeypatch, connector)
    fn = tan.make_triage_apply_fn(_node_def())
    result = await fn(_state(repo="o/r", issue_number=7))
    assert result["artifacts"][0]["status"] == "completed"
    assert [call.resource for call in connector.calls] == ["issue_label", "issue_comment"]


def test_write_payloads_are_empty_below_threshold() -> None:
    decision = evaluate_triage({**_REPORT, "confidence": 0.1}, threshold=0.7)
    assert not tan._write_payloads(decision, {"repo": "o/r", "issue_number": 7})


def test_write_payloads_skip_a_missing_comment() -> None:
    from farna.core.triage import TriageDecision

    decision = TriageDecision(confidence=0.9, threshold=0.7, auto_apply=True, requires_human=False, reason="above_threshold")
    assert not tan._write_payloads(decision, {"repo": "o/r", "issue_number": 7})


async def test_above_threshold_without_labels_posts_only_a_comment(monkeypatch: pytest.MonkeyPatch) -> None:
    connector = _FakeConnector()
    report = {"category": "bug", "confidence": 0.9, "summary": "Login fails on Safari."}
    result = await _run(monkeypatch, _node_def(), _state(report, repo="o/r", issue_number=7), connector)
    assert result["artifacts"][0]["status"] == "completed"
    assert [call.resource for call in connector.calls] == ["issue_comment"]


async def test_missing_target_with_non_mapping_run_input_fails(monkeypatch: pytest.MonkeyPatch) -> None:
    result = await _run(
        monkeypatch,
        _node_def(target=False),
        {"run_context": {"input": "not-a-mapping"}, "output": _REPORT},
    )
    assert result["artifacts"][0]["status"] == "failed"
    assert "issue target" in result["artifacts"][0]["error"]


async def test_write_suppression_envelope_is_returned(monkeypatch: pytest.MonkeyPatch) -> None:
    _patch_connector(monkeypatch, _FakeConnector())
    envelope = {"artifacts": [{"node_id": "apply", "status": "skipped", "output": {"suppressed": True}}]}
    monkeypatch.setattr(node_runner, "_connector_write_gate_phase", AsyncMock(return_value=(envelope, False)))
    result = await _run(monkeypatch, _node_def(), _state(repo="o/r", issue_number=7))
    assert result == envelope


def test_node_runner_dispatches_a_triage_apply_binding() -> None:
    """``make_connector_fn`` must select the dedicated apply node, not a raw write."""
    fn = node_runner.make_connector_fn(_node_def())
    assert fn.__name__ == "triage_apply_apply"


# ---------------------------------------------------------------------------
# upstream report envelope handling
# ---------------------------------------------------------------------------


def test_upstream_report_unwraps_a_nested_output_envelope() -> None:
    report = tan._upstream_report({"output": {"output": _REPORT}})
    assert report == _REPORT


def test_upstream_report_reads_a_manual_output() -> None:
    report = tan._upstream_report({"manual_output": _REPORT})
    assert report == _REPORT


def test_upstream_report_returns_none_without_any_report() -> None:
    assert tan._upstream_report({}) is None
    assert tan._upstream_report({"output": "not-a-mapping"}) is None


async def test_apply_reads_a_nested_envelope_report(monkeypatch: pytest.MonkeyPatch) -> None:
    connector = _FakeConnector()
    state = {"run_context": {"input": {"repo": "o/r", "issue_number": 7}}, "output": {"output": _REPORT}}
    result = await _run(monkeypatch, _node_def(), state, connector)
    assert result["artifacts"][0]["status"] == "completed"
    assert [call.resource for call in connector.calls] == ["issue_label", "issue_comment"]


async def test_cancellation_propagates_from_a_write(monkeypatch: pytest.MonkeyPatch) -> None:
    connector = _FakeConnector(exc=asyncio.CancelledError())
    with pytest.raises(asyncio.CancelledError):
        await _run(monkeypatch, _node_def(), _state(repo="o/r", issue_number=7), connector)


async def test_connector_resolution_error_artifact_is_returned(monkeypatch: pytest.MonkeyPatch) -> None:
    error_artifact = {"artifacts": [{"node_id": "apply", "status": "failed", "error": "no connector"}]}
    monkeypatch.setattr(node_runner, "_connector_resolve_or_error", lambda *a, **k: (None, error_artifact))
    result = await tan._run_triage_apply_node(
        _state(repo="o/r", issue_number=7),
        node_id="apply",
        binding=_node_def()["connector_binding"],
        connector_type="github",
        allowed_connectors=None,
    )
    assert result == error_artifact


async def test_short_lived_connector_without_identity_fails_closed(monkeypatch: pytest.MonkeyPatch) -> None:
    from farna.connectors.credential_issuance import set_run_agent_identities

    connector = _FakeConnector()
    connector.credential_class = "short_lived"
    set_run_agent_identities(None)
    result = await _run(monkeypatch, _node_def(), _state(repo="o/r", issue_number=7), connector)
    artifact = result["artifacts"][0]
    assert artifact["status"] == "failed"
    assert "credential.identity_missing" in artifact["error"]
    assert artifact["error_code"] == "credential.identity_missing"
    assert result["error_code"] == "credential.identity_missing"
    assert result["connector_failure"] is True
    assert not connector.calls
