"""Shared fixtures and helpers for otel_bridge unit tests."""

from collections.abc import Generator
from typing import Any

import pytest
from opentelemetry import trace
from opentelemetry.metrics import _internal as metrics_internal
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.util._once import Once

from farna.core.cost_controller.breakdown import metrics as cost_breakdown_metrics
from farna.otel_bridge import export as export_module
from farna.otel_bridge.export import shutdown_otel

#: Every lazily-cached counter/gauge handle in ``cost_controller.breakdown.metrics``.
#: Each handle is bound to the meter provider that was live when it was first
#: initialised, so a provider swap must drop them or a later cost-controller test
#: records into the previous test's provider (observed as
#: ``TypeError: '>=' not supported between 'int' and 'MagicMock'`` when the cost
#: suites run after these tests, whose provider is built on a MagicMock reader).
_COST_BREAKDOWN_HANDLES = (
    "_check_errors_total",
    "_clamped_total",
    "_out_of_band_high_total",
    "_settings_warning_total",
    "_fallback_legacy_total",
    "_ledger_clamped_total",
    "_ledger_refused_clamped_total",
    "_finalize_deferred_total",
    "_limit_refused_total",
    "_duplicate_terminal_total",
    "_probe_mismatch_runs_total",
    "_probe_total_eq_mismatch_total",
    "_probe_clamped_skip_total",
    "_probe_missing_ledger_row_total",
    "_probe_last_success_ts",
    "_schema_drift_total",
)


def reset_global_provider() -> None:
    """Replace the global TracerProvider AND MeterProvider.

    OTel allows set_tracer_provider() / set_meter_provider() to be called only
    once per process, so the internal Once guards must be reset before swapping
    the providers. They are assigned directly (not via the setters) so the fresh
    guards stay unconsumed, letting each test's setup_otel() call take effect.
    The metrics slot is reset to a FRESH ``_ProxyMeterProvider`` - the
    unconfigured state, and a provider whose instruments swallow every record -
    rather than ``None`` so ``get_meter_provider()`` never reuses a proxy that a
    previous test already handed out.

    Cached instrument handles are dropped too: ``export._handles`` and the
    cost-controller breakdown handles are bound to whichever provider was live
    when first created, so leaving them cached makes a later test record into
    the provider this reset is replacing.
    """
    trace._TRACER_PROVIDER_SET_ONCE = Once()
    trace._TRACER_PROVIDER = TracerProvider()
    metrics_internal._METER_PROVIDER_SET_ONCE = Once()
    metrics_internal._METER_PROVIDER = metrics_internal._ProxyMeterProvider()
    export_module._meter_provider = None
    export_module._proxy_warning_logged = False
    export_module.reset_instrument_handles()
    for name in _COST_BREAKDOWN_HANDLES:
        setattr(cost_breakdown_metrics, name, None)


def span_processors(provider: TracerProvider) -> tuple[Any, ...]:
    return provider._active_span_processor._span_processors


@pytest.fixture(autouse=True)
def reset_otel() -> Generator[None, None, None]:
    """Reset the global TracerProvider before and after each test.

    Resetting before each test keeps the provider isolated between tests, and
    shutting down in teardown flushes and stops any OTLP BatchSpanProcessor
    background thread before the provider is replaced.
    """
    reset_global_provider()
    yield
    shutdown_otel()
    reset_global_provider()
