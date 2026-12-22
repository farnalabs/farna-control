"""Per-phase boot timing instrumentation.

Product boot time is a customer-facing metric and the input HA failover
planning is designed around. This module records one structured log record per
boot phase - ```startup.timing``` - plus one ```startup.timing.total``` summary
record, on EVERY boot, to the ```farna.api.main``` logger. It is cheap (a
monotonic clock read and one log record per phase), carries no secrets, and
never raises into the boot path.

Phases are recorded either as sequential checkpoints (``process_start_to_config``,
``migrations``, ``role_bootstrap``, ``seeds``, ``checkpointer``) or as an
explicit span (``worker_registration``, emitting from the SAQ worker processes).
The readiness route reports the boot-to-first-readiness span the first time it
evaluates readiness, so the total captures the whole path up to a serving
backend.

Process-start offset: the app uses ```psutil.Process().create_time()``` when
available (ms resolution on Linux) and falls back to the monotonic clock anchor
taken when this module is first imported. The fallback over-reports nothing: it
measures from import rather than process creation, which is a lower bound on
the true process-start-to-config time.
"""

from __future__ import annotations

import json
import logging
import time
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import UTC, datetime
from typing import Any

_log = logging.getLogger("farna.api.main")

#: Anchor taken at import time. ``psutil`` is used for the true process start
#: (where available); this monotonic anchor is the fallback.
_IMPORT_MONOTONIC = time.monotonic()


def _process_start_monotonic() -> float:
    """Return the monotonic-clock time the current process started, best effort.

    ``psutil.Process().create_time()`` is wall-clock seconds since the epoch;
    converting it through the current wall/monotonic delta gives a monotonic
    equivalent. If psutil is missing or raises, fall back to the module import
    anchor (a lower bound, never a fabricated zero).
    """
    try:
        import psutil  # type: ignore[import-untyped]

        created_wall = float(psutil.Process().create_time())
        now_wall = time.time()
        now_mono = time.monotonic()
        elapsed_since_start = max(0.0, now_wall - created_wall)
        return now_mono - elapsed_since_start
    except Exception:
        return _IMPORT_MONOTONIC


_PROCESS_START_MONOTONIC = _process_start_monotonic()

#: Per-process, incrementing sequence number so a consumer can order the
#: records even if the log pipeline reorders timestamps.
_sequence = 0

#: Times (monotonic seconds) at which the app first became config-ready and
#: first answered readiness, for the total summary. Reset per process.
_config_ready_monotonic: float | None = None
#: Triggers for which the total summary has already been emitted. Idempotent
#: per process so repeated lifespan entries (tests) do not spam totals.
_emitted_triggers: set[str] = set()


def _next_seq() -> int:
    global _sequence
    _sequence += 1
    return _sequence


def record_timing(phase: str, *, duration_ms: float, since_process_start_ms: float | None = None, **fields: Any) -> None:
    """Emit one ``startup.timing`` record for a boot phase.

    ``duration_ms`` is the phase's own elapsed time; ``since_process_start_ms``
    is the elapsed time from process start to the END of this phase (the
    cumulative checkpoint), which is what a boot timeline reads. Extra keyword
    fields are attached verbatim and must never carry credentials.
    """
    extra: dict[str, Any] = {
        "phase": phase,
        "duration_ms": round(duration_ms, 1),
        "seq": _next_seq(),
    }
    if since_process_start_ms is not None:
        extra["since_process_start_ms"] = round(since_process_start_ms, 1)
    extra.update(fields)
    _emit("startup.timing", extra)


def _elapsed_ms(anchor_monotonic: float) -> float:
    return (time.monotonic() - anchor_monotonic) * 1000.0


def _emit(record_name: str, extra: dict[str, Any]) -> None:
    """Emit one structured timing record, even from a worker with no logging config.

    The API process configures JSON logging in its lifespan; the SAQ workers do
    not (their root logger stays at WARNING with no handlers), so a plain
    ``logger.info`` would be silently dropped there. When INFO is not enabled we
    still emit the same structured JSON record to stdout, so every process that
    starts emits its boot timings.
    """
    if _log.isEnabledFor(logging.INFO):
        _log.info(record_name, extra=extra)
        return
    payload: dict[str, Any] = {
        "timestamp": datetime.now(UTC).isoformat(),
        "level": "INFO",
        "logger": "farna.api.main",
        "message": record_name,
        **extra,
    }
    print(json.dumps(payload), flush=True)  # noqa: T201 - structured boot timing line


@contextmanager
def timing_phase(phase: str, **fields: Any) -> Iterator[None]:
    """Time a block and emit one ``startup.timing`` record on exit.

    The record's ``since_process_start_ms`` is measured at block exit, so the
    cumulative timeline is accurate even when phases are nested or sequential.
    Exceptions propagate unchanged (the timing record still fires).
    """
    start = time.monotonic()
    try:
        yield
    finally:
        record_timing(
            phase,
            duration_ms=(time.monotonic() - start) * 1000.0,
            since_process_start_ms=_elapsed_ms(_PROCESS_START_MONOTONIC),
            **fields,
        )


def mark_config_ready() -> None:
    """Record that settings/config finished loading (the process_start_to_config phase)."""
    global _config_ready_monotonic
    now = time.monotonic()
    _config_ready_monotonic = now
    elapsed_ms = (now - _PROCESS_START_MONOTONIC) * 1000.0
    record_timing(
        "process_start_to_config",
        duration_ms=elapsed_ms,
        since_process_start_ms=elapsed_ms,
    )


def emit_total(*, trigger: str) -> None:
    """Emit the ``startup.timing.total`` summary once the first phase-complete point is reached.

    Called from the lifespan once boot work finishes (``trigger="lifespan_ready"``)
    and from the readiness route on the first 200 (``trigger="first_readiness"``).
    Idempotent per trigger: only the first call for each emits.
    """
    if trigger in _emitted_triggers:
        return
    _emitted_triggers.add(trigger)
    elapsed = _elapsed_ms(_PROCESS_START_MONOTONIC)
    config_ms = None
    if _config_ready_monotonic is not None:
        config_ms = round((_config_ready_monotonic - _PROCESS_START_MONOTONIC) * 1000.0, 1)
    extra: dict[str, Any] = {
        "trigger": trigger,
        "total_ms": round(elapsed, 1),
        "seq": _next_seq(),
    }
    if config_ms is not None:
        extra["process_start_to_config_ms"] = config_ms
    _emit("startup.timing.total", extra)


class PhaseTimer:
    """Stopwatch that emits one ``startup.timing`` record when ``finish`` is called.

    Used where a phase spans existing code that should not be re-indented into a
    ``with`` block (keeps the diff to the boot path minimal).
    """

    def __init__(self, phase: str, **fields: Any) -> None:
        self._phase = phase
        self._fields = fields
        self._start = time.monotonic()

    def finish(self) -> None:
        """Emit the phase record with the elapsed time and cumulative checkpoint."""
        record_timing(
            self._phase,
            duration_ms=(time.monotonic() - self._start) * 1000.0,
            since_process_start_ms=_elapsed_ms(_PROCESS_START_MONOTONIC),
            **self._fields,
        )
