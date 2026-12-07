"""Unit tests for the local boot splash (FAR-3044).

Each test drives a real ``ThreadingHTTPServer`` on an ephemeral loopback port so
the served page, the status JSON and the socket lifecycle are exercised as the
browser and the launcher use them.
"""

from __future__ import annotations

import http.client
import json
from urllib.parse import urlsplit

import pytest

from farna.launcher.splash import BootSplash, _SplashRequestHandler

CSP = "default-src 'self'; script-src 'unsafe-inline'; style-src 'unsafe-inline'"


def _get(url: str, path: str) -> tuple[int, bytes, dict[str, str]]:
    """GET *path* from the splash server rooted at *url*."""
    parsed = urlsplit(url)
    connection = http.client.HTTPConnection(parsed.hostname, parsed.port, timeout=5)
    try:
        connection.request("GET", path)
        response = connection.getresponse()
        body = response.read()
        return response.status, body, dict(response.getheaders())
    finally:
        connection.close()


def test_serves_the_self_contained_waiting_page() -> None:
    splash = BootSplash()
    url = splash.start()
    try:
        status, body, headers = _get(url, "/")
    finally:
        splash.stop()

    page = body.decode("utf-8")
    assert status == 200
    assert "<title>Farna Control</title>" in page
    assert "Waiting for Farna Control to boot..." in page
    assert "This can take up to a minute on the first launch." in page
    assert "Your browser will open Farna Control automatically when it is ready." in page
    assert "Open Farna Control" in page
    assert "animation: spin" in page
    assert "animation: slide" in page
    assert "prefers-color-scheme" in page
    assert headers["Cache-Control"] == "no-store"
    assert headers["Content-Security-Policy"] == CSP
    assert not splash.redirected.is_set()


def test_status_transitions_waiting_to_ready_and_sets_redirected() -> None:
    splash = BootSplash()
    url = splash.start()
    target = "http://127.0.0.1:43210/"
    try:
        _, waiting, _ = _get(url, "/status")
        assert json.loads(waiting) == {"ready": False, "target": None, "error": None}
        assert not splash.redirected.is_set()

        splash.set_ready(target)

        _, ready, _ = _get(url, "/status")
        assert json.loads(ready) == {"ready": True, "target": target, "error": None}
        assert splash.wait_for_redirect(1.0)
    finally:
        splash.stop()


def test_status_reports_an_error() -> None:
    splash = BootSplash()
    url = splash.start()
    try:
        splash.set_error("the service failed to start")

        _, body, _ = _get(url, "/status")
        assert json.loads(body) == {"ready": False, "target": None, "error": "the service failed to start"}
        assert not splash.wait_for_redirect(0.0)
    finally:
        splash.stop()


def test_favicon_is_a_no_content_response() -> None:
    splash = BootSplash()
    url = splash.start()
    try:
        status, body, _ = _get(url, "/favicon.ico")
    finally:
        splash.stop()

    assert status == 204
    assert not body


def test_unknown_path_is_not_found() -> None:
    splash = BootSplash()
    url = splash.start()
    try:
        status, body, _ = _get(url, "/missing")
    finally:
        splash.stop()

    assert status == 404
    assert b"Not found" in body


def test_stop_closes_the_listening_socket() -> None:
    splash = BootSplash()
    url = splash.start()
    port = splash.port

    splash.stop()

    assert port > 0
    with pytest.raises(ConnectionRefusedError):
        _get(url, "/")


def test_start_is_idempotent() -> None:
    splash = BootSplash()
    try:
        first = splash.start()
        second = splash.start()
    finally:
        splash.stop()

    assert second == first


def test_stop_is_idempotent_without_a_started_server() -> None:
    splash = BootSplash()

    assert splash.stop() is None
    assert splash.stop() is None


def test_port_requires_a_started_server() -> None:
    splash = BootSplash()

    with pytest.raises(RuntimeError, match="has not been started"):
        _ = splash.port


def test_wait_for_redirect_times_out() -> None:
    splash = BootSplash()
    try:
        assert not splash.wait_for_redirect(0.01)
    finally:
        splash.stop()


def test_handler_rejects_a_server_it_does_not_own() -> None:
    handler = _SplashRequestHandler.__new__(_SplashRequestHandler)
    handler.server = object()

    with pytest.raises(TypeError, match="must be a _SplashServer"):
        _ = handler._splash
