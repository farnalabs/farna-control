"""Unit tests for the ``scripts/load_test_capacity.py`` request credential.

The capacity harness reports 200-response capacity from the real API, so every
request sent by ``_open_loop`` and ``_closed_loop`` must carry the documented
bearer credential. These tests run both load generators against a loopback HTTP
server and assert the wire request carries the exact Authorization and Accept
headers.
"""

from __future__ import annotations

import asyncio
import json
import threading
from collections.abc import Iterator
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any

import load_test_capacity as harness
import pytest

# The tests talk to a real loopback HTTP server, so opt out of the autouse
# ``assert_all_mocked`` sentinel router installed under the strict transport
# policy.
pytestmark = pytest.mark.transport_allow_live_http

_TOKEN = "capacity-bearer-token"
_LIST_PAYLOAD = json.dumps({"items": [], "total": 0}).encode()
_PROXY_ENV_VARS = (
    "HTTP_PROXY",
    "HTTPS_PROXY",
    "ALL_PROXY",
    "http_proxy",
    "https_proxy",
    "all_proxy",
    "NO_PROXY",
    "no_proxy",
)


class _Recorder:
    """Collect each request path and its lower-cased request headers."""

    def __init__(self) -> None:
        self.requests: list[tuple[str, dict[str, str]]] = []

    def record(self, path: str, headers: Any) -> None:
        self.requests.append((path, {name.lower(): value for name, value in headers.items()}))


@contextmanager
def _capacity_server(recorder: _Recorder) -> Iterator[str]:
    """Serve list-endpoint JSON on loopback and record request headers."""

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            recorder.record(self.path, self.headers)
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(_LIST_PAYLOAD)))
            self.send_header("x-capacity-upstream", "backend-a")
            self.end_headers()
            self.wfile.write(_LIST_PAYLOAD)

        def log_message(self, fmt: str, *args: Any) -> None:
            return

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        host, port = server.server_address[:2]
        yield f"http://{host}:{port}"
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)


def _assert_bearer_credential(requests: list[tuple[str, dict[str, str]]]) -> None:
    assert len(requests) > 0, "load generator sent no requests"
    for path, headers in requests:
        assert headers.get("authorization") == f"Bearer {_TOKEN}", f"{path} request did not carry the bearer credential"
        assert headers.get("accept") == harness.APPLICATION_JSON, f"{path} request did not send the JSON Accept header"


def _isolate_proxy_env(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in _PROXY_ENV_VARS:
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("NO_PROXY", "127.0.0.1,localhost")
    monkeypatch.setenv("no_proxy", "127.0.0.1,localhost")


def test_open_loop_sends_bearer_credential_to_every_endpoint(monkeypatch: pytest.MonkeyPatch) -> None:
    _isolate_proxy_env(monkeypatch)
    recorder = _Recorder()
    with _capacity_server(recorder) as base_url:
        samples, _elapsed = asyncio.run(
            harness._open_loop(
                base_url,
                _TOKEN,
                rate_rps=40.0,
                concurrency=4,
                duration_s=0.15,
                timeout_s=5.0,
            )
        )

    assert all(sample.status == 200 for sample in samples), "open-loop samples did not all succeed"
    assert {path.split("?")[0] for path, _ in recorder.requests} == {"/api/v1/runs", "/api/v1/pipelines"}
    _assert_bearer_credential(recorder.requests)


def test_closed_loop_sends_bearer_credential_on_every_request(monkeypatch: pytest.MonkeyPatch) -> None:
    _isolate_proxy_env(monkeypatch)
    recorder = _Recorder()
    with _capacity_server(recorder) as base_url:
        samples, _elapsed = asyncio.run(
            harness._closed_loop(
                base_url,
                _TOKEN,
                workers=2,
                run_duration_s=0.1,
                timeout_s=5.0,
            )
        )

    assert all(sample.status == 200 for sample in samples), "closed-loop samples did not all succeed"
    _assert_bearer_credential(recorder.requests)
