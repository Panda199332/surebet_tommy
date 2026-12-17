"""Turns the pinnapi live WebSocket into Quotes.

wss://pinnapi.com/ws/feed sends live Soccer, Basketball, and Tennis frames.
When it drops, backfill with GET /kit/v1/markets?sport_id=&event_type=live&when_stale=hide.
A periodic refresh re-reads the same endpoint, so quotes that did not change stop aging out.
The since increment is not used.
REST periods are folded only via description.
A tennis parent's spread and total are set lines; only the (Games) child is a game line.
The socket matchup arrives via participants and markets.
period 0 moneyline is the full-time 1X2, tennis period 1-5 moneylines are Set1-Set5.
Soccer period 1 moneyline, total, and team totals are the first half.
Basketball live period integers are 0 full time, 1-2 halves, 3-6 quarters 1-4. REST periods are folded only via description.
Basketball quarter moneylines and quarter team totals are not included. Basketball team totals split home/away only for period 0.
period 0 total is the full-time over/under. The basketball period 0 spread is one home-line full-time handicap.
Soccer team totals split home/away totals by the home/away at the end of the key.
American prices are converted to decimal odds. Alternative total lines keep their line number as-is.
Tennis set totals and set handicaps are on the parent event; game totals and game handicaps are only on the (Games) child.
Game totals attach by the id of the parent event with the same player names. That id is used even if parentId differs.
Other derived events that end in a parenthesis, like corners, are not included.
"""

from __future__ import annotations

import base64
import json
import logging
import os
import queue
import re
import socket
import ssl
import struct
import threading
import time
from collections import defaultdict, deque
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field, replace
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path
from urllib import error, request
from urllib.parse import quote, urlparse

from .markets import derivative
from .board import PROTECT_WINDOW, QuoteBoard, QuoteRef
from .diag import log_drop
from .event_log import append_event_log
from .models import (
    AWAY,
    DOUBLE_CHANCE,
    DRAW,
    DRAW_NO_BET,
    EUROPEAN_HANDICAP,
    GAME_SPREAD,
    AWAY_TOTAL,
    HOME,
    HOME_TOTAL,
    LINE_QUANT,
    MONEYLINE,
    ODDS_QUANT,
    OVER,
    SET_SPREAD,
    SET_TOTAL,
    SPORTS,
    SPREAD,
    TOTAL,
    UNDER,
    Quote,
    line_token,
    parse_decimal,
)

logger = logging.getLogger("surebet")
RAW_LOG_PATH = Path("logs") / "pinnacle.log"
_raw_lock = threading.Lock()
_raw_logger: logging.Logger | None = None
_RAW_QUEUE_MAX = 1024
_RAW_DROP_REPORT_SECONDS = 10.0
_raw_queue: queue.Queue = queue.Queue(maxsize=_RAW_QUEUE_MAX)
_raw_thread: threading.Thread | None = None
_raw_thread_lock = threading.Lock()
_raw_dropped = 0

SPORT_IDS = {"Soccer": 1, "Tennis": 2, "Basketball": 3}
# Which sports say where their payload went, and how often at most.
FUNNEL_SPORTS = frozenset({"Soccer"})
FUNNEL_SECONDS = 10.0
SPORT_BY_ID = {sport_id: name for name, sport_id in SPORT_IDS.items()}
SCALE_MAX_RPS = 30
DEFAULT_RPS = 20
DEFAULT_REFRESH = 1.0
MAX_REFRESH = 60.0
FEED_URL = "wss://pinnapi.com/ws/feed"
# The server pings every 30 seconds, so this much silence means the socket died.
FEED_IDLE_LIMIT = 90.0
FEED_READ_TIMEOUT = 1.0

_SECT_BY_MARKET = {
    MONEYLINE: "Moneyline",
    SPREAD: "Spreads",
    SET_SPREAD: "Spreads",
    GAME_SPREAD: "Spreads",
    TOTAL: "Totals",
    SET_TOTAL: "Totals",
}
_BASKETBALL_LIVE_PERIODS = {1: "1H", 2: "2H", 3: "Q1", 4: "Q2", 5: "Q3", 6: "Q4"}
_PERIOD_BY_DESCRIPTION = {
    "game": "FT",
    "match": "FT",
    "full time": "FT",
    "ft": "FT",
    "1st half": "1H",
    "first half": "1H",
    "2nd half": "2H",
    "second half": "2H",
    "1st quarter": "Q1",
    "first quarter": "Q1",
    "2nd quarter": "Q2",
    "second quarter": "Q2",
    "3rd quarter": "Q3",
    "third quarter": "Q3",
    "4th quarter": "Q4",
    "fourth quarter": "Q4",
    "1st set": "Set1",
    "set 1": "Set1",
    "first set": "Set1",
    "2nd set": "Set2",
    "set 2": "Set2",
    "second set": "Set2",
    "3rd set": "Set3",
    "set 3": "Set3",
    "third set": "Set3",
    "4th set": "Set4",
    "set 4": "Set4",
    "fourth set": "Set4",
    "5th set": "Set5",
    "set 5": "Set5",
    "fifth set": "Set5",
}

_GAMES_SUFFIX = re.compile(r"\s*\(Games\)\s*$", re.IGNORECASE)
_DERIVATIVE_NAME = re.compile(r"\s*\([^)]+\)\s*$")
_DESIGNATION = {"home": HOME, "away": AWAY, "draw": DRAW}
PLACEHOLDER_NAMES = frozenset({"?", "??", "tbd", "unknown", "-", "n/a", "na"})
_DC_DESIGNATION = {
    "1x": "1X",
    "x2": "X2",
    "12": "12",
    "home_draw": "1X",
    "homedraw": "1X",
    "draw_away": "X2",
    "drawaway": "X2",
    "home_away": "12",
    "homeaway": "12",
}


class RateLimit(Exception):
    pass


class PinnacleError(Exception):
    def __init__(self, status: int):
        super().__init__(f"pinnacle http {status}")
        self.status = status


@dataclass(frozen=True)
class DropRef:
    event_id: str
    period_number: int
    sect: str
    outcome: str
    line: str
    sport: str
    source_event_id: str
    period: str
    market: str
    side: str

    def quote_ref(self) -> QuoteRef:
        return QuoteRef(self.source_event_id, self.period, self.market, self.side, self.line)


@dataclass
class PinnacleParse:
    quotes: list[Quote]
    refs: list[DropRef] = field(default_factory=list)
    stale: bool = False
    unknown_periods: list[str] = field(default_factory=list)
    # Where the events of this payload went, so a sport that brings nothing says why.
    counts: dict[str, int] = field(default_factory=dict)


def parse_pinnacle(payload: object, sport: str, received_at: datetime) -> PinnacleParse:
    if not isinstance(payload, dict):
        return PinnacleParse([], counts={"payload": 0})
    if payload.get("hidden") == "stale" or payload.get("stale") is True:
        return PinnacleParse([], stale=True, counts={"stale": 1})

    events = payload.get("events") or []
    if not isinstance(events, list):
        return PinnacleParse([], counts={"payload": 0})

    counts = {
        "events": len(events),
        "not_live": 0,
        "no_odds": 0,
        "no_periods": 0,
        "matchups": 0,
        "parents": 0,
        "children": 0,
    }
    listed = {
        event.get("event_id")
        for event in events
        if isinstance(event, dict) and event.get("event_id") is not None
    }
    parents: dict[object, dict] = {}
    children: list[dict] = []
    matchups: list[dict] = []
    for event in events:
        if not isinstance(event, dict):
            continue
        if event.get("event_type") not in (None, "live"):
            counts["not_live"] += 1
            continue
        if not event.get("is_have_odds", True):
            counts["no_odds"] += 1
            continue
        if _is_matchup(event):
            matchups.append(event)
            counts["matchups"] += 1
            continue
        if not event.get("periods"):
            counts["no_periods"] += 1
            continue
        if (
            _games_event(event)
            or _derivative_event(event)
            or event.get("parent_id") in listed
        ):
            children.append(event)
            counts["children"] += 1
        else:
            parents[event.get("event_id")] = event
            counts["parents"] += 1

    quotes: list[Quote] = []
    refs: list[DropRef] = []
    unknown: list[str] = []
    seen: set[str] = set()

    def note(label: str) -> None:
        if label not in seen:
            seen.add(label)
            unknown.append(label)

    def take(event, names_from, kind) -> None:
        found, indexed = _event_quotes(event, names_from, sport, kind, received_at, note)
        quotes.extend(found)
        refs.extend(indexed)

    parent_ids = _tennis_parent_ids(matchups) if sport == "Tennis" else {}
    for event in matchups:
        quotes.extend(_matchup_quotes(event, sport, received_at, parent_ids))

    for event in parents.values():
        take(event, event, "match")

    if sport == "Tennis":
        by_pair = {
            pair: parent
            for parent in parents.values()
            if (pair := _name_pair(parent)) is not None
        }
        for event in children:
            parent = parents.get(event.get("parent_id")) or by_pair.get(_name_pair(event))
            names_from = parent or event
            take(event, names_from, "games")

    return PinnacleParse(
        quotes,
        refs,
        stale=False,
        unknown_periods=unknown,
        counts={**counts, "quotes": len(quotes)},
    )


def _is_matchup(event: dict) -> bool:
    if event.get("type") == "matchup":
        return True
    return isinstance(event.get("participants"), list) and isinstance(event.get("markets"), list)


def _games_event(event: dict) -> bool:
    """True when both sides carry the ``(Games)`` suffix of Pinnacle's games feed.

    The REST snapshot sets ``parent_id`` on the match event too, so its presence
    cannot tell a match from its games derivative.
    """
    return bool(
        _GAMES_SUFFIX.search(str(event.get("home") or ""))
        and _GAMES_SUFFIX.search(str(event.get("away") or ""))
    )


def _derivative_event(event: dict) -> bool:
    """True when the names end in a parenthesised derivative suffix such as ``(Corners)``."""
    return bool(
        _DERIVATIVE_NAME.search(str(event.get("home") or ""))
        or _DERIVATIVE_NAME.search(str(event.get("away") or ""))
    )


def _name_pair(event: dict) -> tuple[str, str] | None:
    home = _clean_name(event.get("home"))
    away = _clean_name(event.get("away"))
    if not home or not away:
        return None
    return _name_key(home), _name_key(away)


def _tennis_parent_ids(matchups: list[dict]) -> dict[tuple[str, str], object]:
    found: dict[tuple[str, str], object] = {}
    for event in matchups:
        pair = _matchup_name_pair(event)
        if pair is None or pair[2]:
            continue
        parent_id = event.get("event_id", event.get("id"))
        if parent_id is not None:
            found[(pair[0], pair[1])] = parent_id
    return found


def _matchup_name_pair(event: dict) -> tuple[str, str, bool] | None:
    participants = event.get("participants")
    if not isinstance(participants, list):
        return None
    home = _aligned(participants, "home")
    away = _aligned(participants, "away")
    if home is None or away is None:
        return None
    home_name = str(home.get("name") or "").strip()
    away_name = str(away.get("name") or "").strip()
    if not home_name or not away_name:
        return None
    games = bool(_GAMES_SUFFIX.search(home_name) and _GAMES_SUFFIX.search(away_name))
    if (_DERIVATIVE_NAME.search(home_name) or _DERIVATIVE_NAME.search(away_name)) and not games:
        return None
    return _name_key(home_name), _name_key(away_name), games


def _name_key(name: str) -> str:
    return _GAMES_SUFFIX.sub("", name).strip().casefold()


def _matchup_quotes(
    event: dict,
    sport: str,
    received_at: datetime,
    parent_ids: dict[tuple[str, str], object] | None = None,
) -> list[Quote]:
    participants = event.get("participants")
    if not isinstance(participants, list):
        return []
    home = _aligned(participants, "home")
    away = _aligned(participants, "away")
    if home is None or away is None:
        return []
    home_name = str(home.get("name") or "").strip()
    away_name = str(away.get("name") or "").strip()
    if not _valid_names(home_name, away_name):
        return []
    games = bool(_GAMES_SUFFIX.search(home_name) and _GAMES_SUFFIX.search(away_name))
    if (_DERIVATIVE_NAME.search(home_name) or _DERIVATIVE_NAME.search(away_name)) and not games:
        return []
    if derivative(f"{home_name} {away_name}"):
        # A derivative event that lost its parenthesis still never becomes a quote.
        return []
    if str(event.get("liveMode") or "").casefold() == "danger_zone":
    # Pinnacle's danger-zone copy is not the bettable line. The live_delay
    # matchup for the same parent carries the price the site offers.
        return []
    if games:
        home_name = _GAMES_SUFFIX.sub("", home_name).strip()
        away_name = _GAMES_SUFFIX.sub("", away_name).strip()
        named = (parent_ids or {}).get((_name_key(home_name), _name_key(away_name)))
        source_id = named if named is not None else event.get("parentId", event.get("parent_id"))
    else:
        source_id = event.get("event_id", event.get("id"))
    if source_id is None or not home_name or not away_name:
        return []
    league = event.get("league_name")
    if not league:
        league = event.get("league")
    if isinstance(league, dict):
        league = league.get("name") or ""
    if derivative(str(league or "")):
        # A league that names a derivative market ("... Corners", "... Bookings") is
        # never compared, even when the participants look like a normal match.
        return []
    markets = event.get("markets")
    if not isinstance(markets, list):
        return []
    score = _participant_score(home, away, sport)
    quotes: list[Quote] = []
    for market in markets:
        if not isinstance(market, dict):
            continue
        kind = _matchup_market_kind(market)
        if kind is None or (kind == "double" and sport != "Soccer"):
            continue
        if games and kind not in {"total", "spread"}:
            continue
        tennis_set_total = False
        if kind == "total" and sport == "Tennis":
            try:
                set_number = int(market.get("period"))
            except (TypeError, ValueError):
                set_number = None
            if set_number is not None and 1 <= set_number <= 5:
                tennis_set_total = True
            elif not games:
                continue
        if kind == "team_total" and sport not in {"Soccer", "Basketball"}:
            continue
        period_name = _matchup_period_name(sport, kind, market.get("period"))
        if period_name is None:
            continue
        if str(market.get("status") or "open").casefold() != "open":
            continue
        if kind == "spread" and sport == "Tennis" and not games:
            continue
        if kind == "spread" and sport not in {"Basketball", "Soccer", "Tennis"}:
            continue
        if kind == "dnb" and sport != "Soccer":
            continue
        if kind == "spread" and sport == "Tennis" and period_name != "FT":
            continue
        if kind not in {"total", "spread", "team_total"} and market.get("isAlternate"):
            continue
        prices = market.get("prices")
        if not isinstance(prices, list):
            continue
        if kind == "spread" and sport == "Soccer" and _has_draw(prices):
            line = _european_home_line(prices)
            if line is None or period_name not in {"FT", "1H", "2H"}:
                continue
            for row in prices:
                if not isinstance(row, dict):
                    continue
                label = str(row.get("designation") or "").casefold().replace("-", "_").replace(" ", "")
                side = {"home": HOME, "draw": DRAW, "away": AWAY}.get(label)
                if side is None:
                    continue
                quote = _quote(
                    "pinnacle",
                    sport,
                    source_id,
                    str(league or ""),
                    home_name,
                    away_name,
                    period_name,
                    EUROPEAN_HANDICAP,
                    line,
                    side,
                    _american_decimal(row.get("price")),
                    score,
                    received_at,
                )
                if quote is not None:
                    quotes.append(quote)
            continue
        if kind == "spread" and sport == "Soccer" and period_name != "FT":
            continue
        spread_line = _spread_home_line(prices) if kind == "spread" else None
        if kind == "spread" and spread_line is None:
            continue
        if kind == "moneyline" and sport == "Basketball" and _has_draw(prices):
            continue
        if kind == "spread" and _has_draw(prices):
            continue
        for row in prices:
            if not isinstance(row, dict):
                continue
            label = str(row.get("designation") or "").casefold().replace("-", "_").replace(" ", "")
            line = None
            if kind == "moneyline":
                side = _DESIGNATION.get(label)
                market_name = MONEYLINE
            elif kind == "total":
                side = {"over": OVER, "under": UNDER}.get(label)
                market_name = SET_TOTAL if tennis_set_total else TOTAL
                line = parse_decimal(row.get("points"))
                if side is None or line is None or line <= 0:
                    continue
                line = line.quantize(LINE_QUANT)
            elif kind == "spread":
                side = {"home": HOME, "away": AWAY}.get(label)
                market_name = GAME_SPREAD if sport == "Tennis" and games else SPREAD
                line = spread_line
            elif kind == "dnb":
                side = {"home": HOME, "away": AWAY}.get(label)
                market_name = DRAW_NO_BET
            elif kind == "team_total":
                side = {"over": OVER, "under": UNDER}.get(label)
                market_name = _team_total_name(market)
                line = parse_decimal(row.get("points"))
                if side is None or market_name is None or line is None or line <= 0:
                    continue
                line = line.quantize(LINE_QUANT)
            else:
                side = _DC_DESIGNATION.get(label)
                market_name = DOUBLE_CHANCE
            if side is None:
                continue
            quote = _quote(
                "pinnacle",
                sport,
                source_id,
                str(league or ""),
                home_name,
                away_name,
                period_name,
                market_name,
                line,
                side,
                _american_decimal(row.get("price")),
                score,
                received_at,
            )
            if quote is not None:
                quotes.append(quote)
    return quotes


def _matchup_market_kind(market: dict) -> str | None:
    raw = str(market.get("type") or "").casefold().replace("-", "").replace("_", "")
    bits = str(market.get("key") or "").casefold().split(";")
    token = bits[2] if len(bits) >= 3 else ""
    if raw == "doublechance" or token in {"dc", "doublechance"}:
        return "double"
    if raw in {"drawnobet", "dnb"} or token in {"dnb", "drawnobet"}:
        return "dnb"
    if raw == "moneyline" or token == "m":
        return "moneyline"
    if raw == "total" or token == "ou":
        return "total"
    if raw == "teamtotal" or token == "tt":
        return "team_total"
    if raw == "spread" or token == "s":
        return "spread"
    return None


def _team_total_name(market: dict) -> str | None:
    bits = str(market.get("key") or "").casefold().split(";")
    team = bits[-1] if bits else ""
    if team == "home":
        return HOME_TOTAL
    if team == "away":
        return AWAY_TOTAL
    return None


def _has_draw(prices: list) -> bool:
    for row in prices:
        if not isinstance(row, dict):
            continue
        label = str(row.get("designation") or "").casefold().replace("-", "_").replace(" ", "")
        if label == "draw":
            return True
    return False


def _european_home_line(prices: list) -> Decimal | None:
    home_line = None
    away_line = None
    draw_lines = []
    for row in prices:
        if not isinstance(row, dict):
            continue
        label = str(row.get("designation") or "").casefold().replace("-", "_").replace(" ", "")
        points = parse_decimal(row.get("points"))
        if points is None:
            continue
        points = points.quantize(LINE_QUANT)
        if label == "home":
            home_line = points
        elif label == "away":
            away_line = points
        elif label == "draw":
            draw_lines.append(points)
    if home_line is None or away_line is None or away_line != -home_line:
        return None
    if not draw_lines or any(line != home_line for line in draw_lines):
        return None
    return home_line


def _spread_home_line(prices: list) -> Decimal | None:
    home_line = None
    away_line = None
    for row in prices:
        if not isinstance(row, dict):
            continue
        label = str(row.get("designation") or "").casefold().replace("-", "_").replace(" ", "")
        points = parse_decimal(row.get("points"))
        if points is None:
            continue
        points = points.quantize(LINE_QUANT)
        if label == "home":
            home_line = points
        elif label == "away":
            away_line = points
    if home_line is None or away_line is None or away_line != -home_line:
        return None
    return home_line


def _aligned(participants: list, alignment: str) -> dict | None:
    for row in participants:
        if isinstance(row, dict) and str(row.get("alignment") or "").casefold() == alignment:
            return row
    return None


def _matchup_period_name(sport: str, kind: str, value: object) -> str | None:
    try:
        number = int(value)
    except (TypeError, ValueError):
        return None
    if number == 0:
        return "FT"
    if sport == "Basketball":
        period = _BASKETBALL_LIVE_PERIODS.get(number)
        if period is None or kind == "team_total":
            return None
        if kind in {"moneyline", "total", "spread"}:
            return period
        return None
    if sport == "Soccer" and kind in {"moneyline", "total", "team_total", "double", "spread", "dnb"}:
        if number == 1:
            return "1H"
        if number == 2:
            return "2H"
    if sport == "Tennis" and kind == "moneyline" and 1 <= number <= 5:
        return f"Set{number}"
    if sport == "Tennis" and kind == "total" and 1 <= number <= 5:
        return f"Set{number}"
    return None


def _american_decimal(price: object) -> Decimal | None:
    number = parse_decimal(price)
    if number is None or number == 0:
        return None
    hundred = Decimal(100)
    if number > 0:
        return Decimal(1) + number / hundred
    return Decimal(1) + hundred / abs(number)


def _participant_score(home: dict, away: dict, sport: str) -> str:
    key = "setsWon" if sport == "Tennis" else "score"
    left = home.get("state") if isinstance(home.get("state"), dict) else {}
    right = away.get("state") if isinstance(away.get("state"), dict) else {}
    if left.get(key) is None or right.get(key) is None:
        return ""
    return f"{left[key]}-{right[key]}"


def _event_quotes(event, names_from, sport, kind, received_at, note) -> tuple[list[Quote], list[DropRef]]:
    if kind == "games":
        # A games derivative belongs to the match event, so its quotes share one board event.
        matched_parent = None if names_from is event else names_from.get("event_id")
        source_id = matched_parent or event.get("parent_id") or names_from.get("event_id")
    else:
        source_id = names_from.get("event_id")
    if source_id is None:
        return [], []
    home = _clean_name(names_from.get("home"))
    away = _clean_name(names_from.get("away"))
    if not _valid_names(home, away):
        return [], []
    league = str(names_from.get("league_name") or names_from.get("league") or "")
    score = _match_score(names_from if names_from.get("state") else event, sport)
    out: list[Quote] = []
    refs: list[DropRef] = []
    periods = event.get("periods") or {}
    if not isinstance(periods, dict):
        return [], []
    for period in periods.values():
        if not isinstance(period, dict):
            continue
        description = str(period.get("description") or "").strip()
        if not description:
            note(f"#{period.get('number')}")
            continue
        mapped = _PERIOD_BY_DESCRIPTION.get(description.casefold())
        if mapped is None:
            note(description)
            continue
        price_text = f"{description} {home} {away}"
        if derivative(price_text):
            # Corners, cards and the other derivatives never become quotes, even when
            # their period description looks like a normal one.
            note(description)
            continue
        found, indexed = _prices(
            period,
            sport=sport,
            kind=kind,
            book="pinnacle",
            source_event_id=str(source_id),
            price_event_id=str(event.get("event_id") or source_id),
            period_number=_period_number(period),
            league=league,
            home=home,
            away=away,
            period_name=mapped,
            score=score,
            received_at=received_at,
        )
        out.extend(replace(quote, label=price_text) for quote in found)
        refs.extend(indexed)
    return out, refs


def _period_number(period: dict) -> int | None:
    number = period.get("number")
    if number is None:
        return None
    try:
        return int(number)
    except (TypeError, ValueError):
        return None


def _prices(
    period, sport, kind, book, source_event_id, price_event_id, period_number,
    league, home, away, period_name, score, received_at,
):
    quotes = []
    refs: list[DropRef] = []

    def add(market, line, side, price):
        quote = _quote(
            book, sport, source_event_id, league, home, away,
            period_name, market, line, side, price, score, received_at,
        )
        if quote is None:
            return
        quotes.append(quote)
        if period_number is None:
            return
        refs.append(
            DropRef(
                event_id=price_event_id,
                period_number=period_number,
                sect=_SECT_BY_MARKET[market],
                outcome=side,
                line=line_token(quote.line),
                sport=sport,
                source_event_id=str(source_event_id),
                period=period_name,
                market=market,
                side=side,
            )
        )
    if kind == "match":
        money = period.get("money_line") or {}
        if isinstance(money, dict):
            mapping = ((HOME, money.get("home")), (DRAW, money.get("draw")), (AWAY, money.get("away")))
            for side, price in mapping:
                add(MONEYLINE, None, side, price)
        spread_market = SET_SPREAD if sport == "Tennis" else SPREAD
        total_market = SET_TOTAL if sport == "Tennis" else TOTAL
    elif kind == "games" and sport == "Tennis":
        spread_market = GAME_SPREAD if period_name == "FT" else None
        total_market = SET_TOTAL if period_name.startswith("Set") else TOTAL
    else:
        spread_market = SPREAD
        total_market = TOTAL

    spreads = period.get("spreads") or {}
    if isinstance(spreads, dict):
        for key, row in spreads.items():
            if not isinstance(row, dict):
                continue
            line = parse_decimal(row.get("hdp", key))
            if line is None:
                continue
            line = line.quantize(LINE_QUANT)
            if spread_market is None:
                continue
            for side, price_key in ((HOME, "home"), (AWAY, "away")):
                add(spread_market, line, side, row.get(price_key))

    totals = period.get("totals") or {}
    if isinstance(totals, dict):
        for key, row in totals.items():
            if not isinstance(row, dict):
                continue
            line = parse_decimal(row.get("points", key))
            if line is None or line <= 0:
                continue
            line = line.quantize(LINE_QUANT)
            for side, price_key in ((OVER, "over"), (UNDER, "under")):
                add(total_market, line, side, row.get(price_key))
    return quotes, refs


def _quote(book, sport, source_event_id, league, home, away, period, market, line, side, price, score, received_at):
    odds = parse_decimal(price)
    if odds is None:
        return None
    odds = odds.quantize(ODDS_QUANT)
    if odds <= 1:
        return None
    return Quote(
        book=book,
        sport=sport,
        source_event_id=str(source_event_id),
        league=league,
        home=home,
        away=away,
        period=period,
        market=market,
        line=line.quantize(LINE_QUANT) if isinstance(line, Decimal) else None,
        side=side,
        odds=odds,
        score=score,
        received_at=received_at,
    )


def _clean_name(value: object) -> str:
    text = str(value or "").strip()
    return _GAMES_SUFFIX.sub("", text).strip()


def is_placeholder_name(value: object) -> bool:
    return _clean_name(value).casefold() in PLACEHOLDER_NAMES


def _valid_names(home: object, away: object) -> bool:
    return bool(home and away and not is_placeholder_name(home) and not is_placeholder_name(away))


def _valid_event(event: dict) -> bool:
    names = _display_names(event)
    return names is not None and _valid_names(names[0], names[1])


def _invalid_event_identity(event: dict) -> bool:
    """A full record with placeholder names; partial updates without names are fine."""
    if event.get("home") is not None or event.get("away") is not None:
        return not _valid_names(event.get("home"), event.get("away"))
    if event.get("participants") is not None:
        return _display_names(event) is None
    return False


def _pinnacle_overview_path() -> Path:
    return RAW_LOG_PATH.with_name("pinnacle-overview.txt")


def _display_names(event: dict) -> tuple[str, str] | None:
    home = _clean_name(event.get("home"))
    away = _clean_name(event.get("away"))
    if _valid_names(home, away):
        return home, away
    participants = event.get("participants")
    if isinstance(participants, list):
        home_row = _aligned(participants, "home")
        away_row = _aligned(participants, "away")
        if home_row is not None and away_row is not None:
            home = str(home_row.get("name") or "").strip()
            away = str(away_row.get("name") or "").strip()
            if _valid_names(home, away):
                return home, away
    return None


def log_pinnacle_events(sport: str, events, when: datetime) -> None:
    rows = []
    for event in events:
        if not isinstance(event, dict):
            continue
        names = _display_names(event)
        if names is not None:
            rows.append((when, sport, names[0], names[1]))
    append_event_log(_pinnacle_overview_path(), rows)


def _match_score(event: dict, sport: str) -> str:
    state = event.get("state") or {}
    if not isinstance(state, dict):
        return ""
    home = state.get("home") or {}
    away = state.get("away") or {}
    if not isinstance(home, dict) or not isinstance(away, dict):
        return ""
    key = "setsWon" if sport == "Tennis" else "score"
    if home.get(key) is None or away.get(key) is None:
        return ""
    return f"{home[key]}-{away[key]}"


def log_raw(kind: str, body: object, *, url: str = "", status: int | None = None) -> None:
    """Passes only the received Pinnacle body to the queue. The socket thread does not wait for the file write."""
    record = {
        "ts": datetime.now(timezone.utc).isoformat(),
        "kind": kind,
        "url": url,
        "status": status,
        "body": body,
    }
    _ensure_raw_thread()
    try:
        _raw_queue.put_nowait(record)
    except queue.Full:
        global _raw_dropped
        with _raw_lock:
            _raw_dropped += 1


def flush_raw_log(timeout: float = 5) -> bool:
    """Drains the queue before tests read the file."""
    with _raw_thread_lock:
        thread = _raw_thread
    if thread is None or not thread.is_alive():
        return True
    done = threading.Event()
    try:
        _raw_queue.put(("flush", done), timeout=timeout)
    except queue.Full:
        return False
    return done.wait(timeout)


def _ensure_raw_thread() -> None:
    global _raw_thread
    with _raw_thread_lock:
        if _raw_thread is not None and _raw_thread.is_alive():
            return
        _raw_thread = threading.Thread(target=_raw_worker, name="pinnacle-raw-log", daemon=True)
        _raw_thread.start()


def _raw_worker() -> None:
    reported = 0
    reported_at = 0.0
    while True:
        item = _raw_queue.get()
        if item is None:
            return
        if isinstance(item, tuple) and item and item[0] == "flush":
            item[1].set()
            continue
        try:
            line = json.dumps(item, ensure_ascii=False, default=str)
            _raw_file_logger().info(line)
        except Exception:
            logger.warning("pinnacle raw log failed")
        with _raw_lock:
            dropped = _raw_dropped
        if dropped > reported and time.monotonic() - reported_at >= _RAW_DROP_REPORT_SECONDS:
            logger.warning("pinnacle raw log dropped %s lines (total %s)", dropped - reported, dropped)
            reported = dropped
            reported_at = time.monotonic()


def _raw_file_logger() -> logging.Logger:
    global _raw_logger
    with _raw_lock:
        if _raw_logger is not None:
            return _raw_logger
        RAW_LOG_PATH.parent.mkdir(parents=True, exist_ok=True)
        raw = logging.getLogger("surebet.pinnacle.raw")
        raw.setLevel(logging.INFO)
        raw.propagate = False
        handler = logging.FileHandler(RAW_LOG_PATH, encoding="utf-8")
        handler.setFormatter(logging.Formatter("%(message)s"))
        raw.addHandler(handler)
        _raw_logger = raw
        return raw


def _reset_raw_logger() -> None:
    global _raw_logger, _raw_thread, _raw_dropped
    with _raw_thread_lock:
        thread = _raw_thread
        _raw_thread = None
    if thread is not None and thread.is_alive():
        try:
            _raw_queue.put_nowait(None)
        except queue.Full:
            try:
                _raw_queue.get_nowait()
            except queue.Empty:
                pass
            try:
                _raw_queue.put_nowait(None)
            except queue.Full:
                pass
        thread.join(timeout=5)
    while True:
        try:
            _raw_queue.get_nowait()
        except queue.Empty:
            break
    with _raw_lock:
        _raw_dropped = 0
        if _raw_logger is not None:
            for handler in list(_raw_logger.handlers):
                handler.close()
                _raw_logger.removeHandler(handler)
        _raw_logger = None


def urllib_transport(url: str, headers: dict[str, str], timeout: float = 10) -> tuple[int, object]:
    req = request.Request(url, headers={**headers, "User-Agent": "surebet-scanner"})
    try:
        with request.urlopen(req, timeout=timeout) as resp:
            body = resp.read().decode("utf-8")
            payload = json.loads(body)
            return resp.status, payload
    except error.HTTPError as exc:
        raw = exc.read().decode("utf-8", errors="replace")
        try:
            payload = json.loads(raw)
        except json.JSONDecodeError:
            payload = {"error": raw[:200]}
        return exc.code, payload


class PinnacleApi:
    def __init__(self, base: str, key: str, transport=urllib_transport):
        self.base = base.rstrip("/")
        self.key = key
        self.transport = transport

    def markets(self, sport_id: int, *, log: bool = True) -> dict:
        url = (
            f"{self.base}/kit/v1/markets"
            f"?sport_id={sport_id}&event_type=live&when_stale=hide"
        )
        status, payload = self.transport(url, {"x-portal-apikey": self.key})
        if log:
            pass
        if status == 429:
            raise RateLimit()
        if status != 200 or not isinstance(payload, dict):
            raise PinnacleError(status)
        return payload


class PinnacleSource:
    book = "pinnacle"

    def __init__(
        self,
        api: PinnacleApi,
        sports: tuple[str, ...] = SPORTS,
        rps: float = DEFAULT_RPS,
        refresh_interval: float = DEFAULT_REFRESH,
        protect: timedelta = PROTECT_WINDOW,
    ):
        self.api = api
        self.sports = sports
        self.target_rps = _cap_rps(rps)
        self.refresh_interval = _cap_refresh(refresh_interval)
        self._rate_lock = threading.Lock()
        self._next_request_at = 0.0
        self.protect = protect
        self.feed_stale = False
        self.last_message_at: datetime | None = None
        self._protected = 0
        self._blocked_until: datetime | None = None
        self._pool: ThreadPoolExecutor | None = None
        self._backfill_lock = threading.Lock()
        self._backfill_thread: threading.Thread | None = None
        self._events: dict[str, dict[str, dict]] = {sport: {} for sport in sports}
        self._logged_events: dict[tuple[str, str], datetime] = {}
        self._state_lock = threading.RLock()
        self._bootstrap_sports: set[str] = set()
        self._pending_messages: dict[str, deque[dict]] = defaultdict(deque)
        self._lock = threading.Lock()
        self._funnel_at: dict[str, datetime] = {}
        self.feed = LiveFeed(self)

    def _funnel(self, sport: str, via: str, parsed: PinnacleParse) -> None:
        """Says, at most every ten seconds, what a payload brought and where it went."""
        if sport not in FUNNEL_SPORTS:
            return
        now = datetime.now(timezone.utc)
        with self._lock:
            last = self._funnel_at.get(sport)
            if last is not None and (now - last).total_seconds() < FUNNEL_SECONDS:
                return
            self._funnel_at[sport] = now
            stored = len(self._events.get(sport, {}))
        counts = parsed.counts
        logger.info(
            "pinnacle funnel sport=%s via=%s stored=%s events=%s not_live=%s no_odds=%s "
            "no_periods=%s matchups=%s parents=%s children=%s quotes=%s",
            sport,
            via,
            stored,
            counts.get("events"),
            counts.get("not_live"),
            counts.get("no_odds"),
            counts.get("no_periods"),
            counts.get("matchups"),
            counts.get("parents"),
            counts.get("children"),
            counts.get("quotes"),
        )

    def silent_seconds(self, now: datetime) -> float | None:
        """How long the socket has been quiet, or None before the first frame."""
        with self._lock:
            last = self.last_message_at
        if last is None:
            return None
        return (now - last).total_seconds()

    def take_protected(self) -> int:
        """How many prices the protection window kept since the previous call."""
        with self._lock:
            count, self._protected = self._protected, 0
        return count

    def force_recover(self, board: QuoteBoard, now: datetime) -> None:
        """Clears a stuck stale/exclude state and reloads every sport over REST.

        Also kicks the WebSocket so a silent socket reconnects and tip silence ends.
        Used by the scanner watchdog when the board has had no pinnacle quotes.
        """
        with self._lock:
            was_stale = self.feed_stale
            self.feed_stale = False
            self._blocked_until = None
            self.last_message_at = now
        logger.warning("pinnacle force recover was_stale=%s", was_stale)
        self.backfill(board, now)
        self.feed.kick()

    def subscribe_message(self) -> dict:
        sport_ids = [sport_id for sport_id in (1, 2, 3) if SPORT_BY_ID[sport_id] in self.sports]
        return {"type": "subscribe", "streams": ["live"], "sport_ids": sport_ids, "status": True}

    def start(self, board: QuoteBoard) -> None:
        self.feed.start(board)

    def stop(self) -> None:
        self.feed.stop()
        pool = self._pool
        self._pool = None
        if pool is not None:
            pool.shutdown(wait=False)

    def poll(self, board: QuoteBoard, now: datetime) -> None:
        """Restamp lines the socket has not repeated.

        A live frame arrives only when a price changes, so a quiet line is still
        the last price. While the socket is open those lines stay inside the age
        limit. A closed or stale feed is left to age out.
        """
        if self.feed_stale or not self.feed.connected:
            return
        board.restamp_book(self.book, now)

    def begin_bootstrap(self, sports) -> None:
        with self._state_lock:
            for sport in sports:
                self._bootstrap_sports.add(sport)
                self._pending_messages[sport].clear()

    def _buffer_message(self, message: dict) -> bool:
        kind = message.get("type")
        if kind not in {"snapshot", "live"}:
            return False
        sport = _sport_of(message)
        if not sport:
            return False
        with self._state_lock:
            if sport not in self._bootstrap_sports:
                return False
            self._pending_messages[sport].append(message)
            return True

    def _dispatch_market_message(self, message: dict, board: QuoteBoard, now: datetime) -> str:
        kind = message.get("type")
        if kind == "snapshot":
            self._apply_snapshot(message, board, now)
        elif kind == "live":
            self._apply_live(message, board, now)
        return "continue"

    def handle(self, message: dict, board: QuoteBoard, now: datetime) -> str:
        with self._lock:
            self.last_message_at = now
        kind = message.get("type")

        if kind == "ping":
            return "pong"
        if kind == "error" and message.get("error") == "plan_lacks_ws":
            logger.warning("the pinnacle plan has no WebSocket")
            self.feed.reconnect = False
            for sport in self.sports:
                board.fail_sport(self.book, sport)
            return "stop"
        if kind == "status":
            stale = message.get("stale") is True
            with self._lock:
                was_stale = self.feed_stale
                self.feed_stale = stale
            if stale:
                logger.warning("pinnacle stale")
                for sport in self.sports:
                    board.exclude_sport(self.book, sport)
            elif was_stale:
                # Exclude locks out merge/live until replace_sport. A cleared stale
                # flag alone leaves the board dark, so REST must rewrite it now.
                logger.warning("pinnacle stale cleared, recovering with REST backfill")
                self.begin_bootstrap(self.sports)
                self.backfill_later(board)
            return "continue"
        if self.feed_stale:
            return "continue"
        if self._buffer_message(message):
            return "continue"
        return self._dispatch_market_message(message, board, now)

    def backfill(self, board: QuoteBoard, now: datetime) -> None:
        if self.feed_stale:
            return
        started = time.monotonic()
        for sport, status, events in self._fetch_all(log=True):
            if status in {"rate", "error"}:
                board.fail_sport(self.book, sport)
                self.abort_bootstrap(sport, board)
            elif status == "stale":
                board.exclude_sport(self.book, sport)
                self.abort_bootstrap(sport, board)
            else:
                self.apply_bootstrap(sport, events, board, now)
        logger.info("pinnacle backfill took %.1fs", time.monotonic() - started)

    def apply_bootstrap(self, sport: str, events: list, board: QuoteBoard, now: datetime) -> None:
        self._store_sport(sport, events, now)
        self._publish(sport, board, now)
        self._flush_bootstrap_messages(sport, board)

    def abort_bootstrap(self, sport: str, board: QuoteBoard) -> None:
        self._flush_bootstrap_messages(sport, board)

    def _flush_bootstrap_messages(self, sport: str, board: QuoteBoard) -> None:
        while True:
            with self._state_lock:
                batch = list(self._pending_messages[sport])
                self._pending_messages[sport].clear()
                if not batch:
                    self._bootstrap_sports.discard(sport)
                    return
            for message in batch:
                self._dispatch_market_message(message, board, datetime.now(timezone.utc))

    def backfill_later(self, board: QuoteBoard) -> None:
        """Backfills on its own thread: the socket thread must keep answering pings meanwhile."""
        with self._backfill_lock:
            running = self._backfill_thread
            if running is not None and running.is_alive():
                return
            thread = threading.Thread(
                target=self._backfill_now, args=(board,), name="pinnacle-backfill", daemon=True
            )
            self._backfill_thread = thread
            thread.start()

    def wait_backfill(self, timeout: float = 5.0) -> bool:
        with self._backfill_lock:
            thread = self._backfill_thread
        if thread is None:
            return True
        thread.join(timeout)
        return not thread.is_alive()

    def _backfill_now(self, board: QuoteBoard) -> None:
        try:
            self.backfill(board, datetime.now(timezone.utc))
        except Exception:
            logger.warning("pinnacle backfill failed", exc_info=True)

    def refresh(self, board: QuoteBoard, now: datetime) -> None:
        """Re-reads the live markets over REST so quotes that did not change stop aging out.

        The WebSocket only pushes markets that change, so an unchanged quote keeps its old
        received_at and ages out. This merge keeps those quotes alive without dropping the
        events the REST snapshot no longer lists. A failure here never fails the sport,
        because the WebSocket status still decides whether the book is healthy.
        """
        if self.refresh_interval <= 0 or self.feed_stale:
            return
        if self._blocked_until is not None and now < self._blocked_until:
            return
        limited = False
        for sport, status, events in self._fetch_all():
            if status == "rate":
                limited = True
                continue
            if status != "ok":
                continue
            self._publish_merge(sport, board, now, events)
        if limited:
            self._blocked_until = now + timedelta(seconds=min(self.refresh_interval * 10, 60.0))

    def _fetch_all(self, log: bool = False) -> list[tuple[str, str, list]]:
        """Reads every sport at once, so one slow request does not delay the others."""
        sports = list(self.sports)
        if len(sports) == 1:
            return [(sports[0], *self._fetch(sports[0], log))]
        if self._pool is None:
            self._pool = ThreadPoolExecutor(
                max_workers=len(sports), thread_name_prefix="pinnacle-rest"
            )
        results = list(self._pool.map(lambda sport: self._fetch(sport, log), sports))
        return [(sport, *result) for sport, result in zip(sports, results)]

    def _wait_turn(self) -> None:
        """Keeps the REST requests inside the configured rate, across threads."""
        if self.target_rps <= 0:
            return
        interval = 1.0 / self.target_rps
        with self._rate_lock:
            now = time.monotonic()
            wait = self._next_request_at - now
            if wait > 0:
                time.sleep(wait)
                now = time.monotonic()
            self._next_request_at = max(now, self._next_request_at) + interval

    def _fetch(self, sport: str, log: bool = False) -> tuple[str, list]:
        """One sport over REST; `log` marks a backfill, whose body goes to the raw log."""
        via = "backfill" if log else "refresh"
        try:
            self._wait_turn()
            payload = self.api.markets(SPORT_IDS[sport], log=log)
        except RateLimit:
            logger.warning("pinnacle 429 %s %s", via, sport)
            return "rate", []
        except (PinnacleError, OSError, TimeoutError):
            logger.warning("pinnacle %s failed %s", via, sport)
            return "error", []
        if payload.get("stale") is True or payload.get("hidden") == "stale":
            logger.warning("pinnacle stale %s %s", via, sport)
            return "stale", []
        events = payload.get("events") or []
        if not isinstance(events, list):
            return "error", []
        return "ok", events

    def _apply_snapshot(self, message: dict, board: QuoteBoard, now: datetime) -> None:
        sport = _sport_of(message)
        events = message.get("events")
        if sport not in self.sports or not isinstance(events, list):
            return
        if events and not any(_feed_event(item) for item in events):
            logger.info("pinnacle snapshot format differs from the snapshot parser %s", sport)
            return
        self._store_sport(sport, events, now)
        self._publish(sport, board, now)

    def _apply_live(self, message: dict, board: QuoteBoard, now: datetime) -> None:
        sport = _sport_of(message)
        rec = message.get("rec")
        if sport not in self.sports or not isinstance(rec, dict):
            return
        event_id = _event_id(rec)
        if event_id is None:
            return
        op = message.get("op")
        if op in {"add", "upd"} and _invalid_event_identity(rec):
            with self._lock:
                removed = self._events.get(sport, {}).pop(event_id, None)
                cluster = (
                    self._cluster_locked(sport, removed, include_self=False)
                    if removed is not None
                    else []
                )
            if removed is not None:
                self._publish_cluster(sport, event_id, list(cluster), board, now)
            return
        added = None
        with self._lock:
            store = self._events.setdefault(sport, {})
            if op == "del":
                removed = store.pop(event_id, None)
                if removed is None:
                    return
                cluster = self._cluster_locked(sport, removed, include_self=False)
            elif op in {"add", "upd"} and isinstance(rec.get("periods"), dict):
                current = store.get(event_id, {})
                if event_id not in store:
                    logged_at = self._logged_events.get((sport, event_id))
                    if logged_at is not None and now - logged_at > timedelta(seconds=60):
                        self._logged_events.pop((sport, event_id), None)
                was_logged = (sport, event_id) in self._logged_events
                incoming = dict(rec)
                incoming["event_id"] = rec.get("event_id", event_id)
                if op == "upd" and current:
                    store[event_id] = _merge_event(current, incoming)
                else:
                    store[event_id] = incoming
                if not was_logged:
                    self._logged_events[(sport, event_id)] = now
                    added = store[event_id]
                cluster = self._cluster_locked(sport, store[event_id], include_self=True)
            elif op in {"add", "upd"} and _is_matchup(rec):
                current = store.get(event_id, {})
                if event_id not in store:
                    logged_at = self._logged_events.get((sport, event_id))
                    if logged_at is not None and now - logged_at > timedelta(seconds=60):
                        self._logged_events.pop((sport, event_id), None)
                was_logged = (sport, event_id) in self._logged_events
                incoming = dict(rec)
                incoming["event_id"] = rec.get("event_id", event_id)
                if op == "upd" and current:
                    if isinstance(incoming.get("markets"), list):
                        incoming["markets"] = _merge_markets(current.get("markets") or [], incoming["markets"])
                    else:
                        incoming["markets"] = current.get("markets", [])
                    store[event_id] = {**current, **incoming}
                else:
                    store[event_id] = incoming
                if not was_logged:
                    self._logged_events[(sport, event_id)] = now
                    added = store[event_id]
                cluster = self._cluster_locked(sport, store[event_id], include_self=True)
            else:
                logger.info("pinnacle live record not passed to the parser %s %s", sport, event_id)
                return
            cluster = list(cluster)
        self._publish_cluster(sport, event_id, cluster, board, now)
        if added is not None:
            log_pinnacle_events(sport, [added], now)

    def _cluster_locked(self, sport: str, event: dict, *, include_self: bool) -> list[dict]:
        event_id = _event_id(event)
        if sport == "Tennis" and _is_matchup(event):
            pair = _matchup_name_pair(event)
            if pair is not None:
                found: list[dict] = []
                for other in self._events.get(sport, {}).values():
                    if not isinstance(other, dict) or not _is_matchup(other):
                        continue
                    other_pair = _matchup_name_pair(other)
                    if other_pair is None or (other_pair[0], other_pair[1]) != (pair[0], pair[1]):
                        continue
                    if not include_self and _event_id(other) == event_id:
                        continue
                    found.append(other)
                return found
        if not include_self:
            return []
        current = self._events.get(sport, {}).get(event_id or "")
        return [current] if current is not None else [event]

    def _publish_cluster(self, sport: str, event_id: str, cluster: list[dict], board: QuoteBoard, now: datetime) -> None:
        parsed = parse_pinnacle({"events": cluster}, sport, now)
        for label in parsed.unknown_periods:
            log_drop(logger, f"{sport}:{label}", "pinnacle period dropped %s %s", sport, label)
        self._funnel(sport, "ws", parsed)
        ids = {str(quote.source_event_id) for quote in parsed.quotes}
        ids.add(event_id)
        board.replace_event(self.book, sport, ids, parsed.quotes, now)

    def _store_sport(self, sport: str, events: list, now: datetime | None = None) -> None:
        store: dict[str, dict] = {}
        for event in events:
            if (
                not isinstance(event, dict)
                or not _feed_event(event)
                or not _valid_event(event)
            ):
                continue
            event_id = _event_id(event)
            if event_id is None:
                continue
            stored = dict(event)
            stored["event_id"] = event.get("event_id", event_id)
            store[event_id] = stored
        with self._lock:
            now = now or datetime.now(timezone.utc)
            added = [
                store[event_id]
                for event_id in store
                if (sport, event_id) not in self._logged_events
            ]
            self._events[sport] = store
            for event_id in store:
                self._logged_events[(sport, event_id)] = now
            for key, seen_at in list(self._logged_events.items()):
                if key[0] != sport or key[1] in store:
                    continue
                if now - seen_at > timedelta(seconds=60):
                    self._logged_events.pop(key, None)
        log_pinnacle_events(sport, added, now)

    def _publish(self, sport: str, board: QuoteBoard, now: datetime) -> None:
        with self._lock:
            events = list(self._events.get(sport, {}).values())
        parsed = parse_pinnacle({"events": events}, sport, now)
        for label in parsed.unknown_periods:
            log_drop(logger, f"{sport}:{label}", "pinnacle period dropped %s %s", sport, label)
        self._funnel(sport, "rest", parsed)
        board.replace_sport(self.book, sport, parsed.quotes, now)

    def _publish_merge(self, sport: str, board: QuoteBoard, now: datetime, events: list) -> None:
        parsed = parse_pinnacle({"events": events}, sport, now)
        for label in parsed.unknown_periods:
            log_drop(logger, f"{sport}:{label}", "pinnacle period dropped %s %s", sport, label)
        self._funnel(sport, "refresh", parsed)
        protected = board.merge_quotes(self.book, sport, parsed.quotes, now, self.protect)
        with self._lock:
            self._protected += protected


class LiveFeed:
    def __init__(self, source: PinnacleSource):
        self.source = source
        self.reconnect = True
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._refresh: threading.Thread | None = None
        self._read = self._read_network
        self._conn: _FeedConn | None = None
        self._conn_lock = threading.Lock()

    def start(self, board: QuoteBoard) -> None:
        if self._thread is not None:
            return
        self._board = board
        self._thread = threading.Thread(target=self._run, name="pinnacle-ws", daemon=True)
        self._thread.start()
        interval = getattr(self.source, "refresh_interval", 0.0)
        if interval > 0:
            self._refresh = threading.Thread(
                target=self._refresh_loop,
                args=(board, interval),
                name="pinnacle-refresh",
                daemon=True,
            )
            self._refresh.start()

    @property
    def connected(self) -> bool:
        """True while a feed socket is open. Silence on it is an unchanged price."""
        with self._conn_lock:
            return self._conn is not None

    def kick(self) -> None:
        """Closes the open socket so the reader exits and reconnects with a backfill."""
        with self._conn_lock:
            conn = self._conn
        if conn is None:
            return
        logger.warning("pinnacle WebSocket kick")
        conn.close()

    def stop(self) -> None:
        self._stop.set()
        self.reconnect = False
        self.kick()
        thread = self._refresh
        if thread is not None and thread.is_alive() and threading.current_thread() is not thread:
            thread.join(timeout=5)

    def _refresh_loop(self, board: QuoteBoard, interval: float) -> None:
        """Keeps the REST cadence at `interval` even when a request takes time."""
        next_at = time.monotonic() + interval
        while not self._stop.is_set():
            delay = next_at - time.monotonic()
            if delay > 0 and self._stop.wait(delay):
                return
            started = time.monotonic()
            try:
                self.source.refresh(board, datetime.now(timezone.utc))
            except Exception:
                logger.warning("pinnacle refresh failed")
            next_at = started + interval
            if next_at < time.monotonic():
                next_at = time.monotonic()

    def _run(self) -> None:
        delay = 1.0
        attempt = 0
        while not self._stop.is_set() and self.reconnect:
            opened = time.monotonic()
            try:
                self._read(reconnect=attempt > 0)
                delay = 1.0
                why = "closed"
            except Exception as exc:
                if not self.reconnect or self._stop.is_set():
                    break
                why = f"{type(exc).__name__}: {exc}"
            else:
                if not self.reconnect or self._stop.is_set():
                    break
            logger.warning(
                "pinnacle WebSocket reconnect #%s after %.1fs (%s)",
                attempt + 1,
                time.monotonic() - opened,
                why,
            )
            if self._stop.wait(delay):
                break
            delay = min(delay * 2, 30)
            attempt += 1

    def _read_network(self, reconnect: bool = False) -> None:
        host = urlparse(self.source.api.base).hostname or "pinnapi.com"
        conn = _open_feed(host, self.source.api.key)
        with self._conn_lock:
            self._conn = conn
        try:
            if conn.denied is not None:
                # log_raw("ws", conn.denied, url=FEED_URL, status=conn.status)
                self.source.handle(conn.denied, self._board, datetime.now(timezone.utc))
                return
            self.source.begin_bootstrap(self.source.sports)
            message = self.source.subscribe_message()
            _send_text(conn, json.dumps(message))
            logger.info(
                "pinnacle ws subscribe ids=%s sports=%s",
                message.get("sport_ids"),
                ",".join(sport for sport, sid in SPORT_IDS.items() if sid in (message.get("sport_ids") or [])),
            )
            self.source.backfill_later(self._board)
            while not self._stop.is_set() and self.reconnect:
                text = _recv_text(conn)
                if text is None:
                    return
                try:
                    message = json.loads(text)
                except json.JSONDecodeError:
                    # log_raw("ws", text, url=FEED_URL)
                    continue
                if not isinstance(message, dict):
                    # log_raw("ws", message, url=FEED_URL)
                    continue
                # log_raw("ws", message, url=FEED_URL)
                action = self.source.handle(message, self._board, datetime.now(timezone.utc))
                if action == "pong":
                    _send_text(conn, json.dumps({"type": "pong"}))
                elif action == "stop":
                    return
        finally:
            with self._conn_lock:
                if self._conn is conn:
                    self._conn = None
            conn.close()


def _cap_rps(rps: float) -> float:
    try:
        value = float(rps)
    except (TypeError, ValueError):
        return float(DEFAULT_RPS)
    if value <= 0:
        return float(DEFAULT_RPS)
    return min(value, float(SCALE_MAX_RPS))


def _cap_refresh(seconds: float) -> float:
    try:
        value = float(seconds)
    except (TypeError, ValueError):
        return float(DEFAULT_REFRESH)
    if value != value or value < 0:
        return 0.0
    return min(value, float(MAX_REFRESH))


class _FeedConn:
    def __init__(self, sock: socket.socket, buf: bytes = b""):
        self.sock = sock
        self.buf = buf
        self.denied: dict | None = None
        self.status: int | None = None
        self.last_frame_at = time.monotonic()

    def close(self) -> None:
        try:
            self.sock.close()
        except OSError:
            pass


def _open_feed(host: str, key: str) -> _FeedConn:
    raw = socket.create_connection((host, 443), timeout=10)
    tls = ssl.create_default_context().wrap_socket(raw, server_hostname=host)
    token = base64.b64encode(os.urandom(16)).decode("ascii")
    path = "/ws/feed?key=" + quote(key, safe="")
    tls.sendall(
        (
            f"GET {path} HTTP/1.1\r\n"
            f"Host: {host}\r\n"
            "Upgrade: websocket\r\n"
            "Connection: Upgrade\r\n"
            f"Sec-WebSocket-Key: {token}\r\n"
            "Sec-WebSocket-Version: 13\r\n"
            "\r\n"
        ).encode("ascii")
    )
    data = b""
    while b"\r\n\r\n" not in data:
        chunk = tls.recv(4096)
        if not chunk:
            break
        data += chunk
    head, _, rest = data.partition(b"\r\n\r\n")
    status_line = head.split(b"\r\n", 1)[0].decode("latin1", "replace")
    parts = status_line.split(" ", 2)
    status = int(parts[1]) if len(parts) > 1 and parts[1].isdigit() else 0
    conn = _FeedConn(tls, rest)
    conn.status = status
    if status == 101:
        tls.settimeout(FEED_READ_TIMEOUT)
        return conn
    body = rest
    length = 0
    for line in head.decode("latin1", "replace").split("\r\n")[1:]:
        if line.lower().startswith("content-length:"):
            length = int(line.split(":", 1)[1].strip() or 0)
    while len(body) < length:
        chunk = tls.recv(4096)
        if not chunk:
            break
        body += chunk
    text = body[: length or len(body)].decode("utf-8", "replace")
    try:
        payload = json.loads(text)
    except json.JSONDecodeError:
        payload = {"type": "error", "error": text[:200]}
    if not isinstance(payload, dict):
        payload = {"type": "error", "error": text[:200]}
    if status == 403 and payload.get("error") is None:
        payload = {"type": "error", "error": "plan_lacks_ws"}
    if "type" not in payload:
        payload = {"type": "error", **payload}
    conn.denied = payload
    return conn


def _send_text(conn: _FeedConn, text: str) -> None:
    payload = text.encode("utf-8")
    header = bytearray([0x81])
    size = len(payload)
    if size < 126:
        header.append(0x80 | size)
    elif size < 65536:
        header.append(0x80 | 126)
        header.extend(struct.pack("!H", size))
    else:
        header.append(0x80 | 127)
        header.extend(struct.pack("!Q", size))
    mask = os.urandom(4)
    header.extend(mask)
    masked = bytes(byte ^ mask[index % 4] for index, byte in enumerate(payload))
    conn.sock.sendall(bytes(header) + masked)


def _recv_text(conn: _FeedConn) -> str | None:
    fragments = bytearray()
    assembling = False
    while True:
        frame = _read_frame(conn)
        if frame is None:
            return None
        fin, opcode, payload = frame
        if opcode == 8:
            code = struct.unpack("!H", payload[:2])[0] if len(payload) >= 2 else None
            reason = payload[2:].decode("utf-8", "replace")
            logger.warning("pinnacle WebSocket closed by server code=%s reason=%r", code, reason)
            return None
        if opcode == 9:
            _send_control(conn, 0x8A, payload)
            continue
        if opcode == 10:
            continue
        if opcode == 1:
            fragments = bytearray(payload)
            assembling = True
        elif opcode == 0 and assembling:
            fragments.extend(payload)
        else:
            assembling = False
            continue
        if fin:
            return fragments.decode("utf-8", "replace")


def _send_control(conn: _FeedConn, opcode: int, payload: bytes) -> None:
    if len(payload) > 125:
        return
    header = bytearray([opcode, 0x80 | len(payload)])
    mask = os.urandom(4)
    header.extend(mask)
    masked = bytes(byte ^ mask[index % 4] for index, byte in enumerate(payload))
    conn.sock.sendall(bytes(header) + masked)


def _read_frame(conn: _FeedConn) -> tuple[bool, int, bytes] | None:
    header = _take(conn, 2)
    if header is None:
        return None
    fin = bool(header[0] & 0x80)
    opcode = header[0] & 0x0F
    masked = header[1] & 0x80
    length = header[1] & 0x7F
    if length == 126:
        extra = _take(conn, 2)
        if extra is None:
            return None
        length = struct.unpack("!H", extra)[0]
    elif length == 127:
        extra = _take(conn, 8)
        if extra is None:
            return None
        length = struct.unpack("!Q", extra)[0]
    mask = b""
    if masked:
        mask = _take(conn, 4) or b""
        if len(mask) != 4:
            return None
    payload = _take(conn, length) if length else b""
    if payload is None:
        return None
    if masked:
        payload = bytes(byte ^ mask[index % 4] for index, byte in enumerate(payload))
    conn.last_frame_at = time.monotonic()
    return fin, opcode, payload


def _take(conn: _FeedConn, count: int) -> bytes | None:
    while len(conn.buf) < count:
        try:
            chunk = conn.sock.recv(4096)
        except socket.timeout:
            # A quiet socket is normal between pushes, but a dead one never answers.
            if time.monotonic() - conn.last_frame_at > FEED_IDLE_LIMIT:
                logger.warning("pinnacle WebSocket idle for %.0fs", FEED_IDLE_LIMIT)
                return None
            continue
        if not chunk:
            logger.warning("pinnacle WebSocket connection ended without a close frame")
            return None
        conn.buf += chunk
    out = conn.buf[:count]
    conn.buf = conn.buf[count:]
    return out


def _feed_event(item: object) -> bool:
    return isinstance(item, dict) and (isinstance(item.get("periods"), dict) or _is_matchup(item))


def _event_id(rec: dict) -> str | None:
    value = rec.get("event_id")
    if value is None:
        value = rec.get("id")
    if value is None or value == "":
        return None
    return str(value)


def _market_parts(market: dict) -> tuple:
    return (
        str(market.get("type") or ""),
        str(market.get("period") or ""),
        str(bool(market.get("isAlternate"))),
        str(market.get("side") or ""),
    )


def _merge_markets(current: list, incoming: list) -> list:
    merged: list = []
    by_key: dict[str, int] = {}
    by_parts: dict[tuple, list[int]] = {}
    for market in current:
        if not isinstance(market, dict):
            continue
        index = len(merged)
        merged.append(market)
        key = str(market.get("key") or "")
        if key:
            by_key[key] = index
        by_parts.setdefault(_market_parts(market), []).append(index)
    for market in incoming:
        if not isinstance(market, dict):
            continue
        key = str(market.get("key") or "")
        if key and key in by_key:
            merged[by_key[key]] = market
            continue
        if not key:
            hits = by_parts.get(_market_parts(market), [])
            if len(hits) == 1:
                previous = merged[hits[0]]
                replacement = dict(market)
                if previous.get("key"):
                    replacement["key"] = previous["key"]
                merged[hits[0]] = replacement
                continue
        index = len(merged)
        merged.append(market)
        if key:
            by_key[key] = index
        by_parts.setdefault(_market_parts(market), []).append(index)
    return merged


def _merge_event(current: dict, rec: dict) -> dict:
    merged = dict(current)
    for key, value in rec.items():
        if key == "markets":
            continue
        if key == "periods" and isinstance(value, dict) and isinstance(merged.get("periods"), dict):
            periods = dict(merged["periods"])
            for period_key, period in value.items():
                if isinstance(period, dict) and isinstance(periods.get(period_key), dict):
                    periods[period_key] = _merge_dict(periods[period_key], period)
                else:
                    periods[period_key] = period
            merged["periods"] = periods
        else:
            merged[key] = value
    return merged


def _merge_dict(base: dict, patch: dict) -> dict:
    merged = dict(base)
    for key, value in patch.items():
        if isinstance(value, dict) and isinstance(merged.get(key), dict):
            merged[key] = {**merged[key], **value}
        else:
            merged[key] = value
    return merged


def _sport_of(drop: dict) -> str | None:
    sport_id = drop.get("sport_id")
    if sport_id in SPORT_BY_ID:
        return SPORT_BY_ID[sport_id]
    try:
        if int(sport_id) in SPORT_BY_ID:
            return SPORT_BY_ID[int(sport_id)]
    except (TypeError, ValueError):
        pass
    name = str(drop.get("sport") or "")
    if name in SPORT_IDS:
        return name
    return None
