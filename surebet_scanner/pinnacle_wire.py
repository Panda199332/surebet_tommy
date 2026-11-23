"""Wire form of one Pinnacle quote, shared by the hub and its clients.

A quote carries an age in milliseconds instead of an absolute timestamp, so a
client on a machine with a different clock still computes the same freshness.
"""

from __future__ import annotations

from datetime import datetime, timedelta

from .models import Quote, line_token, parse_decimal

BOOK = "pinnacle"


def quote_key(quote: Quote) -> tuple[str, str, str, str, str]:
    return (
        str(quote.source_event_id),
        quote.period,
        quote.market,
        quote.side,
        line_token(quote.line),
    )


def quote_signature(quote: Quote) -> tuple:
    """What makes a quote new to a client; a restamp alone is not a change."""
    return (
        quote.odds,
        line_token(quote.line),
        quote.score,
        quote.label,
        quote.league,
        quote.home,
        quote.away,
    )


def to_wire(quote: Quote, now: datetime) -> dict:
    age_ms = int(max(0.0, (now - quote.received_at).total_seconds()) * 1000)
    return {
        "sport": quote.sport,
        "eid": str(quote.source_event_id),
        "league": quote.league,
        "home": quote.home,
        "away": quote.away,
        "period": quote.period,
        "market": quote.market,
        "line": line_token(quote.line) or None,
        "side": quote.side,
        "odds": format(quote.odds, "f"),
        "score": quote.score,
        "label": quote.label,
        "age_ms": age_ms,
    }


def from_wire(row: dict, now: datetime) -> Quote | None:
    if not isinstance(row, dict):
        return None
    sport = str(row.get("sport") or "")
    event_id = str(row.get("eid") or "")
    period = str(row.get("period") or "")
    market = str(row.get("market") or "")
    side = str(row.get("side") or "")
    odds = parse_decimal(row.get("odds"))
    if not (sport and event_id and period and market and side and odds is not None):
        return None
    if odds <= 1:
        return None
    line = parse_decimal(row.get("line"))
    try:
        age_ms = max(0, int(row.get("age_ms") or 0))
    except (TypeError, ValueError):
        age_ms = 0
    return Quote(
        book=BOOK,
        sport=sport,
        source_event_id=event_id,
        league=str(row.get("league") or ""),
        home=str(row.get("home") or ""),
        away=str(row.get("away") or ""),
        period=period,
        market=market,
        line=line,
        side=side,
        odds=odds,
        score=str(row.get("score") or ""),
        received_at=now - timedelta(milliseconds=age_ms),
        label=str(row.get("label") or ""),
    )


def quotes_from_wire(rows, now: datetime) -> list[Quote]:
    if not isinstance(rows, list):
        return []
    found = (from_wire(row, now) for row in rows)
    return [quote for quote in found if quote is not None]
