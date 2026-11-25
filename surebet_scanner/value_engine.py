"""Pure value tips: Goldbet selections with positive EV vs Pinnacle fair odds.

Replaces the surebet/middle open path for the live scanner. Matching, score
gates and page filters stay the same; a tip opens when EV is available and at
least ``min_ev`` (percent), not when an arb exists.
"""

from __future__ import annotations

from dataclasses import replace
from datetime import datetime
from decimal import Decimal

from .config import Settings
from .diag import NULL_STATS
from .ev import SUPPORTED_MARKETS, calculate
from .match import MatchedEvent
from .models import (
    AWAY,
    DRAW,
    DRAW_NO_BET,
    EUROPEAN_HANDICAP,
    HOME,
    MONEYLINE,
    OVER,
    TOTAL,
    UNDER,
    CycleResult,
    Leg,
    Quote,
    Surebet,
    line_token,
)
from .page_filter import keep, reject_reason
from .scan_common import _restrict, _score_gate, _score_reason

_ONE = Decimal(1)
_HUNDRED = Decimal(100)
_SOCCER_PERIODS = frozenset({"FT", "1H"})
_BASKET_TOTAL_PERIODS = frozenset({"1H", "Q1", "Q2", "Q3"})

# Markets the value path may tip. Same contract as the product allow-table.
VALUE_CONTRACT: dict[str, dict[str, frozenset[str]]] = {
    "Soccer": {
        TOTAL: _SOCCER_PERIODS,
        DRAW_NO_BET: _SOCCER_PERIODS,
        MONEYLINE: _SOCCER_PERIODS,
        EUROPEAN_HANDICAP: _SOCCER_PERIODS,
    },
    "Basketball": {TOTAL: _BASKET_TOTAL_PERIODS},
}

_MARKET_SIDES: dict[str, tuple[str, ...]] = {
    TOTAL: (OVER, UNDER),
    DRAW_NO_BET: (HOME, AWAY),
    MONEYLINE: (HOME, DRAW, AWAY),
    EUROPEAN_HANDICAP: (HOME, DRAW, AWAY),
}


class ValueEngine:
    """Scans matched events for Goldbet value bets against Pinnacle."""

    def __init__(self, settings: Settings):
        self.settings = settings
        self.open: dict[str, Surebet] = {}
        self.stats = NULL_STATS

    def update(self, matches: list[MatchedEvent], now: datetime, specs=None) -> CycleResult:
        stats = self.stats
        stats.begin(now)
        min_ev = _min_ev_floor(self.settings)

        if specs is None:
            stats.scope = "all"
            found, views, compared = self._scan(matches, now, min_ev)
        else:
            stats.describe_filters(specs)
            found = {}
            merged: dict[str, Surebet] = {}
            compared = 0
            for index, spec in enumerate(specs):
                stats.scope = f"filter{index}"
                floor = spec.min_ev if getattr(spec, "min_ev", None) is not None else min_ev
                part_found, part_views, part_compared = self._scan(
                    _restrict(matches, spec, stats), now, floor
                )
                compared = max(compared, part_compared)
                rule = replace(spec, min_age=None, max_age=None)
                for item in part_found.values():
                    reason = reject_reason(item, rule, now)
                    if reason is None:
                        stats.count("result", "kept", item.sport, item.period, item.market, item.id)
                        _take_best(found, item)
                    else:
                        stats.item("filter", reason, item)
                for item in part_views:
                    if keep(item, rule, now):
                        _take_best(merged, item)
            view_list = list(merged.values())
            closed = tuple(item for key, item in self.open.items() if key not in found)
            self._log_closed(closed, matches, now)
            stats.scope = "all"
            stats.end_cycle()
            self.open = found
            return CycleResult(tuple(found.values()), closed, compared, tuple(view_list))

        closed = tuple(item for key, item in self.open.items() if key not in found)
        self._log_closed(closed, matches, now)
        stats.end_cycle()
        self.open = found
        return CycleResult(tuple(found.values()), closed, compared, tuple(views))

    def _log_closed(self, closed, matches, now) -> None:
        stats = self.stats
        if not stats.enabled or not closed:
            return
        for item in closed:
            reason = stats.why_gone(item.id)
            if reason is None:
                alive = any(item.id.startswith(event.id + "|") for event in matches)
                reason = "lifecycle:event_unmatched" if not alive else "lifecycle:candidate_gone"
            life = (now - item.detected_at).total_seconds()
            stats.gauge("open_lifetime_s", 1, life, life)
            stats.item("closed", reason.replace(":", "_"), item)

    def _scan(
        self, matches: list[MatchedEvent], now: datetime, min_ev: Decimal
    ) -> tuple[dict[str, Surebet], list[Surebet], int]:
        stats = self.stats
        found: dict[str, Surebet] = {}
        views: list[Surebet] = []
        compared = 0
        for event in matches:
            if not _score_ok(event, self.settings, stats):
                continue
            gold_quotes = [
                quote
                for quote in event.quotes
                if quote.book == "goldbet" and _value_allowed(event.sport, quote)
            ]
            for quote in gold_quotes:
                if now - quote.received_at > self.settings.max_leg_age:
                    stats.drop("scan", "goldbet_stale", event, quote.period, quote.market)
                    continue
                compared += 1
                candidate = _candidate(event, quote, now)
                ev = calculate(candidate, event, now, self.settings.max_leg_age, source="value")
                item = replace(candidate, ev=ev, profit=_profit_from_ev(ev))
                views.append(item)
                if not ev.available or ev.ev_percent is None:
                    stats.item("scan", ev.reason or "ev_unavailable", item, False)
                    continue
                stats.gauge(f"best_ev_pct_{event.sport}", 1, float(ev.ev_percent), float(ev.ev_percent))
                if ev.ev_percent < min_ev:
                    stats.item("scan", "below_min_ev", item, False)
                    continue
                previous = self.open.get(item.id)
                detected = previous.detected_at if previous else now
                found[item.id] = replace(item, detected_at=detected)
        return found, views, compared


def _min_ev_floor(settings: Settings) -> Decimal:
    value = getattr(settings, "min_ev", None)
    return value if value is not None else Decimal(0)


def _profit_from_ev(ev) -> Decimal:
    if ev is None or ev.ev_percent is None:
        return Decimal(0)
    return ev.ev_percent / _HUNDRED


def _value_allowed(sport: str, quote: Quote) -> bool:
    periods = VALUE_CONTRACT.get(sport, {}).get(quote.market)
    if periods is None or quote.period not in periods:
        return False
    if quote.market not in SUPPORTED_MARKETS:
        return False
    sides = _MARKET_SIDES.get(quote.market)
    return sides is not None and quote.side in sides


def _candidate(event: MatchedEvent, gold: Quote, now: datetime) -> Surebet:
    line = line_token(gold.line)
    identity = f"{event.id}|{gold.period}|{gold.market}|{line}|{gold.side}"
    pin = _best_pin(event.quotes, gold)
    legs = [
        Leg(
            book="goldbet",
            side=gold.side,
            odds=gold.odds,
            stake=_ONE,
            received_at=gold.received_at,
            source_event_id=gold.source_event_id,
            home=gold.home,
            away=gold.away,
            goldbet=gold.goldbet,
            line=line,
            market=gold.market,
            period=gold.period,
        )
    ]
    if pin is not None:
        legs.append(
            Leg(
                book="pinnacle",
                side=pin.side,
                odds=pin.odds,
                stake=Decimal(0),
                received_at=pin.received_at,
                source_event_id=pin.source_event_id,
                home=pin.home,
                away=pin.away,
                line=line_token(pin.line),
                market=pin.market,
                period=pin.period,
            )
        )
    return Surebet(
        id=identity,
        sport=event.sport,
        league=event.league,
        home=event.home,
        away=event.away,
        period=gold.period,
        market=gold.market,
        line=line,
        legs=tuple(legs),
        profit=Decimal(0),
        detected_at=now,
        flags=(),
        kind="value",
    )


def _best_pin(quotes, gold: Quote) -> Quote | None:
    same = [
        quote
        for quote in quotes
        if quote.book == "pinnacle"
        and quote.side == gold.side
        and quote.period == gold.period
        and quote.market == gold.market
        and line_token(quote.line) == line_token(gold.line)
    ]
    if not same:
        return None
    return max(same, key=lambda quote: (quote.received_at, quote.odds))


def _score_ok(event: MatchedEvent, settings: Settings, stats) -> bool:
    tolerance = settings.score_tolerance_for(event.sport)
    allowed, _flags = _score_gate(event, settings.require_score, tolerance)
    if allowed:
        return True
    reason = _score_reason(event, tolerance)
    stats.drop("scan", reason, event)
    return False


def _take_best(bucket: dict[str, Surebet], item: Surebet) -> None:
    current = bucket.get(item.id)
    if current is None or item.profit > current.profit:
        bucket[item.id] = item
