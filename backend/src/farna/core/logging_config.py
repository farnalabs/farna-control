"""Structured JSON logging configuration for Modulo.

Configures python-json-logger with:
- Standard fields: timestamp, level, logger, module, function, line
- correlation_id from middleware contextvar
- Configurable log level per module via FARNA_CONTROL_LOG_LEVEL env var
- Configurable per-module override via FARNA_CONTROL_LOG_LEVEL_<MODULE_PATH>
- Sensitive field redaction (keys, secrets, tokens → "***")
"""

import asyncio
import logging
import os
import sys
import time as _time
import traceback as tb_module
import uuid
from contextvars import ContextVar
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, ClassVar

from pythonjsonlogger.json import JsonFormatter
from sqlalchemy.exc import ProgrammingError

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

correlation_id_var: ContextVar[str | None] = ContextVar("correlation_id", default=None)
#: Organisation whose context an ERROR record is attributed to. Set ONLY at
#: the points where the organisation becomes known — the auth/principal
#: resolution dependencies (``farna.auth.dependencies.bind_principal_context``,
#: plus its catch-all re-bind in ``api/middleware/catch_all.py``) and the SAQ
#: worker's ``before_process`` hook (``core/saq_worker.py``). A record logged
#: while this is ``None`` is retained as an unattributed error record (absent
#: attribution), never guessed to a tenant organisation.
org_id_var: ContextVar[str | None] = ContextVar("org_id", default=None)
_UNATTRIBUTED_METRIC_EVENT = "ErrorTrackingLogHandler.unattributed_metric_failed"
UNATTRIBUTED_SUPPRESSION_SECONDS = 5.0
MAX_UNATTRIBUTED_SUPPRESSION_ENTRIES = 1024
UNATTRIBUTED_ADMISSION_WINDOW_SECONDS = 60.0
MAX_UNATTRIBUTED_DISTINCT_ADMISSIONS = 120
_unattributed_last_persisted: dict[str, float] = {}
_unattributed_admission_times: list[float] = []
_unattributed_system_role_warned = False


def _unattributed_key_is_suppressed(dedupe_key: str) -> bool:
    last = _unattributed_last_persisted.get(dedupe_key)
    return last is not None and _time.monotonic() - last < UNATTRIBUTED_SUPPRESSION_SECONDS


def _record_unattributed_persisted(dedupe_key: str) -> None:
    if dedupe_key not in _unattributed_last_persisted and len(_unattributed_last_persisted) >= MAX_UNATTRIBUTED_SUPPRESSION_ENTRIES:
        oldest = min(_unattributed_last_persisted, key=_unattributed_last_persisted.__getitem__)
        _unattributed_last_persisted.pop(oldest, None)
    _unattributed_last_persisted[dedupe_key] = _time.monotonic()


def _admit_unattributed_key(dedupe_key: str) -> bool:
    now = _time.monotonic()
    while _unattributed_admission_times and now - _unattributed_admission_times[0] >= UNATTRIBUTED_ADMISSION_WINDOW_SECONDS:
        _unattributed_admission_times.pop(0)
    if dedupe_key in _unattributed_last_persisted:
        return True
    if len(_unattributed_admission_times) >= MAX_UNATTRIBUTED_DISTINCT_ADMISSIONS:
        return False
    _unattributed_admission_times.append(now)
    return True


@dataclass(slots=True)
class RequestContext:
    method: str
    path: str
    status_code: int | None = None
    pending_records: list[logging.LogRecord] = field(default_factory=list)
    flushed: bool = False
    correlation_id: str | None = None


request_context_var: ContextVar[RequestContext | None] = ContextVar("request_context", default=None)


@dataclass(slots=True)
class UnattributedErrorPayload:
    route: str
    status_code: int
    error_class: str
    message: str
    method: str | None = None
    stacktrace: str | None = None
    context_json: dict[str, Any] | None = None
    level: str = "error"
    source: str = "backend"
    environment: str | None = None
    version: str | None = None


def _error_class_from_record(record: logging.LogRecord) -> str:
    exc_info = record.exc_info
    if exc_info and exc_info[0] is not None:
        return str(exc_info[0].__name__)
    declared = getattr(record, "error_class", None)
    if isinstance(declared, str) and declared:
        return declared
    return "LogRecord"


def _status_code_from_record(record: logging.LogRecord) -> int:
    raw = getattr(record, "status_code", None)
    if isinstance(raw, bool):
        return 0
    if isinstance(raw, int):
        return raw
    try:
        return int(raw) if raw is not None else 0
    except (TypeError, ValueError):
        return 0


def _resolve_unattributed_route(record: logging.LogRecord, request_ctx: RequestContext | None) -> str:
    declared = getattr(record, "route", None) or getattr(record, "path", None)
    if isinstance(declared, str) and declared:
        return declared
    if request_ctx is not None and request_ctx.path:
        return request_ctx.path
    return record.name


def _resolve_unattributed_method(record: logging.LogRecord, request_ctx: RequestContext | None) -> str | None:
    declared = getattr(record, "method", None)
    if isinstance(declared, str):
        return declared
    if request_ctx is not None:
        return request_ctx.method
    return None


def _resolve_unattributed_status(record: logging.LogRecord, request_ctx: RequestContext | None) -> int:
    status_code = _status_code_from_record(record)
    if status_code == 0 and request_ctx is not None and request_ctx.status_code is not None:
        status_code = request_ctx.status_code
    if status_code == 0 and record.exc_info:
        return 500
    return status_code


_log = logging.getLogger(__name__)


def record_unattributed_outcome(outcome: str, *, logger: logging.Logger, event: str) -> None:
    from farna.core.error_tracking import metrics as error_metrics

    try:
        error_metrics.record_unattributed_error_outcome(outcome)
    except Exception:
        logger.debug(event, exc_info=True, extra={"error_tracking_skip": True})


def _get_unattributed_session_factory() -> "async_sessionmaker[AsyncSession]":
    """Return the system session factory for unattributed error persistence.

    A seam so the unit suite can refuse a real system-database connection
    without replacing the general system session factory used by routes.
    """
    from farna.api.dependencies import get_or_create_system_session_factory

    return get_or_create_system_session_factory()


async def persist_unattributed_error(
    *,
    logger: logging.Logger,
    metric_event: str,
    failure_event: str,
    outer_failure_event: str,
    capacity_event: str,
    payload: UnattributedErrorPayload,
) -> bool:
    global _unattributed_system_role_warned
    from farna.api.dependencies import system_engine_is_fallback
    from farna.db.crud.error_tracking import record_unattributed_error, unattributed_dedupe_key

    dedupe_key = unattributed_dedupe_key(payload.route, payload.status_code, payload.error_class)
    if _unattributed_key_is_suppressed(dedupe_key):
        record_unattributed_outcome("suppressed", logger=logger, event=metric_event)
        return False
    if not _admit_unattributed_key(dedupe_key):
        record_unattributed_outcome("rate_limited", logger=logger, event=metric_event)
        return False
    if system_engine_is_fallback():
        record_unattributed_outcome("discarded", logger=logger, event=metric_event)
        if not _unattributed_system_role_warned:
            _unattributed_system_role_warned = True
            logger.error(
                "ErrorTrackingLogHandler.unattributed_system_role_missing reason=system_database_role_not_configured",
                extra={"error_tracking_skip": True},
            )
        return False

    try:
        factory = _get_unattributed_session_factory()
        async with factory() as session, session.begin():
            aggregate = await record_unattributed_error(
                session,
                route=payload.route,
                status_code=payload.status_code,
                error_class=payload.error_class,
                message=payload.message,
                method=payload.method,
                stacktrace=payload.stacktrace,
                context_json=payload.context_json,
                level=payload.level,
                source=payload.source,
                environment=payload.environment,
                version=payload.version,
            )
    except Exception as exc:
        record_unattributed_outcome("discarded", logger=logger, event=metric_event)
        logger.exception(
            "%s reason=%s: %s",
            failure_event,
            type(exc).__name__,
            exc,
            extra={"error_tracking_skip": True},
        )
        logger.exception(outer_failure_event, extra={"error_tracking_skip": True})
        return False
    if aggregate is None:
        record_unattributed_outcome("discarded", logger=logger, event=metric_event)
        logger.warning(capacity_event, extra={"error_tracking_skip": True})
        return False
    _record_unattributed_persisted(dedupe_key)
    record_unattributed_outcome("persisted", logger=logger, event=metric_event)
    return True


def discard_request_unattributed(request_context: RequestContext, reason: str) -> int:
    request_context.flushed = True
    discarded = len(request_context.pending_records)
    request_context.pending_records.clear()
    if discarded:
        record_unattributed_outcome("discarded", logger=_log, event=_UNATTRIBUTED_METRIC_EVENT)
        _log.warning(
            "ErrorTrackingLogHandler.request_discarded reason=%s count=%d",
            reason,
            discarded,
            extra={"error_tracking_skip": True},
        )
    return discarded


_SENSITIVE_KEYS: frozenset[str] = frozenset(
    {
        "api_key",
        "api_secret",
        "access_key",
        "secret_key",
        "token",
        "password",
        "passwd",
        "secret",
        "private_key",
        "credential",
        "fernet_key",
        "auth_token",
        "bearer_token",
        "refresh_token",
        "client_secret",
        "client_id",
        "session_key",
        "encryption_key",
    }
)


def redact_sensitive(extra: dict[str, Any]) -> dict[str, Any]:
    """Return a copy of *extra* with sensitive values replaced by '***'."""
    redacted: dict[str, Any] = {}
    for key, value in extra.items():
        if isinstance(key, str) and key.lower() in _SENSITIVE_KEYS:
            redacted[key] = "***"
        elif isinstance(value, dict):
            redacted[key] = redact_sensitive(value)
        else:
            redacted[key] = value
    return redacted


class CorrelationIdFilter(logging.Filter):
    """Inject correlation_id from contextvar into every log record."""

    def filter(self, record: logging.LogRecord) -> bool:
        cid = correlation_id_var.get()
        if cid is not None:
            record.correlation_id = cid
        else:
            record.correlation_id = ""
        return True


class SensitiveFieldFilter(logging.Filter):
    """Redact sensitive field values in the extra dict of each log record."""

    def filter(self, record: logging.LogRecord) -> bool:
        for key in _SENSITIVE_KEYS:
            if hasattr(record, key):
                setattr(record, key, "***")
        return True


class RedisMaintenanceNotificationFilter(logging.Filter):
    """Drop redis-py's per-connect ``MAINT_NOTIFICATIONS`` debug noise.

    redis-py 8.x attempts ``CLIENT MAINT_NOTIFICATIONS`` on every RESP3 connect
    (RESP3 is its default). When the server does not implement the command -
    ``redis:8-alpine`` does not - it logs one DEBUG failure per connection. BOTH
    client paths do this: the async ``redis.asyncio.connection`` logger and the
    sync ``redis.connection`` logger used by the readiness probe.

    Only that exact record is dropped, so every other redis diagnostic - including
    the connection-failure debug records newer redis-py versions add - survives,
    independent of the locked redis-py version.
    """

    _NOISE_PREFIX = "Failed to enable maintenance notifications"

    def filter(self, record: logging.LogRecord) -> bool:
        return not (record.name.startswith("redis") and record.getMessage().startswith(self._NOISE_PREFIX))


def _resolve_log_level(module_name: str) -> str:
    """Resolve log level for a module, checking per-module overrides first."""
    env_key = f"FARNA_CONTROL_LOG_LEVEL_{module_name.upper().replace('.', '_')}"
    override = os.environ.get(env_key)
    if override:
        return override.upper()
    return os.environ.get("FARNA_CONTROL_LOG_LEVEL", "INFO").upper()


def _log_async_emit_error(future: asyncio.Task[None]) -> None:
    """Log unhandled async emit errors; cancelled tasks have nothing to report.

    Cancellation is expected during loop/process shutdown and ``future.exception()``
    raises ``CancelledError`` on a cancelled task. Letting that escape the done
    callback makes asyncio emit an ERROR record that re-enters this handler.
    """
    try:
        exc = future.exception()
    except asyncio.CancelledError:
        return
    if exc is not None:
        _log.error("ErrorTrackingLogHandler.async_emit_failed", exc_info=exc, extra={"error_tracking_skip": True})


class ErrorTrackingLogHandler(logging.Handler):
    """Forward ERROR+ log records to ErrorIngestionService.

    Organisation-bound records are rate-limited: at most 1 write per 5 seconds
    per org_id. Records with no organisation are retained as unattributed error
    aggregates (or discarded with a metric when a cap is hit). Drops records
    when the pending-task count exceeds the backlog limit.
    """

    _last_write_time: ClassVar[dict[str, float]] = {}

    def __init__(self, level: int = logging.ERROR) -> None:
        super().__init__(level=level)
        self._pending_tasks: int = 0
        self._backlog_limit: int = 20

    def emit(self, record: logging.LogRecord) -> None:
        if record.levelno < self.level:
            return
        if getattr(record, "error_tracking_skip", False):
            return

        org_id = org_id_var.get()
        limit = getattr(self, "_backlog_limit", 20)
        request_ctx = request_context_var.get()
        if org_id is None and request_ctx is not None:
            self._queue_unattributed_for_request(record, request_ctx, limit)
            return
        if self._pending_tasks >= limit:
            _log.warning("ErrorTrackingLogHandler.backlog_full — dropping record", extra={"error_tracking_skip": True})
            if org_id is None:
                record_unattributed_outcome("discarded", logger=_log, event=_UNATTRIBUTED_METRIC_EVENT)
            return

        if org_id is not None:
            now = _time.time()
            last = self._last_write_time.get(org_id, 0.0)
            if now - last < 5.0:
                return
            self._last_write_time[org_id] = now

        try:
            loop = asyncio.get_running_loop()
            task = loop.create_task(self._async_emit(record))
            task.add_done_callback(_log_async_emit_error)
            task.add_done_callback(self._decrement_pending)
            self._pending_tasks += 1
        except RuntimeError:
            if org_id is None:
                _log.warning(
                    "ErrorTrackingLogHandler.unattributed_no_event_loop — dropping record",
                    extra={"error_tracking_skip": True},
                )
                record_unattributed_outcome("discarded", logger=_log, event=_UNATTRIBUTED_METRIC_EVENT)

    @staticmethod
    def _queue_unattributed_for_request(record: logging.LogRecord, request_ctx: RequestContext, limit: int) -> None:
        """Queue a request-scoped unattributed record, or drop it at a cap."""
        if request_ctx.flushed:
            _log.warning("ErrorTrackingLogHandler.unattributed_late_record — dropping record", extra={"error_tracking_skip": True})
            record_unattributed_outcome("discarded", logger=_log, event=_UNATTRIBUTED_METRIC_EVENT)
            return
        if len(request_ctx.pending_records) >= limit:
            _log.warning("ErrorTrackingLogHandler.backlog_full — dropping record", extra={"error_tracking_skip": True})
            record_unattributed_outcome("discarded", logger=_log, event=_UNATTRIBUTED_METRIC_EVENT)
            return
        record.__dict__["_farna_unattributed"] = True
        record.__dict__["_farna_correlation_id"] = correlation_id_var.get()
        request_ctx.pending_records.append(record)

    def _decrement_pending(self, _future: asyncio.Task[None]) -> None:
        self._pending_tasks -= 1

    async def _async_emit(self, record: logging.LogRecord) -> None:
        """Async emit — routes an org-bound record to ErrorIngestionService or an unbound one to unattributed storage."""
        try:
            from farna.api.dependencies import (
                get_or_create_engine,
                get_or_create_session_factory,
            )
            from farna.core.error_tracking import ErrorIngestionService
            from farna.db.rls import set_rls_org
            from farna.settings import get_settings
            from farna.version import get_version

            settings = get_settings()
            forced_unattributed = bool(getattr(record, "_farna_unattributed", False))
            org_id = None if forced_unattributed else org_id_var.get()
            request_ctx = request_context_var.get()
            correlation_id = getattr(record, "_farna_correlation_id", None) or correlation_id_var.get() or (request_ctx.correlation_id if request_ctx is not None else None)

            message = record.getMessage()
            level = "error"
            if record.levelno >= logging.CRITICAL:
                level = "critical"
            elif record.levelno >= logging.ERROR:
                level = "error"
            elif record.levelno >= logging.WARNING:
                level = "warning"

            stacktrace = None
            if record.exc_text:
                stacktrace = record.exc_text
            elif record.exc_info:
                stacktrace = "".join(tb_module.format_exception(*record.exc_info))

            event_data: dict[str, Any] = {
                "level": level,
                "message": message,
                "source": "backend",
                "stacktrace": stacktrace,
                "context_json": {
                    "logger": record.name,
                    "module": record.module,
                    "function": record.funcName,
                    "line": record.lineno,
                    "correlation_id": correlation_id,
                },
                "environment": os.environ.get("FARNA_CONTROL_ENV", "development"),
                "version": get_version(),
            }

            if org_id is None:
                await self._persist_unattributed(record, event_data)
                return

            try:
                org_uuid = uuid.UUID(org_id)
            except ValueError:
                _log.warning("Ignoring log event with invalid organisation ID", extra={"error_tracking_skip": True})
                return

            engine = get_or_create_engine(settings)
            factory = get_or_create_session_factory(engine)

            service = ErrorIngestionService()
            async with factory() as session:
                try:
                    async with session.begin():
                        await set_rls_org(session, org_uuid)
                        await service.ingest(session, org_uuid, event_data)
                except ProgrammingError:
                    _log.exception("Database unavailable while forwarding a log event", extra={"error_tracking_skip": True})

                    raise

        except Exception as exc:
            if org_id_var.get() is None:
                record_unattributed_outcome("discarded", logger=_log, event=_UNATTRIBUTED_METRIC_EVENT)
                _log.exception(
                    "ErrorTrackingLogHandler.unattributed_persist_failed reason=%s: %s",
                    type(exc).__name__,
                    exc,
                    extra={"error_tracking_skip": True},
                )
            _log.exception("ErrorTrackingLogHandler.ingest_failed", extra={"error_tracking_skip": True})

    async def _persist_unattributed(self, record: logging.LogRecord, event_data: dict[str, Any]) -> None:
        from farna.core.error_tracking import _sanitize_context_json
        from farna.core.pipeline_engine.error_codes import sanitize_error_text

        request_ctx = request_context_var.get()
        route = sanitize_error_text(_resolve_unattributed_route(record, request_ctx), limit=512)
        method = _resolve_unattributed_method(record, request_ctx)
        if method is not None:
            method = sanitize_error_text(method, limit=64)
        status_code = _resolve_unattributed_status(record, request_ctx)
        error_class = sanitize_error_text(_error_class_from_record(record), limit=255)
        message = sanitize_error_text(event_data["message"])
        raw_stacktrace = event_data.get("stacktrace")
        stacktrace = None if raw_stacktrace is None else sanitize_error_text(raw_stacktrace)
        context_json = _sanitize_context_json(event_data.get("context_json"), sanitize_error_text)

        await persist_unattributed_error(
            logger=_log,
            metric_event=_UNATTRIBUTED_METRIC_EVENT,
            failure_event="ErrorTrackingLogHandler.unattributed_persist_failed",
            outer_failure_event="ErrorTrackingLogHandler.ingest_failed",
            capacity_event="ErrorTrackingLogHandler.unattributed_capacity_exhausted",
            payload=UnattributedErrorPayload(
                route=route,
                status_code=status_code,
                error_class=error_class,
                message=message,
                method=method,
                stacktrace=stacktrace,
                context_json=context_json,
                level=event_data["level"],
                source="backend",
                environment=event_data.get("environment"),
                version=event_data.get("version"),
            ),
        )


async def flush_request_unattributed(request_context: RequestContext) -> None:
    request_context.flushed = True
    pending = list(request_context.pending_records)
    request_context.pending_records.clear()
    if not pending:
        return
    handler = ErrorTrackingLogHandler()
    for record in pending:
        try:
            await handler._async_emit(record)
        except Exception:
            _log.exception("ErrorTrackingLogHandler.request_flush_failed", extra={"error_tracking_skip": True})


_PYTEST_HANDLER_MODULE_PREFIX = "_pytest."


def _is_pytest_capture_handler(handler: logging.Handler) -> bool:
    """Return True for pytest's own log-capture handlers.

    pytest attaches its capture and report handlers to the root logger for each
    test phase. They are not application logging and never exist in production;
    leaving them in place keeps ``caplog`` working when a lifespan under test
    calls ``configure_logging``.
    """
    return type(handler).__module__.startswith(_PYTEST_HANDLER_MODULE_PREFIX)


def _resolve_root_log_level() -> int:
    """Resolve the root log level from FARNA_CONTROL_LOG_LEVEL (INFO default)."""
    level_name = os.environ.get("FARNA_CONTROL_LOG_LEVEL", "INFO").upper()
    return logging.getLevelNamesMapping().get(level_name, logging.INFO)


def configure_logging() -> None:
    """Configure the root logger for structured JSON output.

    Replaces any pre-existing non-pytest root handlers -- including the
    ``RichHandler`` the mcp SDK adds via ``logging.basicConfig`` when
    ``farna.api.mcp_server`` is imported -- so the application has exactly one
    logging pipeline. Call once at application startup; calling it again
    replaces the handlers it installed.
    """
    root_logger = logging.getLogger()
    for existing in root_logger.handlers[:]:
        if not _is_pytest_capture_handler(existing):
            root_logger.removeHandler(existing)
    root_logger.setLevel(_resolve_root_log_level())

    handler = logging.StreamHandler(sys.stdout)
    handler.setLevel(logging.DEBUG)

    formatter = JsonFormatter(
        fmt="%(timestamp)s %(level)s %(name)s %(module)s %(funcName)s %(lineno)d %(message)s %(correlation_id)s",
        rename_fields={
            "timestamp": "timestamp",
            "level": "level",
            "name": "logger",
            "module": "module",
            "funcName": "function",
            "lineno": "line",
            "correlation_id": "correlation_id",
        },
        timestamp=True,
    )
    handler.setFormatter(formatter)
    handler.addFilter(CorrelationIdFilter())
    handler.addFilter(SensitiveFieldFilter())
    # redis-py 8.x attempts `CLIENT MAINT_NOTIFICATIONS` on every RESP3 connect
    # and logs a DEBUG failure per connection when the server lacks the command
    # (`redis:8-alpine` does). Both the async `redis.asyncio.connection` logger
    # and the sync `redis.connection` logger emit it, so the targeted filter is
    # attached to every root handler we configure: it drops only that record
    # while keeping real redis diagnostics, independent of the redis-py version.
    noise_filter = RedisMaintenanceNotificationFilter()
    handler.addFilter(noise_filter)

    error_tracking_handler = ErrorTrackingLogHandler()
    error_tracking_handler.addFilter(noise_filter)

    root_logger.addHandler(handler)
    root_logger.addHandler(error_tracking_handler)

    _apply_per_module_levels()


def _apply_per_module_levels() -> None:
    """Apply per-module log levels from FARNA_CONTROL_LOG_LEVEL_<MODULE> env vars."""
    seen: set[str] = set()
    for env_name, value in os.environ.items():
        if not env_name.startswith("FARNA_CONTROL_LOG_LEVEL_"):
            continue
        module_path = env_name[len("FARNA_CONTROL_LOG_LEVEL_") :].lower().replace("_", ".")
        if module_path in seen:
            continue
        seen.add(module_path)
        level = value.upper()
        logger = logging.getLogger(module_path)
        logger.setLevel(getattr(logging, level, logging.INFO))
        logger.debug("Log level set to %s for %s", level, module_path)
