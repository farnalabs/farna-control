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
import hashlib
import logging
import os
import re
import threading
from dataclasses import dataclass
from typing import Any
from urllib.parse import urlparse, urlunparse

from opentelemetry import metrics, trace
from opentelemetry.exporter.otlp.proto.http.metric_exporter import OTLPMetricExporter
from opentelemetry.exporter.otlp.proto.http.trace_exporter import OTLPSpanExporter
from opentelemetry.sdk.metrics import MeterProvider
from opentelemetry.sdk.metrics.export import PeriodicExportingMetricReader
from opentelemetry.sdk.resources import Resource
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import BatchSpanProcessor, ConsoleSpanExporter, SimpleSpanProcessor

_log = logging.getLogger(__name__)

#: Product setting naming the OTLP traces collector. Unset by default: a
#: self-hosted / air-gapped instance must opt in explicitly.
TRACE_ENDPOINT_SETTING = "FARNA_CONTROL_OTLP_TRACES_ENDPOINT"

#: Standard OTel variable, honoured as a secondary spelling so a deployment
#: that already configures the SDK keeps working. It is the HTTP/protobuf
#: spelling: the exporter below is ``OTLPSpanExporter`` from
#: ``opentelemetry-exporter-otlp-proto-http``, whose default port is 4318 and
#: whose default path is ``/v1/traces`` (the gRPC exporter, port 4317, is a
#: different protocol and must not be pointed at this setting).
TRACE_ENDPOINT_ENV = "OTEL_EXPORTER_OTLP_ENDPOINT"

#: OTLP/HTTP metrics endpoint. When unset it is DERIVED from the traces
#: endpoint by swapping the trailing ``/v1/traces`` signal path for
#: ``/v1/metrics`` - the collector serves both signals on one port, but each
#: signal has its own path. Passing the traces URL to the metric exporter
#: verbatim (the pre-gate behaviour) made every batch POST to ``/v1/traces``,
#: where the collector's trace pipeline discards it: no metric ever arrived.
METRICS_ENDPOINT_ENV = "OTEL_EXPORTER_OTLP_METRICS_ENDPOINT"

#: The trailing OTLP signal path (``/v1/traces``, ``/v1/metrics``, ``/v1/logs``).
_SIGNAL_PATH_RE = re.compile(r"/v1/(?:traces|metrics|logs)/?$")

#: Terminal run statuses that count as a SUCCESSFUL run for the SLO.
_SUCCESSFUL_RUN_STATUSES = frozenset({"complete"})

#: The installed MeterProvider, so shutdown can flush and close it.
_meter_provider: MeterProvider | None = None

#: The "metrics are unconfigured" warning is logged once per process, not once
#: per emit: an unconfigured deployment emits thousands of metrics per run.
_proxy_warning_logged = False


def anonymise_id(raw: str | None) -> str | None:
    """Truncated SHA-256 used for BOTH span attributes and metric label values.

    One implementation so a tenant/pipeline id is exported as the same 16-hex
    value on a span and on a metric - correlate-able within a batch, not
    linkable to an instance, and bounded cardinality per export.
    """
    if raw is None:
        return None
    return hashlib.sha256(raw.encode()).hexdigest()[:16]


def resolve_trace_endpoint() -> str | None:
    """Return the explicitly configured OTLP traces endpoint, or ``None``.

    Preference order: the product setting as Pydantic resolved it
    (``Settings.otlp_traces_endpoint``, which reads ``.env`` as well as the
    process environment), then the raw environment spelling
    ``FARNA_CONTROL_OTLP_TRACES_ENDPOINT``, then the standard
    ``OTEL_EXPORTER_OTLP_ENDPOINT``. All unset (or blank) returns ``None`` and
    no OTLP exporter is created - telemetry stays local.
    """
    try:
        from farna.settings import get_settings

        value = str(get_settings().otlp_traces_endpoint or "").strip()
        if value:
            return value
    except Exception:
        # Settings may be unavailable in a bare unit-test context; the env
        # spellings below still resolve. Never let this break startup.
        _log.debug("otel_bridge.settings_endpoint_unavailable", exc_info=True)
    for name in (TRACE_ENDPOINT_SETTING, TRACE_ENDPOINT_ENV):
        value = os.environ.get(name, "").strip()
        if value:
            return value
    return None


def signal_endpoint(endpoint: str, signal: str) -> str:
    """Return *endpoint* with its OTLP signal path set to ``/v1/<signal>``.

    A collector base URL (``http://collector:4318``) gains the signal path; a
    full signal URL (``http://collector:4318/v1/traces``) has only that path
    rewritten, so a path prefix in front of it survives. This is what keeps the
    metric exporter off the trace pipeline: posting a metrics batch to
    ``/v1/traces`` is silently dropped by the collector.
    """
    base = endpoint.rstrip("/")
    match = _SIGNAL_PATH_RE.search(base)
    if match is not None:
        base = base[: match.start()]
    return f"{base}/v1/{signal}"


def resolve_metrics_endpoint(trace_endpoint: str | None) -> str | None:
    """Return the OTLP/HTTP metrics endpoint, or ``None`` when unconfigured.

    An explicit ``OTEL_EXPORTER_OTLP_METRICS_ENDPOINT`` always wins (the
    operator named a metrics URL outright). Otherwise the traces endpoint is
    reused with its signal path rewritten to ``/v1/metrics`` - one collector
    port, the correct path for the signal. ``None`` means telemetry is off.
    """
    explicit = os.environ.get(METRICS_ENDPOINT_ENV, "").strip()
    if explicit:
        return explicit
    if not trace_endpoint:
        return None
    return signal_endpoint(trace_endpoint, "metrics")


def normalize_run_outcome(status: str | None) -> str:
    """Map a committed run status onto the SLI's ``ok`` / ``error`` buckets.

    Only a ``complete`` run is ``ok``. Every other committed TERMINAL status
    (``failed``, ``cancelled``, ``rejected``, ``check_failed``, ...) counts as
    ``error``, because the SLO is "runs that terminated successfully".
    """
    return "ok" if (status or "").strip().lower() in _SUCCESSFUL_RUN_STATUSES else "error"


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

    Call once at application startup before any spans are created. Safe to call
    again to reconfigure (``toggle_telemetry`` relies on this): it shuts the
    previous providers down and swaps in fresh ones. The tracer provider is
    replaced through ``trace.set_tracer_provider``. The meter provider is stored
    on the module handle (``_meter_provider``) rather than relying on
    ``metrics.set_meter_provider`` being callable again - that setter is
    once-per-process, so ``get_meter`` resolves the live provider from the
    handle. This is what makes a disable -> re-enable actually restore metrics.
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

    global _meter_provider
    metrics_endpoint = resolve_metrics_endpoint(otlp_endpoint)
    if metrics_endpoint:
        try:
            metric_exporter = OTLPMetricExporter(endpoint=metrics_endpoint)
            _meter_provider = MeterProvider(
                resource=resource,
                metric_readers=[PeriodicExportingMetricReader(metric_exporter)],
            )
            metrics.set_meter_provider(_meter_provider)
            _log.info("OTel metrics exporter configured: endpoint=%s", _sanitise_url(metrics_endpoint))
        except asyncio.CancelledError:
            raise
        except Exception:
            _log.exception("Failed to configure OTLP metrics exporter at %s", _sanitise_url(metrics_endpoint))
            _meter_provider = None
    else:
        _meter_provider = None
        _log.info("OTel metrics exporter is disabled: no explicit endpoint configured")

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
    global _meter_provider
    meter_provider, _meter_provider = _meter_provider, None
    if meter_provider is not None:
        try:
            meter_provider.shutdown()
        except asyncio.CancelledError:
            raise
        except Exception:
            _log.exception("Failed to shut down OTel meter provider")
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
# are also the Prometheus series names: ``configs/otel-collector.yml`` sets NO
# ``namespace`` (the instruments are already ``modulo_``-prefixed) and
# ``add_metric_suffixes: false``, so the exporter emits the name verbatim, plus
# ``_bucket``/``_sum``/``_count`` for a histogram.
#
# ``tests/architecture/test_dashboard_instruments.py`` computes the exported
# names from that collector config, fails when a queried metric is not one of
# them, and fails when a queried instrument has no ``emitted_at`` production
# call site. When a panel needs a new metric: add the spec here, wire the emit
# call, then update the dashboard.


@dataclass(frozen=True)
class InstrumentSpec:
    """One metric instrument, exactly as the dashboards/SLOs address it."""

    name: str
    kind: str  # "counter" | "histogram" | "gauge"
    unit: str
    description: str
    labels: tuple[str, ...] = ()
    #: Dotted module paths (under ``backend/src``) whose production code calls
    #: this instrument's emit helper. The architecture oracle requires EVERY
    #: one of them to actually name the helper, so an instrument cannot be
    #: "declared" with no caller (the four that were declared-but-never-emitted
    #: is exactly the defect this field exists to catch) and deleting one of
    #: several call sites fails the oracle rather than passing on the others.
    emitted_at: tuple[str, ...] = ()


#: Dotted production-module paths reused across several registry entries. Named
#: constants keep the ``emitted_at`` declarations drift-free (one edit updates
#: every instrument that shares a call site) and avoid repeating the literal.
_MOD_FINALIZE = "farna.core.cost_controller.finalize"
_MOD_HITL_MANAGER = "farna.core.hitl_manager"
_MOD_OTEL_HANDLER = "farna.otel_bridge.handler"


INSTRUMENT_REGISTRY: tuple[InstrumentSpec, ...] = (
    # --- pipeline performance (configs/grafana/dashboards/pipeline-performance.json)
    InstrumentSpec(
        name="modulo_pipeline_duration_seconds",
        kind="histogram",
        unit="s",
        description="Wall-clock duration of a pipeline run, labelled span_name='pipeline.run'",
        labels=("span_name", "pipeline_name"),
        emitted_at=(_MOD_FINALIZE,),
    ),
    InstrumentSpec(
        name="modulo_node_duration_seconds",
        kind="histogram",
        unit="s",
        description="Wall-clock duration of a graph node, labelled span_name='node.execute'",
        labels=("span_name", "pipeline_name", "node_name"),
        emitted_at=(_MOD_OTEL_HANDLER,),
    ),
    InstrumentSpec(
        name="modulo_runs_total",
        kind="counter",
        unit="1",
        description="Pipeline runs that reached a terminal state, by status (ok|error)",
        labels=("pipeline_name", "status"),
        # ``finalize_cost`` writes it via ``record_pipeline_run``; every raw
        # terminal writer (the stale/slot sweeps, the reconcile terminalizers,
        # ``fail_run_terminal``) goes through its module's
        # ``_emit_terminal_run_telemetry`` post-commit wrapper instead.
        emitted_at=(
            _MOD_FINALIZE,
            "farna.core.cron_helpers",
            "farna.core.pipeline_execution",
            "farna.core.run_terminal_advance",
        ),
    ),
    InstrumentSpec(
        name="modulo_runs_active",
        kind="gauge",
        unit="1",
        description="Pipeline runs currently executing",
        labels=("pipeline_name",),
        emitted_at=(_MOD_OTEL_HANDLER,),
    ),
    # --- HITL review (configs/grafana/dashboards/hitl-review.json)
    InstrumentSpec(
        name="modulo_hitl_reviews_total",
        kind="counter",
        unit="1",
        description="HITL gate transitions, by hitl_status (reached|approved|rejected)",
        labels=("pipeline_name", "hitl_status"),
        emitted_at=(_MOD_HITL_MANAGER,),
    ),
    InstrumentSpec(
        name="modulo_hitl_review_time_seconds",
        kind="histogram",
        unit="s",
        description="Time a HITL gate waited for a human decision",
        labels=("pipeline_name",),
        emitted_at=(_MOD_HITL_MANAGER,),
    ),
    InstrumentSpec(
        name="modulo_hitl_reviews_active",
        kind="gauge",
        unit="1",
        description="HITL gates currently awaiting a human decision",
        labels=("pipeline_name",),
        emitted_at=(_MOD_HITL_MANAGER, _MOD_FINALIZE),
    ),
    InstrumentSpec(
        name="modulo_hitl_claim_tokens_total",
        kind="counter",
        unit="1",
        description="HITL claim-token lifecycle events, by status (claimed|expired)",
        labels=("pipeline_name", "status"),
        emitted_at=(_MOD_HITL_MANAGER,),
    ),
    # --- cost tracking (configs/grafana/dashboards/cost-tracking.json)
    InstrumentSpec(
        name="modulo_cost_usd_total",
        kind="counter",
        unit="USD",
        description="Finalised run spend in USD, by curated cost component (cost_model_id is a component key, not a model)",
        labels=("cost_org_id", "cost_pipeline_id", "cost_model_id"),
        emitted_at=(_MOD_FINALIZE,),
    ),
    InstrumentSpec(
        name="modulo_llm_tokens_total",
        kind="counter",
        unit="{token}",
        description="LLM tokens consumed, by llm_type (input|output); cost_org_id/cost_pipeline_id are anonymised, cost_model_id is the model name",
        labels=("cost_org_id", "cost_pipeline_id", "cost_model_id", "llm_type"),
        emitted_at=(_MOD_OTEL_HANDLER,),
    ),
    # --- SLO instruments (configs/grafana/alerting/, docs/observability.md)
    InstrumentSpec(
        name="modulo_run_queue_wait_seconds",
        kind="histogram",
        unit="s",
        description="Time a run waited in the queue between creation and being claimed for execution",
        labels=("pipeline_name",),
        emitted_at=("farna.core.pipeline_engine.executor_parts.admission",),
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
    """Return the meter the bridge records against, or ``None`` when unconfigured.

    The meter is resolved from this module's own ``_meter_provider`` handle, NOT
    from ``metrics.get_meter_provider()``. ``metrics.set_meter_provider()`` is
    once-per-process (opentelemetry-sdk >= 1.24): after ``toggle_telemetry(False)``
    shuts the provider down, a later re-enable installs a fresh provider into
    ``_meter_provider``, but the process-global still points at the dead one, so
    reading the global would keep handing back instruments bound to a shut-down
    provider. Our handle is swapped on every ``setup_otel()`` and cleared on
    ``shutdown_otel()``, so it always names the live provider.

    The OTel SDK's metrics API returns a ``_ProxyMeterProvider`` when no
    provider has been installed. That proxy silently swallows every record, so
    treating "not ``None``" as "configured" - the previous check - meant every
    helper wrote into a no-op and no series ever reached the collector. When
    ``_meter_provider`` is unset the helpers take their documented no-op path,
    with one warning per process when the global is still the unconfigured proxy.

    A missing metrics SDK must never break a run: every emit helper treats
    ``None`` (or any error) as a no-op.
    """
    global _proxy_warning_logged
    try:
        provider = _meter_provider
        if provider is None:
            if not _proxy_warning_logged:
                from opentelemetry.metrics._internal import _ProxyMeterProvider

                global_provider = metrics.get_meter_provider()
                if global_provider is None or isinstance(global_provider, _ProxyMeterProvider):
                    _log.warning("OTel metrics are unconfigured (no MeterProvider installed); metric helpers are no-ops. Set an OTLP endpoint to export them.")
                    _proxy_warning_logged = True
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
    """Record finalised run spend, per curate component.

    Emitted by the cost controller once a run's spend is finalised; the bridge
    deliberately does not price tokens (pricing is business logic).

    Label contract: ``cost_org_id`` / ``cost_pipeline_id`` are the SAME
    truncated SHA-256 values the spans carry (never raw tenant UUIDs - both the
    anonymisation contract and Prometheus cardinality depend on it), and
    ``cost_model_id`` is a CURATED cost-component key (``llm_tokens``,
    ``sandbox_infra``, ...), not a model name. The controller finalises spend
    without knowing which model produced the tokens; per-model volume lives on
    ``modulo_llm_tokens_total``, where the model IS known.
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


def set_hitl_reviews_active(*, pipeline_name: str, active: int) -> None:
    """Set the pending-gates gauge to an ABSOLUTE level for one pipeline.

    The gauge used to be a process-local counter incremented where GATES FIRE
    (the worker) and decremented where they are decided (the API): two process
    memories, so the worker's count only ever grew and ``sum(...)`` never
    returned to zero. The level is now computed from the database by the caller
    (``HITLManager.sync_active_gauge`` / the terminal finaliser) and SET here,
    so every process publishes the same authoritative count and expiry,
    supersede and cancellation bring it down instead of leaking a +1 forever.

    ``max(active, 0)`` is defensive only - a count cannot be negative.
    """
    try:
        gauge = get_instrument("modulo_hitl_reviews_active")
        if gauge is not None:
            gauge.set(max(int(active), 0), {"pipeline_name": pipeline_name})
    except Exception:
        _log.debug("otel_bridge.metrics.set_hitl_reviews_active_failed", exc_info=True)


def record_run_queue_wait(*, pipeline_name: str, seconds: float) -> None:
    """Record how long a run sat in the queue before it was claimed.

    Measured at the claim transition (``pending`` -> ``running``) as
    ``claimed_at - run.created_at``; that is the "a run starts within 50s"
    SLO window, and the claim is the only point where both ends are known.
    """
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
