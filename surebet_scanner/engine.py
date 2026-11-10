"""Sums implied probability using each book's best odds per side."""

from __future__ import annotations

from dataclasses import replace
from datetime import datetime
from decimal import Decimal
from itertools import product

from .config import Settings
from .expand import collect_cross_market, collect_handicap_middles
from .match import MatchedEvent
from .page_filter import keep
from .models import (
    AWAY,
    DOUBLE_CHANCE,
    DRAW,
    DRAW_NO_BET,
    EUROPEAN_HANDICAP,
    HOME,
    MONEYLINE,
    ONE_TWO,
    ONE_X,
    OVER,
    SET_TOTAL,
    TOTAL,
    UNDER,
    X_TWO,
    CycleResult,
    Leg,
    Quote,
    Surebet,
    line_token,
)
from .names import parse_score

_ONE = Decimal(1)
_TWO = Decimal(2)
_SOCCER_PERIODS = frozenset({"FT", "1H", "2H"})
_SOCCER_DC_PERIODS = _SOCCER_PERIODS
_BASKET_TOTAL_PERIODS = frozenset({"1H", "2H", "Q1", "Q2", "Q3", "Q4"})
_TENNIS_SET_PERIODS = frozenset({"Set1", "Set2", "Set3", "Set4", "Set5"})


class SurebetEngine:
    def __init__(self, settings: Settings):
        self.settings = settings
        self.open: dict[str, Surebet] = {}

    def update(self, matches: list[MatchedEvent], now: datetime, specs=None) -> CycleResult:
        """Scan the matched events.

        Without specs every quote is scanned. With specs, each filter is scanned on
        its own: only the quotes that its sports, periods, books and odds range
        allow are compared, so the best pair is the best pair inside that filter.
        What a filter then keeps is merged, so filters never mix their choices.
        """
        if specs is None:
            found, views, compared = self._scan(matches, now)
            view_list = views
        else:
            found = {}
            merged: dict[str, Surebet] = {}
            compared = 0
            for spec in specs:
                part_found, part_views, part_compared = self._scan(_restrict(matches, spec), now)
                compared = max(compared, part_compared)
                # The age rule is judged when the page or tips show a row. Judging it
                # here would drop a new row before it could ever grow old.
                rule = replace(spec, min_age=None, max_age=None)
                for item in part_found.values():
                    if keep(item, rule, now):
                        _take_best(found, item)
                for item in part_views:
                    if keep(item, rule, now):
                        _take_best(merged, item)
            view_list = list(merged.values())
        closed = tuple(item for key, item in self.open.items() if key not in found)
        self.open = found
        return CycleResult(tuple(found.values()), closed, compared, tuple(view_list))

    def _scan(
        self, matches: list[MatchedEvent], now: datetime
    ) -> tuple[dict[str, Surebet], list[Surebet], int]:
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
                # A quarter line splits both legs into halves, so it needs the half-win
                # arithmetic and stays out. A whole line refunds both legs when the total
                # lands on it: no loss, zero profit in that one case, so it is flagged.
                # A three-way market like the European handicap never pushes.
                structure = ""
                if sides == (OVER, UNDER) and chosen[0].line is not None:
                    if not _is_single_line(chosen[0].line):
                        continue
                    if not _is_half_line(chosen[0].line):
                        structure = "win+lose|push+push"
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
                        structure=structure,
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
                    structure=structure,
                )
            _collect_middles(event, now, flags, self.settings, self.open, found, views)
            collect_handicap_middles(event, now, flags, self.settings, self.open, found, views)
            collect_cross_market(event, now, flags, self.settings, self.open, found, views)
            if event.sport == "Soccer":
                for period in ("FT", "1H", "2H"):
                    _collect_double_chance(event, period, now, flags, self.settings, self.open, found, views)
        return found, views, compared


def _restrict(matches: list[MatchedEvent], spec) -> list[MatchedEvent]:
    """Keep only the quotes one filter can use; its other rules apply to the result."""
    restricted: list[MatchedEvent] = []
    for event in matches:
        if event.sport not in spec.sports:
            continue
        quotes = [
            quote
            for quote in event.quotes
            if quote.period in spec.periods
            and quote.book in spec.books
            and (spec.min_odds is None or quote.odds >= spec.min_odds)
            and (spec.max_odds is None or quote.odds <= spec.max_odds)
        ]
        if quotes:
            restricted.append(replace(event, quotes=quotes))
    return restricted


def _take_best(target: dict[str, Surebet], item: Surebet) -> None:
    """Two filters can find the same id; the higher profit stays."""
    current = target.get(item.id)
    if current is None or item.profit > current.profit:
        target[item.id] = item


_DC_PAIRS = (
    ("DC-01", "goldbet", MONEYLINE, HOME, "pinnacle", DOUBLE_CHANCE, X_TWO),
    ("DC-02", "pinnacle", MONEYLINE, HOME, "goldbet", DOUBLE_CHANCE, X_TWO),
    ("DC-03", "goldbet", MONEYLINE, DRAW, "pinnacle", DOUBLE_CHANCE, ONE_TWO),
    ("DC-04", "pinnacle", MONEYLINE, DRAW, "goldbet", DOUBLE_CHANCE, ONE_TWO),
    ("DC-05", "goldbet", MONEYLINE, AWAY, "pinnacle", DOUBLE_CHANCE, ONE_X),
    ("DC-06", "pinnacle", MONEYLINE, AWAY, "goldbet", DOUBLE_CHANCE, ONE_X),
)


def _collect_double_chance(event, period, now, flags, settings, opened, found, views) -> None:
    if period not in _SOCCER_DC_PERIODS:
        return
    for code, book_a, market_a, side_a, book_b, market_b, side_b in _DC_PAIRS:
        left = _priced(event, book_a, market_a, side_a, period, now, settings.max_leg_age)
        right = _priced(event, book_b, market_b, side_b, period, now, settings.max_leg_age)
        if left is None or right is None:
            continue
        implied = _ONE / left.odds + _ONE / right.odds
        if implied >= 1:
            continue
        profit = _ONE / implied - 1
        identity = f"{event.id}|{period}|{code}|"
        legs = (_dc_leg(left, implied), _dc_leg(right, implied))
        views.append(_dc_surebet(event, identity, period, code, legs, profit, now, flags))
        if profit < settings.min_profit:
            continue
        previous = opened.get(identity)
        detected = previous.detected_at if previous else now
        found[identity] = _dc_surebet(event, identity, period, code, legs, profit, detected, flags)


def _priced(event: MatchedEvent, book: str, market: str, side: str, period: str, now: datetime, max_age) -> Quote | None:
    chosen = None
    for quote in event.quotes:
        if quote.book != book or quote.market != market or quote.side != side or quote.period != period:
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


def _dc_surebet(event, identity, period, market, legs, profit, detected, flags) -> Surebet:
    return Surebet(
        id=identity,
        sport=event.sport,
        league=event.league,
        home=event.home,
        away=event.away,
        period=period,
        market=market,
        line="",
        legs=legs,
        profit=profit,
        detected_at=detected,
        flags=flags,
    )


def _collect_middles(event, now, flags, settings, opened, found, views) -> None:
    """Collect the pairs where the lower line is Over and the upper line is Under.

    Each line is a whole or half line, so a leg is settled in one step. A half
    line never pushes; a whole line pushes when the score equals it, and the
    pushed stake is refunded while the other leg still pays. The two outer cases
    are the lowest net, so their net is the profit ratio and the push and the
    band only pay more. The reversed orientation loses twice and a quarter line
    is split into two halves, so neither is admitted.
    """
    grouped: dict[tuple[str, str], dict[str, dict[Decimal, list[Quote]]]] = {}
    for quote in event.quotes:
        if quote.line is None or quote.side not in {OVER, UNDER}:
            continue
        if _required_sides(event.sport, quote.market, quote.period) != (OVER, UNDER):
            continue
        if now - quote.received_at > settings.max_leg_age:
            continue
        if not _is_single_line(quote.line):
            continue
        sides = grouped.setdefault((quote.period, quote.market), {})
        sides.setdefault(quote.side, {}).setdefault(quote.line, []).append(quote)
    for (period, market), sides in grouped.items():
        over = sides.get(OVER)
        under = sides.get(UNDER)
        if not over or not under:
            continue
        for lower in sorted(over):
            for upper in sorted(under):
                if upper <= lower:
                    continue
                chosen = _middle_choice(_best(over[lower]), _best(under[upper]))
                if chosen is None:
                    continue
                _middle_view(event, period, market, lower, upper, chosen, now, flags, settings, opened, found, views)


def _middle_view(event, period, market, lower, upper, chosen, now, flags, settings, opened, found, views) -> None:
    """A pushed leg only gets its stake back, so the two outer cases are the lowest."""
    implied = _ONE / chosen[0].odds + _ONE / chosen[1].odds
    profit = _ONE / implied - 1
    middle = _TWO / implied - 1
    size = upper - lower
    line = f"{line_token(lower)}-{line_token(upper)}"
    identity = f"{event.id}|{period}|{market}|{line}"
    legs = (_middle_leg(chosen[0], implied), _middle_leg(chosen[1], implied))
    views.append(
        _middle_surebet(event, identity, period, market, line, legs, profit, now, flags, middle, size)
    )
    if implied >= 1 or profit < settings.min_profit:
        return
    previous = opened.get(identity)
    detected = previous.detected_at if previous else now
    found[identity] = _middle_surebet(
        event, identity, period, market, line, legs, profit, detected, flags, middle, size
    )


def _middle_choice(over: list[Quote], under: list[Quote]) -> tuple[Quote, Quote] | None:
    """Pick the highest profit pair whose legs come from different books."""
    winner: tuple[Quote, Quote] | None = None
    winner_implied: Decimal | None = None
    for over_quote in over:
        for under_quote in under:
            if over_quote.book == under_quote.book:
                continue
            implied = _ONE / over_quote.odds + _ONE / under_quote.odds
            if winner_implied is None or implied < winner_implied:
                winner = (over_quote, under_quote)
                winner_implied = implied
    return winner


def _middle_leg(quote: Quote, implied: Decimal) -> Leg:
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
        line=line_token(quote.line),
        market=quote.market,
        period=quote.period,
    )


def _middle_surebet(
    event, identity, period, market, line, legs, profit, detected, flags, middle, size
) -> Surebet:
    return Surebet(
        id=identity,
        sport=event.sport,
        league=event.league,
        home=event.home,
        away=event.away,
        period=period,
        market=market,
        line=line,
        legs=legs,
        profit=profit,
        detected_at=detected,
        flags=flags,
        kind="middle",
        middle=middle,
        middle_size=size,
    )


def _is_half_line(line: Decimal) -> bool:
    """A half line like 2.5 never pushes, so a same-line pair is settled either way."""
    doubled = line * 2
    return doubled == doubled.to_integral_value() and line % 1 != 0


def _is_single_line(line: Decimal) -> bool:
    """A whole or half line is settled in one step; a quarter line is split in two.

    A half line like 2.5 never pushes. A whole line like 2 pushes when the score
    equals it, and the pushed stake is refunded while the other leg still pays.
    A quarter line like 2.25 is split into two halves and needs the half-win and
    half-loss arithmetic, so it stays out.
    """
    doubled = line * 2
    return doubled == doubled.to_integral_value()


def _required_sides(sport: str, market: str, period: str) -> tuple[str, ...] | None:
    if sport == "Soccer" and period in _SOCCER_PERIODS:
        if market == TOTAL:
            return (OVER, UNDER)
        if market == DRAW_NO_BET:
            return (HOME, AWAY)
        if market in {MONEYLINE, EUROPEAN_HANDICAP}:
            return (HOME, DRAW, AWAY)
        return None
    if sport == "Basketball" and market == TOTAL and period in _BASKET_TOTAL_PERIODS:
        return (OVER, UNDER)
    if sport == "Tennis" and market == TOTAL and period == "FT":
        return (OVER, UNDER)
    if sport == "Tennis" and market == SET_TOTAL and period in _TENNIS_SET_PERIODS:
        return (OVER, UNDER)
    return None


def _best(quotes: list[Quote]) -> list[Quote]:
    """Keep each book's best quote so cross-book combinations stay possible."""
    chosen: dict[str, Quote] = {}
    for quote in quotes:
        current = chosen.get(quote.book)
        if current is None or quote.odds > current.odds:
            chosen[quote.book] = quote
    return list(chosen.values())


def _choose(sides: tuple[str, ...], options: dict[str, list[Quote]]) -> tuple[Quote, ...] | None:
    """Pick the highest profit combination whose legs come from two or more books."""
    winner: tuple[Quote, ...] | None = None
    winner_implied: Decimal | None = None
    for combo in product(*(options[side] for side in sides)):
        if len({quote.book for quote in combo}) < 2:
            continue
        implied = sum((_ONE / quote.odds) for quote in combo)
        if winner_implied is None or implied < winner_implied:
            winner = combo
            winner_implied = implied
    return winner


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
