from __future__ import annotations

import asyncio
import json
import logging
import time
import uuid
import weakref
from collections.abc import Mapping
from datetime import UTC, datetime
from typing import Any

from farna.core.provenance import PROVENANCE_OBSERVED
from farna.db.background import background_session
from farna.db.crud.observation_capture import capture_record

_log = logging.getLogger(__name__)

STATUS_SUCCEEDED = "succeeded"
STATUS_FAILED = "failed"
STATUS_INTERRUPTED = "interrupted"

_FIRST_ERROR_STATUS = 400
_MAX_JSON_BYTES = 2 * 1024 * 1024
_MAX_EVENT_LINE_BYTES = 512 * 1024
_MAX_MODEL_ID_LENGTH = 200
_MAX_CONCURRENT_PERSISTS = 16
_TOKEN_FIELDS: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("input_tokens", ("input_tokens", "prompt_tokens")),
    ("output_tokens", ("output_tokens", "completion_tokens")),
    ("total_tokens", ("total_tokens",)),
)

_pending: set[asyncio.Task[None]] = set()
_persist_semaphores: weakref.WeakKeyDictionary[asyncio.AbstractEventLoop, asyncio.Semaphore] = weakref.WeakKeyDictionary()


class ModelResponseObserver:
    def __init__(self, content_type: str | None) -> None:
        self._is_event_stream = "text/event-stream" in (content_type or "").lower()
        self._buffer = bytearray()
        self._skipping = False
        self.served_model_id: str | None = None
        self.tokens: dict[str, int] = {}

    def feed(self, chunk: bytes) -> None:
        if self._is_event_stream:
            self._feed_events(chunk)
        elif not self._skipping:
            self._buffer += chunk
            if len(self._buffer) > _MAX_JSON_BYTES:
                self._buffer.clear()
                self._skipping = True

    def finish(self) -> None:
        remainder = bytes(self._buffer)
        self._buffer.clear()
        if self._skipping or not remainder:
            return
        if self._is_event_stream:
            self._read_event_line(remainder)
        else:
            self._read_json(remainder)

    def _feed_events(self, chunk: bytes) -> None:
        *complete, tail = chunk.split(b"\n")
        for part in complete:
            line = bytes(self._buffer + part)
            if not self._skipping and len(line) <= _MAX_EVENT_LINE_BYTES:
                self._read_event_line(line)
            self._buffer.clear()
            self._skipping = False
        if self._skipping:
            return
        self._buffer += tail
        if len(self._buffer) > _MAX_EVENT_LINE_BYTES:
            self._buffer.clear()
            self._skipping = True

    def _read_event_line(self, line: bytes) -> None:
        if line.startswith(b"data:") and (b'"model"' in line or b'"usage"' in line):
            self._read_json(line.removeprefix(b"data:"))

    def _read_json(self, raw: bytes) -> None:
        try:
            document = json.loads(raw)
        except (ValueError, RecursionError):
            return
        if not isinstance(document, dict):
            return
        self._absorb(document)
        event_type = str(document.get("type") or "")
        if event_type == "message_start":
            envelope = document.get("message")
        elif event_type.startswith("response."):
            envelope = document.get("response")
        else:
            envelope = None
        if isinstance(envelope, dict):
            self._absorb(envelope)

    def _absorb(self, document: Mapping[str, Any]) -> None:
        model = document.get("model")
        if self.served_model_id is None and isinstance(model, str) and 0 < len(model.strip()) <= _MAX_MODEL_ID_LENGTH and model.isprintable():
            self.served_model_id = model.strip()
        usage = document.get("usage")
        if not isinstance(usage, Mapping):
            return
        for field_name, source_names in _TOKEN_FIELDS:
            count = next((usage[name] for name in source_names if name in usage), None)
            if isinstance(count, int) and not isinstance(count, bool) and count >= 0:
                self.tokens[field_name] = count


class ModelCallRecorder:
    def __init__(self, *, run_id: str, org_id: str | None, node_id: str | None, endpoint_profile: str | None = None) -> None:
        self._run_id = run_id
        self._org_id = org_id
        self._node_id = node_id
        self._endpoint_profile = endpoint_profile
        self._call_id = uuid.uuid4().hex
        self._started_at = datetime.now(UTC)
        self._started = time.monotonic()
        self._observer: ModelResponseObserver | None = None
        self._status_code: int | None = None
        self._finished = False

    def response_started(self, status_code: int, content_type: str | None) -> None:
        self._status_code = status_code
        self._observer = ModelResponseObserver(content_type)

    def feed(self, chunk: bytes) -> None:
        if self._observer is None:
            return
        try:
            self._observer.feed(chunk)
        except Exception:
            _log.exception("model_call_capture.observe_failed", extra={"run_id": self._run_id, "call_id": self._call_id})
            self._observer = None

    def finish(self, *, completed: bool) -> None:
        if self._finished:
            return
        self._finished = True
        if self._observer is not None:
            self._observer.finish()
        task = asyncio.get_running_loop().create_task(_persist(self._org_id, self._run_id, self._payload(completed=completed)))
        _pending.add(task)
        task.add_done_callback(_pending.discard)

    def _status(self, *, completed: bool) -> str:
        if self._status_code is None or self._status_code >= _FIRST_ERROR_STATUS:
            return STATUS_FAILED
        return STATUS_SUCCEEDED if completed else STATUS_INTERRUPTED

    def _payload(self, *, completed: bool) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "call_id": self._call_id,
            "run_id": self._run_id,
            "status": self._status(completed=completed),
            "started_at": self._started_at.isoformat(),
            "ended_at": datetime.now(UTC).isoformat(),
            "duration_ms": max(0, int((time.monotonic() - self._started) * 1000)),
            "provenance": PROVENANCE_OBSERVED,
        }
        if self._node_id:
            payload["node_id"] = self._node_id
        if self._endpoint_profile:
            payload["endpoint_profile"] = self._endpoint_profile
        if self._observer is not None:
            payload.update(self._observer.tokens)
            if self._observer.served_model_id is not None:
                payload["served_model_id"] = self._observer.served_model_id
                payload["model_identity_provenance"] = PROVENANCE_OBSERVED
        return payload


def _persist_semaphore() -> asyncio.Semaphore:
    loop = asyncio.get_running_loop()
    semaphore = _persist_semaphores.get(loop)
    if semaphore is None:
        semaphore = asyncio.Semaphore(_MAX_CONCURRENT_PERSISTS)
        _persist_semaphores[loop] = semaphore
    return semaphore


def _valid_scope_ids(org_id: str | None, run_id: str) -> tuple[uuid.UUID, uuid.UUID] | None:
    try:
        org_uuid = uuid.UUID(org_id) if org_id is not None else None
        run_uuid = uuid.UUID(run_id)
    except (TypeError, ValueError, AttributeError):
        return None
    if org_uuid is None:
        return None
    return org_uuid, run_uuid


async def _persist(org_id: str | None, run_id: str, payload: Mapping[str, Any]) -> None:
    scope = _valid_scope_ids(org_id, run_id)
    if scope is None:
        _log.error(
            "model_call_capture.persist_skipped_invalid_scope",
            extra={"run_id": run_id, "org_id": org_id, "call_id": payload["call_id"]},
        )
        return
    org_uuid, run_uuid = scope
    try:
        async with _persist_semaphore(), background_session(str(org_uuid)) as session:
            capture_record(session, run_id=run_uuid, record_class="model_call_metadata", payload=payload)
    except Exception:
        _log.exception(
            "model_call_capture.persist_failed",
            extra={"run_id": run_id, "org_id": org_id, "call_id": payload["call_id"]},
        )


async def drain_model_call_captures(timeout_seconds: float = 10.0) -> None:
    if not _pending:
        return
    _done, unfinished = await asyncio.wait(set(_pending), timeout=timeout_seconds)
    if unfinished:
        _log.error("model_call_capture.drain_timed_out", extra={"unfinished": len(unfinished)})
