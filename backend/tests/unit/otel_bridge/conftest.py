"""Shared fixtures and helpers for otel_bridge unit tests."""

from collections.abc import Generator
from typing import Any

import pytest
from opentelemetry import trace
from opentelemetry.metrics import _internal as metrics_internal
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.util._once import Once

from farna.otel_bridge import export as export_module
from farna.otel_bridge.export import shutdown_otel


def reset_global_provider() -> None:
    """Replace the global TracerProvider AND MeterProvider.

    OTel allows set_tracer_provider() / set_meter_provider() to be called only
    once per process, so the internal Once guards must be reset before swapping
    the providers. They are assigned directly (not via the setters) so the fresh
    guards stay unconsumed, letting each test's setup_otel() call take effect.
    The metrics slot is reset to ``None`` so ``get_meter_provider()`` yields the
    SDK's ``_ProxyMeterProvider`` again - the unconfigured state.
    """
    trace._TRACER_PROVIDER_SET_ONCE = Once()
    trace._TRACER_PROVIDER = TracerProvider()
    metrics_internal._METER_PROVIDER_SET_ONCE = Once()
    metrics_internal._METER_PROVIDER = None
    export_module._meter_provider = None
    export_module._proxy_warning_logged = False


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
