"""Shared scan helpers: score gate, filter restrict, market contract."""

from __future__ import annotations

from dataclasses import replace

from .diag import NULL_STATS
from .match import MatchedEvent
from .models import (
    AWAY,
    DRAW,
    DRAW_NO_BET,
    EUROPEAN_HANDICAP,
    HOME,
    MONEYLINE,
    OVER,
    SET_PERIODS,
    SET_TOTAL,
    TOTAL,
    UNDER,
)
from .names import parse_score, parsed_scores_compatible

_SOCCER_PERIODS = frozenset({"FT", "1H"})
_BASKET_TOTAL_PERIODS = frozenset({"1H", "Q1", "Q2", "Q3"})
_TENNIS_SET_PERIODS = SET_PERIODS
_NONE: frozenset[str] = frozenset()

# Markets the screenshots cover, and the periods each one runs in.
_MARKET_CONTRACT: dict[str, dict[str, frozenset[str]]] = {
    "Soccer": {
        TOTAL: _SOCCER_PERIODS,
        DRAW_NO_BET: _SOCCER_PERIODS,
        MONEYLINE: _SOCCER_PERIODS,
        EUROPEAN_HANDICAP: _SOCCER_PERIODS,
    },
    "Basketball": {TOTAL: _BASKET_TOTAL_PERIODS},
    "Tennis": {TOTAL: frozenset({"FT"}), SET_TOTAL: _TENNIS_SET_PERIODS},
}

_MARKET_SIDES: dict[str, tuple[str, ...]] = {
    TOTAL: (OVER, UNDER),
    SET_TOTAL: (OVER, UNDER),
    DRAW_NO_BET: (HOME, AWAY),
    MONEYLINE: (HOME, DRAW, AWAY),
    EUROPEAN_HANDICAP: (HOME, DRAW, AWAY),
}


def _restrict(matches: list[MatchedEvent], spec, stats=NULL_STATS) -> list[MatchedEvent]:
    """Keep only the quotes one filter can use; its other rules apply to the result."""
    restricted: list[MatchedEvent] = []
    for event in matches:
        if event.sport not in spec.sports:
            stats.drop("restrict", "sport", event)
            continue
        quotes = []
        for quote in event.quotes:
            if quote.period not in spec.periods:
                stats.count("restrict", "period", quote.sport, quote.period, quote.market, event.id)
            elif quote.book not in spec.books:
                stats.count("restrict", "book", quote.sport, quote.period, quote.market, event.id)
            elif spec.min_odds is not None and quote.odds < spec.min_odds:
                stats.count("restrict", "min_odds", quote.sport, quote.period, quote.market, event.id)
            elif spec.max_odds is not None and quote.odds > spec.max_odds:
                stats.count("restrict", "max_odds", quote.sport, quote.period, quote.market, event.id)
            else:
                quotes.append(quote)
        if quotes:
            restricted.append(replace(event, quotes=quotes))
        else:
            stats.drop("restrict", "no_quote_left", event)
    return restricted


def market_supported(sport: str, market: str, period: str) -> bool:
    """Whether the approved markets cover this sport, market and period."""
    return period in _MARKET_CONTRACT.get(sport, {}).get(market, _NONE)


def _required_sides(sport: str, market: str, period: str) -> tuple[str, ...] | None:
    """The sides a market needs on the same line, or None when it is out of scope."""
    if not market_supported(sport, market, period):
        return None
    return _MARKET_SIDES[market]


def _scores_within_tolerance(
    present: list[tuple[int, int]], tolerance: int
) -> bool:
    """True when every pair of book scores is exact or a one-side lag within tolerance."""
    if len(present) < 2:
        return True
    for i, left in enumerate(present):
        for right in present[i + 1 :]:
            if not parsed_scores_compatible(left, right, tolerance):
                return False
    return True


def _score_reason(event: MatchedEvent, tolerance: int = 2) -> str:
    """Why the score gate refused the event, for the drop log."""
    parsed = [parse_score(score) for score in event.scores.values()]
    present = [item for item in parsed if item is not None]
    if len(present) >= 2 and not _scores_within_tolerance(present, tolerance):
        return "score_mismatch"
    return "score_missing"


def _score_gate(
    event: MatchedEvent, require_score: bool, tolerance: int = 2
) -> tuple[bool, tuple[str, ...]]:
    present = []
    missing = False
    for score in event.scores.values():
        parsed = parse_score(score)
        if parsed is None:
            missing = True
            continue
        present.append(parsed)
    if len(present) >= 2 and not _scores_within_tolerance(present, tolerance):
        return False, ()
    if missing or len(event.scores) < 2:
        if require_score:
            return False, ()
        return True, ("scoreUnknown",)
    return True, ()
