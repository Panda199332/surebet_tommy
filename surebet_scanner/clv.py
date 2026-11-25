"""Closing-line feedback for Goldbet-only bets.

The client posts a placement when it bets, and optionally an outcome later. Each
scanner cycle samples Pinnacle's same-side price once the bet is old enough, so
CLV is measured against the live reference book rather than a frozen tip quote.
"""

from __future__ import annotations

import logging
import threading
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path

from .audit_common import JsonlAudit, decimal_text, iso_utc
from .models import parse_decimal

CLV_AUDIT_LOG_PATH = Path("logs") / "clv_audit.log"
audit_logger = logging.getLogger("surebet.clv_audit")
audit_logger.propagate = False
_audit = JsonlAudit(CLV_AUDIT_LOG_PATH, audit_logger)

_ONE = Decimal(1)
_HUNDRED = Decimal(100)


def attach_clv_audit(path: Path | str | None = None) -> None:
    if path is not None:
        _audit.path = Path(path)
    _audit.attach()


def detach_clv_audit() -> None:
    _audit.detach()


def reset_clv_audit() -> None:
    _audit.detach()


def flush_clv_audit() -> None:
    _audit.flush()


@dataclass
class BetPlacement:
    bet_id: str
    tip_id: str
    placed_at: datetime
    sport: str = ""
    market: str = ""
    period: str = ""
    side: str = ""
    line: str = ""
    kind: str = "surebet"
    goldbet_odds: Decimal | None = None
    pinnacle_odds_at_place: Decimal | None = None
    pinnacle_odds_later: Decimal | None = None
    sampled_at: datetime | None = None
    clv_percent: Decimal | None = None
    outcome: str | None = None
    source_event_id: str = ""


@dataclass
class ClvBook:
    """In-memory placements plus an append-only audit log."""

    sample_after: timedelta = timedelta(seconds=60)
    _lock: threading.Lock = field(default_factory=threading.Lock, repr=False)
    _bets: dict[str, BetPlacement] = field(default_factory=dict)

    def place(self, payload: object, matches=(), now: datetime | None = None) -> dict:
        """Records a Goldbet bet the client just sent, with the current Pin price."""
        if not isinstance(payload, dict):
            return {"ok": False, "reason": "invalid_payload"}
        tip_id = str(payload.get("tip_id") or payload.get("id") or "").strip()
        if not tip_id:
            return {"ok": False, "reason": "tip_id_required"}
        moment = now or datetime.now(timezone.utc)
        gold = parse_decimal(payload.get("odds") or payload.get("goldbet_odds"))
        side = str(payload.get("side") or "").strip()
        period = str(payload.get("period") or "").strip()
        market = str(payload.get("market") or "").strip()
        line = str(payload.get("line") if payload.get("line") is not None else "").strip()
        kind = str(payload.get("kind") or "surebet").strip() or "surebet"
        sport = str(payload.get("sport") or "").strip()
        source_event_id = str(payload.get("source_event_id") or "").strip()
        pin = _pinnacle_same_side(matches, tip_id, side, period, market, line)
        if pin is None and payload.get("pinnacle_odds") is not None:
            pin = parse_decimal(payload.get("pinnacle_odds"))
        bet_id = str(payload.get("bet_id") or "").strip() or uuid.uuid4().hex
        row = BetPlacement(
            bet_id=bet_id,
            tip_id=tip_id,
            placed_at=moment,
            sport=sport,
            market=market,
            period=period,
            side=side,
            line=line,
            kind=kind,
            goldbet_odds=gold,
            pinnacle_odds_at_place=pin.odds if isinstance(pin, _PinQuote) else pin,
            source_event_id=source_event_id or (pin.source_event_id if isinstance(pin, _PinQuote) else ""),
        )
        if isinstance(pin, _PinQuote):
            row.pinnacle_odds_at_place = pin.odds
            row.source_event_id = row.source_event_id or pin.source_event_id
            if not row.side:
                row.side = pin.side
            if not row.period:
                row.period = pin.period
            if not row.market:
                row.market = pin.market
            if not row.line and pin.line is not None:
                row.line = str(pin.line)
        with self._lock:
            self._bets[bet_id] = row
        _log(
            {
                "event": "place",
                "bet_id": bet_id,
                "tip_id": tip_id,
                "placed_at": iso_utc(moment),
                "sport": row.sport,
                "market": row.market,
                "period": row.period,
                "side": row.side,
                "line": row.line,
                "kind": row.kind,
                "goldbet_odds": decimal_text(row.goldbet_odds),
                "pinnacle_odds_at_place": decimal_text(row.pinnacle_odds_at_place),
            }
        )
        return {"ok": True, "bet_id": bet_id}

    def result(self, payload: object) -> dict:
        """Attaches won/lost/push/cancelled once the client knows the outcome."""
        if not isinstance(payload, dict):
            return {"ok": False, "reason": "invalid_payload"}
        bet_id = str(payload.get("bet_id") or "").strip()
        tip_id = str(payload.get("tip_id") or payload.get("id") or "").strip()
        outcome = str(payload.get("outcome") or "").strip().casefold()
        if outcome not in {"won", "lost", "push", "cancelled", "void"}:
            return {"ok": False, "reason": "outcome_required"}
        with self._lock:
            row = self._bets.get(bet_id) if bet_id else None
            if row is None and tip_id:
                row = next((item for item in self._bets.values() if item.tip_id == tip_id), None)
            if row is None:
                return {"ok": False, "reason": "bet_not_found"}
            row.outcome = outcome
            snapshot = _row_dict(row)
        _log({"event": "result", **snapshot})
        return {"ok": True, "bet_id": row.bet_id, "outcome": outcome}

    def sample(self, matches, now: datetime, after: timedelta | None = None) -> int:
        """Fills pinnacle_odds_later for bets that are old enough and still open."""
        wait = after if after is not None else self.sample_after
        updated = 0
        with self._lock:
            rows = list(self._bets.values())
        for row in rows:
            if row.pinnacle_odds_later is not None:
                continue
            if row.outcome in {"cancelled", "void"}:
                continue
            if now - row.placed_at < wait:
                continue
            pin = _pinnacle_same_side(
                matches, row.tip_id, row.side, row.period, row.market, row.line
            )
            if pin is None:
                continue
            odds = pin.odds if isinstance(pin, _PinQuote) else parse_decimal(pin)
            if odds is None or odds <= _ONE:
                continue
            clv = _clv_percent(row.goldbet_odds, odds)
            with self._lock:
                current = self._bets.get(row.bet_id)
                if current is None or current.pinnacle_odds_later is not None:
                    continue
                current.pinnacle_odds_later = odds
                current.sampled_at = now
                current.clv_percent = clv
                snapshot = _row_dict(current)
            _log({"event": "sample", **snapshot})
            updated += 1
        return updated

    def summary(self) -> dict:
        with self._lock:
            rows = [_row_dict(item) for item in self._bets.values()]
        sampled = [row for row in rows if row.get("clv_percent") is not None]
        clvs = [Decimal(row["clv_percent"]) for row in sampled]
        by_bucket: dict[str, list[Decimal]] = {}
        for row in sampled:
            key = f"{row.get('sport') or '-'}|{row.get('market') or '-'}|{row.get('kind') or '-'}"
            by_bucket.setdefault(key, []).append(Decimal(row["clv_percent"]))
        return {
            "bets": len(rows),
            "sampled": len(sampled),
            "avg_clv_percent": decimal_text(sum(clvs) / len(clvs)) if clvs else None,
            "buckets": {
                key: {
                    "n": len(values),
                    "avg_clv_percent": decimal_text(sum(values) / len(values)),
                }
                for key, values in sorted(by_bucket.items())
            },
            "recent": rows[-50:],
        }


@dataclass(frozen=True)
class _PinQuote:
    odds: Decimal
    side: str
    period: str
    market: str
    line: object
    source_event_id: str


def _clv_percent(taken, closing) -> Decimal | None:
    """Positive when the taken Goldbet price is longer than the later Pinnacle price."""
    price = parse_decimal(taken)
    close = parse_decimal(closing)
    if price is None or close is None or price <= _ONE or close <= _ONE:
        return None
    return (price / close - _ONE) * _HUNDRED


def pinnacle_same_side(matches, tip_id: str, side: str, period: str, market: str, line: str):
    """Pinnacle quote on the same selection as the Goldbet tip leg, if any."""
    event = _find_event(matches, tip_id)
    if event is None:
        return None
    side = side or _side_from_tip(tip_id, matches)
    period = period or ""
    market = market or ""
    candidates = [
        quote
        for quote in event.quotes
        if quote.book == "pinnacle"
        and (not side or quote.side == side)
        and (not period or quote.period == period)
        and (not market or quote.market == market)
    ]
    if line:
        from .models import line_token

        wanted = line_token(parse_decimal(line)) if parse_decimal(line) is not None else line
        lined = [
            quote
            for quote in candidates
            if line_token(quote.line) == wanted or (quote.line is None and not wanted)
        ]
        if lined:
            candidates = lined
    if not candidates:
        return None
    best = max(candidates, key=lambda quote: (quote.received_at, quote.odds))
    return _PinQuote(
        odds=best.odds,
        side=best.side,
        period=best.period,
        market=best.market,
        line=best.line,
        source_event_id=best.source_event_id,
    )


def _pinnacle_same_side(matches, tip_id: str, side: str, period: str, market: str, line: str):
    return pinnacle_same_side(matches, tip_id, side, period, market, line)


def _side_from_tip(tip_id: str, matches) -> str:
    return ""


def _find_event(matches, tip_id: str):
    if not matches or not tip_id:
        return None
    for event in sorted(matches, key=lambda row: len(getattr(row, "id", "")), reverse=True):
        if tip_id.startswith(getattr(event, "id", "") + "|"):
            return event
    return None


def _row_dict(row: BetPlacement) -> dict:
    return {
        "bet_id": row.bet_id,
        "tip_id": row.tip_id,
        "placed_at": iso_utc(row.placed_at),
        "sampled_at": iso_utc(row.sampled_at) if row.sampled_at else None,
        "sport": row.sport,
        "market": row.market,
        "period": row.period,
        "side": row.side,
        "line": row.line,
        "kind": row.kind,
        "goldbet_odds": decimal_text(row.goldbet_odds),
        "pinnacle_odds_at_place": decimal_text(row.pinnacle_odds_at_place),
        "pinnacle_odds_later": decimal_text(row.pinnacle_odds_later),
        "clv_percent": decimal_text(row.clv_percent),
        "outcome": row.outcome,
    }


def _log(record: dict) -> None:
    try:
        from . import app_log

        app_log.emit_clv(record)
        if _audit.attached:
            _audit.log(record)
    except Exception:
        return
