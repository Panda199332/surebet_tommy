"""Scanner-side Pinnacle source backed by the central Pinnacle hub.

The hub owns the Pinnacle WebSocket and REST calls. This source only keeps the
local board in step with the hub: snapshots replace a sport, events replace an
event, and the local board restamps an unchanged price while the hub reports a
live socket. No Pinnacle key is read here.
"""

from __future__ import annotations

import json
import logging
import threading
import time
from datetime import datetime, timezone
from pathlib import Path

from websockets.sync.client import connect

from .board import QuoteBoard
from .event_log import append_event_log
from .market_contract import PROTOCOL_VERSION
from .pinnacle_wire import quotes_from_wire

logger = logging.getLogger("surebet.hub")

CONNECT_MIN = 1.0
CONNECT_MAX = 30.0
OVERVIEW_LOG_PATH = Path("logs") / "pinnacle-overview.txt"


class PinnacleHubSource:
    book = "pinnacle"

    def __init__(
        self,
        url: str,
        *,
        protocol: int = PROTOCOL_VERSION,
        contract: str | None = None,
        token: str = "",
        connect_timeout: float = 10.0,
    ):
        self.url = url
        self.protocol = protocol
        self.contract = contract
        self.token = token
        self.connect_timeout = connect_timeout
        self.feed_stale = True
        self._board: QuoteBoard | None = None
        self._stop = threading.Event()
        self._wake = threading.Event()
        self._thread: threading.Thread | None = None
        self._lock = threading.Lock()
        self._conn = None
        self._connected = False
        self._fatal = False
        self._health_at: datetime | None = None
        self._hub_silent: float | None = None
        self._protected_total = 0
        self._protected_seen = 0
        self._overview_seen: dict[str, set[str]] = {}

    @property
    def connected(self) -> bool:
        with self._lock:
            return self._connected

    def start(self, board: QuoteBoard) -> None:
        if self._thread is not None:
            return
        self._board = board
        self._thread = threading.Thread(target=self._run, name="pinnacle-hub-client", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        self._wake.set()
        with self._lock:
            conn = self._conn
        if conn is not None:
            try:
                conn.close()
            except Exception:
                pass
        thread = self._thread
        if thread is not None and thread.is_alive() and threading.current_thread() is not thread:
            thread.join(timeout=5)

    def poll(self, board: QuoteBoard, now: datetime) -> None:
        """Keep an unchanged price fresh while the hub socket is healthy."""
        with self._lock:
            live = self._connected and not self.feed_stale
        if live:
            board.restamp_book(self.book, now)

    def silent_seconds(self, now: datetime) -> float | None:
        with self._lock:
            at = self._health_at
            base = self._hub_silent
        if at is None:
            return None
        return max(0.0, (base or 0.0) + (now - at).total_seconds())

    def force_recover(self, board: QuoteBoard, now: datetime) -> None:
        """Only retry the hub connection; Pinnacle recovery belongs to the hub."""
        logger.warning("pinnacle hub reconnect requested")
        self._wake.set()
        with self._lock:
            conn = self._conn
        if conn is not None:
            try:
                conn.close()
            except Exception:
                pass

    def take_protected(self) -> int:
        with self._lock:
            delta = self._protected_total - self._protected_seen
            self._protected_seen = self._protected_total
        return max(0, delta)

    def handle_message(self, message: dict, now: datetime | None = None) -> None:
        """Apply one hub message. Public so a test can drive the board directly."""
        moment = now or datetime.now(timezone.utc)
        if not isinstance(message, dict):
            return
        kind = message.get("type")
        if kind == "hello":
            self._on_hello(message, moment)
        elif kind == "snapshot":
            self._on_snapshot(message, moment)
        elif kind == "event":
            self._on_event(message, moment)
        elif kind == "remove":
            self._on_remove(message, moment)
        elif kind == "health":
            self._on_health(message, moment)

    def _on_hello(self, message: dict, now: datetime) -> None:
        protocol = message.get("protocol")
        contract = message.get("contract")
        if int(protocol or 0) != self.protocol:
            self._fail(f"hub protocol {protocol!r} does not match {self.protocol}")
            return
        if self.contract is not None and str(contract or "") != self.contract:
            self._fail(f"hub contract {contract!r} does not match {self.contract}")
            return
        with self._lock:
            self._connected = True
            self.feed_stale = False
            self._health_at = now
            self._hub_silent = 0.0
        logger.info("pinnacle hub connected %s contract=%s", self.url, contract or "-")

    def _log_added_quotes(self, sport: str, quotes, now: datetime, *, full: bool, ids=None) -> None:
        first = {}
        for quote in quotes:
            first.setdefault(str(quote.source_event_id), quote)
        current = {str(item) for item in (ids if ids is not None else first)}
        with self._lock:
            previous = self._overview_seen.get(sport, set())
            added = [event_id for event_id in current if event_id not in previous]
            self._overview_seen[sport] = current if full else (previous | current)
        rows = [
            (now, sport, first[event_id].home, first[event_id].away)
            for event_id in added
            if event_id in first
        ]
        append_event_log(OVERVIEW_LOG_PATH, rows)

    def _on_snapshot(self, message: dict, now: datetime) -> None:
        board = self._board
        if board is None:
            return
        sport = str(message.get("sport") or "")
        if not sport:
            return
        status = str(message.get("status") or "ok")
        if status == "failed":
            board.fail_sport(self.book, sport)
            return
        if status in {"stale", "excluded"} or message.get("excluded") is True:
            board.exclude_sport(self.book, sport)
            return
        quotes = quotes_from_wire(message.get("quotes"), now)
        board.replace_sport(self.book, sport, quotes, now)
        self._log_added_quotes(sport, quotes, now, full=True)

    def _on_event(self, message: dict, now: datetime) -> None:
        board = self._board
        if board is None:
            return
        sport = str(message.get("sport") or "")
        ids = {str(item) for item in message.get("source_ids") or [] if item is not None}
        if not sport or not ids:
            return
        quotes = quotes_from_wire(message.get("quotes"), now)
        board.replace_event(self.book, sport, ids, quotes, now)
        self._log_added_quotes(sport, quotes, now, full=False, ids=ids)

    def _on_remove(self, message: dict, now: datetime) -> None:
        board = self._board
        if board is None:
            return
        sport = str(message.get("sport") or "")
        ids = {str(item) for item in message.get("source_ids") or [] if item is not None}
        if not sport or not ids:
            return
        board.replace_event(self.book, sport, ids, [], now)
        with self._lock:
            self._overview_seen.setdefault(sport, set()).difference_update(ids)

    def _on_health(self, message: dict, now: datetime) -> None:
        with self._lock:
            self._connected = bool(message.get("connected"))
            self.feed_stale = bool(message.get("stale"))
            self._health_at = now
            self._hub_silent = _float(message.get("silent_s"))
            try:
                self._protected_total = max(0, int(message.get("protected_total") or 0))
            except (TypeError, ValueError):
                self._protected_total = 0
        board = self._board
        if board is None:
            return
        sports = message.get("sports")
        if not isinstance(sports, dict):
            return
        for sport, state in sports.items():
            if not isinstance(state, dict):
                continue
            status = str(state.get("status") or "ok")
            if state.get("excluded") is True or status in {"stale", "excluded"}:
                board.exclude_sport(self.book, sport)
            elif status == "failed":
                board.fail_sport(self.book, sport)

    def _fail(self, reason: str) -> None:
        logger.error("pinnacle hub rejected: %s", reason)
        self._fatal = True
        with self._lock:
            self._connected = False
            self.feed_stale = True
        with self._lock:
            conn = self._conn
        if conn is not None:
            try:
                conn.close()
            except Exception:
                pass

    def _run(self) -> None:
        delay = CONNECT_MIN
        headers = {}
        if self.token:
            headers["Authorization"] = f"Bearer {self.token}"
        while not self._stop.is_set() and not self._fatal:
            opened = time.monotonic()
            try:
                with connect(
                    self.url,
                    proxy=None,
                    open_timeout=self.connect_timeout,
                    close_timeout=5,
                    max_size=16 * 1024 * 1024,
                    additional_headers=headers or None,
                ) as conn:
                    with self._lock:
                        self._conn = conn
                    delay = CONNECT_MIN
                    for raw in conn:
                        if self._stop.is_set() or self._fatal:
                            break
                        try:
                            message = json.loads(raw)
                        except (TypeError, json.JSONDecodeError):
                            continue
                        self.handle_message(message)
            except Exception as exc:
                if not self._stop.is_set() and not self._fatal:
                    logger.warning("pinnacle hub disconnected: %s", exc)
            finally:
                with self._lock:
                    self._conn = None
                    self._connected = False
                    self.feed_stale = True
            if self._stop.is_set() or self._fatal:
                break
            if self._wake.is_set():
                self._wake.clear()
                delay = CONNECT_MIN
                continue
            waited = time.monotonic() - opened
            if self._wake.wait(max(0.0, delay - min(waited, delay))):
                delay = CONNECT_MIN
                continue
            delay = min(delay * 2, CONNECT_MAX)


def _float(value) -> float | None:
    try:
        return float(value)
    except (TypeError, ValueError):
        return None
