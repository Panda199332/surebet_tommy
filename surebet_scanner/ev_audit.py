"""Persistent JSONL audit of every EV calculation attempt.

The audit is information only: a logging failure never changes an EV result or
stops the scanner. Each line is one complete JSON object written with UTF-8 in
append mode, so a restart keeps the earlier records. The writer runs on a daemon
thread and only enqueues the record, so the scanner is never blocked by disk.
"""

from __future__ import annotations

import logging
import threading
from decimal import Decimal
from pathlib import Path

from .audit_common import (
    JsonlAudit,
    age_ms,
    common_fields,
    decimal_text,
    iso_utc,
    price_state_id,
    quote_id,
)

EV_AUDIT_LOG_PATH = Path("logs") / "ev_audit.log"
audit_logger = logging.getLogger("surebet.ev_audit")
audit_logger.propagate = False
_audit = JsonlAudit(EV_AUDIT_LOG_PATH, audit_logger)
_cache_lock = threading.Lock()
_last_price: dict[str, str | None] = {}
_last_ev: dict[str, str | None] = {}

_OK_STATUSES = frozenset({"ok", "integer_line_conditional"})


def attach_ev_audit(path: Path | str | None = None) -> None:
    """Opens the audit file in append mode, creating the logs directory if needed."""
    if path is not None:
        _audit.path = Path(path)
    _audit.attach()


def detach_ev_audit() -> None:
    _audit.detach()


def reset_ev_audit() -> None:
    _audit.detach()
    with _cache_lock:
        _last_price.clear()
        _last_ev.clear()


def flush_ev_audit() -> None:
    _audit.flush()


def log_ev_audit(item, event, result, source: str = "scanner", tip_gate: str | None = None) -> None:
    """Writes one record; any failure is swallowed so the scanner keeps running."""
    try:
        if not _audit.attached:
            return
        state = price_state_id(event.id, event.quotes) if event is not None else None
        with _cache_lock:
            previous_state = _last_price.get(item.id)
            previous_ev = _last_ev.get(item.id)
            record = build_record(
                item,
                event,
                result,
                source=source,
                tip_gate=tip_gate,
                price_state=state,
                previous_price_state_id=previous_state,
                previous_ev=previous_ev,
            )
            _last_price[item.id] = state
            _last_ev[item.id] = record.get("ev_percent")
        _audit.log(record)
    except Exception:
        return


def build_record(
    item,
    event,
    result,
    *,
    source: str = "scanner",
    tip_gate: str | None = None,
    price_state: str | None = None,
    previous_price_state_id: str | None = None,
    previous_ev: str | None = None,
) -> dict:
    quote = getattr(result, "goldbet_quote", None)
    ev_percent = decimal_text(result.ev_percent)
    previous_state = previous_price_state_id
    changed = None
    repeated = None
    if previous_state is not None and price_state is not None:
        changed = previous_state != price_state
        repeated = previous_state == price_state
    record = common_fields(
        item=item,
        event=event,
        quote=quote,
        now=result.calculated_at,
        source=source,
        signal_id=item.id,
        price_state=price_state,
        bookmaker="goldbet",
    )
    record.update(
        {
            "calculated_at": iso_utc(result.calculated_at),
            "signal_kind": item.kind,
            "goldbet_side": result.goldbet_side or None,
            "goldbet_odds": decimal_text(result.goldbet_odds),
            "goldbet_received_at": iso_utc(result.goldbet_received_at),
            "goldbet_quote_id": quote_id(getattr(result, "goldbet_quote", None)),
            "goldbet_age_ms": age_ms(result.goldbet_received_at, result.calculated_at),
            "pinnacle_over_odds": decimal_text(result.pinnacle_over_odds),
            "pinnacle_under_odds": decimal_text(result.pinnacle_under_odds),
            "pinnacle_over_quote_id": quote_id(getattr(result, "pinnacle_over_quote", None)),
            "pinnacle_under_quote_id": quote_id(getattr(result, "pinnacle_under_quote", None)),
            "pinnacle_over_received_at": iso_utc(result.pinnacle_over_received_at),
            "pinnacle_under_received_at": iso_utc(result.pinnacle_under_received_at),
            "pinnacle_over_age_ms": age_ms(result.pinnacle_over_received_at, result.calculated_at),
            "pinnacle_under_age_ms": age_ms(result.pinnacle_under_received_at, result.calculated_at),
            "pinnacle_quote_time_difference_ms": result.pinnacle_quote_time_difference_ms,
            "raw_implied_over_probability": decimal_text(getattr(result, "raw_over_probability", None)),
            "raw_implied_under_probability": decimal_text(getattr(result, "raw_under_probability", None)),
            "normalized_no_vig_over_probability": decimal_text(getattr(result, "normalized_over_probability", None)),
            "normalized_no_vig_under_probability": decimal_text(getattr(result, "normalized_under_probability", None)),
            "reference_side": result.reference_side or None,
            "reference_probability": decimal_text(result.reference_probability),
            "ev_formula": _ev_formula(result),
            "ev_formula_version": "1",
            "ev_percent": ev_percent,
            "ev_basis": result.ev_basis or None,
            "push_probability": decimal_text(result.push_probability),
            "status": result.status,
            "reason": result.reason,
            "ev_calculable": result.status in _OK_STATUSES,
            "ev_unavailable_reason": None if result.status in _OK_STATUSES else result.reason,
            "tip_gate_checked": source in {"api_tips", "api_tip"},
            "tip_gate_eligible": None if source == "scanner" else tip_gate is None,
            "tip_gate_reason": tip_gate,
            "previous_price_state_id": previous_state,
            "price_state_changed": changed,
            "price_state_repeat": repeated,
            "previous_ev_percent": previous_ev,
            "ev_change": _difference(ev_percent, previous_ev),
        }
    )
    return record


def _ev_formula(result) -> str | None:
    if result.ev_basis == "unconditional":
        return "ev = (1 - push_probability) * (win_probability * odds - 1)"
    if result.ev_basis == "conditional_no_push":
        return "ev = win_probability * odds - 1"
    return None


def _difference(current: str | None, previous: str | None) -> str | None:
    if current is None or previous is None:
        return None
    try:
        return format(Decimal(current) - Decimal(previous), "f")
    except Exception:
        return None
