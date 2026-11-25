"""Serve live_page.html with mock tips for local UI review.

  python tools/mock_live_page_server.py
  open http://127.0.0.1:8765/?mock=1
"""
from __future__ import annotations

import json
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
PAGE = ROOT / "surebet_scanner" / "live_page.html"
HOST = "127.0.0.1"
PORT = 8765


class Handler(BaseHTTPRequestHandler):
    def do_GET(self) -> None:
        path = self.path.split("?", 1)[0]
        if path in {"/", "/index.html", "/live_page.html"}:
            body = PAGE.read_bytes()
            self._send(200, "text/html; charset=utf-8", body)
            return
        if path == "/api/tips":
            # Page uses ?mock=1 client-side; still answer so non-mock checks work.
            self._send(200, "application/json", b'{"now":"","surebets":[],"compares":[]}')
            return
        if path == "/api/filters":
            self._send(200, "application/json", b"[]")
            return
        if path == "/api/latency":
            self._send(200, "application/json", b'{"ok":true}')
            return
        self._send(404, "text/plain", b"not found")

    def do_POST(self) -> None:
        path = self.path.split("?", 1)[0]
        length = int(self.headers.get("Content-Length") or 0)
        if length:
            self.rfile.read(length)
        if path in {"/api/filters", "/api/latency"}:
            self._send(200, "application/json", b'{"ok":true}')
            return
        self._send(404, "text/plain", b"not found")

    def log_message(self, format: str, *args) -> None:
        print("%s - %s" % (self.address_string(), format % args))

    def _send(self, code: int, content_type: str, body: bytes) -> None:
        self.send_response(code)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)


def main() -> None:
    if not PAGE.is_file():
        raise SystemExit(f"missing {PAGE}")
    server = ThreadingHTTPServer((HOST, PORT), Handler)
    print(f"Open http://{HOST}:{PORT}/?mock=1")
    print("Ctrl+C to stop")
    server.serve_forever()


if __name__ == "__main__":
    main()
