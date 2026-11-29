"""OTel exporter and metric-instrument configuration.

Configures the global TracerProvider with exporters based on environment:
- Stdout (ConsoleSpanExporter) - disabled by default, requires FARNA_CONTROL_TELEMETRY_ENABLED=true
- OTLP - requires both FARNA_CONTROL_TELEMETRY_ENABLED=true and an explicit
  endpoint (FARNA_CONTROL_OTLP_TRACES_ENDPOINT, or the standard
  OTEL_EXPORTER_OTLP_ENDPOINT). Both are unset by default, so a self-hosted
  instance never exports traces until an operator names a collector.
- LangSmith - configured externally via LANGCHAIN_TRACING_V2 + LANGCHAIN_API_KEY env vars

It also owns the single metric-instrument registry the Grafana dashboards and
the Farnalabs-operated SLO alerts query (FAR-2704). The registry is the one
declaration site; ``tests/architecture/test_dashboard_instruments.py`` fails if
a dashboard queries a metric that is not declared here, so the dashboards and
the emitted instruments cannot drift apart.

Sensitive data (credentials, API keys, user content) is never written to span
attributes or metric label values.
"""

import asyncio
import logging
import os
import threading
from dataclasses import dataclass
from typing import Any
from urllib.parse import urlparse, urlunparse

from opentelemetry import trace
from opentelemetry.exporter.otlp.proto.http.trace_exporter import OTLPSpanExporter
from opentelemetry.sdk.resources import Resource
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import BatchSpanProcessor, ConsoleSpanExporter, SimpleSpanProcessor

_log = logging.getLogger(__name__)

#: Product setting naming the OTLP traces collector. Unset by default: a
#: self-hosted / air-gapped instance must opt in explicitly.
TRACE_ENDPOINT_SETTING = "FARNA_CONTROL_OTLP_TRACES_ENDPOINT"

#: Standard OTel variable, honoured as a secondary spelling so a deployment
#: that already configures the SDK keeps working.
TRACE_ENDPOINT_ENV = "OTEL_EXPORTER_OTLP_ENDPOINT"


def resolve_trace_endpoint() -> str | None:
    """Return the explicitly configured OTLP traces endpoint, or ``None``.

    Preference order: ``FARNA_CONTROL_OTLP_TRACES_ENDPOINT`` (the product
    setting, also surfaced on :class:`farna.settings.Settings`), then the
    standard ``OTEL_EXPORTER_OTLP_ENDPOINT``. Both unset (or blank) returns
    ``None`` and no OTLP exporter is created - telemetry stays local.
    """
    for name in (TRACE_ENDPOINT_SETTING, TRACE_ENDPOINT_ENV):
        value = os.environ.get(name, "").strip()
        if value:
            return value
    return None


def setup_otel(
    service_name: str = "modulo",
    telemetry_enabled: bool = False,
) -> None:
    """Configure the global OTel TracerProvider.

    When **telemetry_enabled** is False (the default), no exporters are
    registered — no telemetry data leaves the process. This satisfies
    the data residency requirement that telemetry is opt-in only.

    When enabled, the stdout exporter is always active for local debugging.
    The OTLP exporter is additionally activated only when an explicit endpoint
    is set - ``FARNA_CONTROL_OTLP_TRACES_ENDPOINT`` (the product setting) or the
    standard ``OTEL_EXPORTER_OTLP_ENDPOINT``. Both are unset by default: a
    self-hosted, air-gapped instance never exports traces unless an operator
    names a collector.

    Call once at application startup before any spans are created. Idempotent —
    replaces the global provider if already set.
    """
    shutdown_otel()
    # A (re)configured provider invalidates every cached instrument handle:
    # drop them so the next emit binds to the active MeterProvider.
    reset_instrument_handles()

    resource = Resource.create({"service.name": service_name})
    provider = TracerProvider(resource=resource)
    if not telemetry_enabled:
        _log.info("OTel telemetry is DISABLED (FARNA_CONTROL_TELEMETRY_ENABLED not set to true). No telemetry data will be exported.")
        trace.set_tracer_provider(provider)
        return

    # Stdout exporter — always enabled when telemetry is on.
    # Prints spans as JSON lines for local debugging. Uses SimpleSpanProcessor
    # (not BatchSpanProcessor) since the console exporter is synchronous.
    provider.add_span_processor(SimpleSpanProcessor(ConsoleSpanExporter()))
    _log.info("OTel stdout exporter configured")

    # OTLP exporter — enabled only when an explicit endpoint is named.
    otlp_endpoint = resolve_trace_endpoint()
    if otlp_endpoint:
        try:
            otlp_exporter = OTLPSpanExporter(endpoint=otlp_endpoint)
            provider.add_span_processor(BatchSpanProcessor(otlp_exporter))
            _log.info("OTel OTLP exporter configured: endpoint=%s", _sanitise_url(otlp_endpoint))
        except asyncio.CancelledError:
            raise
        except Exception:
            _log.exception(
                "Failed to configure OTLP exporter at %s; continuing without it",
                _sanitise_url(otlp_endpoint),
            )

    trace.set_tracer_provider(provider)


def _sanitise_url(url: str) -> str:
    """Strip credentials from a URL for safe logging."""
    parsed = urlparse(url)
    if not parsed.password and not parsed.username:
        return url
    host = parsed.hostname or ""
    clean = parsed._replace(netloc=f"{host}:{parsed.port}") if parsed.port else parsed._replace(netloc=host)
    return urlunparse(clean)


def shutdown_otel() -> None:
    """Flush and shut down the global TracerProvider.

    Call during application shutdown to ensure all buffered spans are exported
    before the process exits. Safe to call multiple times — subsequent calls
    are no-ops once the provider is shut down.
    """
    provider = trace.get_tracer_provider()
    if hasattr(provider, "shutdown"):
        try:
            provider.shutdown()
        except asyncio.CancelledError:
            raise
        except Exception:
            _log.exception("Failed to shut down OTel provider")


# ---------------------------------------------------------------------------
# Metric instrument registry (FAR-2704)
# ---------------------------------------------------------------------------
#
# This is the SINGLE declaration site for every metric the shipped Grafana
# dashboards and the Farnalabs-operated SLO alerts query. The instrument names
# are the exact Prometheus series names (``modulo_*``, matching the house
# pattern), so a dashboard ``expr`` resolves to a registry entry byte-for-byte.
#
# ``tests/architecture/test_dashboard_instruments.py`` parses the dashboards and
# fails when a queried metric is missing here; the counterpart emission test
# proves the bridge actually records the ones it can observe. When a panel needs
# a new metric, add the spec here first and then wire the emit call.


@dataclass(frozen=True)
class InstrumentSpec:
    """One metric instrument, exactly as the dashboards/SLOs address it."""

    name: str
    kind: str  # "counter" | "histogram" | "gauge"
    unit: str
    description: str
    labels: tuple[str, ...] = ()


INSTRUMENT_REGISTRY: tuple[InstrumentSpec, ...] = (
    # --- pipeline performance (configs/grafana/dashboards/pipeline-performance.json)
    InstrumentSpec(
        name="modulo_pipeline_duration_seconds",
        kind="histogram",
        unit="s",
        description="Wall-clock duration of a pipeline run, labelled span_name='pipeline.run'",
        labels=("span_name", "pipeline_name"),
    ),
    InstrumentSpec(
        name="modulo_node_duration_seconds",
        kind="histogram",
        unit="s",
        description="Wall-clock duration of a graph node, labelled span_name='node.execute'",
        labels=("span_name", "pipeline_name", "node_name"),
    ),
    InstrumentSpec(
        name="modulo_runs_total",
        kind="counter",
        unit="1",
        description="Pipeline runs that reached a terminal state, by status (ok|error)",
        labels=("pipeline_name", "status"),
    ),
    InstrumentSpec(
        name="modulo_runs_active",
        kind="gauge",
        unit="1",
        description="Pipeline runs currently executing",
        labels=("pipeline_name",),
    ),
    # --- HITL review (configs/grafana/dashboards/hitl-review.json)
    InstrumentSpec(
        name="modulo_hitl_reviews_total",
        kind="counter",
        unit="1",
        description="HITL gate transitions, by hitl_status (reached|approved|rejected|expired)",
        labels=("pipeline_name", "hitl_status"),
    ),
    InstrumentSpec(
        name="modulo_hitl_review_time_seconds",
        kind="histogram",
        unit="s",
        description="Time a HITL gate waited for a human decision",
        labels=("pipeline_name",),
    ),
    InstrumentSpec(
        name="modulo_hitl_reviews_active",
        kind="gauge",
        unit="1",
        description="HITL gates currently awaiting a human decision",
        labels=("pipeline_name",),
    ),
    InstrumentSpec(
        name="modulo_hitl_claim_tokens_total",
        kind="counter",
        unit="1",
        description="HITL claim-token lifecycle events, by status (claimed|expired)",
        labels=("pipeline_name", "status"),
    ),
    # --- cost tracking (configs/grafana/dashboards/cost-tracking.json)
    InstrumentSpec(
        name="modulo_cost_usd_total",
        kind="counter",
        unit="USD",
        description="LLM spend in USD as finalised by the cost controller",
        labels=("cost_org_id", "cost_pipeline_id", "cost_model_id"),
    ),
    InstrumentSpec(
        name="modulo_llm_tokens_total",
        kind="counter",
        unit="{token}",
        description="LLM tokens consumed, by llm_type (input|output)",
        labels=("cost_org_id", "cost_pipeline_id", "cost_model_id", "llm_type"),
    ),
    # --- SLO instruments (configs/grafana/alerting/, docs/observability.md)
    InstrumentSpec(
        name="modulo_run_queue_wait_seconds",
        kind="histogram",
        unit="s",
        description="Time a run waited between being claimed and starting execution",
        labels=("pipeline_name",),
    ),
)

#: Every registry name, for the dashboard oracle and the emission tests.
INSTRUMENT_NAMES: frozenset[str] = frozenset(spec.name for spec in INSTRUMENT_REGISTRY)

_INSTRUMENTS_BY_NAME: dict[str, InstrumentSpec] = {spec.name: spec for spec in INSTRUMENT_REGISTRY}

_handles: dict[str, Any] = {}
_handles_lock = threading.Lock()

#: Live pipeline runs, by pipeline_name, so the active-runs gauge is a level
#: rather than a rate. Guarded by ``_handles_lock``.
_active_runs: dict[str, int] = {}


def get_meter() -> Any | None:
    """Return the meter the bridge records against, or ``None`` when absent.

    A missing metrics SDK must never break a run: every emit helper treats
    ``None`` (or any error) as a no-op.
    """
    try:
        from opentelemetry import metrics

        provider = metrics.get_meter_provider()
        if provider is None:
            return None
        return provider.get_meter("modulo.otel_bridge", version="0.1.0")
    except Exception:
        _log.debug("otel_bridge.metrics.meter_unavailable", exc_info=True)
        return None


def get_instrument(name: str) -> Any | None:
    """Return the lazily-created handle for a registry instrument, or ``None``."""
    spec = _INSTRUMENTS_BY_NAME.get(name)
    if spec is None:
        raise KeyError(f"{name!r} is not declared in INSTRUMENT_REGISTRY")
    with _handles_lock:
        handle = _handles.get(name)
        if handle is not None:
            return handle
    meter = get_meter()
    if meter is None:
        return None
    try:
        if spec.kind == "counter":
            handle = meter.create_counter(name=spec.name, description=spec.description, unit=spec.unit)
        elif spec.kind == "histogram":
            handle = meter.create_histogram(name=spec.name, description=spec.description, unit=spec.unit)
        elif spec.kind == "gauge":
            handle = meter.create_gauge(name=spec.name, description=spec.description, unit=spec.unit)
        else:  # pragma: no cover - registry is static, guarded by the oracle test
            raise ValueError(f"unknown instrument kind {spec.kind!r}")
    except Exception:
        _log.debug("otel_bridge.metrics.instrument_unavailable name=%s", name, exc_info=True)
        return None
    with _handles_lock:
        _handles[name] = handle
    return handle


def reset_instrument_handles() -> None:
    """Drop cached handles and live counters (tests / a provider swap)."""
    with _handles_lock:
        _handles.clear()
        _active_runs.clear()


def record_pipeline_run(*, pipeline_name: str, status: str, duration_seconds: float) -> None:
    """Record one finished pipeline run: duration histogram + runs counter."""
    try:
        histogram = get_instrument("modulo_pipeline_duration_seconds")
        if histogram is not None:
            histogram.record(
                max(float(duration_seconds), 0.0),
                {"span_name": "pipeline.run", "pipeline_name": pipeline_name},
            )
        counter = get_instrument("modulo_runs_total")
        if counter is not None:
            counter.add(1, {"pipeline_name": pipeline_name, "status": status})
    except Exception:
        _log.debug("otel_bridge.metrics.record_pipeline_run_failed", exc_info=True)


def record_node_duration(*, pipeline_name: str, node_name: str, duration_seconds: float) -> None:
    """Record one finished graph node's duration."""
    try:
        histogram = get_instrument("modulo_node_duration_seconds")
        if histogram is None:
            return
        histogram.record(
            max(float(duration_seconds), 0.0),
            {"span_name": "node.execute", "pipeline_name": pipeline_name, "node_name": node_name},
        )
    except Exception:
        _log.debug("otel_bridge.metrics.record_node_duration_failed", exc_info=True)


def record_llm_tokens(
    *,
    cost_org_id: str,
    cost_pipeline_id: str,
    cost_model_id: str,
    llm_type: str,
    tokens: int,
) -> None:
    """Record LLM token consumption for the cost dashboard's token panels."""
    if tokens <= 0:
        return
    try:
        counter = get_instrument("modulo_llm_tokens_total")
        if counter is None:
            return
        counter.add(
            int(tokens),
            {
                "cost_org_id": cost_org_id,
                "cost_pipeline_id": cost_pipeline_id,
                "cost_model_id": cost_model_id,
                "llm_type": llm_type,
            },
        )
    except Exception:
        _log.debug("otel_bridge.metrics.record_llm_tokens_failed", exc_info=True)


def record_cost_usd(*, cost_org_id: str, cost_pipeline_id: str, cost_model_id: str, usd: float) -> None:
    """Record finalised LLM spend.

    Emitted by the cost controller once a run's spend is finalised; the bridge
    deliberately does not price tokens (pricing is business logic).
    """
    try:
        counter = get_instrument("modulo_cost_usd_total")
        if counter is None:
            return
        counter.add(
            max(float(usd), 0.0),
            {
                "cost_org_id": cost_org_id,
                "cost_pipeline_id": cost_pipeline_id,
                "cost_model_id": cost_model_id,
            },
        )
    except Exception:
        _log.debug("otel_bridge.metrics.record_cost_usd_failed", exc_info=True)


def record_hitl_review(*, pipeline_name: str, hitl_status: str) -> None:
    """Record one HITL gate transition (reached|approved|rejected|expired)."""
    try:
        counter = get_instrument("modulo_hitl_reviews_total")
        if counter is None:
            return
        counter.add(1, {"pipeline_name": pipeline_name, "hitl_status": hitl_status})
    except Exception:
        _log.debug("otel_bridge.metrics.record_hitl_review_failed", exc_info=True)


def record_hitl_review_time(*, pipeline_name: str, seconds: float) -> None:
    """Record how long a HITL gate waited for a human decision."""
    try:
        histogram = get_instrument("modulo_hitl_review_time_seconds")
        if histogram is None:
            return
        histogram.record(max(float(seconds), 0.0), {"pipeline_name": pipeline_name})
    except Exception:
        _log.debug("otel_bridge.metrics.record_hitl_review_time_failed", exc_info=True)


def record_hitl_claim_token(*, pipeline_name: str, status: str) -> None:
    """Record a HITL claim-token lifecycle event (claimed|expired)."""
    try:
        counter = get_instrument("modulo_hitl_claim_tokens_total")
        if counter is None:
            return
        counter.add(1, {"pipeline_name": pipeline_name, "status": status})
    except Exception:
        _log.debug("otel_bridge.metrics.record_hitl_claim_token_failed", exc_info=True)


def record_run_queue_wait(*, pipeline_name: str, seconds: float) -> None:
    """Record the time a run waited between claim and execution start."""
    try:
        histogram = get_instrument("modulo_run_queue_wait_seconds")
        if histogram is None:
            return
        histogram.record(max(float(seconds), 0.0), {"pipeline_name": pipeline_name})
    except Exception:
        _log.debug("otel_bridge.metrics.record_run_queue_wait_failed", exc_info=True)


def run_started(*, pipeline_name: str) -> None:
    """Mark one run as executing; sets the active-runs gauge for that pipeline."""
    try:
        with _handles_lock:
            _active_runs[pipeline_name] = _active_runs.get(pipeline_name, 0) + 1
            active = _active_runs[pipeline_name]
        gauge = get_instrument("modulo_runs_active")
        if gauge is not None:
            gauge.set(active, {"pipeline_name": pipeline_name})
    except Exception:
        _log.debug("otel_bridge.metrics.run_started_failed", exc_info=True)


def run_finished(*, pipeline_name: str) -> None:
    """Mark one run as no longer executing; re-sets the active-runs gauge."""
    try:
        with _handles_lock:
            _active_runs[pipeline_name] = max(_active_runs.get(pipeline_name, 0) - 1, 0)
            active = _active_runs[pipeline_name]
        gauge = get_instrument("modulo_runs_active")
        if gauge is not None:
            gauge.set(active, {"pipeline_name": pipeline_name})
    except Exception:
        _log.debug("otel_bridge.metrics.run_finished_failed", exc_info=True)
