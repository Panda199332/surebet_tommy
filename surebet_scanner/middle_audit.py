"""Persistent JSONL audit of every Middle calculation attempt.

The audit is information only: a logging failure never changes a Middle result
or stops the scanner. Each line is one complete JSON object written with UTF-8
in append mode. The writer runs on a daemon thread and only enqueues the record,
so the scanner is never blocked by disk.
"""

from __future__ import annotations

import logging
import threading
from decimal import Decimal, ROUND_CEILING, ROUND_FLOOR
from pathlib import Path

from .audit_common import (
    JsonlAudit,
    age_ms,
    common_fields,
    decimal_text,
    event_name,
    iso_utc,
    line_token,
    market_normalized,
    market_original,
    period_normalized,
    period_original,
    price_state_id,
    quote_id,
    selection_normalized,
    selection_original,
    team_direction,
)
from .models import (
    AWAY,
    GAME_SPREAD,
    HOME,
    OVER,
    SET_SPREAD,
    SPREAD,
    SET_TOTAL,
    TOTAL,
    UNDER,
)

MIDDLE_AUDIT_LOG_PATH = Path("logs") / "middle_audit.log"
audit_logger = logging.getLogger("surebet.middle_audit")
audit_logger.propagate = False
_audit = JsonlAudit(MIDDLE_AUDIT_LOG_PATH, audit_logger)
_cache_lock = threading.Lock()
_last_price: dict[str | None, str | None] = {}
_last_middle: dict[str | None, str | None] = {}

_HANDICAP_MARKETS = frozenset({SPREAD, SET_SPREAD, GAME_SPREAD})


def attach_middle_audit(path: Path | str | None = None) -> None:
    """Opens the audit file in append mode, creating the logs directory if needed."""
    if path is not None:
        _audit.path = Path(path)
    _audit.attach()


def detach_middle_audit() -> None:
    _audit.detach()


def reset_middle_audit() -> None:
    _audit.detach()
    with _cache_lock:
        _last_price.clear()
        _last_middle.clear()


def flush_middle_audit() -> None:
    _audit.flush()


def log_middle_audit(
    item,
    event,
    first,
    second,
    lower,
    upper,
    profit,
    middle,
    size,
    now,
    *,
    source: str = "scanner",
    reason: str | None = None,
    market_kind: str = "total",
    structure: str = "",
    settlement: dict | None = None,
) -> None:
    """Writes one record; any failure is swallowed so the scanner keeps running."""
    try:
        if not _audit.attached:
            return
        signal_id = _signal_id(item, event, first, reason)
        state = price_state_id(event.id, event.quotes) if event is not None else None
        with _cache_lock:
            previous_state = _last_price.get(signal_id)
            previous_middle = _last_middle.get(signal_id)
            record = build_record(
                item,
                event,
                first,
                second,
                lower,
                upper,
                profit,
                middle,
                size,
                now,
                source=source,
                reason=reason,
                market_kind=market_kind,
                structure=structure,
                settlement=settlement,
                price_state=state,
                previous_price_state_id=previous_state,
                previous_middle=previous_middle,
            )
            _last_price[signal_id] = state
            _last_middle[signal_id] = record.get("middle")
        _audit.log(record)
    except Exception:
        return


def build_record(
    item,
    event,
    first,
    second,
    lower,
    upper,
    profit,
    middle,
    size,
    now,
    *,
    source: str = "scanner",
    reason: str | None = None,
    market_kind: str = "total",
    structure: str = "",
    settlement: dict | None = None,
    price_state: str | None = None,
    previous_price_state_id: str | None = None,
    previous_middle: str | None = None,
) -> dict:
    signal_id = _signal_id(item, event, first, reason)
    state = price_state
    if state is None and event is not None:
        state = price_state_id(event.id, event.quotes)
    quote = first
    profit_value = _first(getattr(item, "profit", None), profit)
    middle_value = _first(getattr(item, "middle", None), middle)
    size_value = _first(getattr(item, "middle_size", None), size)
    record = common_fields(
        item=item,
        event=event,
        quote=quote,
        now=now,
        source=source,
        signal_id=signal_id,
        price_state=state,
        bookmaker=getattr(quote, "book", None),
    )
    record.update(
        {
            "signal_kind": getattr(item, "kind", "middle") if item is not None else "middle",
            "market": _first(getattr(item, "market", None), getattr(quote, "market", None)),
            "period": _first(getattr(item, "period", None), getattr(quote, "period", None)),
            "line": _first(getattr(item, "line", None), line_token(getattr(quote, "line", None))),
            "profit": decimal_text(profit_value),
            "middle": decimal_text(middle_value),
            "middle_size": decimal_text(size_value),
            "middle_gap": _gap(lower, upper),
            "lower_line": decimal_text(lower),
            "upper_line": decimal_text(upper),
            "structure": _first(getattr(item, "structure", ""), structure),
            "reference_team_direction": "home" if market_kind == "handicap" else None,
            "middle_formula": _formula(market_kind),
            "middle_formula_version": "1",
            "legs": _legs(item, first, second, now),
            "matching": _matching(event, first, market_kind),
            "settlement": _settlement(
                first,
                second,
                lower,
                upper,
                market_kind,
                settlement,
                reason,
                profit_value,
                middle_value,
            ),
            "previous_price_state_id": previous_price_state_id,
            "price_state_changed": _changed(previous_price_state_id, state),
            "price_state_repeat": _repeated(previous_price_state_id, state),
            "previous_middle": previous_middle,
            "middle_change": _difference(decimal_text(middle_value), previous_middle),
        }
    )
    return record


def _signal_id(item, event, first, reason: str | None) -> str | None:
    if item is not None:
        return item.id
    if event is None or first is None:
        return None
    suffix = "|rejected" if reason else ""
    return f"{event.id}|{first.period}|{first.market}|{line_token(first.line)}{suffix}"


def _legs(item, first, second, now) -> list[dict]:
    rows = []
    for index, quote in enumerate((first, second)):
        if quote is None:
            continue
        leg = _item_leg(item, index)
        rows.append(_leg(quote, leg, now))
    return rows


def _item_leg(item, index):
    if item is None:
        return None
    legs = getattr(item, "legs", ())
    return legs[index] if index < len(legs) else None


def _leg(quote, leg, now) -> dict:
    original = line_token(quote.line)
    normalized = getattr(leg, "line", None) if leg is not None else original
    if normalized is None:
        normalized = original
    sign = "same" if normalized == original else "opposite"
    return {
        "bookmaker": quote.book,
        "event_id": quote.source_event_id,
        "event_name": event_name(quote),
        "market": quote.market,
        "market_original": market_original(quote),
        "period": quote.period,
        "period_original": period_original(quote),
        "team": team_direction(quote),
        "selection": quote.side,
        "selection_original": selection_original(quote),
        "line": original,
        "line_original": original,
        "line_normalized": normalized,
        "odds": decimal_text(quote.odds),
        "quote_id": quote_id(quote),
        "quote_received_at": iso_utc(quote.received_at),
        "quote_age_ms": age_ms(quote.received_at, now),
        "stake": decimal_text(getattr(leg, "stake", None)) if leg is not None else None,
        "handicap_sign": sign,
        "handicap_original_line": original,
        "handicap_normalized_line": normalized,
    }


def _matching(event, first, market_kind: str) -> dict:
    success = True
    reason = None
    if event is not None and first is not None:
        if getattr(first, "home", None) != getattr(event, "home", None) or getattr(first, "away", None) != getattr(event, "away", None):
            success = False
            reason = "team_direction_mismatch"
        else:
            marker = f"{getattr(first, 'book', '')}:{getattr(first, 'source_event_id', '')}"
            if marker not in event.id:
                success = False
                reason = "wrong_event_matching"
    return {
        "matching_success": success,
        "matching_reason": reason,
        "matching_basis": "event.id prefix",
        "original_event_id": getattr(first, "source_event_id", None),
        "original_event_name": event_name(first),
        "matched_event_id": event.id if event is not None else None,
        "market_original": market_original(first),
        "market_normalized": market_normalized(first),
        "period_original": period_original(first),
        "period_normalized": period_normalized(first),
        "team_direction": team_direction(first),
        "selection_direction": selection_original(first),
        "handicap_sign_normalization": "away_line = -key_line" if market_kind == "handicap" else None,
        "matching_rejection_reason": reason,
    }


def _settlement(
    first,
    second,
    lower,
    upper,
    market_kind: str,
    provided: dict | None,
    reason: str | None,
    profit,
    middle,
) -> dict:
    if provided is not None:
        return provided
    if market_kind == "total":
        return _total_settlement(first, second, lower, upper, reason, profit, middle)
    if market_kind == "handicap":
        return _handicap_settlement(first, second, lower, upper, reason, profit, middle)
    exists = False
    return {
        "conditions": {},
        "win_conditions": [],
        "loss_conditions": [],
        "push_conditions": [],
        "quarter_line_split": False,
        "quarter_line_split_conditions": None,
        "simultaneous_hit_exists": exists,
        "simultaneous_hit_low": None,
        "simultaneous_hit_high": None,
        "middle_verdict": _verdict(reason, profit, middle, exists),
        "rejection_reason": reason,
    }


def _total_settlement(first, second, lower, upper, reason, profit, middle) -> dict:
    over = first if getattr(first, "side", None) == OVER else second
    under = second if getattr(first, "side", None) == OVER else first
    over_line = _first(getattr(over, "line", None), lower) if over is not None else None
    under_line = _first(getattr(under, "line", None), upper) if under is not None else None
    conditions = {}
    if over_line is not None:
        conditions["over"] = {
            "win": f"result > {line_token(over_line)}",
            "push": _push_text(over_line, "result"),
            "lose": f"result < {line_token(over_line)}",
        }
    if under_line is not None:
        conditions["under"] = {
            "win": f"result < {line_token(under_line)}",
            "push": _push_text(under_line, "result"),
            "lose": f"result > {line_token(under_line)}",
        }
    low = _floor(over_line) + 1 if over_line is not None else None
    high = _ceil(under_line) - 1 if under_line is not None else None
    exists = low is not None and high is not None and low <= high
    quarter = _is_quarter(over_line) or _is_quarter(under_line)
    return {
        "conditions": conditions,
        "win_conditions": [row["win"] for row in conditions.values()],
        "loss_conditions": [row["lose"] for row in conditions.values()],
        "push_conditions": [row["push"] for row in conditions.values() if row["push"]],
        "quarter_line_split": quarter,
        "quarter_line_split_conditions": _split_conditions(over_line, under_line) if quarter else None,
        "simultaneous_hit_exists": exists,
        "simultaneous_hit_low": low,
        "simultaneous_hit_high": high,
        "middle_verdict": _verdict(reason, profit, middle, exists),
        "rejection_reason": reason,
    }


def _handicap_settlement(first, second, lower, upper, reason, profit, middle) -> dict:
    home = first if getattr(first, "side", None) == HOME else second
    away = second if getattr(first, "side", None) == HOME else first
    home_threshold = _first(lower, _negated(getattr(home, "line", None))) if home is not None else None
    away_threshold = _first(upper, _negated(getattr(away, "line", None))) if away is not None else None
    conditions = {}
    if home_threshold is not None:
        conditions["home"] = {
            "win": f"margin > {line_token(home_threshold)}",
            "push": _push_text(home_threshold, "margin"),
            "lose": f"margin < {line_token(home_threshold)}",
        }
    if away_threshold is not None:
        conditions["away"] = {
            "win": f"margin < {line_token(away_threshold)}",
            "push": _push_text(away_threshold, "margin"),
            "lose": f"margin > {line_token(away_threshold)}",
        }
    low = _floor(home_threshold) + 1 if home_threshold is not None else None
    high = _ceil(away_threshold) - 1 if away_threshold is not None else None
    exists = low is not None and high is not None and low <= high
    quarter = _is_quarter(home_threshold) or _is_quarter(away_threshold)
    return {
        "conditions": conditions,
        "win_conditions": [row["win"] for row in conditions.values()],
        "loss_conditions": [row["lose"] for row in conditions.values()],
        "push_conditions": [row["push"] for row in conditions.values() if row["push"]],
        "quarter_line_split": quarter,
        "quarter_line_split_conditions": _split_conditions(home_threshold, away_threshold) if quarter else None,
        "simultaneous_hit_exists": exists,
        "simultaneous_hit_low": low,
        "simultaneous_hit_high": high,
        "middle_verdict": _verdict(reason, profit, middle, exists),
        "rejection_reason": reason,
    }


def _verdict(reason, profit, middle, exists: bool) -> str:
    if reason is not None:
        return "rejected"
    if not exists:
        return "no_simultaneous_hit"
    if middle is not None and middle > 0:
        return "middle"
    if profit is not None and profit > 0:
        return "surebet"
    return "not_profitable"


def _push_text(line, prefix: str) -> str | None:
    if line is None or _is_half(line) or _is_quarter(line):
        return None
    return f"{prefix} == {line_token(line)}"


def _split_conditions(first, second) -> dict | None:
    rows = {}
    if first is not None and _is_quarter(first):
        rows["first"] = _split_line(first)
    if second is not None and _is_quarter(second):
        rows["second"] = _split_line(second)
    return rows or None


def _split_line(line: Decimal) -> dict:
    low = line - Decimal("0.25")
    high = line + Decimal("0.25")
    return {
        "split_lines": [line_token(low), line_token(high)],
        "half_stake_each": True,
        "settlement": "half stake on each split line",
    }


def _is_half(line: Decimal | None) -> bool:
    if line is None:
        return False
    doubled = line * 2
    return doubled == doubled.to_integral_value() and line % 1 != 0


def _is_quarter(line: Decimal | None) -> bool:
    if line is None:
        return False
    doubled = line * 2
    return doubled != doubled.to_integral_value()


def _floor(line: Decimal | None) -> int | None:
    if line is None:
        return None
    return int(line.to_integral_value(rounding=ROUND_FLOOR))


def _ceil(line: Decimal | None) -> int | None:
    if line is None:
        return None
    return int(line.to_integral_value(rounding=ROUND_CEILING))


def _negated(line: Decimal | None) -> Decimal | None:
    return -line if line is not None else None


def _gap(lower, upper) -> str | None:
    if lower is None or upper is None:
        return None
    return decimal_text(upper - lower)


def _formula(market_kind: str) -> str:
    if market_kind == "handicap":
        return "handicap_middle = min(outer settlement scenarios)"
    if market_kind == "cross":
        return "cross_market_band = both legs win on the same home margin"
    return "total_middle = 2 / (1/over_odds + 1/under_odds) - 1"


def _changed(previous, current):
    if previous is None or current is None:
        return None
    return previous != current


def _repeated(previous, current):
    if previous is None or current is None:
        return None
    return previous == current


def _difference(current: str | None, previous: str | None) -> str | None:
    if current is None or previous is None:
        return None
    try:
        return format(Decimal(current) - Decimal(previous), "f")
    except Exception:
        return None


def _first(*values):
    for value in values:
        if value is not None and value != "":
            return value
    return None
