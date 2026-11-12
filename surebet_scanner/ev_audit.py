"""Persistent JSONL audit of every EV calculation attempt.

The audit is information only: a logging failure never changes an EV result or
stops the scanner. Each line is one complete JSON object written with UTF-8 in
append mode, so a restart keeps the earlier records.
"""

from __future__ import annotations

import json
import logging
import threading
from datetime import datetime, timezone
from decimal import Decimal
from pathlib import Path

EV_AUDIT_LOG_PATH = Path("logs") / "ev_audit.log"
audit_logger = logging.getLogger("surebet.ev_audit")
audit_logger.propagate = False
_attach_lock = threading.Lock()
_write_lock = threading.Lock()
_handler: logging.Handler | None = None


def attach_ev_audit(path: Path | str | None = None) -> None:
    """Opens the audit file in append mode, creating the logs directory if needed."""
    global _handler
    target = Path(path) if path is not None else EV_AUDIT_LOG_PATH
    with _attach_lock:
        if _handler is not None:
            return
        target.parent.mkdir(parents=True, exist_ok=True)
        handler = logging.FileHandler(target, mode="a", encoding="utf-8")
        handler.setFormatter(logging.Formatter("%(message)s"))
        audit_logger.addHandler(handler)
        audit_logger.setLevel(logging.INFO)
        _handler = handler


def detach_ev_audit() -> None:
    global _handler
    with _attach_lock:
        if _handler is None:
            return
        audit_logger.removeHandler(_handler)
        _handler.close()
        _handler = None


def reset_ev_audit() -> None:
    detach_ev_audit()


def log_ev_audit(item, event, result) -> None:
    """Writes one record; any failure is swallowed so the scanner keeps running."""
    try:
        if _handler is None:
            return
        record = build_record(item, event, result)
        line = json.dumps(record, ensure_ascii=False, separators=(",", ":"))
        with _write_lock:
            audit_logger.info("%s", line)
    except Exception:
        return


def build_record(item, event, result) -> dict:
    return {
        "timestamp": _now_iso(),
        "calculated_at": _iso(result.calculated_at),
        "signal_id": item.id,
        "event_id": event.id if event is not None else None,
        "sport": item.sport,
        "league": item.league,
        "home": item.home,
        "away": item.away,
        "period": item.period,
        "market": item.market,
        "line": item.line or None,
        "signal_kind": item.kind,
        "goldbet_side": result.goldbet_side or None,
        "goldbet_odds": _decimal(result.goldbet_odds),
        "goldbet_received_at": _iso(result.goldbet_received_at),
        "pinnacle_over_odds": _decimal(result.pinnacle_over_odds),
        "pinnacle_under_odds": _decimal(result.pinnacle_under_odds),
        "pinnacle_over_received_at": _iso(result.pinnacle_over_received_at),
        "pinnacle_under_received_at": _iso(result.pinnacle_under_received_at),
        "pinnacle_quote_time_difference_ms": result.pinnacle_quote_time_difference_ms,
        "reference_side": result.reference_side or None,
        "reference_probability": _decimal(result.reference_probability),
        "ev_percent": _decimal(result.ev_percent),
        "ev_basis": result.ev_basis or None,
        "push_probability": _decimal(result.push_probability),
        "status": result.status,
        "reason": result.reason,
    }


def _decimal(value: Decimal | None) -> str | None:
    return format(value, "f") if value is not None else None


def _iso(value: datetime | None) -> str | None:
    if value is None:
        return None
    if value.tzinfo is None:
        value = value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc).isoformat()


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()