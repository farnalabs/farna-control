#!/usr/bin/env python3
"""Loopback-only fixture control server for the bundled-runner image smoke test.

Serves one canonical agent bundle at the real endpoint path and requires the
smoke bearer token. It logs request lines only (never headers or tokens).
"""

from __future__ import annotations

import argparse
import http.server
import pathlib
import sys


class _Handler(http.server.BaseHTTPRequestHandler):
    bundle = b""
    token = ""

    def do_GET(self) -> None:
        if not self.path.startswith("/api/v1/agent-versions/") or not self.path.endswith("/bundle"):
            self.send_response(404)
            self.end_headers()
            return
        if self.headers.get("Authorization") != f"Bearer {self.token}":
            self.send_response(401)
            self.end_headers()
            return
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(self.bundle)))
        self.end_headers()
        self.wfile.write(self.bundle)

    def log_message(self, format: str, *args: object) -> None:
        sys.stderr.write("fixture: " + (format % args) + "\n")


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--bundle", required=True)
    parser.add_argument("--token", required=True)
    parser.add_argument("--port-file", required=True)
    args = parser.parse_args()
    handler = type("_FixtureHandler", (_Handler,), {"bundle": pathlib.Path(args.bundle).read_bytes(), "token": args.token})  # NOSONAR pythonsecurity:S8707 - operator-supplied smoke fixture CLI path
    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), handler)
    pathlib.Path(args.port_file).write_text(str(server.server_port), encoding="utf-8")  # NOSONAR pythonsecurity:S8707 - operator-supplied smoke fixture CLI path
    try:
        server.serve_forever()  # NOSONAR python:S5332 - loopback-only smoke fixture server
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
