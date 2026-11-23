"""Goldbet may enter a surebet only when it beats Pinnacle on the same selection.

Same selection means the same period, market, line and side on the matched event.
A Goldbet price that is equal to or below Pinnacle, or that has no fresh Pinnacle
counterpart, is removed before the engine runs, so every market the boards allow
(same-line, middle, handicap middle, double chance, cross-market) obeys the rule.
"""

from __future__ import annotations

from datetime import datetime, timedelta
from decimal import Decimal

from .models import Quote, line_token


def goldbet_beats_pinnacle(
    quotes: list[Quote],
    now: datetime,
    max_age: timedelta,
) -> list[Quote]:
    """Keeps every non-goldbet quote, and only goldbet quotes that beat Pinnacle.

    The Pinnacle bar is the highest fresh price on that exact period, market, line
    and side. Without a fresh bar the goldbet quote cannot prove an edge, so it
    is dropped.
    """
    pinnacle: dict[tuple[str, str, str, str], Decimal] = {}
    for quote in quotes:
        if quote.book != "pinnacle":
            continue
        if now - quote.received_at > max_age:
            continue
        key = _selection_key(quote)
        current = pinnacle.get(key)
        if current is None or quote.odds > current:
            pinnacle[key] = quote.odds

    kept: list[Quote] = []
    for quote in quotes:
        if quote.book != "goldbet":
            kept.append(quote)
            continue
        if now - quote.received_at > max_age:
            continue
        bar = pinnacle.get(_selection_key(quote))
        if bar is not None and quote.odds > bar:
            kept.append(quote)
    return kept


def _selection_key(quote: Quote) -> tuple[str, str, str, str]:
    return (quote.period, quote.market, line_token(quote.line), quote.side)
