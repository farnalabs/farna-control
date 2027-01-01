#!/usr/bin/env python3

from __future__ import annotations

import argparse
import gzip
import io
import json
import os
import pathlib
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import time
import urllib.parse
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any

TRACE_PATH = "/api/public/otel/v1/traces"
PLUGIN_SCOPE = "opencode-langfuse-plugin"
RUN_TAGS = (
    "farna:run_id=smoke-run-1",
    "farna:node_id=smoke-node",
    "farna:attempt=1",
)
PLUGIN_HOST_DEPENDENCY = "@opencode-ai/plugin"
HEADER_CONTENT_LENGTH = "Content-Length"
HEADER_CONTENT_TYPE = "Content-Type"
CONTENT_TYPE_JSON = "application/json"
FAKE_MODEL_ID = "fake-model"
FAKE_COMPLETION_ID = "chatcmpl-fake"
LOOPBACK_HOST = "127.0.0.1"


def _discard_chunk_trailers(stream: io.BufferedIOBase) -> None:
    while True:
        trailer = stream.readline()
        if trailer in (b"\r\n", b"\n", b""):
            return


def _read_chunk_size(line: bytes) -> int:
    return int(line.split(b";", 1)[0].strip(), 16)


def _read_chunked_body(stream: io.BufferedIOBase) -> bytes:
    chunks: list[bytes] = []
    while True:
        line = stream.readline()
        if not line:
            break
        size = _read_chunk_size(line)
        if size == 0:
            _discard_chunk_trailers(stream)
            break
        chunks.append(stream.read(size))
        stream.read(2)
    return b"".join(chunks)


def _read_request_body(handler: BaseHTTPRequestHandler) -> bytes:
    transfer_encoding = (handler.headers.get("Transfer-Encoding") or "").lower()
    if "chunked" in transfer_encoding:
        return _read_chunked_body(handler.rfile)
    length = int(handler.headers.get(HEADER_CONTENT_LENGTH, "0"))
    return handler.rfile.read(length)


class _ModelHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.0"

    def log_message(self, format: str, *args: object) -> None:
        return

    def _send_json(self, status: int, payload: dict[str, Any]) -> None:
        data = json.dumps(payload).encode("utf-8")
        self.send_response(status)
        self.send_header(HEADER_CONTENT_TYPE, CONTENT_TYPE_JSON)
        self.send_header(HEADER_CONTENT_LENGTH, str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def do_GET(self) -> None:
        if self.path.endswith("/models"):
            self._send_json(200, {"object": "list", "data": [{"id": FAKE_MODEL_ID, "object": "model"}]})
            return
        self._send_json(404, {"error": "not found"})

    def do_POST(self) -> None:
        body = _read_request_body(self)
        server = _stub_server(self)
        with server.lock:
            server.requests.append(self.path)
        if not self.path.endswith("/chat/completions"):
            self._send_json(404, {"error": "not found"})
            return
        payload = json.loads(body or b"{}")
        model = payload.get("model", FAKE_MODEL_ID)
        if not payload.get("stream"):
            self._send_json(
                200,
                {
                    "id": FAKE_COMPLETION_ID,
                    "object": "chat.completion",
                    "created": 1700000000,
                    "model": model,
                    "choices": [{"index": 0, "message": {"role": "assistant", "content": "pong"}, "finish_reason": "stop"}],
                    "usage": {"prompt_tokens": 5, "completion_tokens": 1, "total_tokens": 6},
                },
            )
            return
        self.send_response(200)
        self.send_header(HEADER_CONTENT_TYPE, "text/event-stream")
        self.send_header("Cache-Control", "no-cache")
        self.end_headers()
        chunks = [
            {
                "id": FAKE_COMPLETION_ID,
                "object": "chat.completion.chunk",
                "created": 1700000000,
                "model": model,
                "choices": [{"index": 0, "delta": {"role": "assistant", "content": "pong"}, "finish_reason": None}],
            },
            {
                "id": FAKE_COMPLETION_ID,
                "object": "chat.completion.chunk",
                "created": 1700000000,
                "model": model,
                "choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}],
                "usage": {"prompt_tokens": 5, "completion_tokens": 1, "total_tokens": 6},
            },
        ]
        for chunk in chunks:
            self.wfile.write(("data: " + json.dumps(chunk) + "\n\n").encode("utf-8"))
            self.wfile.flush()
        self.wfile.write(b"data: [DONE]\n\n")
        self.wfile.flush()


class _LangfuseHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, format: str, *args: object) -> None:
        return

    def _handle(self) -> None:
        raw = _read_request_body(self)
        encoding = self.headers.get("Content-Encoding", "")
        decoded = raw
        decode_error: str | None = None
        if encoding == "gzip":
            try:
                decoded = gzip.decompress(raw)
            except OSError as exc:
                decode_error = str(exc)
        payload: Any = None
        try:
            payload = json.loads(decoded) if decoded else None
        except ValueError:
            payload = None
        record = {
            "method": self.command,
            "path": self.path,
            "content_type": self.headers.get(HEADER_CONTENT_TYPE),
            "content_encoding": encoding,
            "authorization": self.headers.get("Authorization"),
            "raw_bytes": len(raw),
            "decode_error": decode_error,
            "payload": payload,
        }
        server = _stub_server(self)
        with server.lock:
            server.records.append(record)
        response = b"{}"
        self.send_response(200)
        self.send_header(HEADER_CONTENT_TYPE, CONTENT_TYPE_JSON)
        self.send_header(HEADER_CONTENT_LENGTH, str(len(response)))
        self.end_headers()
        self.wfile.write(response)

    def do_POST(self) -> None:
        self._handle()

    def do_GET(self) -> None:
        self._handle()

    def do_PUT(self) -> None:
        self._handle()


class _StubServer(ThreadingHTTPServer):
    daemon_threads: bool = True
    lock: threading.Lock
    records: list[dict[str, Any]]
    requests: list[str]


def _stub_server(handler: BaseHTTPRequestHandler) -> _StubServer:
    server = handler.server
    if not isinstance(server, _StubServer):
        raise RuntimeError("stub handler is not attached to a _StubServer")
    return server


def _start_server(handler: type[BaseHTTPRequestHandler]) -> _StubServer:
    server = _StubServer((LOOPBACK_HOST, 0), handler)
    server.lock = threading.Lock()
    server.records = []
    server.requests = []
    thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
    thread.start()
    return server


def _free_port() -> int:
    with socket.socket() as sock:
        sock.bind((LOOPBACK_HOST, 0))
        return int(sock.getsockname()[1])


def _loopback_url(port: int, path: str = "") -> str:
    return urllib.parse.urlunsplit(("http", f"{LOOPBACK_HOST}:{port}", path, "", ""))  # NOSONAR - loopback smoke endpoint only


def _http_json(url: str, method: str = "GET", body: dict[str, Any] | None = None, timeout: float = 10.0) -> Any:
    data = json.dumps(body).encode("utf-8") if body is not None else None
    request = urllib.request.Request(url, data=data, method=method, headers={HEADER_CONTENT_TYPE: CONTENT_TYPE_JSON})  # noqa: S310 - loopback smoke endpoints only
    with urllib.request.urlopen(request, timeout=timeout) as response:  # noqa: S310 - loopback smoke endpoints only
        raw = response.read().decode("utf-8")
        return json.loads(raw) if raw else None


def _seed_config_dependency_state(home: pathlib.Path, opencode_version: str) -> None:
    config_dir = home / ".config" / "opencode"
    (config_dir / "node_modules").mkdir(parents=True)
    dependencies = {PLUGIN_HOST_DEPENDENCY: opencode_version}
    (config_dir / "package.json").write_text(json.dumps({"dependencies": dependencies}), encoding="utf-8")
    (config_dir / "package-lock.json").write_text(
        json.dumps(
            {
                "name": "opencode-config",
                "lockfileVersion": 3,
                "packages": {"": {"dependencies": dependencies}},
            }
        ),
        encoding="utf-8",
    )


def _tail(path: pathlib.Path, lines: int = 25) -> str:
    try:
        content = path.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        return ""
    return "\n".join(content[-lines:])


def _collect_spans(payload: dict[str, Any]) -> list[dict[str, Any]]:
    spans: list[dict[str, Any]] = []
    for resource_span in payload.get("resourceSpans") or []:
        for scope_span in resource_span.get("scopeSpans") or []:
            scope_name = (scope_span.get("scope") or {}).get("name")
            for span in scope_span.get("spans") or []:
                attributes = {attribute.get("key"): attribute.get("value") or {} for attribute in span.get("attributes") or [] if isinstance(attribute, dict)}
                spans.append({"scope": scope_name, "name": span.get("name"), "attributes": attributes})
    return spans


def _string_attribute(attributes: dict[str, Any], key: str) -> str | None:
    value = attributes.get(key)
    if not isinstance(value, dict):
        return None
    string_value = value.get("stringValue")
    return string_value if isinstance(string_value, str) else None


def _string_list_attribute(attributes: dict[str, Any], key: str) -> list[str]:
    value = attributes.get(key)
    if not isinstance(value, dict):
        return []
    values = (value.get("arrayValue") or {}).get("values") or []
    return [item["stringValue"] for item in values if isinstance(item, dict) and isinstance(item.get("stringValue"), str)]


def _wait_for_trace(server: _StubServer, deadline: float) -> dict[str, Any]:
    while time.monotonic() < deadline:
        with server.lock:
            records = list(server.records)
        for record in records:
            if record["method"] == "POST" and record["path"] == TRACE_PATH and isinstance(record["payload"], dict):
                return record
        time.sleep(0.1)
    raise RuntimeError("fake Langfuse receiver did not receive an OTLP trace export")


def _verify_trace(payload: dict[str, Any], session_id: str, model_requests: list[str]) -> list[dict[str, Any]]:
    spans = _collect_spans(payload)
    plugin_spans = [span for span in spans if span["scope"] == PLUGIN_SCOPE]
    if not plugin_spans:
        raise AssertionError(f"trace has no spans from {PLUGIN_SCOPE}: scopes={sorted({span['scope'] for span in spans})}")
    expected_tags = set(RUN_TAGS)
    session_ids = set()
    for span in plugin_spans:
        tags = set(_string_list_attribute(span["attributes"], "langfuse.trace.tags"))
        if not expected_tags.issubset(tags):
            raise AssertionError(f"span {span['name']!r} tags {sorted(tags)} missing {sorted(expected_tags - tags)}")
        span_session_id = _string_attribute(span["attributes"], "session.id")
        if span_session_id is None:
            raise AssertionError(f"span {span['name']!r} has no session.id attribute")
        session_ids.add(span_session_id)
    if session_ids != {session_id}:
        raise AssertionError(f"trace session.id values {sorted(session_ids)} do not match opencode session {session_id}")
    if not any("/chat/completions" in path for path in model_requests):
        raise AssertionError(f"fake model endpoint was not called: requests={model_requests}")
    return plugin_spans


def _build_environment(home: pathlib.Path, plugin_url: str, model_port: int, langfuse_port: int) -> dict[str, str]:
    environment = os.environ.copy()
    for key in ("OPENCODE_CONFIG", "OPENCODE_CONFIG_DIR", "OPENCODE_PURE", "LANGFUSE_DEBUG"):
        environment.pop(key, None)
    environment.update(
        {
            "HOME": str(home),
            "OPENCODE_DISABLE_AUTOUPDATE": "1",
            "OPENCODE_DISABLE_MODELS_FETCH": "1",
            "OPENCODE_DISABLE_DEFAULT_PLUGINS": "1",
            "LANGFUSE_PUBLIC_KEY": "pk-lf-smoke",
            "LANGFUSE_SECRET_KEY": "sk-lf-smoke",
            "LANGFUSE_BASE_URL": _loopback_url(langfuse_port),
            "OPENCODE_CONFIG_CONTENT": json.dumps(
                {
                    "provider": {
                        "fake": {
                            "npm": "@ai-sdk/openai-compatible",
                            "name": "Fake",
                            "options": {"baseURL": _loopback_url(model_port, "/v1"), "apiKey": "test"},
                            "models": {FAKE_MODEL_ID: {"name": FAKE_MODEL_ID}},
                        }
                    },
                    "model": "fake/fake-model",
                    "plugin": [[plugin_url, {"tags": list(RUN_TAGS)}]],
                }
            ),
        }
    )
    return environment


def _spawn_serve(
    project: pathlib.Path,
    environment: dict[str, str],
    out_path: pathlib.Path,
    err_path: pathlib.Path,
    port: int,
) -> subprocess.Popen[bytes]:
    with out_path.open("wb") as stdout_file, err_path.open("wb") as stderr_file:
        return subprocess.Popen(
            ["opencode", "serve", "--hostname", LOOPBACK_HOST, "--port", str(port)],
            cwd=str(project),
            env=environment,
            stdout=stdout_file,
            stderr=stderr_file,
        )


def _wait_until_ready(process: subprocess.Popen[bytes], base_url: str, err_path: pathlib.Path) -> None:
    ready_deadline = time.monotonic() + 45.0
    while time.monotonic() < ready_deadline:
        if process.poll() is not None:
            raise RuntimeError(f"opencode serve exited with {process.returncode}\n{_tail(err_path)}")
        try:
            _http_json(base_url + "/session", timeout=1.0)
            return
        except OSError:
            time.sleep(0.1)
    raise RuntimeError(f"opencode serve did not become ready\n{_tail(err_path)}")


def _report_failure(exc: Exception, err_path: pathlib.Path, out_path: pathlib.Path) -> None:
    sys.stderr.write(f"trace proof FAIL: {exc}\n")
    if err_path.exists():
        sys.stderr.write(f"--- opencode stderr ---\n{_tail(err_path)}\n")
    if out_path.exists():
        sys.stderr.write(f"--- opencode stdout ---\n{_tail(out_path)}\n")


def _stop_process(process: subprocess.Popen[bytes] | None) -> None:
    if process is None or process.poll() is not None:
        return
    process.terminate()
    try:
        process.wait(timeout=5.0)
    except subprocess.TimeoutExpired:
        process.kill()
        process.wait()


def _stop_servers(servers: tuple[_StubServer, ...]) -> None:
    for server in servers:
        server.shutdown()
        server.server_close()


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--plugin-file", required=True)
    args = parser.parse_args()
    plugin_file = pathlib.Path(args.plugin_file)
    if not plugin_file.is_file():
        sys.stderr.write(f"trace proof FAIL: preinstalled plugin missing at {plugin_file}\n")
        return 1
    plugin_url = "file:///" + plugin_file.as_posix().lstrip("/")
    opencode_version = subprocess.check_output(["opencode", "--version"], text=True).strip().splitlines()[-1].strip()
    model_server = _start_server(_ModelHandler)
    langfuse_server = _start_server(_LangfuseHandler)
    workdir = pathlib.Path(tempfile.mkdtemp(prefix="farna-runner-trace-"))
    process: subprocess.Popen[bytes] | None = None
    out_path = workdir / "opencode-serve.out"
    err_path = workdir / "opencode-serve.err"
    try:
        home = workdir / "home"
        project = workdir / "project"
        home.mkdir()
        project.mkdir()
        _seed_config_dependency_state(home, opencode_version)
        environment = _build_environment(
            home,
            plugin_url,
            model_server.server_address[1],
            langfuse_server.server_address[1],
        )
        port = _free_port()
        process = _spawn_serve(project, environment, out_path, err_path, port)
        base_url = _loopback_url(port)
        _wait_until_ready(process, base_url, err_path)
        session = _http_json(base_url + "/session", method="POST", body={}, timeout=10.0)
        session_id = session["id"]
        _http_json(
            f"{base_url}/session/{session_id}/message",
            method="POST",
            body={
                "model": {"providerID": "fake", "modelID": FAKE_MODEL_ID},
                "parts": [{"type": "text", "text": "Reply with pong"}],
            },
            timeout=60.0,
        )
        record = _wait_for_trace(langfuse_server, time.monotonic() + 20.0)
        if record["decode_error"]:
            raise RuntimeError(f"trace body gzip decode failed: {record['decode_error']}")
        with model_server.lock:
            model_requests = list(model_server.requests)
        plugin_spans = _verify_trace(record["payload"], session_id, model_requests)
        print(f"trace proof passed: session={session_id} spans={len(plugin_spans)} tags={','.join(RUN_TAGS)} encoding={record['content_encoding']}")
        return 0
    except Exception as exc:
        _report_failure(exc, err_path, out_path)
        return 1
    finally:
        _stop_process(process)
        _stop_servers((langfuse_server, model_server))
        shutil.rmtree(workdir, ignore_errors=True)


if __name__ == "__main__":
    raise SystemExit(main())
