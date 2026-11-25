"""Shadow-mode EV validation of a Goldbet selection against Pinnacle.

Nothing here filters or changes a signal. It reads Pinnacle's opposing prices at
the same event, period, market and line as the Goldbet selection, turns them into
no-vig probabilities, and reports what the Goldbet price is worth.

Supported:
- Totals / SetTotal (2-way Over/Under)
- DrawNoBet (2-way Home/Away; EV conditional on no draw)
- Moneyline and EuropeanHandicap (3-way Home/Draw/Away)

A quarter line is refused because split settlement is not implemented. An integer
total/EH line is reported only as the EV conditional on no push unless a push
probability is supplied.
"""

from __future__ import annotations

from dataclasses import dataclass, replace
from datetime import datetime, timedelta
from decimal import Decimal
from typing import Mapping

from .models import (
    AWAY,
    DRAW,
    DRAW_NO_BET,
    EUROPEAN_HANDICAP,
    HOME,
    LINE_QUANT,
    MONEYLINE,
    OVER,
    SET_TOTAL,
    TOTAL,
    UNDER,
    Leg,
    Quote,
    Surebet,
    line_token,
    parse_decimal,
)

_ONE = Decimal(1)
_HUNDRED = Decimal(100)
DEFAULT_MAX_AGE = timedelta(seconds=10)
PINNACLE_SYNC_MAX = timedelta(seconds=3)

TWO_WAY_TOTAL_MARKETS = frozenset({TOTAL, SET_TOTAL})
TWO_WAY_DNB_MARKETS = frozenset({DRAW_NO_BET})
THREE_WAY_MARKETS = frozenset({MONEYLINE, EUROPEAN_HANDICAP})
SUPPORTED_MARKETS = TWO_WAY_TOTAL_MARKETS | TWO_WAY_DNB_MARKETS | THREE_WAY_MARKETS

TWO_WAY_TOTAL_SIDES = (OVER, UNDER)
TWO_WAY_DNB_SIDES = (HOME, AWAY)
THREE_WAY_SIDES = (HOME, DRAW, AWAY)

OK = "ok"
INTEGER_CONDITIONAL = "integer_line_conditional"
UNAVAILABLE = "unavailable"


@dataclass(frozen=True)
class EvResult:
    """What one Goldbet selection is worth, with the inputs used to decide it."""

    status: str
    reason: str | None
    calculated_at: datetime
    goldbet_odds: Decimal | None = None
    pinnacle_over_odds: Decimal | None = None
    pinnacle_under_odds: Decimal | None = None
    pinnacle_home_odds: Decimal | None = None
    pinnacle_draw_odds: Decimal | None = None
    pinnacle_away_odds: Decimal | None = None
    reference_side: str = ""
    reference_probability: Decimal | None = None
    ev_percent: Decimal | None = None
    line: str = ""
    line_kind: str = ""
    ev_basis: str = ""
    push_probability: Decimal | None = None
    # Audit context only. It is not part of the public API payload.
    goldbet_side: str = ""
    goldbet_received_at: datetime | None = None
    pinnacle_over_received_at: datetime | None = None
    pinnacle_under_received_at: datetime | None = None
    pinnacle_quote_time_difference_ms: int | None = None
    goldbet_quote: Quote | None = None
    pinnacle_over_quote: Quote | None = None
    pinnacle_under_quote: Quote | None = None
    raw_over_probability: Decimal | None = None
    raw_under_probability: Decimal | None = None
    normalized_over_probability: Decimal | None = None
    normalized_under_probability: Decimal | None = None

    @property
    def available(self) -> bool:
        return self.status in {OK, INTEGER_CONDITIONAL} and self.ev_percent is not None

    def as_dict(self) -> dict:
        return {
            "goldbet_odds": _text(self.goldbet_odds),
            "pinnacle_over_odds": _text(self.pinnacle_over_odds),
            "pinnacle_under_odds": _text(self.pinnacle_under_odds),
            "pinnacle_home_odds": _text(self.pinnacle_home_odds),
            "pinnacle_draw_odds": _text(self.pinnacle_draw_odds),
            "pinnacle_away_odds": _text(self.pinnacle_away_odds),
            "reference_side": self.reference_side,
            "reference_probability": _text(self.reference_probability),
            "ev_percent": _text(self.ev_percent),
            "status": self.status,
            "reason": self.reason,
            "calculated_at": self.calculated_at.isoformat(),
            "line": self.line,
            "line_kind": self.line_kind,
            "ev_basis": self.ev_basis,
            "push_probability": _text(self.push_probability),
        }


def no_vig_probabilities(odds_by_side: Mapping[str, object]) -> dict[str, Decimal] | None:
    """No-vig probabilities for any complete set of decimal prices."""
    raw: dict[str, Decimal] = {}
    for side, value in odds_by_side.items():
        price = parse_decimal(value)
        if price is None or price <= _ONE:
            return None
        raw[side] = _ONE / price
    if len(raw) < 2:
        return None
    total = sum(raw.values(), Decimal(0))
    if total <= 0:
        return None
    return {side: weight / total for side, weight in raw.items()}


def no_vig_probability(over_odds, under_odds) -> tuple[Decimal, Decimal] | None:
    """The two probabilities Pinnacle's Over and Under prices imply without the vig."""
    probs = no_vig_probabilities({OVER: over_odds, UNDER: under_odds})
    if probs is None:
        return None
    return probs[OVER], probs[UNDER]


def expected_value(win_prob, odds, push_probability=None) -> tuple[Decimal, str] | None:
    """EV from a win probability and a decimal price.

    Without a push probability the result is the EV conditional on no push. That
    is the only EV a two-way no-vig pair can support on an integer line, because
    the odds alone do not say how often the line pushes.
    """
    win = parse_decimal(win_prob)
    price = parse_decimal(odds)
    if win is None or price is None or price <= _ONE:
        return None
    base = win * price - _ONE
    if push_probability is None:
        return base, "conditional_no_push"
    push = parse_decimal(push_probability)
    if push is None or push < 0 or push > _ONE:
        return None
    return base * (_ONE - push), "unconditional"


def line_kind(line: Decimal | None) -> str:
    if line is None:
        return ""
    doubled = line * 2
    if doubled != doubled.to_integral_value():
        return "quarter"
    if line == line.to_integral_value():
        return "integer"
    return "half"


def find_event(item: Surebet, matches) -> object | None:
    """The matched event a signal was built from, by the id prefix the engine uses."""
    if not matches:
        return None
    for event in sorted(matches, key=lambda row: len(row.id), reverse=True):
        if item.id.startswith(event.id + "|"):
            return event
    return None


def _calculate(
    item: Surebet,
    event,
    now: datetime,
    max_age: timedelta = DEFAULT_MAX_AGE,
    push_probability=None,
) -> EvResult:
    """The EV of the Goldbet leg at the exact Pinnacle line of the same event."""
    if not item.id.startswith(event.id + "|"):
        return _unavailable("event_mismatch", now)

    market = item.market
    if market not in SUPPORTED_MARKETS:
        return _unavailable("market_not_supported", now)

    gold = next((leg for leg in item.legs if leg.book == "goldbet"), None)
    if gold is None:
        return _unavailable("no_goldbet_leg", now)

    if market in TWO_WAY_TOTAL_MARKETS:
        return _calculate_two_way(
            item,
            event,
            gold,
            now,
            max_age,
            push_probability,
            sides=TWO_WAY_TOTAL_SIDES,
            require_line=True,
            missing_prefix="missing_pinnacle",
        )
    if market in TWO_WAY_DNB_MARKETS:
        return _calculate_two_way(
            item,
            event,
            gold,
            now,
            max_age,
            push_probability,
            sides=TWO_WAY_DNB_SIDES,
            require_line=False,
            missing_prefix="missing_pinnacle",
            decisive_basis="conditional_no_draw",
        )
    return _calculate_three_way(item, event, gold, now, max_age, push_probability)


def _calculate_two_way(
    item: Surebet,
    event,
    gold: Leg,
    now: datetime,
    max_age: timedelta,
    push_probability,
    *,
    sides: tuple[str, str],
    require_line: bool,
    missing_prefix: str,
    decisive_basis: str | None = None,
) -> EvResult:
    side_a, side_b = sides
    if gold.side not in sides:
        return _unavailable("goldbet_side_not_two_way", now)

    line, kind, early = _resolve_line(gold, item, now, require_line=require_line)
    if early is not None:
        return early
    line_text = line_token(line) if line is not None else ""

    gold_quote = _pick(
        [
            quote
            for quote in event.quotes
            if quote.book == "goldbet"
            and quote.side == gold.side
            and quote.period == item.period
            and quote.market == item.market
            and _line_matches(quote.line, line, require_line)
        ]
    )
    if gold_quote is None:
        return _unavailable(
            "goldbet_missing",
            now,
            goldbet_side=gold.side,
            line=line_text,
            line_kind=kind,
        )
    gold_context = {
        "goldbet_side": gold.side,
        "goldbet_received_at": gold_quote.received_at,
        "goldbet_quote": gold_quote,
    }
    if now - gold_quote.received_at > max_age:
        return _unavailable(
            "goldbet_stale",
            now,
            goldbet_odds=gold_quote.odds,
            line=line_text,
            line_kind=kind,
            **gold_context,
        )

    references = _references(
        event.quotes,
        item.period,
        item.market,
        line,
        sides,
        require_line=require_line,
        missing_prefix=missing_prefix,
    )
    if isinstance(references, str):
        return _unavailable(
            references,
            now,
            goldbet_odds=gold_quote.odds,
            line=line_text,
            line_kind=kind,
            **gold_context,
        )

    quote_a, quote_b = references[side_a], references[side_b]
    probs = no_vig_probabilities({side_a: quote_a.odds, side_b: quote_b.odds})
    raw = {
        side_a: _ONE / quote_a.odds if quote_a.odds > _ONE else None,
        side_b: _ONE / quote_b.odds if quote_b.odds > _ONE else None,
    }
    odds_fields = _two_way_odds_fields(sides, quote_a, quote_b)
    time_fields = _two_way_time_fields(sides, quote_a, quote_b)
    reference_context = {
        **gold_context,
        **odds_fields,
        **time_fields,
        "raw_over_probability": raw.get(OVER) or raw.get(HOME),
        "raw_under_probability": raw.get(UNDER) or raw.get(AWAY),
        "normalized_over_probability": None if probs is None else probs.get(side_a),
        "normalized_under_probability": None if probs is None else probs.get(side_b),
        "pinnacle_quote_time_difference_ms": _milliseconds(
            quote_a.received_at, quote_b.received_at
        ),
    }
    if now - quote_a.received_at > max_age or now - quote_b.received_at > max_age:
        return _unavailable(
            "pinnacle_stale",
            now,
            goldbet_odds=gold_quote.odds,
            reference_side=gold.side,
            line=line_text,
            line_kind=kind,
            **reference_context,
        )
    if abs(quote_a.received_at - quote_b.received_at) > PINNACLE_SYNC_MAX:
        return _unavailable(
            "pinnacle_quote_time_mismatch",
            now,
            goldbet_odds=gold_quote.odds,
            reference_side=gold.side,
            line=line_text,
            line_kind=kind,
            **reference_context,
        )
    if probs is None:
        return _unavailable(
            "invalid_pinnacle_odds",
            now,
            goldbet_odds=gold_quote.odds,
            reference_side=gold.side,
            line=line_text,
            line_kind=kind,
            **reference_context,
        )

    reference_probability = probs[gold.side]
    status, reason, basis, push, outcome = _ev_from_probability(
        kind,
        reference_probability,
        gold_quote.odds,
        push_probability,
        decisive_basis=decisive_basis,
    )
    if outcome is None:
        return _unavailable(
            reason or "invalid_ev_input",
            now,
            goldbet_odds=gold_quote.odds,
            reference_side=gold.side,
            line=line_text,
            line_kind=kind,
            **reference_context,
        )
    ev, basis = outcome
    return EvResult(
        status=status,
        reason=reason,
        calculated_at=now,
        goldbet_odds=gold_quote.odds,
        reference_side=gold.side,
        reference_probability=reference_probability,
        ev_percent=ev * _HUNDRED,
        line=line_text,
        line_kind=kind,
        ev_basis=basis,
        push_probability=push,
        **reference_context,
    )


def _calculate_three_way(
    item: Surebet,
    event,
    gold: Leg,
    now: datetime,
    max_age: timedelta,
    push_probability,
) -> EvResult:
    if gold.side not in THREE_WAY_SIDES:
        return _unavailable("goldbet_side_not_three_way", now)

    require_line = item.market == EUROPEAN_HANDICAP
    line, kind, early = _resolve_line(gold, item, now, require_line=require_line)
    if early is not None:
        return early
    line_text = line_token(line) if line is not None else ""

    gold_quote = _pick(
        [
            quote
            for quote in event.quotes
            if quote.book == "goldbet"
            and quote.side == gold.side
            and quote.period == item.period
            and quote.market == item.market
            and _line_matches(quote.line, line, require_line)
        ]
    )
    if gold_quote is None:
        return _unavailable(
            "goldbet_missing",
            now,
            goldbet_side=gold.side,
            line=line_text,
            line_kind=kind,
        )
    gold_context = {
        "goldbet_side": gold.side,
        "goldbet_received_at": gold_quote.received_at,
        "goldbet_quote": gold_quote,
    }
    if now - gold_quote.received_at > max_age:
        return _unavailable(
            "goldbet_stale",
            now,
            goldbet_odds=gold_quote.odds,
            line=line_text,
            line_kind=kind,
            **gold_context,
        )

    references = _references(
        event.quotes,
        item.period,
        item.market,
        line,
        THREE_WAY_SIDES,
        require_line=require_line,
        missing_prefix="missing_pinnacle",
    )
    if isinstance(references, str):
        return _unavailable(
            references,
            now,
            goldbet_odds=gold_quote.odds,
            line=line_text,
            line_kind=kind,
            **gold_context,
        )

    home_q, draw_q, away_q = references[HOME], references[DRAW], references[AWAY]
    received = [home_q.received_at, draw_q.received_at, away_q.received_at]
    reference_context = {
        **gold_context,
        "pinnacle_home_odds": home_q.odds,
        "pinnacle_draw_odds": draw_q.odds,
        "pinnacle_away_odds": away_q.odds,
        "pinnacle_quote_time_difference_ms": int(
            (max(received) - min(received)).total_seconds() * 1000
        ),
        "normalized_over_probability": None,
        "normalized_under_probability": None,
    }
    if any(now - stamp > max_age for stamp in received):
        return _unavailable(
            "pinnacle_stale",
            now,
            goldbet_odds=gold_quote.odds,
            reference_side=gold.side,
            line=line_text,
            line_kind=kind,
            **reference_context,
        )
    if max(received) - min(received) > PINNACLE_SYNC_MAX:
        return _unavailable(
            "pinnacle_quote_time_mismatch",
            now,
            goldbet_odds=gold_quote.odds,
            reference_side=gold.side,
            line=line_text,
            line_kind=kind,
            **reference_context,
        )

    probs = no_vig_probabilities(
        {HOME: home_q.odds, DRAW: draw_q.odds, AWAY: away_q.odds}
    )
    if probs is None:
        return _unavailable(
            "invalid_pinnacle_odds",
            now,
            goldbet_odds=gold_quote.odds,
            reference_side=gold.side,
            line=line_text,
            line_kind=kind,
            **reference_context,
        )

    reference_probability = probs[gold.side]
    # Moneyline never pushes. EH uses the same half/integer/quarter rules as totals.
    if item.market == MONEYLINE:
        status, reason, basis, push, outcome = (
            OK,
            None,
            "unconditional",
            Decimal(0),
            expected_value(reference_probability, gold_quote.odds, Decimal(0)),
        )
    else:
        status, reason, basis, push, outcome = _ev_from_probability(
            kind, reference_probability, gold_quote.odds, push_probability
        )
    if outcome is None:
        return _unavailable(
            reason or "invalid_ev_input",
            now,
            goldbet_odds=gold_quote.odds,
            reference_side=gold.side,
            line=line_text,
            line_kind=kind,
            **reference_context,
        )
    ev, basis = outcome
    return EvResult(
        status=status,
        reason=reason,
        calculated_at=now,
        goldbet_odds=gold_quote.odds,
        reference_side=gold.side,
        reference_probability=reference_probability,
        ev_percent=ev * _HUNDRED,
        line=line_text,
        line_kind=kind,
        ev_basis=basis,
        push_probability=push,
        **reference_context,
    )


def _ev_from_probability(
    kind: str,
    reference_probability: Decimal,
    gold_odds: Decimal,
    push_probability,
    *,
    decisive_basis: str | None = None,
):
    """Returns status, reason, basis hint, push, and expected_value outcome."""
    if decisive_basis is not None:
        # DNB (and similar): two-way prices already condition on a decisive result.
        outcome = expected_value(reference_probability, gold_odds)
        if outcome is None:
            return UNAVAILABLE, "invalid_ev_input", "", None, None
        ev, _ = outcome
        return OK, None, decisive_basis, None, (ev, decisive_basis)
    if kind == "half" or kind == "":
        push = Decimal(0)
        outcome = expected_value(reference_probability, gold_odds, push)
        return OK, None, "", push, outcome
    if push_probability is None:
        outcome = expected_value(reference_probability, gold_odds)
        if outcome is None:
            return UNAVAILABLE, "invalid_ev_input", "", None, None
        return INTEGER_CONDITIONAL, "push_probability_unavailable", "", None, outcome
    push = parse_decimal(push_probability)
    outcome = expected_value(reference_probability, gold_odds, push)
    if outcome is None:
        return UNAVAILABLE, "invalid_push_probability", "", None, None
    return OK, None, "", push, outcome


def _resolve_line(gold: Leg, item: Surebet, now: datetime, *, require_line: bool):
    line = _line(gold, item)
    if require_line and line is None:
        return None, "", _unavailable("line_missing", now, goldbet_side=gold.side)
    if line is None:
        return None, "", None
    line = line.quantize(LINE_QUANT)
    kind = line_kind(line)
    if kind == "quarter":
        return (
            line,
            kind,
            _unavailable(
                "quarter_line_unsupported",
                now,
                goldbet_side=gold.side,
                line=line_token(line),
                line_kind=kind,
            ),
        )
    return line, kind, None


def calculate(
    item: Surebet,
    event,
    now: datetime,
    max_age: timedelta = DEFAULT_MAX_AGE,
    push_probability=None,
    source: str = "scanner",
    tip_gate: str | None = None,
) -> EvResult:
    """Calculate EV for one tip against the matched event quotes."""
    return _calculate(item, event, now, max_age, push_probability)


def annotate(
    result,
    matches,
    now: datetime,
    max_age: timedelta = DEFAULT_MAX_AGE,
    source: str = "scanner",
    tip_gate: str | None = None,
):
    """Returns the same cycle with EV attached, never removing or filtering a signal."""
    cache: dict[str, EvResult] = {}

    def with_ev(item):
        ev = cache.get(item.id)
        if ev is None:
            ev = refresh_ev(item, matches, now, max_age, source=source, tip_gate=tip_gate)
            cache[item.id] = ev
        return replace(item, ev=ev)

    return replace(
        result,
        opened=tuple(with_ev(item) for item in result.opened),
        compares=tuple(with_ev(item) for item in result.compares),
    )


def refresh_ev(
    item: Surebet,
    matches,
    now: datetime,
    max_age: timedelta = DEFAULT_MAX_AGE,
    source: str = "scanner",
    tip_gate: str | None = None,
) -> EvResult:
    """Recomputes from the current quotes, or says the matched event is gone."""
    event = find_event(item, matches)
    if event is None:
        return _unavailable("matched_event_unavailable", now)
    return calculate(item, event, now, max_age, source=source, tip_gate=tip_gate)


def _references(
    quotes,
    period: str,
    market: str,
    line: Decimal | None,
    sides: tuple[str, ...],
    *,
    require_line: bool,
    missing_prefix: str,
) -> dict[str, Quote] | str:
    pinnacle = [quote for quote in quotes if quote.book == "pinnacle"]
    if not pinnacle:
        return "pinnacle_missing"
    same_period = [quote for quote in pinnacle if quote.period == period]
    if not same_period:
        return "period_mismatch"
    same_market = [quote for quote in same_period if quote.market == market]
    if not same_market:
        return "market_mismatch"
    same_line = [
        quote for quote in same_market if _line_matches(quote.line, line, require_line)
    ]
    if not same_line:
        return "line_mismatch"
    found: dict[str, Quote] = {}
    for side in sides:
        picked = _pick([quote for quote in same_line if quote.side == side])
        if picked is None:
            label = side.lower()
            if side == OVER:
                label = "over"
            elif side == UNDER:
                label = "under"
            return f"{missing_prefix}_{label}"
        found[side] = picked
    return found


def _two_way_odds_fields(sides: tuple[str, str], quote_a: Quote, quote_b: Quote) -> dict:
    side_a, side_b = sides
    if sides == TWO_WAY_TOTAL_SIDES:
        return {
            "pinnacle_over_odds": quote_a.odds,
            "pinnacle_under_odds": quote_b.odds,
            "pinnacle_over_quote": quote_a,
            "pinnacle_under_quote": quote_b,
        }
    # DNB Home/Away
    return {
        "pinnacle_home_odds": quote_a.odds if side_a == HOME else quote_b.odds,
        "pinnacle_away_odds": quote_b.odds if side_b == AWAY else quote_a.odds,
        "pinnacle_over_quote": quote_a,
        "pinnacle_under_quote": quote_b,
    }


def _two_way_time_fields(sides: tuple[str, str], quote_a: Quote, quote_b: Quote) -> dict:
    if sides == TWO_WAY_TOTAL_SIDES:
        return {
            "pinnacle_over_received_at": quote_a.received_at,
            "pinnacle_under_received_at": quote_b.received_at,
        }
    return {
        "pinnacle_over_received_at": quote_a.received_at,
        "pinnacle_under_received_at": quote_b.received_at,
    }


def _pick(quotes: list[Quote]) -> Quote | None:
    if not quotes:
        return None
    return max(quotes, key=lambda quote: (quote.received_at, quote.odds))


def _line_matches(left: Decimal | None, right: Decimal | None, require_line: bool) -> bool:
    if not require_line:
        return True
    return left is not None and right is not None and left.quantize(LINE_QUANT) == right.quantize(
        LINE_QUANT
    )


def _same_line(left: Decimal | None, right: Decimal) -> bool:
    return left is not None and left.quantize(LINE_QUANT) == right.quantize(LINE_QUANT)


def _line(gold: Leg, item: Surebet) -> Decimal | None:
    for value in (gold.line, item.line):
        line = parse_decimal(value)
        if line is not None:
            return line
    return None


def _text(value: Decimal | None) -> str | None:
    return format(value, "f") if value is not None else None


def _milliseconds(left: datetime, right: datetime) -> int:
    return int(abs((left - right).total_seconds()) * 1000)


def _unavailable(
    reason: str,
    now: datetime,
    *,
    goldbet_odds: Decimal | None = None,
    goldbet_side: str = "",
    goldbet_received_at: datetime | None = None,
    goldbet_quote: Quote | None = None,
    pinnacle_over_odds: Decimal | None = None,
    pinnacle_under_odds: Decimal | None = None,
    pinnacle_home_odds: Decimal | None = None,
    pinnacle_draw_odds: Decimal | None = None,
    pinnacle_away_odds: Decimal | None = None,
    pinnacle_over_received_at: datetime | None = None,
    pinnacle_under_received_at: datetime | None = None,
    pinnacle_quote_time_difference_ms: int | None = None,
    pinnacle_over_quote: Quote | None = None,
    pinnacle_under_quote: Quote | None = None,
    raw_over_probability: Decimal | None = None,
    raw_under_probability: Decimal | None = None,
    normalized_over_probability: Decimal | None = None,
    normalized_under_probability: Decimal | None = None,
    reference_side: str = "",
    line: str = "",
    line_kind: str = "",
) -> EvResult:
    return EvResult(
        status=UNAVAILABLE,
        reason=reason,
        calculated_at=now,
        goldbet_odds=goldbet_odds,
        goldbet_side=goldbet_side,
        goldbet_received_at=goldbet_received_at,
        goldbet_quote=goldbet_quote,
        pinnacle_over_odds=pinnacle_over_odds,
        pinnacle_under_odds=pinnacle_under_odds,
        pinnacle_home_odds=pinnacle_home_odds,
        pinnacle_draw_odds=pinnacle_draw_odds,
        pinnacle_away_odds=pinnacle_away_odds,
        pinnacle_over_received_at=pinnacle_over_received_at,
        pinnacle_under_received_at=pinnacle_under_received_at,
        pinnacle_quote_time_difference_ms=pinnacle_quote_time_difference_ms,
        pinnacle_over_quote=pinnacle_over_quote,
        pinnacle_under_quote=pinnacle_under_quote,
        raw_over_probability=raw_over_probability,
        raw_under_probability=raw_under_probability,
        normalized_over_probability=normalized_over_probability,
        normalized_under_probability=normalized_under_probability,
        reference_side=reference_side,
        line=line,
        line_kind=line_kind,
    )
