import asyncio
import io
import json
import logging
import sys
import time
import uuid
from collections.abc import Iterator
from contextlib import contextmanager
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from pythonjsonlogger.json import JsonFormatter
from sqlalchemy.exc import ProgrammingError

from farna.core import logging_config as logging_config_module
from farna.core.logging_config import (
    CorrelationIdFilter,
    ErrorTrackingLogHandler,
    RedisMaintenanceNotificationFilter,
    SensitiveFieldFilter,
    _apply_per_module_levels,
    _log_async_emit_error,
    _resolve_log_level,
    configure_logging,
    correlation_id_var,
    org_id_var,
    redact_sensitive,
)

_REAL_GET_UNATTRIBUTED_SESSION_FACTORY = getattr(logging_config_module, "_get_unattributed_session_factory", None)


def test_redact_sensitive_flat() -> None:
    extra = {"api_key": "sk-abc123", "pipeline_id": "p-1", "token": "tok_xyz", "user_id": "u-1"}
    redacted = redact_sensitive(extra)
    assert redacted["api_key"] == "***"
    assert redacted["token"] == "***"
    assert redacted["pipeline_id"] == "p-1"
    assert redacted["user_id"] == "u-1"


def test_redact_sensitive_nested() -> None:
    extra = {"creds": {"api_key": "sk-abc123", "name": "test"}, "safe": "value"}
    redacted = redact_sensitive(extra)
    assert redacted["creds"]["api_key"] == "***"
    assert redacted["creds"]["name"] == "test"
    assert redacted["safe"] == "value"


def test_redact_sensitive_empty() -> None:
    assert not redact_sensitive({})


def test_correlation_id_filter_injects() -> None:
    record = logging.LogRecord(
        name="test",
        level=logging.INFO,
        pathname=__file__,
        lineno=1,
        msg="test",
        args=(),
        exc_info=None,
    )
    assert not hasattr(record, "correlation_id")

    token = correlation_id_var.set("cid-123")
    try:
        result = CorrelationIdFilter().filter(record)
        assert result is True
        assert record.correlation_id == "cid-123"
    finally:
        correlation_id_var.reset(token)


def test_correlation_id_filter_empty_when_not_set() -> None:
    record = logging.LogRecord(
        name="test",
        level=logging.INFO,
        pathname=__file__,
        lineno=1,
        msg="test",
        args=(),
        exc_info=None,
    )
    CorrelationIdFilter().filter(record)
    assert not record.correlation_id


def test_sensitive_field_filter_redacts() -> None:
    record = logging.LogRecord(
        name="test",
        level=logging.INFO,
        pathname=__file__,
        lineno=1,
        msg="test",
        args=(),
        exc_info=None,
    )
    record.api_key = "should-be-redacted"
    record.safe_field = "should-stay"
    SensitiveFieldFilter().filter(record)
    assert record.api_key == "***"
    assert record.safe_field == "should-stay"


def test_json_output_valid_json() -> None:
    """Test that a log record produces valid JSON."""
    stream = io.StringIO()
    handler = logging.StreamHandler(stream)
    handler.setFormatter(
        JsonFormatter(
            fmt="%(message)s %(level)s %(name)s",
            timestamp=True,
        )
    )
    root = logging.getLogger("test_json")
    root.setLevel(logging.DEBUG)
    root.addHandler(handler)
    root.handlers.clear()
    root.addHandler(handler)

    test_logger = logging.getLogger("test_json.child")
    test_logger.info("test.event", extra={"key": "value"})

    handler.flush()
    output = stream.getvalue()
    parsed = json.loads(output.strip())
    assert parsed["message"] == "test.event"
    assert parsed["key"] == "value"


def test_log_level_filtering() -> None:
    """Test that DEBUG messages are filtered when level is INFO."""
    stream = io.StringIO()
    handler = logging.StreamHandler(stream)
    handler.setFormatter(JsonFormatter(fmt="%(message)s"))
    logger = logging.getLogger("test_level_filter")
    logger.setLevel(logging.INFO)
    logger.addHandler(handler)
    logger.handlers.clear()
    logger.addHandler(handler)

    logger.debug("debug.event", extra={"detail": "should not appear"})
    logger.info("info.event", extra={"detail": "should appear"})
    logger.warning("warn.event", extra={"detail": "should appear"})

    handler.flush()
    output = stream.getvalue()
    assert "debug.event" not in output
    assert "info.event" in output
    assert "warn.event" in output

    logger.handlers.clear()


def test_per_module_level_env_var(monkeypatch: pytest.MonkeyPatch) -> None:
    """Test per-module log level override via env var."""
    monkeypatch.setenv("FARNA_CONTROL_LOG_LEVEL_FARNA_CORE_PIPELINE_ENGINE", "DEBUG")

    stream = io.StringIO()
    handler = logging.StreamHandler(stream)
    handler.setFormatter(JsonFormatter(fmt="%(message)s"))

    test_logger = logging.getLogger("farna.core.pipeline_engine.executor")
    test_logger.setLevel(logging.DEBUG)
    test_logger.addHandler(handler)

    test_logger.debug("pipeline.debug_test", extra={"key": "val"})
    handler.flush()
    output = stream.getvalue()
    assert "pipeline.debug_test" in output

    test_logger.handlers.clear()


def test_configure_logging_runs_without_error(monkeypatch: pytest.MonkeyPatch) -> None:
    """configure_logging() wires the root logger for structured JSON output."""
    monkeypatch.setenv("FARNA_CONTROL_LOG_LEVEL", "INFO")
    root_logger = logging.getLogger()
    before_level = root_logger.level
    before_handlers = list(root_logger.handlers)
    try:
        configure_logging()
        assert root_logger.level == logging.INFO
        added = [h for h in root_logger.handlers if h not in before_handlers]
        assert added, "configure_logging() must attach handlers to the root logger"
        stream_handler = next(h for h in added if isinstance(h, logging.StreamHandler))
        assert isinstance(stream_handler.formatter, JsonFormatter)
        assert any(isinstance(f, (CorrelationIdFilter, SensitiveFieldFilter)) for f in stream_handler.filters)
    finally:
        for handler in list(root_logger.handlers):
            root_logger.removeHandler(handler)
        for handler in before_handlers:
            root_logger.addHandler(handler)
        root_logger.setLevel(before_level)


@contextmanager
def isolated_root_logger() -> Iterator[logging.Logger]:
    """Detach every root handler inside the test body and restore the exact set.

    configure_logging() clears non-pytest root handlers, so tests that assert
    the exact handler set detach pytest's own capture handlers first (pytest
    re-attaches them when the call phase starts, so this must be entered inside
    the test body). The finally block restores whatever was attached before.
    """
    root_logger = logging.getLogger()
    before_handlers = list(root_logger.handlers)
    before_level = root_logger.level
    for handler in before_handlers:
        root_logger.removeHandler(handler)
    try:
        yield root_logger
    finally:
        for handler in list(root_logger.handlers):
            root_logger.removeHandler(handler)
        for handler in before_handlers:
            root_logger.addHandler(handler)
        root_logger.setLevel(before_level)


class TestConfigureLoggingPipeline:
    def test_after_main_import_handlers_are_only_the_canonical_pipeline(
        self,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """A RichHandler left on root (as mcp's basicConfig adds at import) is cleared."""
        from rich.logging import RichHandler

        monkeypatch.delenv("FARNA_CONTROL_LOG_LEVEL", raising=False)
        with isolated_root_logger() as root_logger:
            # This test process already imported farna.api.main (conftest and
            # other modules), so re-importing it is a no-op. Reproduce the
            # handler the mcp SDK's logging.basicConfig leaves on root, so the
            # cleanup assertion below is not vacuous.
            root_logger.addHandler(RichHandler(show_time=False))
            import farna.api.main  # noqa: F401

            configure_logging()

            handlers = list(root_logger.handlers)
            assert len(handlers) == 2
            stream_handlers = [h for h in handlers if type(h) is logging.StreamHandler]
            assert len(stream_handlers) == 1
            stream_handler = stream_handlers[0]
            assert isinstance(stream_handler.formatter, JsonFormatter)
            tracking_handlers = [h for h in handlers if isinstance(h, ErrorTrackingLogHandler)]
            assert len(tracking_handlers) == 1
            for handler in handlers:
                assert not type(handler).__module__.startswith("rich")
                assert any(isinstance(f, RedisMaintenanceNotificationFilter) for f in handler.filters)
            assert any(isinstance(f, CorrelationIdFilter) for f in stream_handler.filters)
            assert any(isinstance(f, SensitiveFieldFilter) for f in stream_handler.filters)

    def test_replaces_preexisting_rich_handler(self) -> None:
        """A pre-existing RichHandler on root is removed, not kept alongside JSON."""
        from rich.logging import RichHandler

        with isolated_root_logger() as root_logger:
            root_logger.addHandler(RichHandler(show_time=False))
            configure_logging()

            handlers = list(root_logger.handlers)
            assert len(handlers) == 2
            assert not any(type(handler).__module__.startswith("rich") for handler in handlers)

    def test_repeated_configure_replaces_instead_of_duplicating(
        self,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        monkeypatch.delenv("FARNA_CONTROL_LOG_LEVEL", raising=False)
        with isolated_root_logger() as root_logger:
            configure_logging()
            assert len(root_logger.handlers) == 2
            configure_logging()
            assert len(root_logger.handlers) == 2

    def test_preserves_pytest_capture_handler_and_keeps_caplog_working(
        self,
        monkeypatch: pytest.MonkeyPatch,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        """configure_logging() must not detach pytest's capture handler, so caplog keeps working."""
        monkeypatch.delenv("FARNA_CONTROL_LOG_LEVEL", raising=False)
        root_logger = logging.getLogger()
        before_handlers = list(root_logger.handlers)
        before_level = root_logger.level
        try:
            pytest_handlers = [h for h in root_logger.handlers if type(h).__module__.startswith("_pytest.")]
            assert pytest_handlers, "pytest's capture handler must be attached to root"

            configure_logging()
            configure_logging()

            for handler in pytest_handlers:
                assert handler in root_logger.handlers
            stream_handlers = [h for h in root_logger.handlers if type(h) is logging.StreamHandler]
            assert len(stream_handlers) == 1
            tracking_handlers = [h for h in root_logger.handlers if isinstance(h, ErrorTrackingLogHandler)]
            assert len(tracking_handlers) == 1

            logging.getLogger("farna.test.capture").warning("captured-after-configure")
            assert any(record.getMessage() == "captured-after-configure" for record in caplog.records)
        finally:
            for handler in list(root_logger.handlers):
                root_logger.removeHandler(handler)
            for handler in before_handlers:
                root_logger.addHandler(handler)
            root_logger.setLevel(before_level)

    @pytest.mark.parametrize(
        ("env_value", "expected"),
        [
            (None, logging.INFO),
            ("INFO", logging.INFO),
            ("DEBUG", logging.DEBUG),
            ("WARNING", logging.WARNING),
            ("VERBOSE", logging.INFO),
        ],
    )
    def test_root_level_respects_env(
        self,
        monkeypatch: pytest.MonkeyPatch,
        env_value: str | None,
        expected: int,
    ) -> None:
        if env_value is None:
            monkeypatch.delenv("FARNA_CONTROL_LOG_LEVEL", raising=False)
        else:
            monkeypatch.setenv("FARNA_CONTROL_LOG_LEVEL", env_value)
        with isolated_root_logger() as root_logger:
            configure_logging()
            assert root_logger.level == expected

    def test_redis_debug_record_not_emitted_at_default_level(
        self,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """At the INFO default, redis DEBUG noise never reaches any root handler."""
        monkeypatch.delenv("FARNA_CONTROL_LOG_LEVEL", raising=False)
        stream = io.StringIO()
        monkeypatch.setattr(sys, "stdout", stream)
        with isolated_root_logger() as root_logger:
            configure_logging()
            assert root_logger.level == logging.INFO

            async_logger = logging.getLogger("redis.asyncio.connection")
            sync_logger = logging.getLogger("redis.connection")
            before_async_level = async_logger.level
            before_sync_level = sync_logger.level
            async_logger.setLevel(logging.NOTSET)
            sync_logger.setLevel(logging.NOTSET)
            try:
                async_logger.debug("Failed to enable maintenance notifications: unknown subcommand 'MAINT_NOTIFICATIONS'. Try CLIENT HELP.")
                sync_logger.debug("connection failure detail: timeout")
                async_logger.warning("redis readiness probe warning")
            finally:
                async_logger.setLevel(before_async_level)
                sync_logger.setLevel(before_sync_level)

            for handler in root_logger.handlers:
                handler.flush()
            output = stream.getvalue()
            assert "MAINT_NOTIFICATIONS" not in output
            assert "connection failure detail: timeout" not in output
            assert "redis readiness probe warning" in output


class TestRedisMaintenanceNotificationNoise:
    """FAR-2798: redis-py's per-connect MAINT_NOTIFICATIONS DEBUG must not flood the log.

    ``redis:8-alpine`` does not implement ``CLIENT MAINT_NOTIFICATIONS``, so
    redis-py 8.x (RESP3 by default) logs a DEBUG failure on every connection
    attempt. BOTH client paths emit it - the async ``redis.asyncio.connection``
    logger and the sync ``redis.connection`` logger the readiness probe uses. A
    targeted filter drops only that record so genuine diagnostics survive.
    """

    _ASYNC_LOGGER = "redis.asyncio.connection"
    _SYNC_LOGGER = "redis.connection"
    _MSG = "Failed to enable maintenance notifications: unknown subcommand 'MAINT_NOTIFICATIONS'. Try CLIENT HELP."

    def test_maintenance_debug_dropped_on_both_client_paths(self, monkeypatch: pytest.MonkeyPatch) -> None:
        root_logger = logging.getLogger()
        before_root_level = root_logger.level
        before_handlers = list(root_logger.handlers)
        stream = io.StringIO()
        # configure_logging() binds its stream handler to sys.stdout, so point
        # stdout at the capture to read exactly what the production handler emits.
        monkeypatch.setattr(sys, "stdout", stream)
        monkeypatch.setenv("FARNA_CONTROL_LOG_LEVEL", "DEBUG")
        try:
            configure_logging()
            # The noise only exists when DEBUG logging is explicitly enabled.
            assert root_logger.level == logging.DEBUG

            for name in (self._ASYNC_LOGGER, self._SYNC_LOGGER):
                redis_logger = logging.getLogger(name)
                redis_logger.debug(self._MSG)
                # A genuine diagnostic on the same logger must still be emitted.
                redis_logger.debug("connection failure detail: %s", "timeout")

            for handler in root_logger.handlers:
                handler.flush()
            output = stream.getvalue()

            # The per-connect maintenance noise is dropped on BOTH client paths ...
            assert "MAINT_NOTIFICATIONS" not in output
            # ... while genuine diagnostics from each logger survive.
            assert output.count("connection failure detail: timeout") == 2
        finally:
            for handler in list(root_logger.handlers):
                root_logger.removeHandler(handler)
            for handler in before_handlers:
                root_logger.addHandler(handler)
            root_logger.setLevel(before_root_level)

    def test_filter_drops_only_the_maintenance_record(self) -> None:
        noise = logging.LogRecord(
            name=self._SYNC_LOGGER,
            level=logging.DEBUG,
            pathname=__file__,
            lineno=1,
            msg=self._MSG,
            args=(),
            exc_info=None,
        )
        genuine = logging.LogRecord(
            name=self._ASYNC_LOGGER,
            level=logging.DEBUG,
            pathname=__file__,
            lineno=1,
            msg="add_debug_log_for_connection_failure: timeout",
            args=(),
            exc_info=None,
        )
        unrelated = logging.LogRecord(
            name="farna.core.pipeline_engine",
            level=logging.DEBUG,
            pathname=__file__,
            lineno=1,
            msg=self._MSG,
            args=(),
            exc_info=None,
        )
        noise_filter = RedisMaintenanceNotificationFilter()
        assert noise_filter.filter(noise) is False
        assert noise_filter.filter(genuine) is True
        # A non-redis logger is never touched, even for an identical message.
        assert noise_filter.filter(unrelated) is True


def test_known_sensitive_keys_redacted_in_extra() -> None:
    """Test that all known sensitive field patterns are caught."""
    sensitive = {
        "api_key": "visible",
        "api_secret": "visible",
        "access_key": "visible",
        "secret_key": "visible",
        "token": "visible",
        "password": "visible",
        "passwd": "visible",
        "secret": "visible",
        "private_key": "visible",
        "credential": "visible",
    }
    redacted = redact_sensitive(sensitive)
    for key in sensitive:
        assert redacted[key] == "***", f"{key} was not redacted"


def test_safe_fields_preserved() -> None:
    extra = {
        "run_id": "r-123",
        "pipeline_id": "p-456",
        "org_id": "o-789",
        "user_id": "u-abc",
        "review_id": "g-xyz",
        "duration_ms": 1500,
    }
    redacted = redact_sensitive(extra)
    assert redacted == extra


# ── Helpers ──────────────────────────────────────────────────────────────────


def _record(
    level: int = logging.ERROR,
    msg: str = "boom",
    exc_info: tuple | None = None,
) -> logging.LogRecord:
    return logging.LogRecord(
        name="test.logging_config",
        level=level,
        pathname=__file__,
        lineno=1,
        msg=msg,
        args=(),
        exc_info=exc_info,
    )


class _AsyncCtx:
    """Minimal async context manager returning a fixed value from __aenter__."""

    def __init__(self, aenter_value: object) -> None:
        self._value = aenter_value

    async def __aenter__(self) -> object:
        return self._value

    async def __aexit__(self, *_exc: object) -> bool:
        return False


class TestResolveLogLevel:
    def test_defaults_to_info(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.delenv("FARNA_CONTROL_LOG_LEVEL", raising=False)
        monkeypatch.delenv("FARNA_CONTROL_LOG_LEVEL_FARNA_CORE_FOO", raising=False)
        assert _resolve_log_level("farna.core.foo") == "INFO"

    def test_global_override(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv("FARNA_CONTROL_LOG_LEVEL", "DEBUG")
        monkeypatch.delenv("FARNA_CONTROL_LOG_LEVEL_FARNA_CORE_FOO", raising=False)
        assert _resolve_log_level("farna.core.foo") == "DEBUG"

    def test_per_module_override_wins(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv("FARNA_CONTROL_LOG_LEVEL", "WARNING")
        monkeypatch.setenv("FARNA_CONTROL_LOG_LEVEL_FARNA_CORE_FOO", "ERROR")
        assert _resolve_log_level("farna.core.foo") == "ERROR"

    def test_dotted_module_path_becomes_underscored_env_key(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.delenv("FARNA_CONTROL_LOG_LEVEL", raising=False)
        monkeypatch.setenv("FARNA_CONTROL_LOG_LEVEL_FARNA_API_ROUTES_RUNS", "WARNING")
        assert _resolve_log_level("farna.api.routes.runs") == "WARNING"


async def _completed_future(exc: BaseException | None = None) -> asyncio.Future[None]:
    """Build a finished ``asyncio.Future``.

    Constructing an ``asyncio.Future`` needs a running event loop on Python
    3.12+ (``get_event_loop`` no longer fabricates one), so callers run as
    ``async def`` tests inside pytest-asyncio's stable session loop. The
    callback under test only calls ``future.exception()``, which is
    loop-independent.
    """

    future: asyncio.Future[None] = asyncio.Future()
    if exc is not None:
        future.set_exception(exc)
    else:
        future.set_result(None)
    return future


class TestLogAsyncEmitError:
    async def test_logs_exception_when_present(self, caplog: pytest.LogCaptureFixture) -> None:
        future: asyncio.Future[None] = await _completed_future(exc=ValueError("boom"))
        with caplog.at_level(logging.ERROR, logger="farna.core.logging_config"):
            _log_async_emit_error(future)
        assert any("async_emit_failed" in r.getMessage() for r in caplog.records)

    async def test_no_exception_no_log(self, caplog: pytest.LogCaptureFixture) -> None:
        future: asyncio.Future[None] = await _completed_future()
        with caplog.at_level(logging.ERROR, logger="farna.core.logging_config"):
            _log_async_emit_error(future)
        assert not caplog.records


class TestErrorTrackingLogHandlerEmit:
    @pytest.fixture(autouse=True)
    def _clean_last_write_times(self) -> None:
        ErrorTrackingLogHandler._last_write_time.clear()
        yield
        ErrorTrackingLogHandler._last_write_time.clear()

    def test_filters_records_below_level(self) -> None:
        handler = ErrorTrackingLogHandler(level=logging.ERROR)
        handler.emit(_record(level=logging.WARNING))
        assert handler._pending_tasks == 0

    def test_no_org_id_without_event_loop_discards_and_logs(
        self,
        monkeypatch: pytest.MonkeyPatch,
        caplog: pytest.LogCaptureFixture,
    ) -> None:

        recorded: list[str] = []
        monkeypatch.setattr("farna.core.error_tracking.metrics.record_unattributed_error_outcome", recorded.append)
        handler = ErrorTrackingLogHandler()
        token = org_id_var.set(None)
        try:
            with caplog.at_level(logging.WARNING, logger="farna.core.logging_config"):
                handler.emit(_record(level=logging.ERROR))
        finally:
            org_id_var.reset(token)
        assert handler._pending_tasks == 0
        assert recorded == ["discarded"]
        assert any("unattributed_no_event_loop" in record.getMessage() for record in caplog.records)

    async def test_unbound_org_record_is_retained_as_unattributed(self) -> None:
        handler = ErrorTrackingLogHandler()
        emitted: list[logging.LogRecord] = []

        async def fake_async_emit(rec: logging.LogRecord) -> None:
            emitted.append(rec)

        handler._async_emit = fake_async_emit  # type: ignore[method-assign]
        token = org_id_var.set(None)
        try:
            handler.emit(_record(level=logging.ERROR))
            await asyncio.sleep(0)
            assert len(emitted) == 1
            await asyncio.sleep(0)
            assert handler._pending_tasks == 0
        finally:
            org_id_var.reset(token)

    def test_marked_record_is_skipped_by_the_handler(self) -> None:
        handler = ErrorTrackingLogHandler()
        record = _record(level=logging.ERROR)
        record.error_tracking_skip = True  # type: ignore[attr-defined]
        token = org_id_var.set(None)
        try:
            handler.emit(record)
        finally:
            org_id_var.reset(token)
        assert handler._pending_tasks == 0

    def test_backlog_full_drops_record(self, caplog: pytest.LogCaptureFixture) -> None:
        handler = ErrorTrackingLogHandler()
        handler._pending_tasks = handler._backlog_limit
        token = org_id_var.set("org-1")
        try:
            with caplog.at_level(logging.WARNING, logger="farna.core.logging_config"):
                handler.emit(_record(level=logging.ERROR))
        finally:
            org_id_var.reset(token)
        assert handler._pending_tasks == handler._backlog_limit
        assert any("backlog_full" in r.getMessage() for r in caplog.records)

    def test_backlog_full_without_org_counts_discarded(self, monkeypatch: pytest.MonkeyPatch) -> None:

        recorded: list[str] = []
        monkeypatch.setattr("farna.core.error_tracking.metrics.record_unattributed_error_outcome", recorded.append)
        handler = ErrorTrackingLogHandler()
        handler._pending_tasks = handler._backlog_limit
        token = org_id_var.set(None)
        try:
            handler.emit(_record(level=logging.ERROR))
        finally:
            org_id_var.reset(token)
        assert recorded == ["discarded"]

    def test_pending_request_records_full_discards_and_logs(
        self,
        monkeypatch: pytest.MonkeyPatch,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        from farna.core import logging_config as logging_config_mod

        recorded: list[str] = []
        monkeypatch.setattr("farna.core.error_tracking.metrics.record_unattributed_error_outcome", recorded.append)
        handler = ErrorTrackingLogHandler()
        ctx = logging_config_mod.RequestContext(method="POST", path="/api/v1/auth/login")
        ctx.pending_records = [_record(level=logging.ERROR) for _ in range(handler._backlog_limit)]
        org_token = org_id_var.set(None)
        ctx_token = logging_config_mod.request_context_var.set(ctx)
        try:
            with caplog.at_level(logging.WARNING, logger="farna.core.logging_config"):
                handler.emit(_record(level=logging.ERROR))
        finally:
            logging_config_mod.request_context_var.reset(ctx_token)
            org_id_var.reset(org_token)
        assert recorded == ["discarded"]
        assert len(ctx.pending_records) == handler._backlog_limit
        assert any("backlog_full" in record.getMessage() for record in caplog.records)

    async def test_flush_logs_when_async_emit_raises(
        self,
        monkeypatch: pytest.MonkeyPatch,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        from farna.core import logging_config as logging_config_mod

        ctx = logging_config_mod.RequestContext(method="GET", path="/x", status_code=200)
        ctx.pending_records.append(_record(level=logging.ERROR))

        async def boom(self: object, record: logging.LogRecord) -> None:
            raise RuntimeError("flush boom")

        monkeypatch.setattr(logging_config_mod.ErrorTrackingLogHandler, "_async_emit", boom)
        with caplog.at_level(logging.ERROR, logger="farna.core.logging_config"):
            await logging_config_mod.flush_request_unattributed(ctx)
        assert any("request_flush_failed" in record.getMessage() for record in caplog.records)
        assert not ctx.pending_records

    async def test_record_emitted_after_flush_is_discarded_and_logged(
        self,
        monkeypatch: pytest.MonkeyPatch,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        from farna.core import logging_config as logging_config_mod

        outcomes: list[str] = []
        monkeypatch.setattr("farna.core.error_tracking.metrics.record_unattributed_error_outcome", outcomes.append)
        ctx = logging_config_mod.RequestContext(method="GET", path="/x", status_code=200)
        org_token = org_id_var.set(None)
        ctx_token = logging_config_mod.request_context_var.set(ctx)
        try:
            await logging_config_mod.flush_request_unattributed(ctx)
            handler = ErrorTrackingLogHandler()
            with caplog.at_level(logging.WARNING, logger="farna.core.logging_config"):
                handler.emit(_record(level=logging.ERROR))
        finally:
            logging_config_mod.request_context_var.reset(ctx_token)
            org_id_var.reset(org_token)
        assert outcomes == ["discarded"]
        assert not ctx.pending_records
        assert any("unattributed_late_record" in record.getMessage() for record in caplog.records)

    def test_rate_limited_within_window(self) -> None:
        handler = ErrorTrackingLogHandler()
        ErrorTrackingLogHandler._last_write_time["org-1"] = time.time()
        token = org_id_var.set("org-1")
        try:
            handler.emit(_record(level=logging.ERROR))
        finally:
            org_id_var.reset(token)
        assert handler._pending_tasks == 0

    async def test_creates_task_and_manages_pending_count(self) -> None:
        handler = ErrorTrackingLogHandler()
        emitted = False

        async def fake_async_emit(_record: logging.LogRecord) -> None:
            nonlocal emitted
            emitted = True

        handler._async_emit = fake_async_emit  # type: ignore[method-assign]
        token = org_id_var.set("org-1")
        try:
            handler.emit(_record(level=logging.ERROR))
            await asyncio.sleep(0)
            assert emitted is True
            assert handler._pending_tasks == 1
            await asyncio.sleep(0)
            assert handler._pending_tasks == 0
        finally:
            org_id_var.reset(token)

    def test_no_running_loop_is_swallowed(self) -> None:
        """Outside an event loop, create_task raises RuntimeError — emit must not crash."""
        handler = ErrorTrackingLogHandler()
        token = org_id_var.set("org-1")
        try:
            handler.emit(_record(level=logging.ERROR))
        finally:
            org_id_var.reset(token)
        assert handler._pending_tasks == 0


class TestErrorTrackingLogHandlerAsyncEmit:
    _ORG = "11111111-2222-3333-4444-555555555555"

    def _patch_deps(
        self,
        monkeypatch: pytest.MonkeyPatch,
        service: MagicMock,
        session: MagicMock,
    ) -> None:
        from farna import version as version_mod
        from farna.api import dependencies as deps_mod
        from farna.core import error_tracking as et_mod
        from farna.db import rls as rls_mod

        monkeypatch.setattr(deps_mod, "get_or_create_engine", MagicMock(return_value=AsyncMock()))
        monkeypatch.setattr(
            deps_mod,
            "get_or_create_session_factory",
            MagicMock(return_value=MagicMock(return_value=_AsyncCtx(session))),
        )
        monkeypatch.setattr(et_mod, "ErrorIngestionService", MagicMock(return_value=service))
        monkeypatch.setattr(rls_mod, "set_rls_org", AsyncMock())
        monkeypatch.setattr(version_mod, "get_version", MagicMock(return_value="9.9.9"))

    def _make_session(self) -> MagicMock:
        session = MagicMock()
        session.begin.return_value = _AsyncCtx("tx")
        return session

    async def test_happy_path_ingests_event(self, monkeypatch: pytest.MonkeyPatch) -> None:
        service = MagicMock()
        service.ingest = AsyncMock()
        session = self._make_session()
        self._patch_deps(monkeypatch, service, session)
        handler = ErrorTrackingLogHandler()
        token = org_id_var.set(self._ORG)
        try:
            await handler._async_emit(_record(level=logging.CRITICAL, msg="boom"))
        finally:
            org_id_var.reset(token)

        service.ingest.assert_awaited_once()
        args = service.ingest.await_args.args
        assert args[1] == uuid.UUID(self._ORG)
        event = args[2]
        assert event["level"] == "critical"
        assert event["message"] == "boom"
        assert event["source"] == "backend"
        assert event["stacktrace"] is None
        assert event["version"] == "9.9.9"
        assert event["context_json"]["logger"] == "test.logging_config"
        assert event["context_json"]["line"] == 1

    @pytest.mark.parametrize(
        ("record_level", "expected"),
        [
            (logging.ERROR, "error"),
            (logging.WARNING, "warning"),
            (logging.CRITICAL, "critical"),
        ],
    )
    async def test_level_mapping(
        self,
        monkeypatch: pytest.MonkeyPatch,
        record_level: int,
        expected: str,
    ) -> None:
        service = MagicMock()
        service.ingest = AsyncMock()
        session = self._make_session()
        self._patch_deps(monkeypatch, service, session)
        handler = ErrorTrackingLogHandler()
        token = org_id_var.set(self._ORG)
        try:
            await handler._async_emit(_record(level=record_level))
        finally:
            org_id_var.reset(token)
        assert service.ingest.await_args.args[2]["level"] == expected

    async def test_stacktrace_formatted_from_exc_info(self, monkeypatch: pytest.MonkeyPatch) -> None:
        try:
            raise ValueError("boom")
        except ValueError:
            exc_info = sys.exc_info()

        service = MagicMock()
        service.ingest = AsyncMock()
        session = self._make_session()
        self._patch_deps(monkeypatch, service, session)
        handler = ErrorTrackingLogHandler()
        token = org_id_var.set(self._ORG)
        try:
            await handler._async_emit(_record(level=logging.ERROR, exc_info=exc_info))
        finally:
            org_id_var.reset(token)
        assert "ValueError" in service.ingest.await_args.args[2]["stacktrace"]

    async def test_stacktrace_uses_preformatted_exc_text(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """A record with exc_text already set must use it instead of re-formatting."""
        service = MagicMock()
        service.ingest = AsyncMock()
        session = self._make_session()
        self._patch_deps(monkeypatch, service, session)
        handler = ErrorTrackingLogHandler()
        record = _record(level=logging.ERROR)
        record.exc_text = "preformatted traceback"
        token = org_id_var.set(self._ORG)
        try:
            await handler._async_emit(record)
        finally:
            org_id_var.reset(token)
        assert service.ingest.await_args.args[2]["stacktrace"] == "preformatted traceback"

    async def test_invalid_org_id_logs_warning(self, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture) -> None:
        service = MagicMock()
        service.ingest = AsyncMock()
        session = self._make_session()
        self._patch_deps(monkeypatch, service, session)
        handler = ErrorTrackingLogHandler()
        token = org_id_var.set("not-a-uuid")
        try:
            with caplog.at_level(logging.WARNING, logger="farna.core.logging_config"):
                await handler._async_emit(_record(level=logging.ERROR))
        finally:
            org_id_var.reset(token)
        assert any("invalid organisation ID" in r.getMessage() for r in caplog.records)
        service.ingest.assert_not_awaited()

    async def test_none_org_id_persists_unattributed_not_org_ingest(self, monkeypatch: pytest.MonkeyPatch) -> None:
        from farna.api import dependencies as deps_mod
        from farna.db.crud import error_tracking as crud_mod

        service = MagicMock()
        service.ingest = AsyncMock()
        session = self._make_session()
        self._patch_deps(monkeypatch, service, session)
        monkeypatch.setattr(
            deps_mod,
            "get_or_create_system_session_factory",
            MagicMock(return_value=MagicMock(return_value=_AsyncCtx(session))),
        )
        record_unattributed = AsyncMock()
        monkeypatch.setattr(crud_mod, "record_unattributed_error", record_unattributed)
        outcomes: list[str] = []
        monkeypatch.setattr("farna.core.error_tracking.metrics.record_unattributed_error_outcome", outcomes.append)

        handler = ErrorTrackingLogHandler()
        record = _record(level=logging.ERROR, msg="pre-auth boom")
        record.path = "/api/v1/auth/login"  # type: ignore[attr-defined]
        record.method = "POST"  # type: ignore[attr-defined]
        record.status_code = 500  # type: ignore[attr-defined]
        token = org_id_var.set(None)
        try:
            await handler._async_emit(record)
        finally:
            org_id_var.reset(token)

        service.ingest.assert_not_awaited()
        record_unattributed.assert_awaited_once()
        kwargs = record_unattributed.await_args.kwargs
        assert kwargs["route"] == "/api/v1/auth/login"
        assert kwargs["method"] == "POST"
        assert kwargs["status_code"] == 500
        assert kwargs["error_class"] == "LogRecord"
        assert kwargs["message"] == "pre-auth boom"
        assert outcomes == ["persisted"]

    async def test_unattributed_persist_failure_is_logged_with_reason_and_discarded(
        self,
        monkeypatch: pytest.MonkeyPatch,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        from farna.api import dependencies as deps_mod
        from farna.db.crud import error_tracking as crud_mod

        session = self._make_session()
        service = MagicMock()
        service.ingest = AsyncMock()
        self._patch_deps(monkeypatch, service, session)
        monkeypatch.setattr(
            deps_mod,
            "get_or_create_system_session_factory",
            MagicMock(return_value=MagicMock(return_value=_AsyncCtx(session))),
        )
        monkeypatch.setattr(
            crud_mod,
            "record_unattributed_error",
            AsyncMock(side_effect=RuntimeError("dedupe store down")),
        )
        outcomes: list[str] = []
        monkeypatch.setattr("farna.core.error_tracking.metrics.record_unattributed_error_outcome", outcomes.append)

        handler = ErrorTrackingLogHandler()
        token = org_id_var.set(None)
        try:
            with caplog.at_level(logging.ERROR, logger="farna.core.logging_config"):
                await handler._async_emit(_record(level=logging.ERROR, msg="pre-auth boom"))
        finally:
            org_id_var.reset(token)

        assert outcomes == ["discarded"]
        messages = [r.getMessage() for r in caplog.records]
        assert any("unattributed_persist_failed" in m and "RuntimeError" in m for m in messages)

    def _patch_unattributed_deps(
        self,
        monkeypatch: pytest.MonkeyPatch,
        record_unattributed: Any,
    ) -> None:
        from farna.api import dependencies as deps_mod
        from farna.db.crud import error_tracking as crud_mod

        session = self._make_session()
        monkeypatch.setattr(
            deps_mod,
            "get_or_create_system_session_factory",
            MagicMock(return_value=MagicMock(return_value=_AsyncCtx(session))),
        )
        monkeypatch.setattr(crud_mod, "record_unattributed_error", record_unattributed)

    async def test_unattributed_uses_request_context_route_method_and_status(
        self,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        from farna.core import logging_config as logging_config_mod

        record_unattributed = AsyncMock()
        self._patch_unattributed_deps(monkeypatch, record_unattributed)
        outcomes: list[str] = []
        monkeypatch.setattr("farna.core.error_tracking.metrics.record_unattributed_error_outcome", outcomes.append)
        handler = ErrorTrackingLogHandler()
        org_token = org_id_var.set(None)
        ctx_token = logging_config_mod.request_context_var.set(logging_config_mod.RequestContext(method="POST", path="/api/v1/auth/login", status_code=503))
        try:
            await handler._async_emit(_record(level=logging.ERROR, msg="pre-auth boom"))
        finally:
            logging_config_mod.request_context_var.reset(ctx_token)
            org_id_var.reset(org_token)

        kwargs = record_unattributed.await_args.kwargs
        assert kwargs["route"] == "/api/v1/auth/login"
        assert kwargs["method"] == "POST"
        assert kwargs["status_code"] == 503
        assert outcomes == ["persisted"]

    async def test_unattributed_exception_record_without_context_falls_back_to_500(
        self,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:

        record_unattributed = AsyncMock()
        self._patch_unattributed_deps(monkeypatch, record_unattributed)
        monkeypatch.setattr("farna.core.error_tracking.metrics.record_unattributed_error_outcome", lambda _outcome: None)
        handler = ErrorTrackingLogHandler()
        org_token = org_id_var.set(None)
        try:
            await handler._async_emit(_record(level=logging.ERROR, msg="boom", exc_info=(ValueError, ValueError("x"), None)))
        finally:
            org_id_var.reset(org_token)

        kwargs = record_unattributed.await_args.kwargs
        assert kwargs["route"] == "test.logging_config"
        assert kwargs["status_code"] == 500
        assert kwargs["error_class"] == "ValueError"

    async def test_unattributed_preflight_failure_is_discarded_and_logged(
        self,
        monkeypatch: pytest.MonkeyPatch,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        outcomes: list[str] = []
        monkeypatch.setattr("farna.core.error_tracking.metrics.record_unattributed_error_outcome", outcomes.append)
        monkeypatch.setattr(
            "farna.core.error_tracking._sanitize_context_json",
            lambda *_args, **_kwargs: (_ for _ in ()).throw(RuntimeError("sanitize boom")),
        )
        handler = ErrorTrackingLogHandler()
        token = org_id_var.set(None)
        try:
            with caplog.at_level(logging.ERROR, logger="farna.core.logging_config"):
                await handler._async_emit(_record(level=logging.ERROR, msg="pre-auth boom"))
        finally:
            org_id_var.reset(token)

        assert outcomes == ["discarded"]
        messages = [record.getMessage() for record in caplog.records]
        assert any("unattributed_persist_failed" in message for message in messages)
        assert any("ErrorTrackingLogHandler.ingest_failed" in message for message in messages)

    async def test_unattributed_capacity_exhausted_discards_and_logs(
        self,
        monkeypatch: pytest.MonkeyPatch,
        caplog: pytest.LogCaptureFixture,
    ) -> None:

        record_unattributed = AsyncMock(return_value=None)
        self._patch_unattributed_deps(monkeypatch, record_unattributed)
        outcomes: list[str] = []
        monkeypatch.setattr("farna.core.error_tracking.metrics.record_unattributed_error_outcome", outcomes.append)
        handler = ErrorTrackingLogHandler()
        org_token = org_id_var.set(None)
        try:
            with caplog.at_level(logging.WARNING, logger="farna.core.logging_config"):
                await handler._async_emit(_record(level=logging.ERROR, msg="pre-auth boom"))
        finally:
            org_id_var.reset(org_token)

        assert outcomes == ["discarded"]
        assert any("unattributed_capacity_exhausted" in record.getMessage() for record in caplog.records)

    async def test_unattributed_persist_sanitizes_message_and_stacktrace(
        self,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:

        record_unattributed = AsyncMock()
        self._patch_unattributed_deps(monkeypatch, record_unattributed)
        monkeypatch.setattr("farna.core.error_tracking.metrics.record_unattributed_error_outcome", lambda _outcome: None)
        handler = ErrorTrackingLogHandler()
        record = _record(level=logging.ERROR, msg="bad\x00message" + "x" * 6000)
        org_token = org_id_var.set(None)
        try:
            await handler._async_emit(record)
        finally:
            org_id_var.reset(org_token)

        kwargs = record_unattributed.await_args.kwargs
        assert "\x00" not in kwargs["message"]
        assert len(kwargs["message"]) <= 5000

    async def test_unattributed_failure_diagnostics_are_marked_skip(
        self,
        monkeypatch: pytest.MonkeyPatch,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        self._patch_unattributed_deps(monkeypatch, AsyncMock(side_effect=RuntimeError("dedupe store down")))
        handler = ErrorTrackingLogHandler()
        org_token = org_id_var.set(None)
        try:
            with caplog.at_level(logging.ERROR, logger="farna.core.logging_config"):
                await handler._async_emit(_record(level=logging.ERROR, msg="pre-auth boom"))
        finally:
            org_id_var.reset(org_token)
        error_records = [record for record in caplog.records if record.levelno >= logging.ERROR]
        assert error_records
        assert all(getattr(record, "error_tracking_skip", False) is True for record in error_records)

    async def test_programming_error_is_logged_and_re_raised(
        self,
        monkeypatch: pytest.MonkeyPatch,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        from farna.db import rls as rls_mod

        service = MagicMock()
        service.ingest = AsyncMock()
        session = self._make_session()
        self._patch_deps(monkeypatch, service, session)
        monkeypatch.setattr(rls_mod, "set_rls_org", AsyncMock(side_effect=ProgrammingError("stmt", {}, Exception("db down"))))
        handler = ErrorTrackingLogHandler()
        token = org_id_var.set(self._ORG)
        try:
            with caplog.at_level(logging.ERROR, logger="farna.core.logging_config"):
                await handler._async_emit(_record(level=logging.ERROR))
        finally:
            org_id_var.reset(token)
        assert any("Database unavailable" in r.getMessage() for r in caplog.records)
        assert any("ingest_failed" in r.getMessage() for r in caplog.records)
        service.ingest.assert_not_awaited()

    async def test_unexpected_exception_is_logged_not_raised(
        self,
        monkeypatch: pytest.MonkeyPatch,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        from farna import version as version_mod

        service = MagicMock()
        service.ingest = AsyncMock()
        session = self._make_session()
        self._patch_deps(monkeypatch, service, session)
        monkeypatch.setattr(version_mod, "get_version", MagicMock(side_effect=RuntimeError("boom")))
        handler = ErrorTrackingLogHandler()
        token = org_id_var.set(self._ORG)
        try:
            with caplog.at_level(logging.ERROR, logger="farna.core.logging_config"):
                await handler._async_emit(_record(level=logging.ERROR))
        finally:
            org_id_var.reset(token)
        assert any("ingest_failed" in r.getMessage() for r in caplog.records)
        service.ingest.assert_not_awaited()


class TestApplyPerModuleLevels:
    def test_sets_level_from_env(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv("FARNA_CONTROL_LOG_LEVEL_FARNA_CORE_FOO", "WARNING")
        logger = logging.getLogger("farna.core.foo")
        logger.setLevel(logging.NOTSET)
        try:
            _apply_per_module_levels()
            assert logger.level == logging.WARNING
        finally:
            logger.setLevel(logging.NOTSET)

    def test_unknown_level_falls_back_to_info(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv("FARNA_CONTROL_LOG_LEVEL_FARNA_CORE_FOO", "BOGUSLEVEL")
        logger = logging.getLogger("farna.core.foo")
        logger.setLevel(logging.NOTSET)
        try:
            _apply_per_module_levels()
            assert logger.level == logging.INFO
        finally:
            logger.setLevel(logging.NOTSET)

    def test_duplicate_module_paths_deduped(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv("FARNA_CONTROL_LOG_LEVEL_FARNA_CORE_FOO_BAR", "ERROR")
        monkeypatch.setenv("FARNA_CONTROL_LOG_LEVEL_FARNA_CORE_FOO.BAR", "DEBUG")
        logger = logging.getLogger("farna.core.foo.bar")
        logger.setLevel(logging.NOTSET)
        try:
            _apply_per_module_levels()
            assert logger.level == logging.ERROR
        finally:
            logger.setLevel(logging.NOTSET)


def test_resolve_log_level_per_module_override_wins(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A per-module FARNA_CONTROL_LOG_LEVEL_<MODULE> override beats the global default."""
    monkeypatch.setenv("FARNA_CONTROL_LOG_LEVEL", "ERROR")
    monkeypatch.setenv("FARNA_CONTROL_LOG_LEVEL_FARNA_CORE_PIPELINE_ENGINE", "WARNING")
    assert _resolve_log_level("farna.core.pipeline_engine") == "WARNING"


def test_resolve_log_level_falls_back_to_global(monkeypatch: pytest.MonkeyPatch) -> None:
    """Without a per-module override the global FARNA_CONTROL_LOG_LEVEL applies."""
    monkeypatch.setenv("FARNA_CONTROL_LOG_LEVEL", "DEBUG")
    assert _resolve_log_level("farna.core.unrelated") == "DEBUG"


def test_resolve_log_level_defaults_to_info(monkeypatch: pytest.MonkeyPatch) -> None:
    """With neither env var set the level defaults to INFO."""
    monkeypatch.delenv("FARNA_CONTROL_LOG_LEVEL", raising=False)
    monkeypatch.delenv("FARNA_CONTROL_LOG_LEVEL_FARNA_UNKNOWN", raising=False)
    assert _resolve_log_level("farna.unknown") == "INFO"


async def test_log_async_emit_error_ignores_cancelled_future(caplog: pytest.LogCaptureFixture) -> None:
    task = asyncio.create_task(asyncio.sleep(10))
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    with caplog.at_level(logging.ERROR, logger="farna.core.logging_config"):
        _log_async_emit_error(task)
    assert not [r for r in caplog.records if "async_emit_failed" in r.getMessage()]


def test_log_async_emit_error_reports_exception(caplog: pytest.LogCaptureFixture) -> None:
    """A failing async-emit task surfaces its exception through the module logger."""
    future = MagicMock()
    future.exception.return_value = RuntimeError("boom")
    with caplog.at_level(logging.ERROR):
        _log_async_emit_error(future)
    assert any("ErrorTrackingLogHandler.async_emit_failed" in r.getMessage() for r in caplog.records)


def test_log_async_emit_error_ignores_clean_future(caplog: pytest.LogCaptureFixture) -> None:
    """A healthy async-emit task logs nothing."""
    future = MagicMock()
    future.exception.return_value = None
    with caplog.at_level(logging.ERROR):
        _log_async_emit_error(future)
    assert not [r for r in caplog.records if "async_emit_failed" in r.getMessage()]


def test_get_unattributed_session_factory_delegates_to_dependency_factory(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from farna.api import dependencies as deps_mod

    sentinel = object()
    monkeypatch.setattr(deps_mod, "get_or_create_system_session_factory", lambda: sentinel)
    assert _REAL_GET_UNATTRIBUTED_SESSION_FACTORY is not None
    assert _REAL_GET_UNATTRIBUTED_SESSION_FACTORY() is sentinel


def test_apply_per_module_levels_sets_logger_level(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """FARNA_CONTROL_LOG_LEVEL_<MODULE> env vars map to the matching logger's level."""
    monkeypatch.setenv("FARNA_CONTROL_LOG_LEVEL_FARNA_CORE_PIPELINE_ENGINE", "WARNING")
    _apply_per_module_levels()
    assert logging.getLogger("farna.core.pipeline.engine").level == logging.WARNING
    logging.getLogger("farna.core.pipeline.engine").setLevel(logging.NOTSET)


def test_apply_per_module_levels_invalid_level_falls_back_to_info(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An unrecognised level string falls back to INFO rather than raising."""
    monkeypatch.setenv("FARNA_CONTROL_LOG_LEVEL_FARNA_CORE_PIPELINE_ENGINE", "VERBOSE")
    _apply_per_module_levels()
    assert logging.getLogger("farna.core.pipeline.engine").level == logging.INFO
    logging.getLogger("farna.core.pipeline.engine").setLevel(logging.NOTSET)


def test_apply_per_module_levels_ignores_dup_module_paths(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Duplicate module paths (case/underscore variants) are applied only once."""
    monkeypatch.setenv("FARNA_CONTROL_LOG_LEVEL_A_B", "WARNING")
    monkeypatch.setenv("FARNA_CONTROL_LOG_LEVEL_a.b", "WARNING")
    _apply_per_module_levels()
    assert logging.getLogger("a.b").level == logging.WARNING
    logging.getLogger("a.b").setLevel(logging.NOTSET)


def test_emit_swallows_missing_event_loop() -> None:
    """emit() must not raise when no asyncio event loop is running."""
    token = org_id_var.set("00000000-0000-0000-0000-000000000001")
    try:
        handler = ErrorTrackingLogHandler()
        with patch("asyncio.get_running_loop", side_effect=RuntimeError("no running loop")):
            handler.emit(
                logging.LogRecord(
                    name="test",
                    level=logging.ERROR,
                    pathname=__file__,
                    lineno=1,
                    msg="boom",
                    args=(),
                    exc_info=None,
                )
            )
        assert handler._pending_tasks == 0
    finally:
        org_id_var.reset(token)


class TestUnattributedRecordHelpers:
    def test_metric_failure_is_swallowed_and_logged(self, caplog: pytest.LogCaptureFixture) -> None:
        from farna.core import logging_config as logging_config_mod
        from farna.core.error_tracking import metrics as metrics_mod

        record_unattributed_outcome = logging_config_mod.record_unattributed_outcome

        with (
            patch.object(metrics_mod, "record_unattributed_error_outcome", side_effect=RuntimeError("metric down")),
            caplog.at_level(logging.DEBUG, logger="farna.core.logging_config"),
        ):
            record_unattributed_outcome(
                "persisted",
                logger=logging_config_mod._log,
                event="ErrorTrackingLogHandler.unattributed_metric_failed",
            )
        assert any("unattributed_metric_failed" in record.getMessage() for record in caplog.records)

    def test_error_class_prefers_exc_info_then_extra_then_default(self) -> None:
        from farna.core.logging_config import _error_class_from_record

        exc_record = _record(exc_info=(ValueError, ValueError("x"), None))
        declared_record = _record()
        declared_record.error_class = "CustomError"  # type: ignore[attr-defined]
        plain_record = _record()

        assert _error_class_from_record(exc_record) == "ValueError"
        assert _error_class_from_record(declared_record) == "CustomError"
        assert _error_class_from_record(plain_record) == "LogRecord"

    def test_status_code_from_record_handles_bool_int_text_and_garbage(self) -> None:
        from farna.core.logging_config import _status_code_from_record

        bool_record = _record()
        bool_record.status_code = True  # type: ignore[attr-defined]
        int_record = _record()
        int_record.status_code = 503  # type: ignore[attr-defined]
        text_record = _record()
        text_record.status_code = "502"  # type: ignore[attr-defined]
        garbage_record = _record()
        garbage_record.status_code = "not-a-number"  # type: ignore[attr-defined]
        none_record = _record()

        assert _status_code_from_record(bool_record) == 0
        assert _status_code_from_record(int_record) == 503
        assert _status_code_from_record(text_record) == 502
        assert _status_code_from_record(garbage_record) == 0
        assert _status_code_from_record(none_record) == 0


def test_unattributed_admission_prunes_old_entries_and_allows_known_key(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import time as time_mod

    from farna.core import logging_config as logging_mod

    now = time_mod.monotonic()
    monkeypatch.setattr(logging_mod, "_unattributed_admission_times", [now - 120.0])
    monkeypatch.setattr(logging_mod, "_unattributed_last_persisted", {})
    assert logging_mod._admit_unattributed_key("new-key")
    assert len(logging_mod._unattributed_admission_times) == 1
    monkeypatch.setattr(logging_mod, "_unattributed_last_persisted", {"known-key": now})
    assert logging_mod._admit_unattributed_key("known-key")


def test_discard_request_unattributed_empty_context() -> None:
    from farna.core.logging_config import RequestContext, discard_request_unattributed

    context = RequestContext(method="GET", path="/api/v1/auth/login")
    assert discard_request_unattributed(context, "cancelled") == 0
    assert context.flushed is True


async def test_unattributed_persistence_never_dials_a_database_in_unit_tests(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from sqlalchemy.ext.asyncio import create_async_engine

    from farna.api import dependencies as deps
    from farna.core import logging_config as logging_mod
    from farna.core.error_tracking import metrics as metrics_mod

    attempts: list[tuple[object, object]] = []
    outcomes: list[str] = []

    async def blocked_create_connection(
        _loop: object,
        *args: object,
        **_kwargs: object,
    ) -> object:
        host = args[1] if len(args) > 1 else None
        port = args[2] if len(args) > 2 else None
        attempts.append((host, port))
        raise OSError("unit-test database connection blocked")

    engine = create_async_engine("postgresql+asyncpg://localhost/farna-control-system-unit-test")
    monkeypatch.setattr(asyncio.BaseEventLoop, "create_connection", blocked_create_connection)
    monkeypatch.setattr(logging_mod, "_unattributed_last_persisted", {})
    monkeypatch.setattr(logging_mod, "_unattributed_admission_times", [])
    monkeypatch.setattr(logging_mod, "_unattributed_system_role_warned", False)
    monkeypatch.setattr(deps, "_SYSTEM_ASYNC_ENGINE", engine)
    monkeypatch.setattr(deps, "_SYSTEM_SESSION_FACTORY", None)
    monkeypatch.setattr(deps, "_SYSTEM_ENGINE_IS_FALLBACK", False)
    monkeypatch.setattr(metrics_mod, "record_unattributed_error_outcome", outcomes.append)

    try:
        result = await logging_mod.persist_unattributed_error(
            logger=logging.getLogger("test.unattributed.unit_guard"),
            metric_event="test.metric",
            failure_event="test.failure",
            outer_failure_event="test.outer",
            capacity_event="test.capacity",
            payload=logging_mod.UnattributedErrorPayload(
                route="/far-3820/unit-guard",
                status_code=500,
                error_class="RuntimeError",
                message="unit test error",
            ),
        )
    finally:
        await engine.dispose()

    assert result is False
    assert not attempts
    assert outcomes == ["discarded"]


async def test_unattributed_failed_write_is_not_marked_suppressed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from farna.core import logging_config as logging_mod

    outcomes: list[str] = []
    factory = MagicMock(side_effect=RuntimeError("db down"))
    monkeypatch.setattr(logging_mod, "_unattributed_last_persisted", {})
    monkeypatch.setattr(logging_mod, "_unattributed_admission_times", [])
    monkeypatch.setattr(logging_mod, "_unattributed_system_role_warned", False)
    monkeypatch.setattr("farna.api.dependencies.system_engine_is_fallback", lambda: False)
    monkeypatch.setattr("farna.api.dependencies.get_or_create_system_session_factory", factory)
    monkeypatch.setattr("farna.core.error_tracking.metrics.record_unattributed_error_outcome", outcomes.append)
    for _ in range(2):
        await logging_mod.persist_unattributed_error(
            logger=logging.getLogger("test.unattributed.failure"),
            metric_event="test.metric",
            failure_event="test.failure",
            outer_failure_event="test.outer",
            capacity_event="test.capacity",
            payload=logging_mod.UnattributedErrorPayload(
                route="/api/v1/auth/login",
                status_code=500,
                error_class="RuntimeError",
                message="login failed",
            ),
        )
    assert factory.call_count == 2
    assert outcomes == ["discarded", "discarded"]


async def test_unattributed_fallback_guard_logs_once_and_skips_database(monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture) -> None:
    from farna.core import logging_config as logging_mod

    outcomes: list[str] = []
    factory = MagicMock(side_effect=AssertionError("must not open a session"))
    monkeypatch.setattr(logging_mod, "_unattributed_last_persisted", {})
    monkeypatch.setattr(logging_mod, "_unattributed_admission_times", [])
    monkeypatch.setattr(logging_mod, "_unattributed_system_role_warned", False)
    monkeypatch.setattr("farna.api.dependencies.system_engine_is_fallback", lambda: True)
    monkeypatch.setattr("farna.api.dependencies.get_or_create_system_session_factory", factory)
    monkeypatch.setattr("farna.core.error_tracking.metrics.record_unattributed_error_outcome", outcomes.append)
    with caplog.at_level(logging.ERROR, logger="farna.core.logging_config"):
        for index in range(2):
            await logging_mod.persist_unattributed_error(
                logger=logging.getLogger("test.unattributed.fallback"),
                metric_event="test.metric",
                failure_event="test.failure",
                outer_failure_event="test.outer",
                capacity_event="test.capacity",
                payload=logging_mod.UnattributedErrorPayload(
                    route=f"/api/v1/auth/step{index}",
                    status_code=500,
                    error_class="RuntimeError",
                    message="login failed",
                ),
            )
    factory.assert_not_called()
    assert outcomes == ["discarded", "discarded"]
    warnings = [record.getMessage() for record in caplog.records if "unattributed_system_role_missing" in record.getMessage()]
    assert len(warnings) == 1


@pytest.fixture(autouse=True)
def _reset_unattributed_suppression() -> None:
    from farna.core import logging_config

    logging_config._unattributed_last_persisted.clear()
    logging_config._unattributed_admission_times.clear()
    logging_config._unattributed_system_role_warned = False
