"""Local boot splash shown while the Finder launch waits for the service (FAR-3044).

A double-click on the macOS app used to be visually silent for the whole first
boot: the launcher waits up to five minutes for ``/healthz/ready`` before it
opens the UI, and the optional osascript notification is easy to miss. This
module serves a tiny, self-contained loopback page immediately, then redirects
the browser to the real UI once the launcher reports readiness.

The page is deliberately dependency-free: it is plain HTML, CSS and JavaScript
served by :class:`http.server.ThreadingHTTPServer`, so it works before the API
and its static frontend are available. The server binds ``127.0.0.1`` on an
ephemeral port and runs in a daemon thread; :meth:`BootSplash.stop` always
closes it.
"""

from __future__ import annotations

import http.server
import json
import threading
from typing import Any

__all__ = ["BootSplash"]

#: The page is fully self-contained: no external fonts, scripts or styles.
_PAGE = """<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Farna Control</title>
<style>
:root {
  color-scheme: light dark;
  --bg: #f6f7f9;
  --fg: #1b1f24;
  --muted: #5c6672;
  --accent: #2563eb;
  --track: #dde3ea;
  --error: #b91c1c;
}
@media (prefers-color-scheme: dark) {
  :root {
    --bg: #0f141a;
    --fg: #e8edf3;
    --muted: #9aa7b4;
    --accent: #60a5fa;
    --track: #243040;
    --error: #f87171;
  }
}
* { box-sizing: border-box; }
html, body { height: 100%; margin: 0; }
body {
  display: flex;
  align-items: center;
  justify-content: center;
  background: var(--bg);
  color: var(--fg);
  font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, Helvetica, Arial, sans-serif;
}
main { width: min(32rem, calc(100vw - 3rem)); text-align: center; }
h1 { font-size: 1.25rem; margin: 0 0 0.75rem; letter-spacing: 0.01em; }
.spinner {
  width: 2.5rem;
  height: 2.5rem;
  margin: 0 auto 1.25rem;
  border: 3px solid var(--track);
  border-top-color: var(--accent);
  border-radius: 50%;
  animation: spin 1s linear infinite;
}
@keyframes spin { to { transform: rotate(360deg); } }
.progress {
  position: relative;
  overflow: hidden;
  height: 0.375rem;
  margin: 1.5rem auto 0;
  border-radius: 999px;
  background: var(--track);
}
.progress::after {
  content: "";
  position: absolute;
  inset: 0;
  width: 40%;
  border-radius: inherit;
  background: var(--accent);
  animation: slide 1.4s ease-in-out infinite;
}
@keyframes slide {
  0% { transform: translateX(-100%); }
  100% { transform: translateX(350%); }
}
p { margin: 0.5rem 0; line-height: 1.5; }
.muted { color: var(--muted); font-size: 0.95rem; }
#open {
  display: none;
  margin-top: 1.5rem;
  color: var(--accent);
  font-weight: 600;
  text-decoration: none;
}
#open.visible { display: inline-block; }
#error {
  display: none;
  margin-top: 1.5rem;
  color: var(--error);
  font-weight: 600;
  word-break: break-word;
}
body.failed .spinner, body.failed .progress { display: none; }
body.failed #error { display: block; }
</style>
</head>
<body>
<main>
  <div class="spinner" aria-hidden="true"></div>
  <h1>Farna Control</h1>
  <p>Waiting for Farna Control to boot...</p>
  <p class="muted">This can take up to a minute on the first launch. Your browser will open Farna Control automatically when it is ready.</p>
  <div class="progress" role="progressbar" aria-label="Starting Farna Control"></div>
  <a id="open" href="#">Open Farna Control</a>
  <p id="error" role="alert"></p>
</main>
<script>
(function () {
  var openLink = document.getElementById("open");
  var errorText = document.getElementById("error");
  function poll() {
    var request = new XMLHttpRequest();
    request.open("GET", "/status", true);
    request.timeout = 5000;
    request.onload = function () {
      if (request.status !== 200) { window.setTimeout(poll, 1000); return; }
      var status;
      try { status = JSON.parse(request.responseText); } catch (exc) { window.setTimeout(poll, 1000); return; }
      if (status.error) {
        document.body.classList.add("failed");
        errorText.textContent = status.error;
        return;
      }
      if (status.ready && status.target) {
        openLink.href = status.target;
        openLink.classList.add("visible");
        window.location.replace(status.target);
        return;
      }
      window.setTimeout(poll, 1000);
    };
    request.onerror = function () { window.setTimeout(poll, 1000); };
    request.ontimeout = function () { window.setTimeout(poll, 1000); };
    request.send();
  }
  window.setTimeout(poll, 1000);
})();
</script>
</body>
</html>
"""

_CSP = "default-src 'self'; script-src 'unsafe-inline'; style-src 'unsafe-inline'"
_STATUS_PATH = "/status"
_FAVICON_PATH = "/favicon.ico"


class BootSplash:
    """A loopback splash page that redirects to the UI once it is ready."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._target: str | None = None
        self._error: str | None = None
        self._server: _SplashServer | None = None
        self._thread: threading.Thread | None = None
        self._port: int | None = None
        #: Set once the browser has been told the service is ready.
        self.redirected = threading.Event()

    @property
    def port(self) -> int:
        """The bound loopback port (available after :meth:`start`)."""
        if self._port is None:
            raise RuntimeError("the boot splash has not been started")
        return self._port

    def start(self) -> str:
        """Bind ``127.0.0.1:0``, serve in a daemon thread, and return the URL."""
        if self._server is not None:
            return f"http://127.0.0.1:{self.port}/"
        server = _SplashServer(("127.0.0.1", 0), _SplashRequestHandler)
        server.owner = self
        self._server = server
        self._port = int(server.server_address[1])
        self._thread = threading.Thread(target=server.serve_forever, name="farna-boot-splash", daemon=True)
        self._thread.start()
        return f"http://127.0.0.1:{self._port}/"

    def set_ready(self, target_url: str) -> None:
        """Mark the service ready; the next ``/status`` poll redirects there."""
        with self._lock:
            self._target = target_url
            self._error = None

    def set_error(self, message: str) -> None:
        """Replace the waiting page with *message* on the next poll."""
        with self._lock:
            self._error = message

    def wait_for_redirect(self, timeout: float) -> bool:
        """Return whether the browser fetched a ready status within *timeout*."""
        return self.redirected.wait(timeout)

    def stop(self) -> None:
        """Stop serving and close the listening socket (idempotent)."""
        server = self._server
        thread = self._thread
        self._server = None
        self._thread = None
        if server is not None:
            server.shutdown()
            server.server_close()
        if thread is not None:
            thread.join(timeout=10)


class _SplashServer(http.server.ThreadingHTTPServer):
    """Threading HTTPServer carrying the owning splash; request threads are daemons."""

    daemon_threads = True
    owner: BootSplash


class _SplashRequestHandler(http.server.BaseHTTPRequestHandler):
    """Serve the splash page, its status JSON, and a no-content favicon."""

    protocol_version = "HTTP/1.1"

    @property
    def _splash(self) -> BootSplash:
        server = self.server
        if not isinstance(server, _SplashServer):
            raise TypeError("splash server must be a _SplashServer")
        return server.owner

    def log_message(self, format: str, *args: Any) -> None:
        """Suppress request logging; the splash is not a service."""

    def do_GET(self) -> None:
        path = self.path.split("?", 1)[0]
        if path == "/":
            self._send(200, "text/html; charset=utf-8", _PAGE.encode("utf-8"))
        elif path == _STATUS_PATH:
            self._send_status()
        elif path == _FAVICON_PATH:
            self._send(204, "text/plain; charset=utf-8", b"")
        else:
            self._send(404, "text/plain; charset=utf-8", b"Not found\n")

    def _send(self, status: int, content_type: str, body: bytes) -> None:
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Security-Policy", _CSP)
        self.end_headers()
        if body:
            self.wfile.write(body)

    def _send_status(self) -> None:
        splash = self._splash
        with splash._lock:
            target = splash._target
            error = splash._error
        ready = target is not None
        payload = json.dumps({"ready": ready, "target": target, "error": error}).encode("utf-8")
        self._send(200, "application/json", payload)
        if ready:
            # The response is on the wire: the browser has been told.
            splash.redirected.set()


# ``http.server`` dispatches to do_GET by name and ThreadingHTTPServer reads
# ``daemon_threads`` at runtime, so vulture cannot see a call site. Reference
# them explicitly so the dead-code gate counts them as used (the same pattern
# as ``guardrails/loop_intercept._BRIDGE_HANDLER_CONTRACT``).
_SPLASH_HANDLER_CONTRACT = (
    _SplashRequestHandler.do_GET,
    _SplashRequestHandler.log_message,
    _SplashServer.daemon_threads,
)
