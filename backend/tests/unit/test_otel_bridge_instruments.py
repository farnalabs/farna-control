"""Unit tests for the otel_bridge metric registry and its off-by-default telemetry.

FAR-2704. Covers three contracts:

1. the registry is the single declaration site (names, kinds, labels);
2. the emit helpers record the exact metric names and label sets the Grafana
   dashboards query - and are no-ops, never exceptions, when no meter exists;
3. OTLP trace export stays OFF when no endpoint is configured: a self-hosted,
   air-gapped instance must never phone home without an explicit setting.
"""

from __future__ import annotations

from collections.abc import Callable, Iterator
from typing import Any, cast
from unittest.mock import patch
from uuid import UUID

import pytest
from opentelemetry import trace
from opentelemetry.sdk.trace import TracerProvider as SdkTracerProvider

from farna.otel_bridge import export as export_module
from farna.otel_bridge.export import (
    INSTRUMENT_NAMES,
    INSTRUMENT_REGISTRY,
    get_instrument,
    record_cost_usd,
    record_hitl_claim_token,
    record_hitl_review,
    record_hitl_review_time,
    record_llm_tokens,
    record_node_duration,
    record_pipeline_run,
    record_run_queue_wait,
    reset_instrument_handles,
    resolve_trace_endpoint,
    run_finished,
    run_started,
    setup_otel,
)
from farna.otel_bridge.handler import LangGraphOtelBridge
from tests.unit.otel_bridge.conftest import reset_global_provider, span_processors


class FakeInstrument:
    """Records every add/record/set call an emit helper makes."""

    def __init__(self, kind: str) -> None:
        self.kind = kind
        self.calls: list[tuple[str, float, dict[str, Any]]] = []

    def add(self, value: float, attributes: dict[str, Any] | None = None, **_kwargs: Any) -> None:
        self.calls.append(("add", value, dict(attributes or {})))

    def record(self, value: float, attributes: dict[str, Any] | None = None, **_kwargs: Any) -> None:
        self.calls.append(("record", value, dict(attributes or {})))

    def set(self, value: float, attributes: dict[str, Any] | None = None, **_kwargs: Any) -> None:
        self.calls.append(("set", value, dict(attributes or {})))


class FakeMeter:
    """A meter returning one :class:`FakeInstrument` per instrument name."""

    def __init__(self) -> None:
        self.instruments: dict[str, FakeInstrument] = {}

    def _factory(self, kind: str) -> Callable[..., FakeInstrument]:
        def create(name: str, description: str | None = None, unit: str | None = None, **_kwargs: Any) -> FakeInstrument:
            return self.instruments.setdefault(name, FakeInstrument(kind))

        return create

    def create_counter(self, name: str, **_kwargs: Any) -> FakeInstrument:
        return self._factory("counter")(name)

    def create_histogram(self, name: str, **_kwargs: Any) -> FakeInstrument:
        return self._factory("histogram")(name)

    def create_gauge(self, name: str, **_kwargs: Any) -> FakeInstrument:
        return self._factory("gauge")(name)


@pytest.fixture(autouse=True)
def clean_handles() -> Iterator[None]:
    reset_instrument_handles()
    yield
    reset_instrument_handles()


@pytest.fixture
def fake_meter(monkeypatch: pytest.MonkeyPatch) -> FakeMeter:
    meter = FakeMeter()
    monkeypatch.setattr(export_module, "get_meter", lambda: meter)
    return meter


def _calls(meter: FakeMeter, name: str) -> list[tuple[str, float, dict[str, Any]]]:
    assert name in meter.instruments, f"{name} was never created"
    return meter.instruments[name].calls


# ---------------------------------------------------------------------------
# Registry contract
# ---------------------------------------------------------------------------


def test_registry_declares_every_dashboard_instrument() -> None:
    """The instruments the three shipped dashboards query are all declared."""
    expected = {
        "modulo_pipeline_duration_seconds",
        "modulo_node_duration_seconds",
        "modulo_runs_total",
        "modulo_runs_active",
        "modulo_hitl_reviews_total",
        "modulo_hitl_review_time_seconds",
        "modulo_hitl_reviews_active",
        "modulo_hitl_claim_tokens_total",
        "modulo_cost_usd_total",
        "modulo_llm_tokens_total",
        # SLO-only instrument (queue-wait SLO), no dashboard panel.
        "modulo_run_queue_wait_seconds",
    }
    assert expected <= INSTRUMENT_NAMES
    assert len(INSTRUMENT_NAMES) == len(INSTRUMENT_REGISTRY)


def test_instrument_kinds_match_their_prometheus_shape() -> None:
    kinds = {spec.name: spec.kind for spec in INSTRUMENT_REGISTRY}
    assert kinds["modulo_runs_total"] == "counter"
    assert kinds["modulo_pipeline_duration_seconds"] == "histogram"
    assert kinds["modulo_run_queue_wait_seconds"] == "histogram"
    assert kinds["modulo_runs_active"] == "gauge"


def test_unknown_instrument_name_is_rejected_loudly() -> None:
    with pytest.raises(KeyError):
        get_instrument("modulo_not_a_registry_instrument")


# ---------------------------------------------------------------------------
# Emission contract
# ---------------------------------------------------------------------------


def test_pipeline_run_records_duration_and_status(fake_meter: FakeMeter) -> None:
    record_pipeline_run(pipeline_name="checkout", status="error", duration_seconds=1.25)

    assert _calls(fake_meter, "modulo_pipeline_duration_seconds") == [("record", 1.25, {"span_name": "pipeline.run", "pipeline_name": "checkout"})]
    assert _calls(fake_meter, "modulo_runs_total") == [("add", 1, {"pipeline_name": "checkout", "status": "error"})]


def test_node_duration_uses_the_dashboard_span_name(fake_meter: FakeMeter) -> None:
    record_node_duration(pipeline_name="checkout", node_name="plan", duration_seconds=0.5)
    assert _calls(fake_meter, "modulo_node_duration_seconds") == [("record", 0.5, {"span_name": "node.execute", "pipeline_name": "checkout", "node_name": "plan"})]


def test_llm_tokens_record_both_directions_with_cost_labels(fake_meter: FakeMeter) -> None:
    record_llm_tokens(cost_org_id="o1", cost_pipeline_id="p1", cost_model_id="gpt-x", llm_type="input", tokens=12)
    record_llm_tokens(cost_org_id="o1", cost_pipeline_id="p1", cost_model_id="gpt-x", llm_type="output", tokens=7)

    calls = _calls(fake_meter, "modulo_llm_tokens_total")
    assert calls == [
        ("add", 12, {"cost_org_id": "o1", "cost_pipeline_id": "p1", "cost_model_id": "gpt-x", "llm_type": "input"}),
        ("add", 7, {"cost_org_id": "o1", "cost_pipeline_id": "p1", "cost_model_id": "gpt-x", "llm_type": "output"}),
    ]


def test_zero_or_negative_tokens_are_not_recorded(fake_meter: FakeMeter) -> None:
    record_llm_tokens(cost_org_id="o", cost_pipeline_id="p", cost_model_id="m", llm_type="input", tokens=0)
    record_llm_tokens(cost_org_id="o", cost_pipeline_id="p", cost_model_id="m", llm_type="output", tokens=-3)
    assert "modulo_llm_tokens_total" not in fake_meter.instruments


def test_cost_and_hitl_and_queue_wait_helpers_record_the_declared_labels(fake_meter: FakeMeter) -> None:
    record_cost_usd(cost_org_id="o", cost_pipeline_id="p", cost_model_id="m", usd=0.42)
    record_hitl_review(pipeline_name="checkout", hitl_status="approved")
    record_hitl_review_time(pipeline_name="checkout", seconds=30)
    record_hitl_claim_token(pipeline_name="checkout", status="expired")
    record_run_queue_wait(pipeline_name="checkout", seconds=4)

    assert _calls(fake_meter, "modulo_cost_usd_total") == [("add", 0.42, {"cost_org_id": "o", "cost_pipeline_id": "p", "cost_model_id": "m"})]
    assert _calls(fake_meter, "modulo_hitl_reviews_total") == [("add", 1, {"pipeline_name": "checkout", "hitl_status": "approved"})]
    assert _calls(fake_meter, "modulo_hitl_review_time_seconds") == [("record", 30, {"pipeline_name": "checkout"})]
    assert _calls(fake_meter, "modulo_hitl_claim_tokens_total") == [("add", 1, {"pipeline_name": "checkout", "status": "expired"})]
    assert _calls(fake_meter, "modulo_run_queue_wait_seconds") == [("record", 4, {"pipeline_name": "checkout"})]


def test_active_runs_gauge_is_a_level_per_pipeline(fake_meter: FakeMeter) -> None:
    run_started(pipeline_name="checkout")
    run_started(pipeline_name="checkout")
    run_finished(pipeline_name="checkout")
    run_finished(pipeline_name="checkout")
    run_finished(pipeline_name="checkout")

    assert _calls(fake_meter, "modulo_runs_active") == [
        ("set", 1, {"pipeline_name": "checkout"}),
        ("set", 2, {"pipeline_name": "checkout"}),
        ("set", 1, {"pipeline_name": "checkout"}),
        ("set", 0, {"pipeline_name": "checkout"}),
        ("set", 0, {"pipeline_name": "checkout"}),
    ]


def test_every_emit_helper_is_a_noop_without_a_meter(monkeypatch: pytest.MonkeyPatch) -> None:
    """No metrics SDK: recording must be silent, never raise."""
    monkeypatch.setattr(export_module, "get_meter", lambda: None)

    record_pipeline_run(pipeline_name="p", status="ok", duration_seconds=1)
    record_node_duration(pipeline_name="p", node_name="n", duration_seconds=1)
    record_llm_tokens(cost_org_id="o", cost_pipeline_id="p", cost_model_id="m", llm_type="input", tokens=1)
    record_cost_usd(cost_org_id="o", cost_pipeline_id="p", cost_model_id="m", usd=1)
    record_hitl_review(pipeline_name="p", hitl_status="reached")
    record_hitl_review_time(pipeline_name="p", seconds=1)
    record_hitl_claim_token(pipeline_name="p", status="claimed")
    record_run_queue_wait(pipeline_name="p", seconds=1)
    run_started(pipeline_name="p")
    run_finished(pipeline_name="p")


def test_an_instrument_creation_failure_does_not_break_the_caller(monkeypatch: pytest.MonkeyPatch) -> None:
    class ExplodingMeter:
        def create_counter(self, *_args: Any, **_kwargs: Any) -> Any:
            raise RuntimeError("sdk unavailable")

    monkeypatch.setattr(export_module, "get_meter", lambda: ExplodingMeter())
    record_pipeline_run(pipeline_name="p", status="ok", duration_seconds=1)  # must not raise


# ---------------------------------------------------------------------------
# Handler wiring: the bridge emits what it can actually observe
# ---------------------------------------------------------------------------


def test_end_run_root_records_duration_status_and_active_gauge(fake_meter: FakeMeter) -> None:
    bridge = LangGraphOtelBridge()
    bridge.set_run_context("org-1", "pipeline-1", "checkout")

    bridge.start_run_root("org-1:run-1")
    assert _calls(fake_meter, "modulo_runs_active")[-1] == ("set", 1, {"pipeline_name": "checkout"})

    bridge.end_run_root()

    duration_calls = _calls(fake_meter, "modulo_pipeline_duration_seconds")
    assert len(duration_calls) == 1
    kind, value, labels = duration_calls[0]
    assert kind == "record"
    assert value >= 0
    assert labels == {"span_name": "pipeline.run", "pipeline_name": "checkout"}
    assert _calls(fake_meter, "modulo_runs_total") == [("add", 1, {"pipeline_name": "checkout", "status": "ok"})]
    assert _calls(fake_meter, "modulo_runs_active")[-1] == ("set", 0, {"pipeline_name": "checkout"})


def test_an_errored_span_marks_the_run_failed(fake_meter: FakeMeter) -> None:
    bridge = LangGraphOtelBridge()
    bridge.set_run_context("org-1", "pipeline-1", "checkout")
    bridge.start_run_root("org-1:run-1")

    run_id = UUID("11111111-1111-1111-1111-111111111111")
    bridge.on_chain_start({"name": "node"}, {}, run_id=run_id)
    bridge.on_chain_error(RuntimeError("boom"), run_id=run_id)
    bridge.end_run_root()

    assert _calls(fake_meter, "modulo_runs_total") == [("add", 1, {"pipeline_name": "checkout", "status": "error"})]
    # The chain span also yields a node duration under span_name="node.execute".
    node_calls = _calls(fake_meter, "modulo_node_duration_seconds")
    assert node_calls[0][0] == "record"
    assert node_calls[0][2] == {"span_name": "node.execute", "pipeline_name": "checkout", "node_name": "node"}


def test_pipeline_name_defaults_to_unknown_not_an_invented_id(fake_meter: FakeMeter) -> None:
    bridge = LangGraphOtelBridge()
    bridge.set_run_context("org-1", "pipeline-1")
    bridge.start_run_root("org-1:run-1")
    bridge.end_run_root()

    assert _calls(fake_meter, "modulo_runs_total") == [("add", 1, {"pipeline_name": "unknown", "status": "ok"})]


def test_llm_end_records_prompt_and_completion_tokens(fake_meter: FakeMeter) -> None:
    bridge = LangGraphOtelBridge(org_id="org-1", pipeline_id="pipeline-1")
    llm_output = {"token_usage": {"prompt_tokens": 9, "completion_tokens": 4}}
    bridge._record_llm_token_metric(llm_output, "langgraph.llm.gpt-x")

    assert _calls(fake_meter, "modulo_llm_tokens_total") == [
        ("add", 9, {"cost_org_id": "org-1", "cost_pipeline_id": "pipeline-1", "cost_model_id": "gpt-x", "llm_type": "input"}),
        ("add", 4, {"cost_org_id": "org-1", "cost_pipeline_id": "pipeline-1", "cost_model_id": "gpt-x", "llm_type": "output"}),
    ]


# ---------------------------------------------------------------------------
# Off-by-default OTLP trace export
# ---------------------------------------------------------------------------


def _no_endpoint(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("FARNA_CONTROL_OTLP_TRACES_ENDPOINT", raising=False)
    monkeypatch.delenv("OTEL_EXPORTER_OTLP_ENDPOINT", raising=False)


def test_resolve_trace_endpoint_is_none_when_unset(monkeypatch: pytest.MonkeyPatch) -> None:
    _no_endpoint(monkeypatch)
    assert resolve_trace_endpoint() is None


def test_resolve_trace_endpoint_treats_blank_as_unset(monkeypatch: pytest.MonkeyPatch) -> None:
    _no_endpoint(monkeypatch)
    monkeypatch.setenv("FARNA_CONTROL_OTLP_TRACES_ENDPOINT", "   ")
    assert resolve_trace_endpoint() is None


def test_resolve_trace_endpoint_prefers_the_product_setting(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("FARNA_CONTROL_OTLP_TRACES_ENDPOINT", "http://collector:4318/v1/traces")
    monkeypatch.setenv("OTEL_EXPORTER_OTLP_ENDPOINT", "http://legacy:4318/v1/traces")
    assert resolve_trace_endpoint() == "http://collector:4318/v1/traces"


def test_resolve_trace_endpoint_falls_back_to_the_standard_env(monkeypatch: pytest.MonkeyPatch) -> None:
    _no_endpoint(monkeypatch)
    monkeypatch.setenv("OTEL_EXPORTER_OTLP_ENDPOINT", "http://legacy:4318/v1/traces")
    assert resolve_trace_endpoint() == "http://legacy:4318/v1/traces"


def test_no_otlp_exporter_is_created_when_the_endpoint_setting_is_empty(monkeypatch: pytest.MonkeyPatch) -> None:
    """Telemetry on + no endpoint = stdout only; nothing leaves the process."""
    reset_global_provider()
    _no_endpoint(monkeypatch)
    try:
        with patch("farna.otel_bridge.export.OTLPSpanExporter") as mock_exporter:
            setup_otel(service_name="air-gap", telemetry_enabled=True)
        mock_exporter.assert_not_called()
        processors = span_processors(cast(SdkTracerProvider, trace.get_tracer_provider()))
        assert len(processors) == 1, "only the stdout debug exporter may be registered"
    finally:
        reset_global_provider()
