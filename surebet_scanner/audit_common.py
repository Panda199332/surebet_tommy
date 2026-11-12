"""Shared helpers for the JSONL audit logs.

The audit files are append-only JSONL. Every helper here only describes data
that already exists on a Quote or a signal; nothing is recalculated for a
business decision. A logging failure is swallowed by the callers.
"""

from __future__ import annotations

import hashlib
import json
import queue
import threading
import time
import uuid
from datetime import datetime, timezone
from decimal import Decimal
from pathlib import Path

from .models import AWAY, HOME, Quote, line_token

_FLUSH = object()


class JsonlAudit:
    """One append-only JSONL file written by a daemon thread.

    `log` only enqueues the record, so a slow or broken disk cannot hold the
    scanner. The writer catches every exception. `flush` waits for the queue
    to drain and is used by the tests and on detach.
    """

    def __init__(self, path: Path, logger, max_queue: int = 10000):
        self.path = Path(path)
        self.logger = logger
        self.max_queue = max_queue
        self._lock = threading.Lock()
        self._handler = None
        self._queue: queue.Queue | None = None
        self._thread: threading.Thread | None = None

    @property
    def attached(self) -> bool:
        return self._handler is not None

    def attach(self) -> None:
        with self._lock:
            if self._handler is not None:
                return
            self.path.parent.mkdir(parents=True, exist_ok=True)
            handler = _handler_for(self.path)
            self.logger.addHandler(handler)
            self.logger.setLevel(20)
            self.logger.propagate = False
            self._handler = handler
            self._queue = queue.Queue(maxsize=self.max_queue)
            self._thread = threading.Thread(
                target=self._writer,
                args=(self._queue,),
                name=f"{self.logger.name}-writer",
                daemon=True,
            )
            self._thread.start()

    def detach(self) -> None:
        with self._lock:
            if self._handler is None:
                return
            queue_ref = self._queue
            thread = self._thread
            handler = self._handler
            self._queue = None
            self._thread = None
            self._handler = None
        if queue_ref is not None:
            try:
                queue_ref.put(_FLUSH)
            except queue.Full:
                pass
        if thread is not None:
            thread.join(timeout=5)
        self.logger.removeHandler(handler)
        handler.close()

    def flush(self) -> None:
        with self._lock:
            queue_ref = self._queue
            thread = self._thread
        if queue_ref is None or thread is None:
            return
        done = threading.Event()
        try:
            queue_ref.put(("flush", done))
        except queue.Full:
            return
        done.wait(timeout=5)

    def log(self, record: dict) -> None:
        queue_ref = self._queue
        if queue_ref is None:
            return
        try:
            line = json.dumps(record, ensure_ascii=False, separators=(",", ":"))
            queue_ref.put_nowait(line)
        except Exception:
            return

    def _writer(self, queue_ref: queue.Queue) -> None:
        while True:
            try:
                item = queue_ref.get()
            except Exception:
                return
            if item is _FLUSH:
                return
            if isinstance(item, tuple) and len(item) == 2 and item[0] == "flush":
                item[1].set()
                continue
            try:
                self.logger.info("%s", item)
            except Exception:
                pass


def _handler_for(path: Path):
    import logging

    handler = logging.FileHandler(path, mode="a", encoding="utf-8")
    handler.setFormatter(logging.Formatter("%(message)s"))
    return handler


def iso_utc(value: datetime | None) -> str | None:
    if value is None:
        return None
    if value.tzinfo is None:
        value = value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc).isoformat()


def decimal_text(value: Decimal | None) -> str | None:
    return format(value, "f") if value is not None else None


def age_ms(received_at: datetime | None, now: datetime | None) -> int | None:
    if received_at is None or now is None:
        return None
    return int((now - received_at).total_seconds() * 1000)


def quote_id(quote: Quote | None) -> str | None:
    """A stable id for the exact price, event, market and timestamp."""
    if quote is None:
        return None
    payload = {
        "book": quote.book,
        "source_event_id": quote.source_event_id,
        "period": quote.period,
        "market": quote.market,
        "line": line_token(quote.line),
        "side": quote.side,
        "odds": decimal_text(quote.odds),
        "received_at": iso_utc(quote.received_at),
    }
    digest = hashlib.sha1(
        json.dumps(payload, sort_keys=True, separators=(",", ":")).encode("utf-8")
    ).hexdigest()
    return "quote:" + digest


def price_state_id(event_id: str | None, quotes) -> str | None:
    """The event and every quote in it, so a repeated state has the same id."""
    if not event_id or not quotes:
        return None
    ids = sorted(quote_id(quote) for quote in quotes if quote is not None)
    payload = {"event_id": event_id, "quotes": ids}
    digest = hashlib.sha1(
        json.dumps(payload, sort_keys=True, separators=(",", ":")).encode("utf-8")
    ).hexdigest()
    return "price:" + digest


def event_name(quote: Quote | None) -> str | None:
    if quote is None:
        return None
    gold = quote.goldbet
    if gold is not None and gold.event_name:
        return gold.event_name
    return f"{quote.home} vs {quote.away}"


def market_original(quote: Quote | None) -> str | None:
    if quote is None:
        return None
    return quote.label or quote.market


def market_normalized(quote: Quote | None) -> str | None:
    return quote.market if quote is not None else None


def period_original(quote: Quote | None) -> str | None:
    return quote.period if quote is not None else None


def period_normalized(quote: Quote | None) -> str | None:
    return quote.period if quote is not None else None


def selection_original(quote: Quote | None) -> str | None:
    return quote.side if quote is not None else None


def selection_normalized(quote: Quote | None) -> str | None:
    return quote.side if quote is not None else None


def line_original(quote: Quote | None) -> str | None:
    return line_token(quote.line) if quote is not None else None


def line_normalized(quote: Quote | None) -> str | None:
    return line_token(quote.line) if quote is not None else None


def team_direction(quote: Quote | None) -> str | None:
    if quote is None:
        return None
    if quote.side == HOME:
        return "home"
    if quote.side == AWAY:
        return "away"
    return None


def common_fields(
    *,
    item,
    event,
    quote: Quote | None,
    now: datetime,
    source: str,
    signal_id: str | None,
    price_state: str | None,
    bookmaker: str | None = None,
) -> dict:
    """The fields both audit logs share. Missing values are null."""
    fallback = item if item is not None else None
    return {
        "timestamp": iso_utc(now),
        "audit_id": uuid.uuid4().hex,
        "signal_id": signal_id,
        "event_id": event.id if event is not None else None,
        "price_state_id": price_state,
        "source": source,
        "sport": _first(getattr(fallback, "sport", None), getattr(quote, "sport", None), getattr(event, "sport", None)),
        "league": _first(getattr(fallback, "league", None), getattr(quote, "league", None), getattr(event, "league", None)),
        "home": _first(getattr(fallback, "home", None), getattr(quote, "home", None), getattr(event, "home", None)),
        "away": _first(getattr(fallback, "away", None), getattr(quote, "away", None), getattr(event, "away", None)),
        "bookmaker": _first(bookmaker, getattr(quote, "book", None), "goldbet"),
        "original_event_id": _first(
            getattr(quote, "source_event_id", None),
            _goldbet_event_id(fallback),
        ),
        "original_event_name": _first(
            event_name(quote),
            _fallback_event_name(fallback),
        ),
        "period_original": _first(period_original(quote), getattr(fallback, "period", None)),
        "period_normalized": _first(period_normalized(quote), getattr(fallback, "period", None)),
        "market_original": _first(market_original(quote), getattr(fallback, "market", None)),
        "market_normalized": _first(market_normalized(quote), getattr(fallback, "market", None)),
        "selection_original": _first(selection_original(quote), _leg_side(fallback)),
        "selection_normalized": _first(selection_normalized(quote), _leg_side(fallback)),
        "line_original": _first(line_original(quote), getattr(fallback, "line", None)),
        "line_normalized": _first(line_normalized(quote), getattr(fallback, "line", None)),
        "quote_id": quote_id(quote),
        "quote_received_at": iso_utc(getattr(quote, "received_at", None)),
        "quote_age_ms": age_ms(getattr(quote, "received_at", None), now),
    }


def _first(*values):
    for value in values:
        if value is not None and value != "":
            return value
    return None


def _goldbet_event_id(item):
    if item is None:
        return None
    for leg in getattr(item, "legs", ()):
        if getattr(leg, "book", None) == "goldbet":
            return getattr(leg, "source_event_id", None)
    return None


def _fallback_event_name(item):
    if item is None:
        return None
    return f"{item.home} vs {item.away}"


def _leg_side(item):
    if item is None:
        return None
    for leg in getattr(item, "legs", ()):
        if getattr(leg, "book", None) == "goldbet":
            return getattr(leg, "side", None)
    legs = getattr(item, "legs", ())
    return getattr(legs[0], "side", None) if legs else None


def wait_for_logs(timeout: float = 0.05) -> None:
    """Small helper for tests that want a deterministic read."""
    time.sleep(timeout)
