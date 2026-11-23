"""Turns a Goldbet live snapshot into Quotes.

It does not read the site. The input is a BetburgerInfo whose opbookmaker is
goldbet-live. The failure envelope is {"ok": false}. {"ok": true, "items": []}
is a successful snapshot with no events.
"""

from __future__ import annotations

import json
import logging
import re
from dataclasses import dataclass, field
from datetime import datetime
from decimal import Decimal
from pathlib import Path

from .board import QuoteBoard
from .diag import log_drop
from .markets import derivative, goldbet_label, soft_allowed
from .models import (
    AWAY,
    AWAY_TOTAL,
    DOUBLE_CHANCE,
    DRAW,
    DRAW_NO_BET,
    EUROPEAN_HANDICAP,
    GAME_SPREAD,
    HOME,
    HOME_TOTAL,
    LINE_QUANT,
    MONEYLINE,
    ODDS_QUANT,
    ONE_TWO,
    ONE_X,
    OVER,
    PERIODS,
    SET_PERIODS,
    SET_SPREAD,
    SET_TOTAL,
    SPORTS,
    SPREAD,
    TOTAL,
    UNDER,
    X_TWO,
    GoldbetPick,
    Quote,
    parse_decimal,
)

logger = logging.getLogger("surebet")

_OUTCOME = re.compile(
    r"^(?P<kind>1X|X2|12|1|X|2|Over|Under|SetHome|SetAway|Home|Away|EhHome|EhDraw|EhAway|DnbHome|DnbAway)(?:\s+(?P<line>[+-]?\d+(?:[.,]\d+)?))?$",
    re.IGNORECASE,
)
_TEAM_OUTCOME = re.compile(
    r"^(?P<team>Home|Away)\s+(?P<kind>Over|Under)\s+(?P<line>[+-]?\d+(?:[.,]\d+)?)$",
    re.IGNORECASE,
)


@dataclass
class GoldbetParse:
    quotes: list[Quote]
    unknown_labels: list[str] = field(default_factory=list)


def _extra(value: object) -> dict:
    if isinstance(value, str):
        try:
            value = json.loads(value)
        except json.JSONDecodeError:
            return {}
    if isinstance(value, dict):
        return value
    return {}


def _field(item: dict, *names: str) -> object:
    for name in names:
        if name in item and item[name] not in (None, ""):
            return item[name]
    return None


def parse_goldbet(items: object, received_at: datetime) -> GoldbetParse:
    rows = items
    if isinstance(items, dict):
        rows = items.get("items", [])
    if not isinstance(rows, list):
        return GoldbetParse([])

    quotes: list[Quote] = []
    unknown: list[str] = []
    seen: set[str] = set()

    def push_unknown(label: str) -> None:
        if label not in seen:
            seen.add(label)
            unknown.append(label)

    for item in rows:
        if not isinstance(item, dict):
            continue
        op = str(item.get("opbookmaker") or item.get("opBookmaker") or "")
        if op.casefold() != "goldbet-live":
            continue
        bookmaker = item.get("bookmaker")
        if bookmaker not in (None, "") and str(bookmaker).casefold() != "goldbet":
            continue
        sport = str(item.get("sport") or "")
        if sport not in SPORTS:
            continue
        period = str(item.get("period") or "")
        if period not in PERIODS:
            continue
        extra = _extra(item.get("extra"))
        if extra.get("suspended") is True:
            continue
        home = _field(item, "homeTeam", "home_team", "home")
        away = _field(item, "awayTeam", "away_team", "away")
        raw_id = _field(item, "raw_id", "rawId", "eid")
        if home is None or away is None or raw_id is None:
            continue
        outcome = str(item.get("outcome") or "").strip()
        mark_name = _mark_name(extra)
        if mark_name and goldbet_label(sport, mark_name) is None:
            # The book named a market the allowlist does not hold. It never becomes a
            # quote, whatever its outcome text would have made of it.
            push_unknown(mark_name)
            continue
        parsed = _parse_outcome(outcome)
        if parsed is None:
            push_unknown(outcome or "(empty)")
            continue
        market, line, side = parsed
        if market == SPREAD:
            market = _scoped_spread(sport, extra)
        elif market == TOTAL and sport == "Tennis" and period in SET_PERIODS:
            market = SET_TOTAL
        if not soft_allowed(sport, market, period):
            # A market or period the soft book does not carry never becomes a quote.
            push_unknown(mark_name or outcome)
            continue
        odds = parse_decimal(item.get("odds"))
        if odds is None:
            continue
        odds = odds.quantize(ODDS_QUANT)
        if odds <= 1:
            continue
        score = str(extra.get("score") or "").replace(" ", "")
        label = _market_label(extra, outcome)
        if derivative(label):
            # A corner or cards market that arrives under a normal name never leaves
            # the adapter, whatever key the outcome would have given it.
            push_unknown(label)
            continue
        quotes.append(
            Quote(
                book="goldbet",
                sport=sport,
                source_event_id=str(raw_id),
                league=str(item.get("league") or ""),
                home=str(home),
                away=str(away),
                period=period,
                market=market,
                line=line,
                side=side,
                odds=odds,
                score=score,
                received_at=received_at,
                goldbet=_goldbet_pick(extra),
                label=label,
            )
        )
    return GoldbetParse(quotes, unknown)


def _mark_name(extra: dict) -> str:
    """The market name the book sent, if it sent one."""
    raw = extra.get("goldbet")
    if not isinstance(raw, dict):
        return ""
    return _text(raw.get("markName"))


def _market_label(extra: dict, outcome: str) -> str:
    """The market text the book sent, with the selection when it carries one."""
    raw = extra.get("goldbet")
    parts = [outcome]
    if isinstance(raw, dict):
        parts.append(_text(raw.get("markName")))
        parts.append(_text(raw.get("selName")))
        parts.append(_text(raw.get("spreadId")))
    return " ".join(part for part in parts if part)


def _text(value: object) -> str:
    if value is None:
        return ""
    return str(value).strip()


def _goldbet_pick(extra: dict) -> GoldbetPick | None:
    raw = extra.get("goldbet")
    if not isinstance(raw, dict):
        return None
    return GoldbetPick(
        sel_id=_text(raw.get("selId")),
        odds_id=_text(raw.get("oddsId")),
        mark_id=_text(raw.get("markId")),
        mark_type_id=_text(raw.get("markTypId")),
        sel_name=_text(raw.get("selName")),
        spread_id=_text(raw.get("spreadId")),
        mark_name=_text(raw.get("markName")),
        event_id=_text(raw.get("evtId")),
        discipline_id=_text(raw.get("disId")),
        aams_id=_text(raw.get("aamsId")),
        tournament_id=_text(raw.get("tId")),
        event_name=_text(raw.get("evtName")),
        sport_name=_text(raw.get("sportName")),
        first_team=_text(raw.get("firstTeam")),
        second_team=_text(raw.get("secondTeam")),
        league_name=_text(raw.get("tName")),
    )


def _scoped_spread(sport: str, extra: dict) -> str:
    scope = str(extra.get("lineScope") or "")
    raw = extra.get("goldbet")
    name = str(raw.get("markName") or "") if isinstance(raw, dict) else ""
    folded = name.casefold()
    if not scope:
        if "gioch" in folded or "game" in folded:
            scope = "game"
        elif "set" in folded:
            scope = "set"
    if sport == "Tennis" and scope == "game":
        return GAME_SPREAD
    if sport == "Tennis" and scope == "set":
        return SET_SPREAD
    return SPREAD


def _parse_outcome(outcome: str) -> tuple[str, Decimal | None, str] | None:
    team = _TEAM_OUTCOME.match(outcome.strip())
    if team:
        line = parse_decimal(team.group("line"))
        if line is None or line <= 0:
            return None
        market = HOME_TOTAL if team.group("team").casefold() == "home" else AWAY_TOTAL
        side = OVER if team.group("kind").casefold() == "over" else UNDER
        return market, line.quantize(LINE_QUANT), side
    match = _OUTCOME.match(outcome)
    if not match:
        return None
    kind = match.group("kind").casefold()
    line_raw = match.group("line")
    line = parse_decimal(line_raw) if line_raw else None
    if kind in {"1x", "x2", "12"}:
        if line is not None:
            return None
        side = {"1x": ONE_X, "x2": X_TWO, "12": ONE_TWO}[kind]
        return DOUBLE_CHANCE, None, side
    if kind in {"1", "x", "2"}:
        if line is not None:
            return None
        side = {"1": HOME, "x": DRAW, "2": AWAY}[kind]
        return MONEYLINE, None, side
    if kind in {"dnbhome", "dnbaway"}:
        if line is not None:
            return None
        return DRAW_NO_BET, None, HOME if kind == "dnbhome" else AWAY
    if kind in {"ehhome", "ehdraw", "ehaway"}:
        if line is None:
            return None
        side = {"ehhome": HOME, "ehdraw": DRAW, "ehaway": AWAY}[kind]
        return EUROPEAN_HANDICAP, line.quantize(LINE_QUANT), side
    if line is None:
        return None
    line = line.quantize(LINE_QUANT)
    if kind in {"over", "under"}:
        if line <= 0:
            return None
        side = OVER if kind == "over" else UNDER
        return TOTAL, line, side
    if kind == "home":
        return SPREAD, line, HOME
    return SPREAD, (-line).quantize(LINE_QUANT), AWAY


class GoldbetFileSource:
    book = "goldbet"

    def __init__(self, path: str | Path, sports: tuple[str, ...] = SPORTS):
        self.path = Path(path)
        self.sports = sports
        self._sig: tuple[int, int] | None = None

    def poll(self, board: QuoteBoard, now: datetime) -> None:
        if not self.path.exists():
            board.fail_book(self.book, self.sports)
            self._sig = None
            return
        stat = self.path.stat()
        sig = (stat.st_mtime_ns, stat.st_size)
        if sig == self._sig:
            return
        try:
            payload = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            logger.warning("could not read the goldbet snapshot")
            board.fail_book(self.book, self.sports)
            self._sig = sig
            return
        if isinstance(payload, dict) and payload.get("ok") is False:
            logger.warning("goldbet snapshot is in a failed state")
            board.fail_book(self.book, self.sports)
            self._sig = sig
            return
        parsed = parse_goldbet(payload, now)
        for label in parsed.unknown_labels:
            log_drop(logger, label, "goldbet label dropped %s", label)
        board.replace_book(self.book, parsed.quotes, now, self.sports)
        self._sig = sig
