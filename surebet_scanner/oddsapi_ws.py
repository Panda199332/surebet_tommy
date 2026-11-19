"""Odds-API.io WebSocket soft-book feed.

Publishes Quotes under book=`goldbet` so the rest of the scanner is unchanged.
Odds frames carry no team names, so a live catalog (`/events/live`) and a
per-id lookup (`/events/{id}`) supply them. A REST `/odds/multi` snapshot taken
with `includeSeq=true` seeds the board and the `lastSeq` the socket resumes from.
"""

from __future__ import annotations

import asyncio
import json
import logging
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from typing import Callable

from .board import QuoteBoard
from .oddsapi_catalog import OddsApiCatalog
from .oddsapi_map import (
    SOFT_BOOK,
    EventMeta,
    event_meta_from_row,
    market_names,
    parse_market_name,
    quotes_from_odds_message,
    restamp_scores,
    score_text,
)

logger = logging.getLogger("surebet")

DEFAULT_WS = "wss://api.odds-api.io/v3/ws"
DEFAULT_REST = "https://api.odds-api.io/v3"
# Odds-API accepts at most 40 names per connection.
DEFAULT_MARKETS = ",".join(market_names())
DEFAULT_SPORTS = ("football", "basketball", "tennis")
DEFAULT_BOOKIE = "Goldbet IT"
# A reconnect within 2s of a limit close is refused with 1013, so never retry faster.
RECONNECT_MIN = 3.0
RECONNECT_MAX = 30.0
# A session that stayed up this long resets the backoff.
STABLE_SESSION = 60.0
# Limit-style closes (1008 limit/slow, 1013 cooldown) wait at least this long.
LIMIT_CLOSE_WAIT = 5.0
# /odds/multi takes at most 10 event ids per call.
MULTI_CHUNK = 10
SNAPSHOT_WORKERS = 4
# An id /events/{id} could not resolve is not asked about again for this long.
MISS_TTL = 60.0
# How often the live catalog is reloaded so newly started matches are known.
CATALOG_REFRESH = 60.0


class OddsApiWsSource:
    book = SOFT_BOOK

    def __init__(
        self,
        api_key: str,
        *,
        ws_url: str = DEFAULT_WS,
        rest_base: str = DEFAULT_REST,
        markets: str = DEFAULT_MARKETS,
        sports: tuple[str, ...] = DEFAULT_SPORTS,
        bookie: str = DEFAULT_BOOKIE,
        status: str = "live",
        channels: str = "odds,scores,status",
        connect: Callable | None = None,
        fetch: Callable | None = None,
        snapshot: bool = True,
        catalog: OddsApiCatalog | None = None,
    ):
        self.api_key = (api_key or "").strip()
        self.ws_url = (ws_url or DEFAULT_WS).rstrip("?")
        self.rest_base = (rest_base or DEFAULT_REST).rstrip("/")
        self.markets = (markets or DEFAULT_MARKETS).strip()
        self.sports = tuple(s.strip() for s in sports if str(s).strip()) or DEFAULT_SPORTS
        self.bookie = (bookie or "").strip()
        self.bookie_allow = frozenset({self.bookie.casefold()}) if self.bookie else None
        self.status = (status or "live").strip() or "live"
        self.channels = (channels or "odds,scores,status").strip()
        self.snapshot = snapshot
        self.catalog = catalog
        self._connect = connect
        self._fetch = fetch or self._urlopen
        self._board: QuoteBoard | None = None
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._lock = threading.Lock()
        self._events: dict[str, EventMeta] = {}
        self._misses: dict[str, float] = {}
        self._last_seq: int | None = None
        self._resumed_with_seq = False
        self._reconnect = threading.Event()
        self._catalog_at = 0.0
        # True from the welcome frame until the connection ends.
        self._live = False
        self.last_message_at: datetime | None = None

    def start(self, board: QuoteBoard) -> None:
        if self._thread is not None:
            return
        if not self.api_key:
            logger.warning("ODDSAPI_KEY is missing so oddsapi soft feed will not start")
            return
        self._board = board
        self._stop.clear()
        self._thread = threading.Thread(target=self._run, name="oddsapi-ws", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        self._reconnect.set()
        thread = self._thread
        if thread is not None and thread.is_alive() and threading.current_thread() is not thread:
            thread.join(timeout=5)
        self._thread = None

    def poll(self, board: QuoteBoard, now: datetime) -> None:
        """Keeps the held prices fresh while the stream is live.

        The socket pushes every change and every removal, so a price it has not
        touched is still offered. Without this an unchanged price would age out
        of `max_leg_age` and the goldbet stale gate although it is current.
        """
        with self._lock:
            live = self._live
        if live:
            board.restamp_book(SOFT_BOOK, now)
        if self.catalog is not None:
            self.catalog.flush(now)

    def note_matches(self, matches, unmatched, now: datetime) -> None:
        """Tells the catalog which Pinnacle event each soft event paired with."""
        if self.catalog is None:
            return
        for event in matches:
            soft = next((quote for quote in event.quotes if quote.book == SOFT_BOOK), None)
            sharp = next((quote for quote in event.quotes if quote.book == "pinnacle"), None)
            if soft is None or sharp is None:
                continue
            self.catalog.note_pairing(
                str(soft.source_event_id),
                {
                    "matched": True,
                    "id": str(sharp.source_event_id),
                    "home": sharp.home,
                    "away": sharp.away,
                    "league": sharp.league,
                    "reason": "",
                },
                now,
            )
        for row in unmatched or ():
            if row.event.book != SOFT_BOOK:
                continue
            nearest = row.nearest
            self.catalog.note_pairing(
                str(row.event.source_event_id),
                {
                    "matched": False,
                    "id": nearest.source_event_id if nearest is not None else None,
                    "home": nearest.home if nearest is not None else None,
                    "away": nearest.away if nearest is not None else None,
                    "league": nearest.league if nearest is not None else None,
                    "reason": row.reason,
                    "name_score": round(row.score, 3),
                },
                now,
            )

    def force_recover(self, board: QuoteBoard, now: datetime) -> None:
        """Drops the resume point and reconnects, so the board is rebuilt from REST."""
        self._board = board
        self._drop_seq("force_recover")
        with self._lock:
            self.last_message_at = now

    def silent_seconds(self, now: datetime) -> float | None:
        with self._lock:
            last = self.last_message_at
        if last is None:
            return None
        return (now - last).total_seconds()

    def bootstrap_events(self) -> int:
        """Loads live events for each sport so thin odds frames can resolve teams."""
        loaded = 0
        for slug in self.sports:
            rows, _ = self._get("/events/live", {"sport": slug})
            if not isinstance(rows, list):
                continue
            for row in rows:
                meta = event_meta_from_row(row if isinstance(row, dict) else {})
                if meta is None:
                    continue
                self._put_event(meta)
                loaded += 1
        self._catalog_at = time.monotonic()
        logger.info("oddsapi catalog events=%s sports=%s", loaded, ",".join(self.sports))
        return loaded

    def load_snapshot(self, board: QuoteBoard, now: datetime) -> int:
        """Seeds the board from /odds/multi and takes the seq the socket resumes from.

        Returns how many events carried prices for the configured bookmaker.
        """
        if not self.bookie:
            return 0
        with self._lock:
            ids = list(self._events)
        chunks = [ids[start : start + MULTI_CHUNK] for start in range(0, len(ids), MULTI_CHUNK)]

        def fetch(chunk: list[str]):
            return self._get(
                "/odds/multi",
                {
                    "eventIds": ",".join(chunk),
                    "bookmakers": self.bookie,
                    "markets": self.markets,
                    "includeSeq": "true",
                },
            )

        with ThreadPoolExecutor(max_workers=SNAPSHOT_WORKERS) as pool:
            answers = list(pool.map(fetch, chunks))
        priced = 0
        cursor: int | None = None
        for rows, headers in answers:
            seq = _int(headers.get("x-oddsapi-seq")) if headers else None
            if seq is not None and (cursor is None or seq < cursor):
                # Resume from the oldest cursor so replay covers every chunk.
                cursor = seq
            if not isinstance(rows, list):
                continue
            for row in rows:
                if not isinstance(row, dict):
                    continue
                meta = event_meta_from_row(row)
                if meta is not None:
                    self._put_event(meta)
                books = row.get("bookmakers")
                if not isinstance(books, dict):
                    continue
                for name, markets in books.items():
                    if self.bookie_allow is not None and str(name).casefold() not in self.bookie_allow:
                        continue
                    self._apply_odds(
                        {"type": "created", "id": row.get("id"), "bookie": name, "markets": markets},
                        board,
                        now,
                    )
                    priced += 1
        if cursor is not None:
            with self._lock:
                self._last_seq = cursor
        logger.info(
            "oddsapi snapshot events=%s priced=%s bookie=%s seq=%s",
            len(ids),
            priced,
            self.bookie,
            cursor,
        )
        return priced

    def handle(self, message: dict, board: QuoteBoard, now: datetime) -> None:
        """Applies one WS JSON object to the catalog and QuoteBoard."""
        if not isinstance(message, dict):
            return
        seq = _int(message.get("seq"))
        with self._lock:
            self.last_message_at = now
            if seq is not None and (self._last_seq is None or seq > self._last_seq):
                self._last_seq = seq

        kind = str(message.get("type") or "").strip().casefold()
        if kind == "welcome":
            self._welcome(message)
            with self._lock:
                self._live = True
            return
        if kind == "resync_required":
            logger.warning(
                "oddsapi resync_required reason=%s last_seq=%s current_seq=%s",
                message.get("reason"),
                message.get("last_seq"),
                message.get("current_seq"),
            )
            self._drop_seq("resync_required")
            return
        if kind == "replay_complete":
            outcome = str(message.get("outcome") or "").strip().casefold()
            logger.info(
                "oddsapi replay_complete outcome=%s through_seq=%s",
                outcome,
                message.get("through_seq"),
            )
            if outcome == "resync_required" or (outcome == "live" and self._resumed_with_seq):
                self._drop_seq(f"replay_{outcome}")
            return
        if kind in {"created", "updated"}:
            self._apply_odds(message, board, now)
            return
        if kind in {"deleted", "no_markets"}:
            self._clear_event_bookie(message, board, now)
            return
        if kind == "score":
            self._apply_score(message, board, now)
            return
        if kind == "status":
            self._apply_status(message, board, now)
            return

    def _welcome(self, message: dict) -> None:
        books = message.get("bookmakers") or []
        logger.info(
            "oddsapi ws welcome bookmakers=%s sports=%s status=%s markets=%s channels=%s",
            books,
            message.get("sport_filter"),
            message.get("status_filter"),
            message.get("market_filter"),
            message.get("channels"),
        )
        warning = message.get("warning")
        if warning:
            logger.warning("oddsapi ws warning %s", warning)
        if self.bookie_allow is not None:
            selected = {str(name).casefold() for name in books if name}
            if not selected & self.bookie_allow:
                logger.warning(
                    "oddsapi bookie %r is not selected on this account (selected=%s); "
                    "select it via /bookmakers/selected/select or the dashboard",
                    self.bookie,
                    books,
                )

    def _drop_seq(self, why: str) -> None:
        """Forgets the resume point and asks the socket loop to rebuild from REST."""
        with self._lock:
            self._last_seq = None
        logger.warning("oddsapi rebuild from REST (%s)", why)
        self._reconnect.set()

    def _run(self) -> None:
        delay = RECONNECT_MIN
        while not self._stop.is_set():
            started = time.monotonic()
            wait_floor = 0.0
            try:
                board = self._board
                with self._lock:
                    need_rebuild = self._last_seq is None
                if need_rebuild:
                    self.bootstrap_events()
                    if self.snapshot and board is not None:
                        self.load_snapshot(board, datetime.now(timezone.utc))
                wait_floor = asyncio.run(self._session())
            except Exception:
                logger.exception("oddsapi WebSocket session failed")
            if self._stop.is_set():
                break
            if time.monotonic() - started >= STABLE_SESSION:
                delay = RECONNECT_MIN
            pause = max(delay, wait_floor)
            if self._stop.wait(pause):
                break
            delay = min(delay * 2, RECONNECT_MAX)

    async def _session(self) -> float:
        """Reads one connection until it closes. Returns a minimum wait before reconnecting."""
        try:
            import websockets
        except ImportError as exc:
            raise RuntimeError(
                "websockets is required for oddsapi soft feed; pip install websockets"
            ) from exc

        self._reconnect.clear()
        url = self._ws_connect_url()
        connect = self._connect or websockets.connect
        with self._lock:
            self._resumed_with_seq = self._last_seq is not None
            resume = self._last_seq
        logger.info(
            "oddsapi ws connect sports=%s bookie=%s lastSeq=%s",
            ",".join(self.sports),
            self.bookie,
            resume,
        )
        try:
            async with connect(url, ping_interval=30, ping_timeout=10) as ws:
                while not self._stop.is_set():
                    if self._reconnect.is_set():
                        await ws.close()
                        return 0.0
                    if time.monotonic() - self._catalog_at >= CATALOG_REFRESH:
                        await asyncio.to_thread(self.bootstrap_events)
                    try:
                        raw = await asyncio.wait_for(ws.recv(), timeout=1.0)
                    except asyncio.TimeoutError:
                        continue
                    except Exception as exc:
                        return _close_wait(exc)
                    try:
                        message = json.loads(raw)
                    except json.JSONDecodeError:
                        continue
                    if not isinstance(message, dict):
                        continue
                    board = self._board
                    if board is None:
                        continue
                    self.handle(message, board, datetime.now(timezone.utc))
            return 0.0
        finally:
            with self._lock:
                self._live = False

    def _ws_connect_url(self) -> str:
        params = {
            "apiKey": self.api_key,
            "markets": self.markets,
            "sport": ",".join(self.sports),
            "status": self.status,
            "channels": self.channels,
            "replayComplete": "true",
        }
        with self._lock:
            last = self._last_seq
        if last is not None:
            params["lastSeq"] = str(last)
        return f"{self.ws_url}?{urllib.parse.urlencode(params)}"

    def _apply_odds(self, message: dict, board: QuoteBoard, now: datetime) -> None:
        bookie = str(message.get("bookie") or "").strip()
        if self.bookie_allow is not None and bookie.casefold() not in self.bookie_allow:
            return
        meta = self._meta_for_message(message)
        if meta is None:
            return
        parsed = quotes_from_odds_message(message, meta, now, bookie_allow=self.bookie_allow)
        board.replace_event(SOFT_BOOK, meta.sport, {meta.event_id}, list(parsed.quotes), now)
        if self.catalog is not None:
            self.catalog.note_odds(meta, bookie, message.get("markets"), parse_market_name, now)

    def _clear_event_bookie(self, message: dict, board: QuoteBoard, now: datetime) -> None:
        event_id = str(message.get("id") or "").strip()
        bookie = str(message.get("bookie") or "").strip()
        if self.bookie_allow is not None and bookie.casefold() not in self.bookie_allow:
            return
        replaced = message.get("replacedBy")
        if replaced is not None:
            logger.debug("oddsapi event %s replacedBy=%s", event_id, replaced)
        meta = self._get_event(event_id)
        if meta is None:
            return
        board.replace_event(SOFT_BOOK, meta.sport, {event_id}, [], now)

    def _apply_score(self, message: dict, board: QuoteBoard, now: datetime) -> None:
        event_id = str(message.get("id") or "").strip()
        meta = self._get_event(event_id)
        if meta is None:
            return
        text = score_text(message.get("scores"))
        updated = replace(meta, score=text or meta.score)
        self._put_event(updated)
        quotes = [
            quote
            for quote in board.active(now, timedelta(hours=1))
            if quote.book == SOFT_BOOK and str(quote.source_event_id) == event_id
        ]
        if not quotes:
            return
        board.replace_event(
            SOFT_BOOK,
            updated.sport,
            {event_id},
            restamp_scores(quotes, updated.score, now),
            now,
        )

    def _apply_status(self, message: dict, board: QuoteBoard, now: datetime) -> None:
        event_id = str(message.get("id") or "").strip()
        status = str(message.get("status") or "").strip().casefold()
        existing = self._get_event(event_id)
        if existing is not None:
            self._put_event(
                replace(
                    existing,
                    status=status,
                    score=score_text(message.get("scores")) or existing.score,
                )
            )
        if status in {"settled", "cancelled"}:
            if existing is not None:
                board.replace_event(SOFT_BOOK, existing.sport, {event_id}, [], now)
            replaced = message.get("replacedBy")
            if replaced is not None:
                logger.debug("oddsapi status %s replacedBy=%s", event_id, replaced)

    def _meta_for_message(self, message: dict) -> EventMeta | None:
        rich = event_meta_from_row(message)
        if rich is not None:
            existing = self._get_event(rich.event_id)
            if existing is not None and not rich.score:
                rich = replace(rich, score=existing.score)
            self._put_event(rich)
            return rich
        event_id = str(message.get("id") or "").strip()
        if not event_id:
            return None
        meta = self._get_event(event_id)
        if meta is not None:
            return meta
        return self._lookup_event(event_id)

    def _lookup_event(self, event_id: str) -> EventMeta | None:
        """Resolves an id the catalog has not seen yet, at most once a minute per id."""
        now = time.monotonic()
        with self._lock:
            missed = self._misses.get(event_id)
            if missed is not None and now - missed < MISS_TTL:
                return None
        row, _ = self._get(f"/events/{urllib.parse.quote(event_id, safe='')}", {})
        meta = event_meta_from_row(row) if isinstance(row, dict) else None
        if meta is None:
            with self._lock:
                self._misses[event_id] = now
            logger.debug("oddsapi skip odds id=%s (event not resolvable)", event_id)
            return None
        self._put_event(meta)
        with self._lock:
            self._misses.pop(event_id, None)
        return meta

    def _put_event(self, meta: EventMeta) -> None:
        with self._lock:
            known = self._events.get(meta.event_id)
            if known is not None and not meta.score and known.score:
                # Odds snapshots often omit scores; the matcher needs one, so keep what we had.
                meta = replace(meta, score=known.score)
            self._events[meta.event_id] = meta
        if self.catalog is not None:
            self.catalog.note_event(meta, datetime.now(timezone.utc))

    def _get_event(self, event_id: str) -> EventMeta | None:
        with self._lock:
            return self._events.get(str(event_id))

    def _get(self, path: str, params: dict[str, str]) -> tuple[object | None, dict[str, str]]:
        query = dict(params)
        query["apiKey"] = self.api_key
        url = f"{self.rest_base}{path}?{urllib.parse.urlencode(query)}"
        try:
            return self._fetch(url)
        except Exception:
            logger.warning("oddsapi REST failed path=%s", path)
            return None, {}

    @staticmethod
    def _urlopen(url: str) -> tuple[object | None, dict[str, str]]:
        try:
            with urllib.request.urlopen(url, timeout=20) as response:
                headers = {key.casefold(): value for key, value in response.headers.items()}
                return json.loads(response.read().decode("utf-8")), headers
        except urllib.error.HTTPError as exc:
            path = urllib.parse.urlparse(url).path
            try:
                body = exc.read().decode("utf-8", "replace")[:300]
            except Exception:
                body = ""
            logger.warning("oddsapi REST %s status=%s body=%s", path, exc.code, body)
            return None, {}


def _int(value) -> int | None:
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value
    if isinstance(value, str) and value.strip().isdigit():
        return int(value.strip())
    return None


def _close_wait(exc: Exception) -> float:
    """Logs why the socket closed and how long the next connect must wait."""
    code = getattr(getattr(exc, "rcvd", None), "code", None)
    reason = getattr(getattr(exc, "rcvd", None), "reason", "")
    logger.warning("oddsapi ws closed code=%s reason=%s", code, reason or type(exc).__name__)
    if code in (1008, 1013):
        return LIMIT_CLOSE_WAIT
    return 0.0
