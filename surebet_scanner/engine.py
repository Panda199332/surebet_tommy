"""Sums implied probability using each book's best odds per side."""

from __future__ import annotations

from dataclasses import replace
from datetime import datetime
from decimal import Decimal
from bisect import bisect_right
from itertools import product

from .config import Settings
from .expand import collect_cross_market
from .match import MatchedEvent
from .diag import NULL_STATS
from .middle_audit import log_middle_audit
from .page_filter import keep, reject_reason
from .models import (
    AWAY,
    DOUBLE_CHANCE,
    DRAW,
    DRAW_NO_BET,
    EUROPEAN_HANDICAP,
    GAME_SPREAD,
    HOME,
    MONEYLINE,
    ONE_TWO,
    ONE_X,
    OVER,
    SET_PERIODS,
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
    line_token,
)
from .names import parse_score, parsed_scores_compatible

_ONE = Decimal(1)
_TWO = Decimal(2)
_SOCCER_PERIODS = frozenset({"FT", "1H"})
_SOCCER_DC_PERIODS = _SOCCER_PERIODS
_BASKET_TOTAL_PERIODS = frozenset({"1H", "Q1", "Q2", "Q3"})
_TENNIS_SET_PERIODS = SET_PERIODS
_NONE: frozenset[str] = frozenset()
# The markets the screenshots cover, and the periods each one runs in. This is the
# whole contract with the client: a market outside it is out of scope, not a defect.
# Asian handicap stays a cross-market leg only. European handicap is a three-way
# surebet on its own line; double chance is paired with moneyline below.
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
_CROSS_ONLY_MARKETS = frozenset({DOUBLE_CHANCE, SPREAD})
_MARKET_SIDES: dict[str, tuple[str, ...]] = {
    TOTAL: (OVER, UNDER),
    SET_TOTAL: (OVER, UNDER),
    DRAW_NO_BET: (HOME, AWAY),
    MONEYLINE: (HOME, DRAW, AWAY),
    EUROPEAN_HANDICAP: (HOME, DRAW, AWAY),
}


class SurebetEngine:
    def __init__(self, settings: Settings):
        self.settings = settings
        self.open: dict[str, Surebet] = {}
        self.stats = NULL_STATS
        self._cycle_outside: set[tuple[str, str, str]] = set()
        self._outside: frozenset[tuple[str, str, str]] = frozenset()

    def update(self, matches: list[MatchedEvent], now: datetime, specs=None) -> CycleResult:
        """Scan the matched events.

        Without specs every quote is scanned. With specs, each filter is scanned on
        its own: only the quotes that its sports, periods, books and odds range
        allow are compared, so the best pair is the best pair inside that filter.
        What a filter then keeps is merged, so filters never mix their choices.
        """
        stats = self.stats
        stats.begin(now)
        self._cycle_outside = set()

        if specs is None:
            stats.scope = "all"
            found, views, compared = self._scan(matches, now)
            view_list = views
        else:
            stats.describe_filters(specs)
            found = {}
            merged: dict[str, Surebet] = {}
            compared = 0
            for index, spec in enumerate(specs):
                stats.scope = f"filter{index}"
                part_found, part_views, part_compared = self._scan(
                    _restrict(matches, spec, stats, now, self.settings.max_leg_age),
                    now,
                    spec.compare_same_line,
                )
                compared = max(compared, part_compared)
                # The age rule is judged when the page or tips show a row. Judging it
                # here would drop a new row before it could ever grow old.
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
        self._note_outside()
        stats.scope = "all"
        stats.end_cycle()
        self.open = found
        return CycleResult(tuple(found.values()), closed, compared, tuple(view_list))

    def _note_outside(self) -> None:
        """Writes once which markets the board carries that the screenshots do not cover.

        It is one line per change instead of one drop count per cycle, so the log
        says what is missing without pretending it is a lost surebet.
        """
        stats = self.stats
        if not stats.enabled:
            return
        current = frozenset(self._cycle_outside)
        if current == self._outside:
            return
        self._outside = current
        if not current:
            stats.note("markets outside the contract: none")
            return
        listed = ", ".join(f"{sport} {market} {period}" for sport, market, period in sorted(current))
        stats.note(f"markets outside the contract: {listed}")

    def _log_closed(self, closed, matches, now) -> None:
        """Says why each surebet that was open last cycle is gone."""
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
        self, matches: list[MatchedEvent], now: datetime, same_line_checked: bool = True
    ) -> tuple[dict[str, Surebet], list[Surebet], int]:
        stats = self.stats
        found: dict[str, Surebet] = {}
        views: list[Surebet] = []
        compared = 0
        for event in matches:
            tolerance = self.settings.score_tolerance_for(event.sport)
            allowed, flags = _score_gate(
                event,
                self.settings.require_score,
                tolerance,
            )
            if not same_line_checked:
                flags = flags + ("same_line_skipped",)
            if not allowed:
                reason = _score_reason(event, tolerance)
                stats.drop("scan", reason, event)
                stats.detail(
                    ("scan", reason, event.id),
                    lambda: f"stage=scan reason={reason} {event.sport} {event.home} vs {event.away} scores={event.scores}",
                )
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
                    # Cross-market legs are in scope but never scanned alone.
                    if key.market not in _CROSS_ONLY_MARKETS:
                        # Out of scope rather than lost: the screenshots do not offer it.
                        self._cycle_outside.add((event.sport, key.market, key.period))
                    continue
                by_side: dict[str, list[Quote]] = {side: [] for side in sides}
                for quote in fresh:
                    if quote.side in by_side:
                        by_side[quote.side].append(quote)
                absent = [side for side in sides if not by_side[side]]
                if absent:
                    stale = len(rows) - len(fresh)
                    why = "missing_side_" + "+".join(absent) + ("_stale_quotes" if stale else "")
                    stats.drop("scan", why, event, key.period, key.market)
                    continue
                compared += 1
                options = {side: _best(by_side[side]) for side in sides}
                chosen = _choose(sides, options)
                if chosen is None:
                    books = "+".join(sorted({quote.book for quote in fresh}))
                    stats.drop("scan", f"single_book_{books}", event, key.period, key.market)
                    continue
                # A quarter line splits both legs into halves, so it needs the half-win
                # arithmetic and stays out. A whole line refunds both legs when the total
                # lands on it: no loss, zero profit in that one case, so it is flagged.
                # A three-way market like the European handicap never pushes.
                structure = ""
                if sides == (OVER, UNDER) and chosen[0].line is not None:
                    if not _is_single_line(chosen[0].line):
                        stats.drop("scan", "quarter_line_unsupported", event, key.period, key.market)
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
                        line=line_token(quote.line),
                        market=quote.market,
                        period=quote.period,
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
                stats.gauge(f"best_profit_pct_{event.sport}", 1, float(profit * 100), float(profit * 100))
                if implied >= 1:
                    stats.count("scan", "not_profitable", event.sport, key.period, key.market, identity)
                    continue
                if profit < self.settings.min_profit:
                    stats.item("scan", "below_min_profit", views[-1])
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
            _collect_middles(event, now, flags, self.settings, self.open, found, views, stats)
            collect_cross_market(event, now, flags, self.settings, self.open, found, views, stats)
            if event.sport == "Soccer":
                for period in ("FT", "1H"):
                    _collect_double_chance(event, period, now, flags, self.settings, self.open, found, views, stats)
        return found, views, compared


def _same_line_bar(quote: Quote, event: MatchedEvent, now: datetime | None, max_age) -> Decimal | None:
    if now is None or max_age is None:
        return None
    best: Decimal | None = None
    line = line_token(quote.line)
    for other in event.quotes:
        if (
            other.book != "pinnacle"
            or other.sport != quote.sport
            or other.period != quote.period
            or other.market != quote.market
            or other.side != quote.side
            or line_token(other.line) != line
        ):
            continue
        if now - other.received_at > max_age:
            continue
        if best is None or other.odds > best:
            best = other.odds
    return best


def _restrict(
    matches: list[MatchedEvent], spec, stats=NULL_STATS, now: datetime | None = None, max_age=None
) -> list[MatchedEvent]:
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
            elif quote.book == "goldbet" and spec.compare_same_line:
                bar = _same_line_bar(quote, event, now, max_age)
                if bar is None:
                    stats.count("restrict", "same_line_missing", quote.sport, quote.period, quote.market, event.id)
                    continue
                diff = quote.odds - bar
                if spec.min_same_line_diff is not None and diff < spec.min_same_line_diff:
                    stats.count("restrict", "same_line_diff_low", quote.sport, quote.period, quote.market, event.id)
                    continue
                if spec.max_same_line_diff is not None and diff > spec.max_same_line_diff:
                    stats.count("restrict", "same_line_diff_high", quote.sport, quote.period, quote.market, event.id)
                    continue
                quotes.append(quote)
            else:
                quotes.append(quote)
        if quotes:
            restricted.append(replace(event, quotes=quotes))
        else:
            stats.drop("restrict", "no_quote_left", event)
    return restricted


def _take_best(target: dict[str, Surebet], item: Surebet) -> None:
    """Two filters can find the same id; the higher profit stays."""
    current = target.get(item.id)
    if current is None or item.profit > current.profit:
        target[item.id] = item


# Both orientations: goldbet moneyline vs pinnacle DC, and goldbet DC vs pinnacle
# moneyline. Same tip codes so the page filter still treats them as double chance.
_DC_PAIRS = (
    ("DC-01", "goldbet", MONEYLINE, HOME, "pinnacle", DOUBLE_CHANCE, X_TWO),
    ("DC-01", "pinnacle", MONEYLINE, HOME, "goldbet", DOUBLE_CHANCE, X_TWO),
    ("DC-03", "goldbet", MONEYLINE, DRAW, "pinnacle", DOUBLE_CHANCE, ONE_TWO),
    ("DC-03", "pinnacle", MONEYLINE, DRAW, "goldbet", DOUBLE_CHANCE, ONE_TWO),
    ("DC-05", "goldbet", MONEYLINE, AWAY, "pinnacle", DOUBLE_CHANCE, ONE_X),
    ("DC-05", "pinnacle", MONEYLINE, AWAY, "goldbet", DOUBLE_CHANCE, ONE_X),
)


def _collect_double_chance(event, period, now, flags, settings, opened, found, views, stats=NULL_STATS) -> None:
    if period not in _SOCCER_DC_PERIODS:
        return
    # Only the books that really quote a double chance here can carry one leg. Asking
    # for the rest of the pairs only fills the drop log with impossible combinations.
    offered = {
        quote.book
        for quote in event.quotes
        if quote.market == DOUBLE_CHANCE and quote.period == period
    }
    for code, book_a, market_a, side_a, book_b, market_b, side_b in _DC_PAIRS:
        dc_book = book_b if market_b == DOUBLE_CHANCE else book_a
        if dc_book not in offered:
            continue
        left = _priced(event, book_a, market_a, side_a, period, now, settings.max_leg_age)
        right = _priced(event, book_b, market_b, side_b, period, now, settings.max_leg_age)
        if left is None or right is None:
            stats.drop("scan", "dc_missing_leg", event, period, code)
            continue
        implied = _ONE / left.odds + _ONE / right.odds
        identity = f"{event.id}|{period}|{code}|"
        if implied >= 1:
            stats.count("scan", "not_profitable", event.sport, period, code, identity)
            continue
        profit = _ONE / implied - 1
        legs = (_dc_leg(left, implied), _dc_leg(right, implied))
        item = _dc_surebet(event, identity, period, code, legs, profit, now, flags)
        _keep_best_view(views, item)
        if profit < settings.min_profit:
            stats.item("scan", "below_min_profit", item)
            continue
        previous = opened.get(identity)
        detected = previous.detected_at if previous else now
        better = _dc_surebet(event, identity, period, code, legs, profit, detected, flags)
        current = found.get(identity)
        if current is None or better.profit > current.profit:
            found[identity] = better


def _keep_best_view(views: list[Surebet], item: Surebet) -> None:
    """One orientation per DC code; keep the higher profit in the compare list."""
    for index, row in enumerate(views):
        if row.id != item.id:
            continue
        if item.profit > row.profit:
            views[index] = item
        return
    views.append(item)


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
        line=line_token(quote.line),
        market=quote.market,
        period=quote.period,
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


def _collect_middles(event, now, flags, settings, opened, found, views, stats=NULL_STATS) -> None:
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
            if quote.line is not None and quote.market in {TOTAL, SET_TOTAL}:
                log_middle_audit(
                    None,
                    event,
                    quote,
                    None,
                    quote.line,
                    None,
                    None,
                    None,
                    None,
                    now,
                    source="scanner",
                    reason="total_side_mismatch",
                    market_kind="total",
                )
            continue
        if quote.market in {SPREAD, SET_SPREAD, GAME_SPREAD}:
            continue
        if _required_sides(event.sport, quote.market, quote.period) != (OVER, UNDER):
            reason = "market_mismatch"
            contract = _MARKET_CONTRACT.get(event.sport, {})
            if quote.market in contract and quote.period not in contract[quote.market]:
                reason = "period_mismatch"
            log_middle_audit(
                None,
                event,
                quote,
                None,
                quote.line,
                None,
                None,
                None,
                None,
                now,
                source="scanner",
                reason=reason,
                market_kind="total",
            )
            continue
        if now - quote.received_at > settings.max_leg_age:
            stats.count("scan", "leg_too_old", event.sport, quote.period, quote.market, event.id)
            log_middle_audit(
                None,
                event,
                quote,
                None,
                quote.line,
                None,
                None,
                None,
                None,
                now,
                source="scanner",
                reason="leg_too_old",
                market_kind="total",
            )
            continue
        if not _is_single_line(quote.line):
            stats.count("scan", "quarter_line_unsupported", event.sport, quote.period, quote.market, event.id)
            log_middle_audit(
                None,
                event,
                quote,
                None,
                quote.line,
                None,
                None,
                None,
                None,
                now,
                source="scanner",
                reason="quarter_line_unsupported",
                market_kind="total",
            )
            continue
        sides = grouped.setdefault((quote.period, quote.market), {})
        sides.setdefault(quote.side, {}).setdefault(quote.line, []).append(quote)
    for (period, market), sides in grouped.items():
        over = sides.get(OVER)
        under = sides.get(UNDER)
        if not over or not under:
            stats.count("scan", "middle_one_side_only", event.sport, period, market, event.id)
            quote = _first_quote(over, under)
            if quote is not None:
                log_middle_audit(
                    None,
                    event,
                    quote,
                    None,
                    quote.line,
                    None,
                    None,
                    None,
                    None,
                    now,
                    source="scanner",
                    reason="middle_one_side_only",
                    market_kind="total",
                )
            continue
        unders = sorted(under)
        for lower in sorted(over):
            # Only the under lines above this over line can form a middle.
            for upper in unders[bisect_right(unders, lower):]:
                chosen = _middle_choice(_best(over[lower]), _best(under[upper]))
                if chosen is None:
                    stats.count("scan", "middle_single_book", event.sport, period, market, event.id)
                    continue
                _middle_view(
                    event, period, market, lower, upper, chosen, now, flags, settings, opened, found, views, stats
                )


def _middle_view(
    event, period, market, lower, upper, chosen, now, flags, settings, opened, found, views, stats=NULL_STATS
) -> None:
    """A pushed leg only gets its stake back, so the two outer cases are the lowest."""
    implied = _ONE / chosen[0].odds + _ONE / chosen[1].odds
    profit = _ONE / implied - 1
    middle = _TWO / implied - 1
    size = upper - lower
    line = f"{line_token(lower)}-{line_token(upper)}"
    identity = f"{event.id}|{period}|{market}|{line}"
    if settings.max_middle_gap is not None and size > settings.max_middle_gap:
        stats.count("scan", "middle_gap_too_large", event.sport, period, market, identity)
        log_middle_audit(
            None,
            event,
            chosen[0],
            chosen[1],
            lower,
            upper,
            profit,
            middle,
            size,
            now,
            source="scanner",
            reason="middle_gap_too_large",
            market_kind="total",
        )
        return
    legs = (_middle_leg(chosen[0], implied), _middle_leg(chosen[1], implied))
    item = _middle_surebet(event, identity, period, market, line, legs, profit, now, flags, middle, size)
    views.append(item)
    reason = None
    if implied >= 1:
        reason = "not_profitable"
    elif profit < settings.min_profit:
        reason = "below_min_profit"
    log_middle_audit(
        item,
        event,
        chosen[0],
        chosen[1],
        lower,
        upper,
        profit,
        middle,
        size,
        now,
        source="scanner",
        reason=reason,
        market_kind="total",
    )
    if implied >= 1:
        stats.count("scan", "not_profitable", event.sport, period, market, identity)
        return
    if profit < settings.min_profit:
        stats.item("scan", "below_min_profit", views[-1])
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
    """The sides a market needs on the same line, or None when it is out of scope."""
    if not market_supported(sport, market, period):
        return None
    return _MARKET_SIDES[market]


def market_supported(sport: str, market: str, period: str) -> bool:
    """Whether the approved markets cover this sport, market and period.

    The table is the whole contract with the screenshots the client bets from.
    Anything outside it is not a defect: it is simply not offered, so it is
    skipped without a drop count.
    """
    return period in _MARKET_CONTRACT.get(sport, {}).get(market, _NONE)


def _first_quote(over, under) -> Quote | None:
    for group in (over, under):
        if not group:
            continue
        for line in sorted(group):
            if group[line]:
                return group[line][0]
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
    # Same lag rule as matching: one side may trail by a few points; both sides
    # moving means a different game moment and must not open a tip.
    if len(present) >= 2 and not _scores_within_tolerance(present, tolerance):
        return False, ()
    if missing or len(event.scores) < 2:
        if require_score:
            return False, ()
        return True, ("scoreUnknown",)
    return True, ()

