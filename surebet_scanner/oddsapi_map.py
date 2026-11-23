"""Maps Odds-API.io WebSocket / REST odds into board Quotes.

Soft book stays named `goldbet` so tip gate, page, and client contracts do not
change. Selection ids from the page scrape are not available here, so a stable
synthetic GoldbetPick is attached so tips can leave the gate during A/B runs.
"""

from __future__ import annotations

from dataclasses import dataclass, replace
from datetime import datetime
from decimal import Decimal, InvalidOperation
from typing import Iterable

from .markets import derivative
from .models import (
    AWAY,
    DOUBLE_CHANCE,
    DRAW,
    DRAW_NO_BET,
    EUROPEAN_HANDICAP,
    GoldbetPick,
    HOME,
    LINE_QUANT,
    MONEYLINE,
    ODDS_QUANT,
    ONE_TWO,
    ONE_X,
    OVER,
    Quote,
    SET_TOTAL,
    TOTAL,
    UNDER,
    X_TWO,
)

SOFT_BOOK = "goldbet"

# Odds-API sport slug / name → internal sport.
SPORT_BY_TOKEN = {
    "football": "Soccer",
    "soccer": "Soccer",
    "basketball": "Basketball",
    "tennis": "Tennis",
}

# The exact Odds-API market names that may become a market, per sport. A name that
# is not written here is refused whatever it looks like, so "Corners Totals",
# "Bookings Totals", "Totals (Aces)" or "Totals Regulation" never pass as Totals.
# The same name means different things per sport (tennis "Totals" counts sets,
# "Totals (Games)" counts games), so each sport has its own table. Asian Spreads
# stay out: only the three-way European handicap (home key = hdp) is mapped.
_SET_ORDINALS = (("1st", "Set1"), ("2nd", "Set2"), ("3rd", "Set3"), ("4th", "Set4"), ("5th", "Set5"))
_MARKET_PERIOD: dict[str, dict[str, tuple[str, str]]] = {
    "Soccer": {
        "ml": (MONEYLINE, "FT"),
        "ml ht": (MONEYLINE, "1H"),
        "ml 2h": (MONEYLINE, "2H"),
        "totals": (TOTAL, "FT"),
        "totals ht": (TOTAL, "1H"),
        "totals 2h": (TOTAL, "2H"),
        "double chance": (DOUBLE_CHANCE, "FT"),
        "double chance ht": (DOUBLE_CHANCE, "1H"),
        "double chance 2h": (DOUBLE_CHANCE, "2H"),
        "draw no bet": (DRAW_NO_BET, "FT"),
        "draw no bet ht": (DRAW_NO_BET, "1H"),
        "draw no bet 2h": (DRAW_NO_BET, "2H"),
        "european handicap": (EUROPEAN_HANDICAP, "FT"),
        "european handicap ht": (EUROPEAN_HANDICAP, "1H"),
        "european handicap 2h": (EUROPEAN_HANDICAP, "2H"),
    },
    "Basketball": {
        # Two-way and including overtime, like the Pinnacle match lines.
        "ml": (MONEYLINE, "FT"),
        "totals": (TOTAL, "FT"),
        "totals ht": (TOTAL, "1H"),
        "totals 2h": (TOTAL, "2H"),
        "totals 1q": (TOTAL, "Q1"),
        "totals 2q": (TOTAL, "Q2"),
        "totals 3q": (TOTAL, "Q3"),
        "totals 4q": (TOTAL, "Q4"),
    },
    "Tennis": {
        "ml": (MONEYLINE, "FT"),
        "totals (games)": (TOTAL, "FT"),
        **{f"ml {word} set": (MONEYLINE, period) for word, period in _SET_ORDINALS},
        **{f"totals {word} set": (SET_TOTAL, period) for word, period in _SET_ORDINALS},
    },
}
_DISPLAY = {
    "ml": "ML",
    "ht": "HT",
    "2h": "2H",
    "1q": "1Q",
    "2q": "2Q",
    "3q": "3Q",
    "4q": "4Q",
}


def market_names() -> tuple[str, ...]:
    """Every name the tables accept, spelled the way Odds-API sends it (for `markets=`)."""
    names: dict[str, None] = {}
    for table in _MARKET_PERIOD.values():
        for key in table:
            words = [_DISPLAY.get(word, word.capitalize() if word.isalpha() else word) for word in key.split(" ")]
            text = " ".join(words).replace("(games)", "(Games)")
            names[text] = None
    return tuple(names)


@dataclass
class EventMeta:
    """Teams / sport / score remembered for thin odds frames."""

    event_id: str
    sport: str
    home: str
    away: str
    league: str = ""
    score: str = ""
    status: str = ""


@dataclass(frozen=True)
class OddsApiParse:
    quotes: tuple[Quote, ...]
    event_id: str
    bookie: str
    unknown_markets: tuple[str, ...] = ()


def sport_from_payload(raw) -> str | None:
    """Internal sport name from a slug, display name, or sport object."""
    if isinstance(raw, dict):
        for key in ("slug", "name"):
            mapped = sport_from_payload(raw.get(key))
            if mapped:
                return mapped
        return None
    text = str(raw or "").strip()
    if not text:
        return None
    return SPORT_BY_TOKEN.get(text.casefold())


def score_text(scores) -> str:
    """`home-away` from an Odds-API scores object, or empty."""
    if not isinstance(scores, dict):
        return ""
    home = scores.get("home")
    away = scores.get("away")
    if home is None or away is None:
        return ""
    return f"{home}-{away}".replace(" ", "")


def event_meta_from_row(row: dict) -> EventMeta | None:
    """Builds catalog metadata from a REST event or a rich WS frame."""
    if not isinstance(row, dict):
        return None
    event_id = str(row.get("id") or "").strip()
    home = str(row.get("home") or "").strip()
    away = str(row.get("away") or "").strip()
    sport = sport_from_payload(row.get("sport"))
    if not (event_id and home and away and sport):
        return None
    league = ""
    raw_league = row.get("league")
    if isinstance(raw_league, dict):
        league = str(raw_league.get("name") or "").strip()
    elif raw_league:
        league = str(raw_league).strip()
    return EventMeta(
        event_id=event_id,
        sport=sport,
        home=home,
        away=away,
        league=league,
        score=score_text(row.get("scores")),
        status=str(row.get("status") or "").strip().casefold(),
    )


def parse_market_name(name: object, sport: str) -> tuple[str, str] | None:
    """Internal (market, period) for an Odds-API market name, or None if unused."""
    text = " ".join(str(name or "").split())
    if derivative(text):
        return None
    return _MARKET_PERIOD.get(sport, {}).get(text.casefold())


def quotes_from_odds_message(
    message: dict,
    meta: EventMeta,
    received_at: datetime,
    *,
    book: str = SOFT_BOOK,
    bookie_allow: frozenset[str] | None = None,
) -> OddsApiParse:
    """Turns one created/updated odds frame into Quotes for the soft book."""
    bookie = str(message.get("bookie") or "").strip()
    event_id = str(message.get("id") or meta.event_id).strip()
    if bookie_allow is not None and bookie.casefold() not in bookie_allow:
        return OddsApiParse((), event_id, bookie)
    markets = message.get("markets")
    if not isinstance(markets, list):
        return OddsApiParse((), event_id, bookie)
    url = str(message.get("url") or "").strip()
    quotes: list[Quote] = []
    unknown: list[str] = []
    for market_row in markets:
        if not isinstance(market_row, dict):
            continue
        name = str(market_row.get("name") or "").strip()
        parsed = parse_market_name(name, meta.sport)
        if parsed is None:
            if name:
                unknown.append(name)
            continue
        market, period = parsed
        rows = market_row.get("odds")
        if not isinstance(rows, list):
            continue
        for row in rows:
            if not isinstance(row, dict):
                continue
            quotes.extend(
                _quotes_from_line(
                    row,
                    market=market,
                    period=period,
                    label=name,
                    meta=meta,
                    event_id=event_id,
                    received_at=received_at,
                    book=book,
                    url=url,
                )
            )
    return OddsApiParse(tuple(quotes), event_id, bookie, tuple(dict.fromkeys(unknown)))


def restamp_scores(quotes: Iterable[Quote], score: str, received_at: datetime) -> list[Quote]:
    """Same quotes with a new score stamp (score channel)."""
    text = (score or "").strip()
    return [replace(quote, score=text or quote.score, received_at=received_at) for quote in quotes]


def _quotes_from_line(
    row: dict,
    *,
    market: str,
    period: str,
    label: str,
    meta: EventMeta,
    event_id: str,
    received_at: datetime,
    book: str,
    url: str,
) -> list[Quote]:
    line = _line(row.get("hdp"))
    out: list[Quote] = []
    if market == DOUBLE_CHANCE:
        sides = (
            (ONE_X, row.get("1X") or row.get("1x")),
            (ONE_TWO, row.get("12")),
            (X_TWO, row.get("X2") or row.get("x2")),
        )
    elif market in {TOTAL, SET_TOTAL}:
        if line is None or line <= 0:
            return out
        sides = ((OVER, row.get("over")), (UNDER, row.get("under")))
    elif market == MONEYLINE:
        three_way = _odds(row.get("draw")) is not None
        if three_way != (meta.sport == "Soccer"):
            # Soccer 1X2 needs its draw; elsewhere a draw means a three-way result,
            # not the two-way line Pinnacle quotes.
            return out
        sides = ((HOME, row.get("home")), (DRAW, row.get("draw")), (AWAY, row.get("away")))
        if meta.sport != "Soccer":
            sides = (sides[0], sides[2])
    elif market == DRAW_NO_BET:
        sides = ((HOME, row.get("home")), (AWAY, row.get("away")))
    elif market == EUROPEAN_HANDICAP:
        # Three-way only. The home key is hdp, matching Pinnacle's European home line.
        if line is None or _odds(row.get("draw")) is None:
            return out
        sides = ((HOME, row.get("home")), (DRAW, row.get("draw")), (AWAY, row.get("away")))
    else:
        return out
    if market in {MONEYLINE, DOUBLE_CHANCE, DRAW_NO_BET}:
        line = None
    for side, raw_odds in sides:
        odds = _odds(raw_odds)
        if odds is None:
            continue
        pick = _pick(
            meta,
            event_id=event_id,
            market=market,
            period=period,
            side=side,
            line=line,
            label=label,
            link=_side_link(row, side) or url,
        )
        out.append(
            Quote(
                book=book,
                sport=meta.sport,
                source_event_id=event_id,
                league=meta.league,
                home=meta.home,
                away=meta.away,
                period=period,
                market=market,
                line=line,
                side=side,
                odds=odds,
                score=meta.score,
                received_at=received_at,
                goldbet=pick,
                label=label,
            )
        )
    return out


def _side_link(row: dict, side: str) -> str:
    if side == HOME:
        return str(row.get("homeLink") or "").strip()
    if side == AWAY:
        return str(row.get("awayLink") or "").strip()
    if side == DRAW:
        return str(row.get("drawLink") or "").strip()
    return ""


def _pick(
    meta: EventMeta,
    *,
    event_id: str,
    market: str,
    period: str,
    side: str,
    line: Decimal | None,
    label: str,
    link: str,
) -> GoldbetPick:
    line_token = "" if line is None else format(line, "f")
    sel = f"{period}:{market}:{side}:{line_token}"
    return GoldbetPick(
        sel_id=sel,
        odds_id=link,
        mark_id=label,
        mark_type_id="oddsapi",
        sel_name=side,
        spread_id=line_token,
        mark_name=label,
        event_id=event_id,
        discipline_id=meta.sport,
        aams_id="",
        tournament_id="",
        event_name=f"{meta.home} - {meta.away}",
        sport_name=meta.sport,
        first_team=meta.home,
        second_team=meta.away,
        league_name=meta.league,
    )


def _odds(raw) -> Decimal | None:
    if raw is None or raw == "":
        return None
    try:
        value = Decimal(str(raw).replace(",", "."))
    except (InvalidOperation, ValueError):
        return None
    if value <= 1:
        return None
    return value.quantize(ODDS_QUANT)


def _line(raw) -> Decimal | None:
    if raw is None or raw == "":
        return None
    try:
        return Decimal(str(raw).replace(",", ".")).quantize(LINE_QUANT)
    except (InvalidOperation, ValueError):
        return None
