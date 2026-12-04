"""Stdlib HTTP server around App. Loopback by default; no framework needed."""
from __future__ import annotations

import ipaddress
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from edgecall.api import MAX_BODY_BYTES, App


def make_handler(app: App):
    class Handler(BaseHTTPRequestHandler):
        server_version = "edgecall/0.3"
        protocol_version = "HTTP/1.1"

        def _dispatch(self, method: str) -> None:
            length = int(self.headers.get("Content-Length") or 0)
            if length > MAX_BODY_BYTES:
                self.close_connection = True   # don't read an oversized body at all
                response = app.handle(method, self.path, dict(self.headers), b"", declared_length=length)
            else:
                body = self.rfile.read(length) if length else b""
                response = app.handle(method, self.path, dict(self.headers), body)
            self.send_response(response.status)
            self.send_header("Content-Type", response.content_type)
            self.send_header("Content-Length", str(len(response.body)))
            for key, value in response.headers.items():
                self.send_header(key, value)
            self.end_headers()
            self.wfile.write(response.body)

        def do_GET(self):  # noqa: N802
            self._dispatch("GET")

        def do_POST(self):  # noqa: N802
            self._dispatch("POST")

        def log_message(self, fmt, *args):  # access logs go through telemetry instead
            return

    return Handler


def make_server(app: App, host: str, port: int, allow_non_loopback: bool = False) -> ThreadingHTTPServer:
    if not allow_non_loopback and not ipaddress.ip_address(host).is_loopback:
        raise SystemExit(f"refusing to bind {host}: the demo binds loopback only (pass --allow-non-loopback to override)")
    server = ThreadingHTTPServer((host, port), make_handler(app))
    server.daemon_threads = True
    return server
