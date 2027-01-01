"""Tests for the FAR-3028 per-phase boot timing instrumentation.

The instrumentation emits one structured ``startup.timing`` record per boot
phase plus a ``startup.timing.total`` summary. It must be cheap, carry no
secrets, never raise into the boot path, and remain idempotent per trigger.
"""

from __future__ import annotations

import json
import logging
import sys
import time
from collections.abc import Iterator
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest
from fastapi import Response

from farna.core import boot_timing

_LOGGER = "farna.api.main"


def _records(caplog: pytest.LogCaptureFixture, message: str) -> list[logging.LogRecord]:
    return [record for record in caplog.records if record.name == _LOGGER and record.getMessage() == message]


@pytest.fixture(autouse=True)
def _restore_root_logging() -> Iterator[None]:
    # The lifespan tests call configure_logging(), which attaches the canonical
    # logging pipeline to the root logger; restore the previous handlers so no
    # later test sees a duplicate ErrorTrackingLogHandler.
    root = logging.getLogger()
    handlers = list(root.handlers)
    level = root.level
    yield
    for handler in list(root.handlers):
        root.removeHandler(handler)
    for handler in handlers:
        root.addHandler(handler)
    root.setLevel(level)


@pytest.fixture(autouse=True)
def _fresh_timeline(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(boot_timing, "_sequence", 0)
    monkeypatch.setattr(boot_timing, "_config_ready_monotonic", None)
    monkeypatch.setattr(boot_timing, "_emitted_triggers", set())
    monkeypatch.setattr(boot_timing, "_PROCESS_START_MONOTONIC", time.monotonic())


def test_record_timing_without_cumulative_elapsed(caplog: pytest.LogCaptureFixture) -> None:
    with caplog.at_level(logging.INFO, logger=_LOGGER):
        boot_timing.record_timing("custom_phase", duration_ms=12.345)
    records = _records(caplog, "startup.timing")
    assert len(records) == 1
    assert records[0].phase == "custom_phase"
    assert records[0].duration_ms == pytest.approx(12.3)
    assert not hasattr(records[0], "since_process_start_ms")


def test_record_timing_with_cumulative_elapsed_and_fields(caplog: pytest.LogCaptureFixture) -> None:
    with caplog.at_level(logging.INFO, logger=_LOGGER):
        boot_timing.record_timing("custom_phase", duration_ms=5.0, since_process_start_ms=99.96, role="saq_worker")
    records = _records(caplog, "startup.timing")
    assert len(records) == 1
    assert records[0].since_process_start_ms == 100.0
    assert records[0].role == "saq_worker"


def test_timing_phase_emits_duration_and_cumulative_checkpoint(caplog: pytest.LogCaptureFixture) -> None:
    with caplog.at_level(logging.INFO, logger=_LOGGER), boot_timing.timing_phase("migrations", extra_field="x"):
        pass
    records = _records(caplog, "startup.timing")
    assert len(records) == 1
    assert records[0].phase == "migrations"
    assert records[0].extra_field == "x"
    assert records[0].duration_ms >= 0.0
    assert records[0].since_process_start_ms >= 0.0


def test_timing_phase_records_even_when_block_raises(caplog: pytest.LogCaptureFixture) -> None:
    with caplog.at_level(logging.INFO, logger=_LOGGER), pytest.raises(ValueError, match="boom"), boot_timing.timing_phase("failing_phase"):
        raise ValueError("boom")
    records = _records(caplog, "startup.timing")
    assert len(records) == 1
    assert records[0].phase == "failing_phase"


def test_mark_config_ready_emits_process_start_to_config(caplog: pytest.LogCaptureFixture) -> None:
    with caplog.at_level(logging.INFO, logger=_LOGGER):
        boot_timing.mark_config_ready()
    records = _records(caplog, "startup.timing")
    assert len(records) == 1
    assert records[0].phase == "process_start_to_config"
    assert records[0].since_process_start_ms == records[0].duration_ms


def test_mark_config_ready_reads_monotonic_once(
    caplog: pytest.LogCaptureFixture,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    timestamps = iter([101.25, 101.75])
    clock_reads = 0

    def fake_monotonic() -> float:
        nonlocal clock_reads
        clock_reads += 1
        return next(timestamps)

    monkeypatch.setattr(boot_timing, "_PROCESS_START_MONOTONIC", 100.0)
    monkeypatch.setattr(boot_timing, "time", SimpleNamespace(monotonic=fake_monotonic))
    with caplog.at_level(logging.INFO, logger=_LOGGER):
        boot_timing.mark_config_ready()
    records = _records(caplog, "startup.timing")
    assert clock_reads == 1
    assert len(records) == 1
    assert records[0].duration_ms == 1250.0
    assert records[0].since_process_start_ms == 1250.0


def test_emit_total_includes_config_ms_when_marked(caplog: pytest.LogCaptureFixture) -> None:
    boot_timing.mark_config_ready()
    with caplog.at_level(logging.INFO, logger=_LOGGER):
        boot_timing.emit_total(trigger="lifespan_ready")
    totals = _records(caplog, "startup.timing.total")
    assert len(totals) == 1
    assert totals[0].trigger == "lifespan_ready"
    assert "process_start_to_config_ms" in totals[0].__dict__


def test_emit_total_omits_config_ms_when_not_marked(caplog: pytest.LogCaptureFixture) -> None:
    with caplog.at_level(logging.INFO, logger=_LOGGER):
        boot_timing.emit_total(trigger="lifespan_ready")
    totals = _records(caplog, "startup.timing.total")
    assert len(totals) == 1
    assert "process_start_to_config_ms" not in totals[0].__dict__


def test_emit_total_is_idempotent_per_trigger(caplog: pytest.LogCaptureFixture) -> None:
    with caplog.at_level(logging.INFO, logger=_LOGGER):
        boot_timing.emit_total(trigger="first_readiness")
        boot_timing.emit_total(trigger="first_readiness")
        boot_timing.emit_total(trigger="lifespan_ready")
    totals = _records(caplog, "startup.timing.total")
    triggers = [record.trigger for record in totals]
    assert triggers == ["first_readiness", "lifespan_ready"]


def test_fallback_emits_structured_json_when_info_disabled(
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(boot_timing._log, "isEnabledFor", lambda level: False)
    boot_timing.record_timing("worker_registration", duration_ms=4.0, since_process_start_ms=5.0, role="saq_worker")
    lines = capsys.readouterr().out.strip().splitlines()
    payload = json.loads(lines[-1])
    assert payload["message"] == "startup.timing"
    assert payload["logger"] == "farna.api.main"
    assert payload["phase"] == "worker_registration"
    assert payload["role"] == "saq_worker"


def test_emit_total_fallback_emits_structured_json_when_info_disabled(
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(boot_timing._log, "isEnabledFor", lambda level: False)
    boot_timing.emit_total(trigger="lifespan_ready")
    lines = capsys.readouterr().out.strip().splitlines()
    payload = json.loads(lines[-1])
    assert payload["message"] == "startup.timing.total"
    assert payload["trigger"] == "lifespan_ready"


def test_process_start_monotonic_uses_psutil_when_available(monkeypatch: pytest.MonkeyPatch) -> None:
    fake_time = SimpleNamespace(time=lambda: 1000.0, monotonic=lambda: 500.0)
    monkeypatch.setattr(boot_timing, "time", fake_time)
    fake_psutil = SimpleNamespace(Process=lambda: SimpleNamespace(create_time=lambda: 997.5))
    monkeypatch.setitem(sys.modules, "psutil", fake_psutil)
    start = boot_timing._process_start_monotonic()
    assert start == pytest.approx(497.5)


def test_process_start_monotonic_falls_back_when_psutil_missing(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setitem(sys.modules, "psutil", None)
    start = boot_timing._process_start_monotonic()
    assert start == boot_timing._IMPORT_MONOTONIC


@pytest.mark.anyio
async def test_worker_startup_hook_emits_worker_registration_phase(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    from farna.core import saq_worker

    impl = AsyncMock()
    monkeypatch.setattr(saq_worker, "_startup_event_bus_hook_impl", impl)
    with caplog.at_level(logging.INFO, logger=_LOGGER):
        await saq_worker._startup_event_bus_hook({})
    impl.assert_awaited_once_with({})
    records = _records(caplog, "startup.timing")
    assert len(records) == 1
    assert records[0].phase == "worker_registration"
    assert records[0].role == "saq_worker"


@pytest.mark.anyio
async def test_lifespan_emits_config_and_total_timings(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    from farna.api import main as main_module

    monkeypatch.setattr(main_module, "get_settings", lambda: object())
    monkeypatch.setattr(main_module, "validate_scim_boot_config", lambda settings: None)
    monkeypatch.setattr(main_module, "_configure_license_and_otel", lambda settings: None)
    monkeypatch.setattr(main_module, "_discover_plugins", lambda settings: None)
    monkeypatch.setattr(main_module, "_configure_capacity_platform_probe", lambda settings: None)
    monkeypatch.setattr(main_module, "_run_boot_guards_and_seeds", AsyncMock())
    monkeypatch.setattr(main_module, "_register_shutdown_manager", lambda settings: None)
    monkeypatch.setattr(main_module, "_start_background_tasks", AsyncMock(return_value={}))
    monkeypatch.setattr(main_module, "_teardown_tasks", AsyncMock())
    monkeypatch.setattr("farna.core.license_bootstrap.restore_persisted_license", AsyncMock())
    monkeypatch.setattr("farna.core.health_alerts.install_event_loop_stall_attribution", MagicMock())

    with caplog.at_level(logging.INFO, logger=_LOGGER):
        async with main_module._lifespan(main_module.app):
            pass

    phases = [record.phase for record in _records(caplog, "startup.timing")]
    assert "process_start_to_config" in phases
    triggers = [record.trigger for record in _records(caplog, "startup.timing.total")]
    assert "lifespan_ready" in triggers


@pytest.mark.anyio
async def test_readiness_route_emits_first_readiness_total(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    from farna.api.routes import health as health_routes

    ok_result = health_routes.ReadinessResponse(status="ok", version="0.0.0-test", uptime_seconds=0.1, checks={})
    monkeypatch.setattr(health_routes, "evaluate_readiness", AsyncMock(return_value=ok_result))
    with caplog.at_level(logging.INFO, logger=_LOGGER):
        result = await health_routes.readiness(Response(), None)
    assert result is ok_result
    triggers = [record.trigger for record in _records(caplog, "startup.timing.total")]
    assert triggers == ["first_readiness"]


@pytest.mark.anyio
async def test_readiness_route_does_not_emit_total_when_unavailable(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    from farna.api.routes import health as health_routes

    unavailable = health_routes.ReadinessResponse(status="unavailable", version="0.0.0-test", uptime_seconds=0.1, checks={})
    monkeypatch.setattr(health_routes, "evaluate_readiness", AsyncMock(return_value=unavailable))
    response = Response()
    with caplog.at_level(logging.INFO, logger=_LOGGER):
        result = await health_routes.readiness(response, None)
    assert result is unavailable
    assert response.status_code == 503
    assert not _records(caplog, "startup.timing.total")
