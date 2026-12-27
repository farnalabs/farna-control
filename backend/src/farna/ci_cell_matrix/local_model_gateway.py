from __future__ import annotations

import hashlib
import json
import logging
import threading
import time
from collections.abc import Mapping
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any, Final, Self, cast
from urllib.parse import parse_qs, urlparse

from farna.canonical_json import canonical_json_bytes
from farna.core.model_endpoint_contract import DEFAULT_MODEL, MAX_INPUT_CHARS, MAX_PROMPT_CHARS

MAX_BODY_BYTES: Final[int] = 65536
MAX_DELAY_MS: Final[int] = 5000
# Repeated gateway error code (S1192).
_INVALID_INPUT_CODE: Final[str] = "gateway.invalid_input"

_log = logging.getLogger(__name__)


def _gateway_completion_content(model: str, prompt: str) -> str:
    digest = hashlib.sha256(f"{model}:{prompt}".encode()).hexdigest()[:16]
    return f"local-completion:{digest}"


def _error_payload(code: str) -> dict[str, Any]:
    return {"error": {"code": code}}


def _chat_prompt(body: Mapping[str, Any]) -> str:
    messages = body.get("messages")
    if isinstance(messages, list) and messages:
        last = messages[-1]
        if isinstance(last, Mapping) and isinstance(last.get("content"), str):
            return str(last["content"])
    prompt = body.get("prompt")
    return prompt if isinstance(prompt, str) else ""


class _GatewayHTTPServer(ThreadingHTTPServer):
    daemon_threads = True
    block_on_close = False
    target: LocalModelEndpointTarget


class _GatewayHandler(BaseHTTPRequestHandler):
    server_version = "farnalocalgateway/1.0"

    def log_message(self, format: str, *args: Any) -> None:
        return None

    @property
    def _target(self) -> LocalModelEndpointTarget:
        return cast(_GatewayHTTPServer, self.server).target

    def _send_json(self, status: int, payload: Mapping[str, Any]) -> None:
        raw = canonical_json_bytes(payload)
        try:
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)  # NOSONAR pythonsecurity:S5131 - loopback test gateway returns JSON with an explicit Content-Type, never HTML
        except OSError as exc:
            _log.warning("loopback gateway response dropped: %s", exc)

    def _send_event_stream(self, payload: Mapping[str, Any]) -> None:
        content = str(payload["choices"][0]["message"]["content"])
        raw = f"data: {canonical_json_bytes({'choices': [{'delta': {'content': content}}]}).decode('utf-8')}\n\ndata: [DONE]\n\n".encode()
        try:
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)  # NOSONAR pythonsecurity:S5131 - loopback test gateway returns SSE with an explicit Content-Type, never HTML
        except OSError as exc:
            _log.warning("loopback gateway stream response dropped: %s", exc)

    def _maybe_delay(self) -> None:
        raw_delay = parse_qs(urlparse(self.path).query).get("delay_ms", ["0"])[0]
        try:
            delay_ms = int(raw_delay)
        except ValueError:
            delay_ms = 0
        total_ms = max(0, min(delay_ms, MAX_DELAY_MS)) + self._target.response_delay_ms
        if total_ms > 0:
            time.sleep(total_ms / 1000.0)

    def _read_json_body(self) -> tuple[dict[str, Any] | None, tuple[int, str] | None]:
        raw_length = self.headers.get("Content-Length", "0") or "0"
        try:
            length = int(raw_length)
        except ValueError:
            return None, (400, _INVALID_INPUT_CODE)
        if length < 0 or length > MAX_BODY_BYTES:
            return None, (413, "gateway.payload_too_large")
        if length == 0:
            return {}, None
        raw = self.rfile.read(length)
        if len(raw) != length:
            return None, (400, _INVALID_INPUT_CODE)
        try:
            payload = json.loads(raw)
        except ValueError:
            return None, (400, _INVALID_INPUT_CODE)
        if not isinstance(payload, Mapping):
            return None, (400, _INVALID_INPUT_CODE)
        return dict(payload), None

    def do_GET(self) -> None:
        path = urlparse(self.path).path
        if path == "/health":
            self._send_json(200, {"status": "ok", "model": DEFAULT_MODEL})
        elif path == "/v1/models":
            self._send_json(200, {"models": [DEFAULT_MODEL]})
        elif path == "/v1/usage":
            self._send_json(200, self._target.usage_snapshot())
        else:
            self._send_json(404, _error_payload("gateway.not_found"))

    def do_POST(self) -> None:
        self._maybe_delay()
        body, body_error = self._read_json_body()
        if body_error is not None or body is None:
            status, code = body_error if body_error is not None else (400, _INVALID_INPUT_CODE)
            self._send_json(status, _error_payload(code))
            return
        path = urlparse(self.path).path
        if path == "/v1/chat/completions":
            self._handle_completion(body)
            return
        if path == "/v1/embeddings":
            self._handle_embeddings(body)
            return
        self._send_json(404, _error_payload("gateway.not_found"))

    def _handle_completion(self, body: Mapping[str, Any]) -> None:
        model = str(body.get("model") or DEFAULT_MODEL)
        if model == "forbidden-model":
            self._send_json(403, _error_payload("gateway.policy_denied"))
            return
        prompt = _chat_prompt(body)
        if not prompt.strip():
            self._send_json(400, _error_payload(_INVALID_INPUT_CODE))
            return
        if len(prompt) > MAX_PROMPT_CHARS:
            self._send_json(400, _error_payload("gateway.prompt_too_long"))
            return
        content = _gateway_completion_content(model, prompt)
        if body.get("response_format") is not None:
            content = canonical_json_bytes({"echo": prompt}).decode("utf-8")
        tokens = len(prompt.split())
        usage = {"prompt_tokens": tokens, "completion_tokens": 2, "total_tokens": tokens + 2}
        self._target.record_usage(tokens + 2)
        payload = {
            "id": f"chatcmpl-local-{hashlib.sha256(prompt.encode('utf-8')).hexdigest()[:8]}",
            "object": "chat.completion",
            "model": model,
            "choices": [{"index": 0, "message": {"role": "assistant", "content": content}, "finish_reason": "stop"}],
            "usage": usage,
        }
        if body.get("stream") is True:
            self._send_event_stream(payload)
            return
        self._send_json(200, payload)

    def _handle_embeddings(self, body: Mapping[str, Any]) -> None:
        model = str(body.get("model") or DEFAULT_MODEL)
        if model == "forbidden-model":
            self._send_json(403, _error_payload("gateway.policy_denied"))
            return
        text = body.get("input")
        if not isinstance(text, str) or not text.strip():
            self._send_json(400, _error_payload(_INVALID_INPUT_CODE))
            return
        if len(text) > MAX_INPUT_CHARS:
            self._send_json(400, _error_payload("gateway.input_too_long"))
            return
        tokens = len(text.split())
        self._target.record_usage(tokens)
        self._send_json(
            200,
            {
                "object": "list",
                "model": model,
                "data": [{"index": 0, "embedding": [float(len(text)), 1.0]}],
                "usage": {"prompt_tokens": tokens, "total_tokens": tokens},
            },
        )


class LocalModelEndpointTarget:
    def __init__(self, *, response_delay_ms: int = 0) -> None:
        self._lock = threading.Lock()
        self._calls = 0
        self._tokens = 0
        self.response_delay_ms = max(0, int(response_delay_ms))
        self._server = _GatewayHTTPServer(("127.0.0.1", 0), _GatewayHandler)
        self._server.target = self
        self._port = int(self._server.server_address[1])
        self._thread = threading.Thread(target=self._server.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
        self._thread.start()
        self._closed = False

    @property
    def base_url(self) -> str:
        return f"http://127.0.0.1:{self._port}"

    def record_usage(self, tokens: int) -> None:
        with self._lock:
            self._calls += 1
            self._tokens += tokens

    def usage_snapshot(self) -> dict[str, Any]:
        with self._lock:
            return {"model": DEFAULT_MODEL, "calls": self._calls, "tokens": self._tokens}

    def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        self._server.shutdown()
        self._server.server_close()
        self._thread.join(timeout=2.0)

    def __enter__(self) -> Self:
        return self

    def __exit__(self, *_exc: object) -> None:
        self.close()


__all__ = [
    "DEFAULT_MODEL",
    "MAX_BODY_BYTES",
    "MAX_DELAY_MS",
    "MAX_INPUT_CHARS",
    "MAX_PROMPT_CHARS",
    "LocalModelEndpointTarget",
]
