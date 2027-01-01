import asyncio
import logging
import os
import threading
import traceback as tb_module
from collections.abc import Awaitable, Callable
from contextvars import Token
from typing import Any

from fastapi import HTTPException, Request
from fastapi.responses import JSONResponse
from starlette.middleware.base import BaseHTTPMiddleware
from starlette.responses import Response

from farna.api.models.problem import ProblemDetail, ProblemType
from farna.core.logging_config import (
    RequestContext,
    UnattributedErrorPayload,
    correlation_id_var,
    discard_request_unattributed,
    flush_request_unattributed,
    org_id_var,
    persist_unattributed_error,
    record_unattributed_outcome,
    request_context_var,
)
from farna.version import get_version

logger = logging.getLogger(__name__)

_unhandled_exception_count: int = 0
_unhandled_count_lock = threading.Lock()
_UNATTRIBUTED_METRIC_EVENT = "middleware.unattributed_metric_failed"


def _format_exception(exc: BaseException | None) -> str | None:
    if exc is None:
        return None
    return "".join(tb_module.format_exception(type(exc), exc, exc.__traceback__))


def _bind_request_org(request: Request) -> Token[str | None] | None:
    """Bind the request's organisation into ``org_id_var`` for this error path (FAR-1417).

    This middleware sits OUTSIDE the route's task context (BaseHTTPMiddleware
    runs the downstream app in its own task), so the value the auth dependency
    bound in the route's context is invisible here — an ERROR logged from this
    ``except`` would otherwise be unbound and could not be attributed to an
    organisation, which is exactly the diagnostic this middleware exists to
    emit. ``request.state`` is ASGI-scope-backed and therefore shared with
    every layer, so re-bind from it before logging.

    Returns the ``org_id_var`` token for the caller's ``finally`` reset, or
    ``None`` when no organisation was ever resolved (pre-auth failures are
    retained with absent attribution — see ``ErrorTrackingLogHandler.emit``).
    """
    org_id = getattr(request.state, "organisation_id", None)
    if org_id is None:
        return None
    return org_id_var.set(str(org_id))


def _sync_request_correlation(request: Request, request_context: RequestContext) -> None:
    request_context.correlation_id = getattr(request.state, "correlation_id", None) or correlation_id_var.get() or getattr(request.state, "request_id", None)


class CatchAllMiddleware(BaseHTTPMiddleware):
    async def dispatch(self, request: Request, call_next: Callable[[Request], Awaitable[Response]]) -> Response:
        request_context = RequestContext(method=request.method, path=str(request.url.path))
        request_context_token = request_context_var.set(request_context)
        try:
            try:
                response = await call_next(request)
            except HTTPException as exc:
                _sync_request_correlation(request, request_context)
                request_context.status_code = exc.status_code
                await flush_request_unattributed(request_context)
                raise
            except asyncio.CancelledError:
                _sync_request_correlation(request, request_context)
                discard_request_unattributed(request_context, "cancelled")
                logger.warning("middleware.request_cancelled", extra={"error_tracking_skip": True})
                raise
            except Exception as exc:
                _sync_request_correlation(request, request_context)
                global _unhandled_exception_count
                with _unhandled_count_lock:
                    _unhandled_exception_count += 1

                rid = getattr(request.state, "request_id", None)
                org_token = _bind_request_org(request)
                pre_auth = getattr(request.state, "organisation_id", None) is None
                try:
                    logger.exception(
                        "middleware.unhandled_exception",
                        extra={
                            "method": request.method,
                            "path": str(request.url.path),
                            "request_id": rid,
                            "status_code": 500,
                            "error_tracking_skip": pre_auth,
                            "total_unhandled": _unhandled_exception_count,
                        },
                    )
                    try:
                        await _ingest_unhandled_error(request, exc)
                    except Exception:
                        # Best-effort ingest must never abort the 500 response. The helper
                        # swallows most failures internally, but this guard guarantees the
                        # catch-all contract (a structured 500 for every unhandled
                        # exception) even if the ingest path itself raises.
                        logger.exception("middleware.error_ingest_dispatch_failed", extra={"error_tracking_skip": True})
                    request_context.status_code = 500
                    await flush_request_unattributed(request_context)
                    return _make_500_response(rid)
                finally:
                    if org_token is not None:
                        org_id_var.reset(org_token)
            _sync_request_correlation(request, request_context)
            request_context.status_code = getattr(response, "status_code", None)
            await flush_request_unattributed(request_context)
            return response
        finally:
            request_context_var.reset(request_context_token)


async def _ingest_unhandled_error(request: Request, exc: BaseException | None = None) -> None:
    """Best-effort ingest of unhandled exceptions to error tracking."""
    try:
        org_id = getattr(request.state, "organisation_id", None)
        user_id = getattr(request.state, "user_id", None)
        correlation_id = getattr(request.state, "correlation_id", None) or correlation_id_var.get() or getattr(request.state, "request_id", None)
        raw_route = str(request.url.path)
        request_id = getattr(request.state, "request_id", None)
        environment = os.environ.get("FARNA_CONTROL_ENV", "development")
        version = get_version()

        if org_id is None:
            from farna.core.error_tracking import _sanitize_context_json
            from farna.core.pipeline_engine.error_codes import sanitize_error_text

            route = sanitize_error_text(raw_route, limit=512)
            method = sanitize_error_text(request.method, limit=64)
            error_class = sanitize_error_text(type(exc).__name__ if exc is not None else "UnhandledException", limit=255)
            raw_stacktrace = _format_exception(exc)
            stacktrace = None if raw_stacktrace is None else sanitize_error_text(raw_stacktrace)
            context_json = _sanitize_context_json(
                {
                    "method": method,
                    "path": route,
                    "correlation_id": correlation_id,
                    "request_id": request_id,
                    "user_id": str(user_id) if user_id else None,
                },
                sanitize_error_text,
            )
            await persist_unattributed_error(
                logger=logger,
                metric_event=_UNATTRIBUTED_METRIC_EVENT,
                failure_event="middleware.unattributed_persist_failed",
                outer_failure_event="middleware.error_ingest_failed",
                capacity_event="middleware.unattributed_capacity_exhausted",
                payload=UnattributedErrorPayload(
                    route=route,
                    status_code=500,
                    error_class=error_class,
                    message=sanitize_error_text(f"Unhandled exception: {method} {route}"),
                    method=method,
                    stacktrace=stacktrace,
                    context_json=context_json,
                    level="error",
                    source="backend",
                    environment=environment,
                    version=version,
                ),
            )
            return

        route = raw_route
        from farna.api.dependencies import (
            get_or_create_engine,
            get_or_create_session_factory,
        )
        from farna.core.error_tracking import ErrorIngestionService
        from farna.db.rls import set_rls_org
        from farna.settings import get_settings

        settings = get_settings()
        engine = get_or_create_engine(settings)
        factory = get_or_create_session_factory(engine)

        event_data: dict[str, Any] = {
            "level": "error",
            "message": f"Unhandled exception: {request.method} {route}",
            "source": "backend",
            "context_json": {
                "method": request.method,
                "path": route,
                "correlation_id": correlation_id,
                "user_id": str(user_id) if user_id else None,
            },
            "environment": environment,
            "version": version,
        }

        service = ErrorIngestionService()
        async with factory() as session, session.begin():
            await set_rls_org(session, org_id)
            await service.ingest(session, org_id, event_data)
    except Exception as error:
        if getattr(request.state, "organisation_id", None) is None:
            record_unattributed_outcome("discarded", logger=logger, event=_UNATTRIBUTED_METRIC_EVENT)
            logger.exception(
                "middleware.unattributed_persist_failed reason=%s: %s",
                type(error).__name__,
                error,
                extra={"error_tracking_skip": True},
            )
        logger.exception("middleware.error_ingest_failed", extra={"error_tracking_skip": True})


def _make_500_response(request_id: str | None) -> JSONResponse:
    """Build a 500 response, defensively handling serialisation failures."""
    try:
        return ProblemDetail.from_type(
            problem_type=ProblemType.INTERNAL_ERROR,
            detail="An unexpected error occurred",
            request_id=request_id,
        ).to_response()
    except Exception:
        logger.exception("middleware.error_response_failed")
        return ProblemDetail.fallback_internal_error(request_id)
