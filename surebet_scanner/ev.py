"""Shadow-mode EV validation of a Goldbet selection against Pinnacle.

Nothing here filters or changes a signal. It reads Pinnacle's Over and Under
prices at the exact same event, period, market and line as the Goldbet
selection, turns them into no-vig probabilities, and reports what the Goldbet
price is worth. A quarter line is refused because its split settlement is not
implemented, and an integer line is reported only as the EV conditional on no
push unless the push probability is supplied.
"""

from __future__ import annotations

from dataclasses import dataclass, replace
from datetime import datetime, timedelta
from decimal import Decimal

from .ev_audit import log_ev_audit
from .models import (
    LINE_QUANT,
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
SUPPORTED_MARKETS = frozenset({TOTAL, SET_TOTAL})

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


def no_vig_probability(over_odds, under_odds) -> tuple[Decimal, Decimal] | None:
    """The two probabilities Pinnacle's Over and Under prices imply without the vig."""
    over = parse_decimal(over_odds)
    under = parse_decimal(under_odds)
    if over is None or under is None or over <= _ONE or under <= _ONE:
        return None
    over_raw = _ONE / over
    under_raw = _ONE / under
    total = over_raw + under_raw
    if total <= 0:
        return None
    return over_raw / total, under_raw / total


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
    if gold.side not in (OVER, UNDER):
        return _unavailable("goldbet_side_not_two_way", now)

    line = _line(gold, item)
    if line is None:
        return _unavailable("line_missing", now, goldbet_side=gold.side)
    line = line.quantize(LINE_QUANT)
    kind = line_kind(line)
    if kind == "quarter":
        return _unavailable(
            "quarter_line_unsupported",
            now,
            goldbet_side=gold.side,
            line=line_token(line),
            line_kind=kind,
        )

    gold_quote = _pick(
        [
            quote
            for quote in event.quotes
            if quote.book == "goldbet"
            and quote.side == gold.side
            and quote.period == item.period
            and quote.market == market
            and _same_line(quote.line, line)
        ]
    )
    if gold_quote is None:
        return _unavailable(
            "goldbet_missing",
            now,
            goldbet_side=gold.side,
            line=line_token(line),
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
            line=line_token(line),
            line_kind=kind,
            **gold_context,
        )

    references = _references(event.quotes, item.period, market, line)
    if isinstance(references, str):
        return _unavailable(
            references,
            now,
            goldbet_odds=gold_quote.odds,
            line=line_token(line),
            line_kind=kind,
            **gold_context,
        )
    over_quote, under_quote = references
    raw_over = _ONE / over_quote.odds if over_quote.odds > _ONE else None
    raw_under = _ONE / under_quote.odds if under_quote.odds > _ONE else None
    probabilities = no_vig_probability(over_quote.odds, under_quote.odds)
    normalized_over = probabilities[0] if probabilities is not None else None
    normalized_under = probabilities[1] if probabilities is not None else None
    reference_context = {
        **gold_context,
        "pinnacle_over_received_at": over_quote.received_at,
        "pinnacle_under_received_at": under_quote.received_at,
        "pinnacle_quote_time_difference_ms": _milliseconds(
            over_quote.received_at, under_quote.received_at
        ),
        "pinnacle_over_quote": over_quote,
        "pinnacle_under_quote": under_quote,
        "raw_over_probability": raw_over,
        "raw_under_probability": raw_under,
        "normalized_over_probability": normalized_over,
        "normalized_under_probability": normalized_under,
    }
    if now - over_quote.received_at > max_age or now - under_quote.received_at > max_age:
        return _unavailable(
            "pinnacle_stale",
            now,
            goldbet_odds=gold_quote.odds,
            pinnacle_over_odds=over_quote.odds,
            pinnacle_under_odds=under_quote.odds,
            reference_side=gold.side,
            line=line_token(line),
            line_kind=kind,
            **reference_context,
        )
    if abs(over_quote.received_at - under_quote.received_at) > PINNACLE_SYNC_MAX:
        return _unavailable(
            "pinnacle_quote_time_mismatch",
            now,
            goldbet_odds=gold_quote.odds,
            pinnacle_over_odds=over_quote.odds,
            pinnacle_under_odds=under_quote.odds,
            reference_side=gold.side,
            line=line_token(line),
            line_kind=kind,
            **reference_context,
        )

    if probabilities is None:
        return _unavailable(
            "invalid_pinnacle_odds",
            now,
            goldbet_odds=gold_quote.odds,
            pinnacle_over_odds=over_quote.odds,
            pinnacle_under_odds=under_quote.odds,
            reference_side=gold.side,
            line=line_token(line),
            line_kind=kind,
            **reference_context,
        )
    p_over, p_under = probabilities
    reference_probability = p_over if gold.side == OVER else p_under

    status = OK
    reason = None
    basis = ""
    push = None
    if kind == "half":
        push = Decimal(0)
        outcome = expected_value(reference_probability, gold_quote.odds, push)
    elif push_probability is None:
        outcome = expected_value(reference_probability, gold_quote.odds)
        if outcome is not None:
            status = INTEGER_CONDITIONAL
            reason = "push_probability_unavailable"
    else:
        push = parse_decimal(push_probability)
        outcome = expected_value(reference_probability, gold_quote.odds, push)
        if outcome is None:
            return _unavailable(
                "invalid_push_probability",
                now,
                goldbet_odds=gold_quote.odds,
                pinnacle_over_odds=over_quote.odds,
                pinnacle_under_odds=under_quote.odds,
                reference_side=gold.side,
                line=line_token(line),
                line_kind=kind,
                **reference_context,
            )
    if outcome is None:
        return _unavailable(
            "invalid_ev_input",
            now,
            goldbet_odds=gold_quote.odds,
            pinnacle_over_odds=over_quote.odds,
            pinnacle_under_odds=under_quote.odds,
            reference_side=gold.side,
            line=line_token(line),
            line_kind=kind,
            **reference_context,
        )
    ev, basis = outcome
    return EvResult(
        status=status,
        reason=reason,
        calculated_at=now,
        goldbet_odds=gold_quote.odds,
        pinnacle_over_odds=over_quote.odds,
        pinnacle_under_odds=under_quote.odds,
        reference_side=gold.side,
        reference_probability=reference_probability,
        ev_percent=ev * _HUNDRED,
        line=line_token(line),
        line_kind=kind,
        ev_basis=basis,
        push_probability=push,
        **reference_context,
    )


def calculate(
    item: Surebet,
    event,
    now: datetime,
    max_age: timedelta = DEFAULT_MAX_AGE,
    push_probability=None,
    source: str = "scanner",
    tip_gate: str | None = None,
) -> EvResult:
    """Calculate once and send exactly that result to the persistent audit."""
    result = _calculate(item, event, now, max_age, push_probability)
    log_ev_audit(item, event, result, source=source, tip_gate=tip_gate)
    return result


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
        result = _unavailable("matched_event_unavailable", now)
        log_ev_audit(item, None, result, source=source, tip_gate=tip_gate)
        return result
    return calculate(item, event, now, max_age, source=source, tip_gate=tip_gate)


def _references(quotes, period: str, market: str, line: Decimal) -> tuple[Quote, Quote] | str:
    pinnacle = [quote for quote in quotes if quote.book == "pinnacle"]
    if not pinnacle:
        return "pinnacle_missing"
    same_period = [quote for quote in pinnacle if quote.period == period]
    if not same_period:
        return "period_mismatch"
    same_market = [quote for quote in same_period if quote.market == market]
    if not same_market:
        return "market_mismatch"
    same_line = [quote for quote in same_market if _same_line(quote.line, line)]
    if not same_line:
        return "line_mismatch"
    over = _pick([quote for quote in same_line if quote.side == OVER])
    under = _pick([quote for quote in same_line if quote.side == UNDER])
    if over is None:
        return "missing_pinnacle_over"
    if under is None:
        return "missing_pinnacle_under"
    return over, under


def _pick(quotes: list[Quote]) -> Quote | None:
    if not quotes:
        return None
    return max(quotes, key=lambda quote: (quote.received_at, quote.odds))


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
