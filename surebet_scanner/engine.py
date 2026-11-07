"""Sums implied probability using the best odds per side."""

from __future__ import annotations

from datetime import datetime
from decimal import Decimal
from itertools import product

from .config import Settings
from .match import MatchedEvent
from .models import (
    AWAY,
    AWAY_TOTAL,
    DOUBLE_CHANCE,
    DRAW,
    HOME,
    HOME_TOTAL,
    MONEYLINE,
    ONE_TWO,
    ONE_X,
    OVER,
    GAME_SPREAD,
    SET_SPREAD,
    SET_TOTAL,
    SPREAD,
    TOTAL,
    UNDER,
    X_TWO,
    CycleResult,
    Leg,
    Quote,
    Surebet,
)
from .names import parse_score

_ONE = Decimal(1)
SUREBET_MARKETS = frozenset({MONEYLINE, TOTAL, SPREAD, GAME_SPREAD, HOME_TOTAL, AWAY_TOTAL})
SUREBET_PERIODS = frozenset({"FT"})
_TENNIS_SET_PERIODS = frozenset({"Set1", "Set2", "Set3", "Set4", "Set5"})
_SOCCER_HALF_MARKETS = frozenset({MONEYLINE, TOTAL, HOME_TOTAL, AWAY_TOTAL})
_TEAM_TOTALS = frozenset({HOME_TOTAL, AWAY_TOTAL})
_BASKETBALL_HALF_PERIODS = frozenset({"1H", "2H"})
_BASKETBALL_QUARTER_PERIODS = frozenset({"Q1", "Q2", "Q3", "Q4"})
_BASKETBALL_HALF_MARKETS = frozenset({MONEYLINE, TOTAL, SPREAD})
_BASKETBALL_QUARTER_MARKETS = frozenset({TOTAL, SPREAD, MONEYLINE})


class SurebetEngine:
    def __init__(self, settings: Settings):
        self.settings = settings
        self.open: dict[str, Surebet] = {}

    def update(self, matches: list[MatchedEvent], now: datetime) -> CycleResult:
        found: dict[str, Surebet] = {}
        views: list[Surebet] = []
        compared = 0
        for event in matches:
            allowed, flags = _score_gate(event, self.settings.require_score)
            if not allowed:
                continue
            grouped: dict[tuple, list[Quote]] = {}
            for quote in event.quotes:
                grouped.setdefault(quote.key, []).append(quote)
            for key, rows in grouped.items():
                fresh = [
                    quote
                    for quote in rows
                    if now - quote.received_at <= self.settings.max_leg_age
                ]
                sides = _required_sides(event.sport, key.market, key.period)
                if sides is None:
                    continue
                by_side: dict[str, list[Quote]] = {side: [] for side in sides}
                for quote in fresh:
                    if quote.side in by_side:
                        by_side[quote.side].append(quote)
                if any(not by_side[side] for side in sides):
                    continue
                compared += 1
                options = {side: _best(by_side[side]) for side in sides}
                chosen = _choose(sides, options)
                if chosen is None:
                    continue
                implied = sum((_ONE / quote.odds) for quote in chosen)
                profit = _ONE / implied - 1
                identity = f"{event.id}|{key.period}|{key.market}|{key.line}"
                legs = tuple(
                    Leg(
                        book=quote.book,
                        side=quote.side,
                        odds=quote.odds,
                        stake=(_ONE / quote.odds) / implied,
                        received_at=quote.received_at,
                        source_event_id=quote.source_event_id,
                        home=quote.home,
                        away=quote.away,
                        goldbet=quote.goldbet,
                    )
                    for quote in chosen
                )
                views.append(
                    Surebet(
                        id=identity,
                        sport=event.sport,
                        league=event.league,
                        home=event.home,
                        away=event.away,
                        period=key.period,
                        market=key.market,
                        line=key.line,
                        legs=legs,
                        profit=profit,
                        detected_at=now,
                        flags=flags,
                    )
                )
                if implied >= 1 or profit < self.settings.min_profit:
                    continue
                previous = self.open.get(identity)
                detected = previous.detected_at if previous else now
                found[identity] = Surebet(
                    id=identity,
                    sport=event.sport,
                    league=event.league,
                    home=event.home,
                    away=event.away,
                    period=key.period,
                    market=key.market,
                    line=key.line,
                    legs=legs,
                    profit=profit,
                    detected_at=detected,
                    flags=flags,
                )
            if event.sport == "Soccer":
                _collect_double_chance(event, now, flags, self.settings, self.open, found, views)
        closed = tuple(item for key, item in self.open.items() if key not in found)
        self.open = found
        return CycleResult(tuple(found.values()), closed, compared, tuple(views))


_DC_PAIRS = (
    ("DC-01", "goldbet", MONEYLINE, HOME, "pinnacle", DOUBLE_CHANCE, X_TWO),
    ("DC-02", "pinnacle", MONEYLINE, HOME, "goldbet", DOUBLE_CHANCE, X_TWO),
    ("DC-03", "goldbet", MONEYLINE, DRAW, "pinnacle", DOUBLE_CHANCE, ONE_TWO),
    ("DC-04", "pinnacle", MONEYLINE, DRAW, "goldbet", DOUBLE_CHANCE, ONE_TWO),
    ("DC-05", "goldbet", MONEYLINE, AWAY, "pinnacle", DOUBLE_CHANCE, ONE_X),
    ("DC-06", "pinnacle", MONEYLINE, AWAY, "goldbet", DOUBLE_CHANCE, ONE_X),
)


def _collect_double_chance(event, now, flags, settings, opened, found, views) -> None:
    for code, book_a, market_a, side_a, book_b, market_b, side_b in _DC_PAIRS:
        left = _priced(event, book_a, market_a, side_a, now, settings.max_leg_age)
        right = _priced(event, book_b, market_b, side_b, now, settings.max_leg_age)
        if left is None or right is None:
            continue
        implied = _ONE / left.odds + _ONE / right.odds
        if implied >= 1:
            continue
        profit = _ONE / implied - 1
        identity = f"{event.id}|FT|{code}|"
        legs = (_dc_leg(left, implied), _dc_leg(right, implied))
        views.append(_dc_surebet(event, identity, code, legs, profit, now, flags))
        if profit < settings.min_profit:
            continue
        previous = opened.get(identity)
        detected = previous.detected_at if previous else now
        found[identity] = _dc_surebet(event, identity, code, legs, profit, detected, flags)


def _priced(event: MatchedEvent, book: str, market: str, side: str, now: datetime, max_age) -> Quote | None:
    chosen = None
    for quote in event.quotes:
        if quote.book != book or quote.market != market or quote.side != side or quote.period != "FT":
            continue
        if now - quote.received_at > max_age:
            continue
        if chosen is None or quote.odds > chosen.odds:
            chosen = quote
    return chosen


def _dc_leg(quote: Quote, implied: Decimal) -> Leg:
    return Leg(
        book=quote.book,
        side=quote.side,
        odds=quote.odds,
        stake=(_ONE / quote.odds) / implied,
        received_at=quote.received_at,
        source_event_id=quote.source_event_id,
        home=quote.home,
        away=quote.away,
        goldbet=quote.goldbet,
    )


def _dc_surebet(event, identity, market, legs, profit, detected, flags) -> Surebet:
    return Surebet(
        id=identity,
        sport=event.sport,
        league=event.league,
        home=event.home,
        away=event.away,
        period="FT",
        market=market,
        line="",
        legs=legs,
        profit=profit,
        detected_at=detected,
        flags=flags,
    )


def _required_sides(sport: str, market: str, period: str) -> tuple[str, ...] | None:
    if market not in SUREBET_MARKETS:
        return None
    if market == SPREAD and sport not in {"Basketball", "Soccer"}:
        return None
    if market == SPREAD and sport == "Soccer" and period != "FT":
        return None
    if market == GAME_SPREAD and not (sport == "Tennis" and period == "FT"):
        return None
    if market in _TEAM_TOTALS and sport == "Soccer" and period not in {"FT", "1H"}:
        return None
    if market in _TEAM_TOTALS and sport == "Basketball" and period != "FT":
        return None
    if market in _TEAM_TOTALS and sport not in {"Soccer", "Basketball"}:
        return None
    tennis_set = sport == "Tennis" and market == MONEYLINE and period in _TENNIS_SET_PERIODS
    soccer_half = sport == "Soccer" and period == "1H" and market in _SOCCER_HALF_MARKETS
    basketball_half = (
        sport == "Basketball" and period in _BASKETBALL_HALF_PERIODS and market in _BASKETBALL_HALF_MARKETS
    )
    basketball_quarter = (
        sport == "Basketball"
        and period in _BASKETBALL_QUARTER_PERIODS
        and market in _BASKETBALL_QUARTER_MARKETS
    )
    if period not in SUREBET_PERIODS and not tennis_set and not soccer_half and not basketball_half and not basketball_quarter:
        return None
    if market == MONEYLINE and sport == "Soccer":
        return None
    if market in {TOTAL, SET_TOTAL, HOME_TOTAL, AWAY_TOTAL}:
        return (OVER, UNDER)
    if market in {MONEYLINE, SPREAD, SET_SPREAD, GAME_SPREAD}:
        return (HOME, AWAY)
    return None


def _best(quotes: list[Quote]) -> list[Quote]:
    best_odds = max(quote.odds for quote in quotes)
    chosen: dict[str, Quote] = {}
    for quote in quotes:
        if quote.odds == best_odds and quote.book not in chosen:
            chosen[quote.book] = quote
    return list(chosen.values())


def _choose(sides: tuple[str, ...], options: dict[str, list[Quote]]) -> tuple[Quote, ...] | None:
    winner: tuple[tuple[str, ...], tuple[Quote, ...]] | None = None
    for combo in product(*(options[side] for side in sides)):
        books = tuple(sorted({quote.book for quote in combo}))
        if len(books) < 2:
            continue
        if winner is None or books < winner[0]:
            winner = (books, combo)
    if winner is None:
        return None
    return winner[1]


def _score_gate(event: MatchedEvent, require_score: bool) -> tuple[bool, tuple[str, ...]]:
    present = []
    missing = False
    for score in event.scores.values():
        parsed = parse_score(score)
        if parsed is None:
            missing = True
            continue
        present.append(parsed)
    if len(present) >= 2 and any(item != present[0] for item in present[1:]):
        return False, ()
    if missing or len(event.scores) < 2:
        if require_score:
            return False, ()
        return True, ("scoreUnknown",)
    return True, ()
