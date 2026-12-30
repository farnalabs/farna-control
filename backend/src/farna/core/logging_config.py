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
from typing import Any, ClassVar

from pythonjsonlogger.json import JsonFormatter
from sqlalchemy.exc import ProgrammingError

correlation_id_var: ContextVar[str | None] = ContextVar("correlation_id", default=None)
#: Organisation whose context an ERROR record is attributed to. Set ONLY at
#: the points where the organisation becomes known — the auth/principal
#: resolution dependencies (``farna.auth.dependencies.bind_principal_context``,
#: plus its catch-all re-bind in ``api/middleware/catch_all.py``) and the SAQ
#: worker's ``before_process`` hook (``core/saq_worker.py``). A record logged
#: while this is ``None`` is persisted as an UNATTRIBUTED error event
#: (``organisation_id`` NULL, ``attribution='unattributed'``) through the
#: bounded pre-auth dedupe store — never dropped.
org_id_var: ContextVar[str | None] = ContextVar("org_id", default=None)


def _record_unattributed_outcome(outcome: str) -> None:
    """Emit the persisted/discarded counter for an unattributed error (best effort)."""
    try:
        from farna.core.error_tracking.metrics import record_unattributed_error_outcome

        record_unattributed_error_outcome(outcome)
    except Exception:
        _log.debug("ErrorTrackingLogHandler.unattributed_metric_failed", exc_info=True)


def _error_class_from_record(record: logging.LogRecord) -> str:
    """Best-effort exception class name for an unattributed log record."""
    exc_info = record.exc_info
    if exc_info and exc_info[0] is not None:
        return str(exc_info[0].__name__)
    declared = getattr(record, "error_class", None)
    if isinstance(declared, str) and declared:
        return declared
    return "LogRecord"


def _status_code_from_record(record: logging.LogRecord) -> int:
    """Best-effort HTTP status carried on a log record (0 when not applicable)."""
    raw = getattr(record, "status_code", None)
    if isinstance(raw, bool):
        return 0
    if isinstance(raw, int):
        return raw
    try:
        return int(raw) if raw is not None else 0
    except (TypeError, ValueError):
        return 0


_log = logging.getLogger(__name__)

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
    """Log any unhandled exception from ErrorTrackingLogHandler's async emit."""
    exc = future.exception()
    if exc is not None:
        _log.error("ErrorTrackingLogHandler.async_emit_failed", exc_info=exc)


class ErrorTrackingLogHandler(logging.Handler):
    """Forward ERROR+ log records to ErrorIngestionService.

    Rate-limited: at most 1 write per 5 seconds per org_id.
    Drops records when the pending-task count exceeds the backlog limit.
    """

    _last_write_time: ClassVar[dict[str, float]] = {}

    def __init__(self, level: int = logging.ERROR) -> None:
        super().__init__(level=level)
        self._pending_tasks: int = 0
        self._backlog_limit: int = 20

    def emit(self, record: logging.LogRecord) -> None:
        if record.levelno < self.level:
            return
        # A producer that persists the record itself (CatchAllMiddleware's
        # structured 500 ingest) sets this marker so the handler does not
        # double-count the same failure.
        if getattr(record, "error_tracking_skip", False):
            return

        org_id = org_id_var.get()
        limit = getattr(self, "_backlog_limit", 20)
        if self._pending_tasks >= limit:
            _log.warning("ErrorTrackingLogHandler.backlog_full — dropping record")
            if org_id is None:
                _record_unattributed_outcome("discarded")
            return

        if org_id is not None:
            # Per-org write throttle (existing behaviour for attributed errors).
            now = _time.time()
            last = self._last_write_time.get(org_id, 0.0)
            if now - last < 5.0:
                return
            self._last_write_time[org_id] = now
        # Unattributed (pre-auth) records are NOT throttled here: volume is
        # bounded by the DB-level dedupe window (see crud.error_tracking).

        try:
            loop = asyncio.get_running_loop()
            task = loop.create_task(self._async_emit(record))
            task.add_done_callback(_log_async_emit_error)
            task.add_done_callback(self._decrement_pending)
            self._pending_tasks += 1
        except RuntimeError:
            if org_id is None:
                _record_unattributed_outcome("discarded")

    def _decrement_pending(self, _future: asyncio.Task[None]) -> None:
        self._pending_tasks -= 1

    async def _async_emit(self, record: logging.LogRecord) -> None:
        """Async emit — creates a DB session and persists the record.

        With an organisation context the existing org-scoped ingestion path runs
        unchanged. Without one (pre-auth), the record is persisted as an
        unattributed error event through the bounded dedupe store — never
        dropped.
        """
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
            org_id = org_id_var.get()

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
                    "correlation_id": correlation_id_var.get(),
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
                _log.warning("Ignoring log event with invalid organisation ID")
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
                    _log.exception("Database unavailable while forwarding a log event")

                    raise

        except Exception as exc:
            # An unattributed persist failure must be logged WITH THE REASON and
            # never break the (already failing) response path; the metric marks
            # the discarded record so a silent regression is observable.
            if org_id_var.get() is None:
                _record_unattributed_outcome("discarded")
                _log.error(
                    "ErrorTrackingLogHandler.unattributed_persist_failed reason=%s: %s",
                    type(exc).__name__,
                    exc,
                    exc_info=True,
                )
            _log.exception("ErrorTrackingLogHandler.ingest_failed")

    async def _persist_unattributed(self, record: logging.LogRecord, event_data: dict[str, Any]) -> None:
        """Persist one pre-auth log record as an unattributed error event.

        Uses the system (BYPASSRLS) session because the tenant app role has no
        organisation context (RLS cannot authorise a NULL-organisation write).
        Raises on failure; ``_async_emit`` logs the reason and marks the record
        discarded.
        """
        from farna.api.dependencies import get_or_create_system_session_factory
        from farna.db.crud.error_tracking import record_unattributed_error

        declared_route = getattr(record, "route", None) or getattr(record, "path", None)
        route = declared_route if isinstance(declared_route, str) and declared_route else record.name
        declared_method = getattr(record, "method", None)
        method = declared_method if isinstance(declared_method, str) else None
        status_code = _status_code_from_record(record)
        error_class = _error_class_from_record(record)

        factory = get_or_create_system_session_factory()
        async with factory() as session, session.begin():
            await record_unattributed_error(
                session,
                route=route,
                status_code=status_code,
                error_class=error_class,
                message=event_data["message"],
                method=method,
                stacktrace=event_data.get("stacktrace"),
                context_json=event_data.get("context_json"),
                level=event_data["level"],
                source="backend",
                environment=event_data.get("environment"),
                version=event_data.get("version"),
            )
        _record_unattributed_outcome("persisted")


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
