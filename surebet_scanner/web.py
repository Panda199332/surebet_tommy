"""이 컴퓨터의 모든 주소에서 여는 라이브 페이지.

목록 API 는 걸러지지 않은 현재 슈어벳을 준다. 페이지가 보낸 켜진 필터는
팁 API 에만 적용한다. 필터가 없으면 팁은 비어 있다.
"""

from __future__ import annotations

import json
import logging
import socket
import threading
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from .models import Surebet
from .page_filter import keep_any, parse_filter_specs

logger = logging.getLogger("surebet")

HOST = "0.0.0.0"
PORT = 8765
_PAGE = Path(__file__).with_name("live_page.html")


def tips(surebets: tuple, specs: list, now: datetime | None = None) -> dict:
    moment = now or datetime.now(timezone.utc)
    kept = tuple(item for item in surebets if keep_any(item, specs, moment))
    return snapshot(kept, (), moment)


def snapshot(surebets: tuple, compares: tuple = (), now: datetime | None = None) -> dict:
    moment = now or datetime.now(timezone.utc)
    return {
        "now": moment.isoformat(),
        "surebets": [_item(item) for item in surebets],
        "compares": [_item(item) for item in compares],
    }


def _item(item: Surebet) -> dict:
    return {
        "id": item.id,
        "sport": item.sport,
        "league": item.league,
        "home": item.home,
        "away": item.away,
        "period": item.period,
        "market": item.market,
        "line": item.line,
        "profit": format(item.profit, "f"),
        "detected_at": item.detected_at.isoformat(),
        "legs": [_leg(leg) for leg in item.legs],
    }


def _leg(leg) -> dict:
    row = {
        "book": leg.book,
        "side": leg.side,
        "odds": format(leg.odds, "f"),
        "stake": format(leg.stake, "f"),
    }
    if leg.goldbet is not None:
        row["goldbet"] = leg.goldbet.as_dict()
    return row


class LivePage:
    def __init__(self, server: ThreadingHTTPServer, thread: threading.Thread):
        self.server = server
        self.thread = thread

    def stop(self) -> None:
        self.server.shutdown()
        self.server.server_close()


def start_live_page(sink) -> LivePage | None:
    handler = _handler(sink)
    try:
        server = ThreadingHTTPServer((HOST, PORT), handler)
    except OSError:
        logger.warning("라이브 페이지를 열지 못했다. %s:%s", HOST, PORT)
        return None
    thread = threading.Thread(target=server.serve_forever, name="surebet-page", daemon=True)
    thread.start()
    for url in _listen_urls():
        logger.info("라이브 페이지 %s", url)
    return LivePage(server, thread)


def _listen_urls() -> list[str]:
    urls = [f"http://127.0.0.1:{PORT}"]
    seen = {"127.0.0.1"}
    try:
        infos = socket.getaddrinfo(socket.gethostname(), None, socket.AF_INET, socket.SOCK_STREAM)
    except OSError:
        infos = []
    for info in infos:
        ip = info[4][0]
        if ip in seen:
            continue
        seen.add(ip)
        urls.append(f"http://{ip}:{PORT}")
    return urls


def _handler(sink):
    page = _PAGE.read_text(encoding="utf-8")
    specs: list = []
    lock = threading.Lock()

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            path = self.path.split("?", 1)[0]
            if path in {"/", "/index.html"}:
                body = page.encode("utf-8")
                self._send(200, "text/html; charset=utf-8", body)
                return
            if path == "/api/surebets":
                body = json.dumps(
                    snapshot(sink.surebets, getattr(sink, "compares", ())),
                    ensure_ascii=False,
                ).encode("utf-8")
                self._send(200, "application/json; charset=utf-8", body)
                return
            if path == "/api/tips":
                with lock:
                    current = list(specs)
                body = json.dumps(
                    tips(tuple(sink.surebets), current),
                    ensure_ascii=False,
                ).encode("utf-8")
                self._send(200, "application/json; charset=utf-8", body)
                return
            self._send(404, "text/plain; charset=utf-8", b"not found")

        def do_POST(self) -> None:
            path = self.path.split("?", 1)[0]
            if path != "/api/filters":
                self._send(404, "text/plain; charset=utf-8", b"not found")
                return
            length = int(self.headers.get("Content-Length") or 0)
            raw = self.rfile.read(length) if length else b""
            try:
                payload = json.loads(raw.decode("utf-8")) if raw else []
            except (UnicodeDecodeError, json.JSONDecodeError):
                payload = None
            parsed = parse_filter_specs(payload)
            with lock:
                specs.clear()
                specs.extend(parsed)
            self._send(200, "text/plain; charset=utf-8", b"ok")

        def _send(self, status: int, content_type: str, body: bytes) -> None:
            self.send_response(status)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, fmt: str, *args) -> None:
            return

    return Handler
