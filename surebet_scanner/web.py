"""Live page served on every address of this computer.

The list API returns the current unfiltered surebets. The enabled filters sent
by the page apply only to the tips API. With no enabled filters, tips keep every
opened surebet that passes the tip gate.
"""

from __future__ import annotations

import json
import logging
import socket
import threading
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

from dataclasses import replace

from .ev import DEFAULT_MAX_AGE, refresh_ev
from .models import AWAY, EUROPEAN_HANDICAP, GAME_SPREAD, SET_SPREAD, SPREAD, Surebet
from .page_filter import TipGate, keep_any, parse_filter_specs, reject_reason

_HUNDRED = Decimal("100")

logger = logging.getLogger("surebet")

HOST = "0.0.0.0"
PORT = 8765
_PAGE = Path(__file__).with_name("live_page.html")
LATENCY_LOG_PATH = Path("logs") / "latency.log"
_latency_lock = threading.Lock()
_latency_logger: logging.Logger | None = None


def tips(
    surebets: tuple,
    specs: list,
    now: datetime | None = None,
    stats=None,
    gate: TipGate | None = None,
    matches: tuple | None = None,
    max_age=None,
    gate_only: bool = False,
    announced: set[str] | None = None,
) -> dict:
    """The tips a filter would send, minus what the client could not safely bet.

    The filter decides what the client asked for. The gate then removes the tips
    whose reference leg is stale, whose socket went quiet, or whose goldbet
    selection is incomplete. For ``kind=value`` tips the live EV is recomputed
    and tips below ``min_ev`` (filter or TipGate default) are held back.

    ``surebets`` is the full open list for the page. ``new`` is only tips not yet
    announced (betting clients should consume ``new``). Pass ``announced`` (a
    mutable set owned by the server) to track that; without it every kept tip is
    treated as new for that call.
    """
    moment = now or datetime.now(timezone.utc)
    window = max_age or DEFAULT_MAX_AGE
    if gate_only or not specs:
        allowed = tuple(surebets)
    else:
        allowed = tuple(item for item in surebets if keep_any(item, specs, moment))
    kept = allowed
    if gate is not None:
        held: list[tuple[str, object]] = []
        survivors = []
        for item in allowed:
            reason = gate.reason(item, moment, matches)
            if reason is None:
                survivors.append(item)
            else:
                held.append((reason, item))
        kept = tuple(survivors)
        if stats is not None and stats.enabled:
            for reason, item in held:
                stats.item("tips", reason, item, False, "tips")
    refreshed: list = []
    for item in kept:
        ok, reason, annotated = _apply_value_ev(
            item,
            moment,
            matches,
            window,
            specs=() if gate_only else specs,
            gate=gate,
            source="api_tips",
        )
        if ok:
            refreshed.append(annotated)
        elif stats is not None and stats.enabled:
            stats.item("tips", reason or "below_min_ev", item, False, "tips")
    if stats is not None and stats.enabled:
        _count_tip_drops(surebets, allowed, specs, moment, stats)

    def ev_lookup(item):
        if matches is None:
            return getattr(item, "ev", None)
        return refresh_ev(
            item,
            matches,
            moment,
            window,
            source="api_tips",
            tip_gate=gate.reason(item, moment, matches) if gate is not None else None,
        )

    payload = snapshot(tuple(refreshed), (), moment, ev_lookup)
    rows = payload["surebets"]
    current_ids = {row["id"] for row in rows}
    if announced is None:
        payload["new"] = list(rows)
        _emit_tip_rows(rows, moment)
    else:
        new_rows = [row for row in rows if row["id"] not in announced]
        announced.intersection_update(current_ids)
        for row in new_rows:
            announced.add(row["id"])
        payload["new"] = new_rows
        _emit_tip_rows(new_rows, moment)
    return payload


def tip_status(
    surebets: tuple,
    tip_id: str,
    odds: str = "",
    now: datetime | None = None,
    gate: TipGate | None = None,
    matches: tuple | None = None,
    max_age=None,
    specs: list | None = None,
) -> dict:
    """Whether the client may still bet this tip, asked right before it bets.

    Re-runs the tip gate and, for value tips, the live EV floor. The client's
    screen Goldbet price must still match. EV below ``min_ev`` refuses the bet.
    """
    moment = now or datetime.now(timezone.utc)
    item = next((row for row in surebets if row.id == tip_id), None)
    if item is None:
        return {"valid": False, "reason": "not_open"}
    response = _tip_check(
        item,
        odds,
        moment,
        gate,
        matches,
        specs=specs or (),
        max_age=max_age,
    )
    return response


def _tip_check(
    item: Surebet,
    odds: str,
    moment: datetime,
    gate: TipGate | None,
    matches=None,
    *,
    specs: list = (),
    max_age=None,
) -> dict:
    if gate is not None:
        reason = gate.reason(item, moment, matches)
        if reason is not None:
            return {"valid": False, "reason": reason}
    sent = _two_decimals(odds)
    screen = _goldbet_odds(item)
    if sent is not None and screen is not None and sent != screen:
        return {"valid": False, "reason": "goldbet_moved"}
    window = max_age or DEFAULT_MAX_AGE
    if item.kind == "value":
        ok, reason, annotated = _apply_value_ev(
            item, moment, matches, window, specs=specs, gate=gate, source="api_tip"
        )
        response = {"valid": ok, "reason": "open" if ok else (reason or "below_min_ev")}
        if getattr(annotated, "ev", None) is not None:
            response["ev"] = annotated.ev.as_dict()
        return response
    response = {"valid": True, "reason": "open"}
    if matches is not None:
        gate_reason = gate.reason(item, moment, matches) if gate is not None else None
        ev = refresh_ev(
            item, matches, moment, window, source="api_tip", tip_gate=gate_reason
        )
        response["ev"] = ev.as_dict()
    return response


def _apply_value_ev(
    item: Surebet,
    moment: datetime,
    matches,
    max_age,
    *,
    specs: list,
    gate: TipGate | None,
    source: str,
) -> tuple[bool, str | None, Surebet]:
    """Refresh EV for value tips and enforce the min_ev floor.

    Non-value tips pass through unchanged. Without matches, value tips stay as
    opened (EV cannot be re-checked here).
    """
    if item.kind != "value":
        return True, None, item
    if matches is None:
        return True, None, item
    gate_reason = gate.reason(item, moment, matches) if gate is not None else None
    ev = refresh_ev(item, matches, moment, max_age, source=source, tip_gate=gate_reason)
    profit = (ev.ev_percent / _HUNDRED) if ev.ev_percent is not None else Decimal(0)
    annotated = replace(item, ev=ev, profit=profit)
    if not ev.available or ev.ev_percent is None:
        return False, ev.reason or "ev_unavailable", annotated
    if specs:
        if not keep_any(annotated, specs, moment):
            reasons = [reject_reason(annotated, spec, moment) for spec in specs]
            return False, next((row for row in reasons if row), "filter"), annotated
        return True, None, annotated
    floor = gate.min_ev if gate is not None else None
    if floor is not None and ev.ev_percent < floor:
        return False, "below_min_ev", annotated
    return True, None, annotated


def _two_decimals(value: object) -> Decimal | None:
    """A price rounded the way the client rounds it, or None when it is not a price."""
    if value is None or value == "":
        return None
    try:
        return Decimal(str(value)).quantize(Decimal("0.01"))
    except (InvalidOperation, ValueError):
        return None


def _goldbet_odds(item) -> Decimal | None:
    gold = next((leg for leg in item.legs if leg.book == "goldbet"), None)
    return _two_decimals(gold.odds) if gold is not None else None


def _count_tip_drops(surebets: tuple, kept: tuple, specs: list, now: datetime, stats) -> None:
    """Counts why a surebet the engine opened is not in the tips, once per rule and filter."""
    kept_ids = {item.id for item in kept}
    for item in surebets:
        if item.id in kept_ids:
            continue
        # Empty specs mean every opened surebet is allowed through the filter stage.
        if not specs:
            continue
        reasons = [reject_reason(item, spec, now) or "kept" for spec in specs]
        stats.item("tips", "+".join(sorted(set(reasons))), item, False, "tips")


def _emit_tip_rows(rows: list, moment: datetime) -> None:
    """One tip.jsonl row per tip the API would send (create/send ≈ API expose time)."""
    from . import app_log

    send_ts = moment.astimezone(timezone.utc).isoformat()
    for row in rows:
        gold = next((leg for leg in row.get("legs") or [] if leg.get("book") == "goldbet"), None)
        pin = next((leg for leg in row.get("legs") or [] if leg.get("book") == "pinnacle"), None)
        ev = row.get("ev") or {}
        app_log.emit_tip(
            {
                "tip_id": row.get("id"),
                "sport": row.get("sport"),
                "league": row.get("league"),
                "home": row.get("home"),
                "away": row.get("away"),
                "period": row.get("period"),
                "market": row.get("market"),
                "line": row.get("line"),
                "side": gold.get("side") if gold else None,
                "tip_create_ts": row.get("detected_at"),
                "tip_send_ts": send_ts,
                "match_ts": None,
                "detail_ts": gold.get("received_at") if gold else None,
                "goldbet_odds": gold.get("odds") if gold else None,
                "pinnacle_odds": pin.get("odds") if pin else None,
                "goldbet_home_away": _book_ha(row, "goldbet"),
                "pinnacle_home_away": _book_ha(row, "pinnacle"),
                "ev": ev.get("ev_percent"),
                "ev_status": ev.get("status"),
                "ev_reason": ev.get("reason"),
            }
        )


def _book_ha(row: dict, book: str) -> dict:
    out = {}
    for leg in row.get("legs") or []:
        if leg.get("book") == book and leg.get("side") in {"Home", "Away", "Over", "Under", "1", "X", "2", "1X", "X2", "12"}:
            out[str(leg.get("side"))] = leg.get("odds")
    return out


def snapshot(
    surebets: tuple,
    compares: tuple = (),
    now: datetime | None = None,
    ev_lookup=None,
) -> dict:
    moment = now or datetime.now(timezone.utc)
    return {
        "now": moment.isoformat(),
        "surebets": [_item(item, _ev_for(item, ev_lookup)) for item in surebets],
        "compares": [_item(item, _ev_for(item, ev_lookup)) for item in compares],
    }


def _ev_for(item: Surebet, ev_lookup):
    if ev_lookup is None:
        return getattr(item, "ev", None)
    return ev_lookup(item)


def _item(item: Surebet, ev=None) -> dict:
    row = {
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
        "kind": item.kind,
        "middle": format(item.middle, "f"),
        "middle_size": format(item.middle_size, "f"),
        "structure": item.structure,
        "legs": [_leg(item, leg) for leg in item.legs],
    }
    if ev is not None:
        row["ev"] = ev.as_dict()
    return row


def _leg(item: Surebet, leg) -> dict:
    row = {
        "book": leg.book,
        "side": leg.side,
        "line": leg.line if leg.line is not None else _leg_line(item.market, item.line, leg.side),
        "odds": format(leg.odds, "f"),
        "stake": format(leg.stake, "f"),
        "received_at": leg.received_at.isoformat(),
    }
    if leg.goldbet is not None:
        row["goldbet"] = leg.goldbet.as_dict()
    return row


def _leg_line(market: str, line: str, side: str) -> str:
    """The handicap key is the home line. An away pick is the opposite sign."""
    if market in {SPREAD, SET_SPREAD, GAME_SPREAD, EUROPEAN_HANDICAP} and side == AWAY and line:
        return _opposite_line(line)
    return line


def _opposite_line(line: str) -> str:
    text = line.strip()
    if text in {"", "0"}:
        return text
    if text.startswith("+"):
        text = text[1:]
    if text.startswith("-"):
        flipped = text[1:]
        return "0" if flipped in {"", "0"} else flipped
    return f"-{text}"


def latency_records(payload: object) -> list[dict]:
    """Computes latency from each painted row's collection time and screen time."""
    if not isinstance(payload, list):
        return []
    records = []
    for row in payload[:50]:
        record = _latency_record(row)
        if record is not None:
            records.append(record)
    return records


def _latency_record(row: object) -> dict | None:
    if not isinstance(row, dict):
        return None
    painted = _parse_time(row.get("painted_at"))
    legs = row.get("legs")
    if painted is None or not isinstance(legs, list):
        return None
    by_book: dict[str, dict] = {}
    for leg in legs:
        if isinstance(leg, dict) and isinstance(leg.get("book"), str):
            by_book[leg["book"]] = leg
    gold = by_book.get("goldbet")
    pinnacle = by_book.get("pinnacle")
    if gold is None or pinnacle is None:
        return None
    gold_at = _parse_time(gold.get("received_at"))
    pinnacle_at = _parse_time(pinnacle.get("received_at"))
    if gold_at is None or pinnacle_at is None:
        return None
    record = {
        "sport": row.get("sport"),
        "home": row.get("home"),
        "away": row.get("away"),
        "period": row.get("period"),
        "market": row.get("market"),
        "line": row.get("line"),
        "goldbet_odds": gold.get("odds"),
        "pinnacle_odds": pinnacle.get("odds"),
        "goldbet_fetched_at": gold_at.isoformat(),
        "pinnacle_fetched_at": pinnacle_at.isoformat(),
        "page_at": painted.isoformat(),
        "goldbet_to_page_ms": _ms(painted, gold_at),
        "pinnacle_to_page_ms": _ms(painted, pinnacle_at),
        "fetch_skew_ms": _ms(pinnacle_at, gold_at),
    }
    published = _parse_time(row.get("published_at"))
    if published is not None:
        record["published_at"] = published.isoformat()
        record["goldbet_to_publish_ms"] = _ms(published, gold_at)
        record["publish_to_page_ms"] = _ms(painted, published)
    return record


def _parse_time(value: object) -> datetime | None:
    if not isinstance(value, str) or not value:
        return None
    try:
        moment = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    if moment.tzinfo is None:
        return None
    return moment.astimezone(timezone.utc)


def _ms(later: datetime, earlier: datetime) -> int:
    return int((later - earlier).total_seconds() * 1000)


def _latency_file() -> logging.Logger:
    global _latency_logger
    with _latency_lock:
        if _latency_logger is not None:
            return _latency_logger
        LATENCY_LOG_PATH.parent.mkdir(parents=True, exist_ok=True)
        named = logging.getLogger("surebet.latency")
        named.setLevel(logging.INFO)
        named.propagate = False
        handler = logging.FileHandler(LATENCY_LOG_PATH, encoding="utf-8")
        handler.setFormatter(logging.Formatter("%(message)s"))
        named.addHandler(handler)
        _latency_logger = named
        return named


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
        logger.warning("could not open the live page. %s:%s", HOST, PORT)
        return None
    thread = threading.Thread(target=server.serve_forever, name="surebet-page", daemon=True)
    thread.start()
    for url in _listen_urls():
        logger.info("live page %s", url)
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


def alias_snapshot(book) -> dict:
    """The alias tiers and the pairs waiting for an operator, for the page."""
    if book is None:
        return {"pending": [], "manual": [], "llm": [], "leagues": []}

    def rows(table):
        return [
            {"book": book_name, "raw": raw, "canonical": canonical}
            for (book_name, raw), canonical in sorted(table.items())
        ]

    return {
        "pending": list(book.pending),
        "manual": rows(book.manual),
        "llm": rows(book.llm),
        "leagues": rows(book.leagues),
    }


def approve_aliases(book, payload) -> int:
    """Stores the aliases an operator approved, above everything a score or a resolver said."""
    if book is None or not isinstance(payload, list):
        return 0
    approved = 0
    names: set[str] = set()
    for row in payload:
        if not isinstance(row, dict):
            continue
        book_name = str(row.get("book") or "").strip()
        raw = str(row.get("raw") or "").strip()
        canonical = str(row.get("canonical") or "").strip()
        if not (book_name and raw and canonical):
            continue
        book.manual[(book_name, raw)] = canonical
        book.llm.pop((book_name, raw), None)
        book.dirty = True
        names.add(raw)
        approved += 1
    if approved:
        book.pending = [
            row
            for row in book.pending
            if not any(str(row.get(key) or "").endswith(name) for key in ("left", "right") for name in names)
        ]
        book.save()
    return approved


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
                query = parse_qs(urlparse(self.path).query)
                gate_only = (query.get("gate_only") or ["0"])[0].strip().casefold() in {
                    "1",
                    "true",
                    "yes",
                    "on",
                }
                with lock:
                    current = list(specs)
                announced = getattr(sink, "announced_ids", None)
                if announced is None:
                    sink.announced_ids = set()
                    announced = sink.announced_ids
                body = json.dumps(
                    tips(
                        tuple(sink.surebets),
                        current,
                        None,
                        getattr(sink, "stats", None),
                        getattr(sink, "gate", None),
                        getattr(sink, "matches", ()),
                        getattr(sink, "ev_max_age", None),
                        gate_only=gate_only,
                        announced=announced,
                    ),
                    ensure_ascii=False,
                ).encode("utf-8")
                self._send(200, "application/json; charset=utf-8", body)
                return
            if path == "/api/tip":
                query = parse_qs(urlparse(self.path).query)
                body = json.dumps(
                    tip_status(
                        tuple(sink.surebets),
                        (query.get("id") or [""])[0],
                        (query.get("odds") or [""])[0],
                        None,
                        getattr(sink, "gate", None),
                        getattr(sink, "matches", ()),
                        getattr(sink, "ev_max_age", None),
                        list(specs),
                    ),
                    ensure_ascii=False,
                ).encode("utf-8")
                self._send(200, "application/json; charset=utf-8", body)
                return
            if path == "/api/aliases":
                body = json.dumps(
                    alias_snapshot(getattr(sink, "aliases", None)),
                    ensure_ascii=False,
                ).encode("utf-8")
                self._send(200, "application/json; charset=utf-8", body)
                return
            if path == "/api/clv":
                book = getattr(sink, "clv", None)
                body = json.dumps(
                    book.summary() if book is not None else {"bets": 0, "sampled": 0, "buckets": {}, "recent": []},
                    ensure_ascii=False,
                ).encode("utf-8")
                self._send(200, "application/json; charset=utf-8", body)
                return
            self._send(404, "text/plain; charset=utf-8", b"not found")

        def do_POST(self) -> None:
            path = self.path.split("?", 1)[0]
            length = int(self.headers.get("Content-Length") or 0)
            raw = self.rfile.read(length) if length else b""
            try:
                payload = json.loads(raw.decode("utf-8")) if raw else []
            except (UnicodeDecodeError, json.JSONDecodeError):
                payload = None
            if path == "/api/filters":
                parsed = parse_filter_specs(payload)
                with lock:
                    specs.clear()
                    specs.extend(parsed)
                if isinstance(payload, list):
                    sink.specs = tuple(parsed)
                self._send(200, "text/plain; charset=utf-8", b"ok")
                return
            if path == "/api/latency":
                from . import app_log

                for record in latency_records(payload):
                    # Page paint latency folds into tip.jsonl rather than a separate file.
                    app_log.emit_tip({"kind": "page_latency", **record})
                self._send(200, "text/plain; charset=utf-8", b"ok")
                return
            if path == "/api/aliases":
                approved = approve_aliases(getattr(sink, "aliases", None), payload)
                self._send(200, "text/plain; charset=utf-8", ("ok %d" % approved).encode("utf-8"))
                return
            if path == "/api/bets":
                book = getattr(sink, "clv", None)
                if book is None:
                    self._send(503, "application/json; charset=utf-8", b'{"ok":false,"reason":"clv_unavailable"}')
                    return
                result = book.place(payload, getattr(sink, "matches", ()))
                self._send(
                    200 if result.get("ok") else 400,
                    "application/json; charset=utf-8",
                    json.dumps(result, ensure_ascii=False).encode("utf-8"),
                )
                return
            if path == "/api/bets/result":
                book = getattr(sink, "clv", None)
                if book is None:
                    self._send(503, "application/json; charset=utf-8", b'{"ok":false,"reason":"clv_unavailable"}')
                    return
                result = book.result(payload)
                self._send(
                    200 if result.get("ok") else 400,
                    "application/json; charset=utf-8",
                    json.dumps(result, ensure_ascii=False).encode("utf-8"),
                )
                return
            self._send(404, "text/plain; charset=utf-8", b"not found")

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
