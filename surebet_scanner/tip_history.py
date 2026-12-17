"""CSV history of the Goldbet price of every generated tip leg.

The tracker follows the exact market line of the Goldbet leg that produced the
tip. It keeps a closed tip in the tracker until its event ends, so the price
movement after the tip disappears is still recorded. One CSV row is written per
odds sample so the file is ready for pandas groupby/pivot analysis.
"""

from __future__ import annotations

import csv
import logging
import threading
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path

from .audit_common import decimal_text, iso_utc
from .models import Surebet, line_token, parse_decimal

TIP_HISTORY_CSV_PATH = Path("logs") / "tip-goldbet-odds.csv"
EVENT_END_GRACE = timedelta(seconds=60)

CSV_FIELDS = (
    "tip_id",
    "detected_at",
    "surebet_profit_pct",
    "initial_odds",
    "sport",
    "league",
    "event",
    "period",
    "market",
    "line",
    "side",
    "sample_index",
    "sample_time",
    "odds",
    "state",
    "history_id",
    "source_event_id",
)

logger = logging.getLogger("surebet.tip_history")
logger.propagate = False
_csv_path = TIP_HISTORY_CSV_PATH
_attached = False


def attach_tip_history(path: Path | str | None = None) -> None:
    global _csv_path, _attached
    if path is not None:
        _csv_path = Path(path)
    _csv_path.parent.mkdir(parents=True, exist_ok=True)
    _attached = True


def detach_tip_history() -> None:
    global _attached
    _attached = False


def reset_tip_history() -> None:
    global _csv_path, _attached
    _csv_path = TIP_HISTORY_CSV_PATH
    _attached = False


def flush_tip_history() -> None:
    return None


@dataclass
class _Entry:
    history_id: str
    tip_id: str
    detected_at: datetime
    sport: str
    league: str
    home: str
    away: str
    period: str
    market: str
    line: str
    side: str
    source_event_id: str
    profit: Decimal | None = None
    initial_odds: Decimal | None = None
    state: str = "open"
    last_odds: Decimal | None = None
    last_received_at: datetime | None = None
    last_price_changed_at: datetime | None = None
    closed_at: datetime | None = None
    missing_since: datetime | None = None
    ended_at: datetime | None = None
    samples: list[tuple[datetime, Decimal]] = field(default_factory=list)


class TipHistoryTracker:
    """Tracks the exact Goldbet leg price while the event is still present."""

    def __init__(self, event_end_grace: timedelta = EVENT_END_GRACE) -> None:
        self.event_end_grace = event_end_grace
        self._lock = threading.Lock()
        self._entries: dict[str, _Entry] = {}
        self._loaded = False
        self._csv_dirty = False

    def observe(self, opened, closed, matches, now: datetime) -> None:
        if not _attached:
            return
        self._load_csv()
        matches = tuple(matches or ())
        with self._lock:
            for tip in opened or ():
                for entry in _entries_for_tip(tip):
                    current = self._entries.get(entry.history_id)
                    if current is None:
                        self._entries[entry.history_id] = entry
                        self._sample(entry, matches, now, force=True)
                    elif current.state != "event_end":
                        self._sample(current, matches, now)
            for tip in closed or ():
                for entry in _entries_for_tip(tip):
                    current = self._entries.get(entry.history_id)
                    if current is None:
                        current = entry
                        self._entries[entry.history_id] = current
                    if current.state != "event_end" and current.closed_at is None:
                        current.closed_at = now
                        current.state = "closed"
                        self._csv_dirty = True
                    if current.state != "event_end":
                        self._sample(current, matches, now)
            for entry in list(self._entries.values()):
                if entry.state == "event_end":
                    continue
                event = _event_for_entry(matches, entry)
                if event is None:
                    if entry.missing_since is None:
                        entry.missing_since = now
                    elif now - entry.missing_since >= self.event_end_grace:
                        entry.state = "event_end"
                        entry.ended_at = now
                        self._csv_dirty = True
                    continue
                entry.missing_since = None
                self._sample(entry, event, now)
        if self._csv_dirty:
            self._render_csv()

    def _sample(self, entry: _Entry, matches, now: datetime, force: bool = False) -> None:
        event = matches if hasattr(matches, "quotes") else _event_for_entry(matches, entry)
        if event is None:
            return
        quote = _exact_goldbet_quote(event, entry)
        if quote is None:
            return
        if not force and entry.last_odds is not None and quote.odds == entry.last_odds:
            return
        entry.last_odds = quote.odds
        entry.last_received_at = quote.received_at
        entry.last_price_changed_at = quote.price_changed_at
        entry.samples.append((now, quote.odds))
        self._csv_dirty = True

    def _load_csv(self) -> None:
        if self._loaded or not _attached:
            return
        self._loaded = True
        path = _csv_path
        if not path.exists():
            return
        try:
            with path.open("r", encoding="utf-8", newline="") as handle:
                rows = list(csv.DictReader(handle))
        except (OSError, csv.Error):
            return
        grouped: dict[str, list[dict]] = {}
        for row in rows:
            history_id = str(row.get("history_id") or "")
            if history_id:
                grouped.setdefault(history_id, []).append(row)
        with self._lock:
            for history_id, group in grouped.items():
                entry = _entry_from_rows(history_id, group)
                if entry is not None:
                    self._entries[history_id] = entry

    def _render_csv(self) -> None:
        if not _attached:
            return
        with self._lock:
            entries = [
                entry
                for entry in self._entries.values()
                if entry.samples
            ]
            entries.sort(key=lambda entry: (entry.samples[0][0], entry.history_id))
            rows = []
            for entry in entries:
                event = f"{entry.home} vs {entry.away}"
                profit = (
                    f"{entry.profit * Decimal(100):.4f}"
                    if entry.profit is not None
                    else ""
                )
                initial = decimal_text(entry.initial_odds)
                for index, (moment, odds) in enumerate(entry.samples, start=1):
                    rows.append(
                        {
                            "tip_id": entry.tip_id,
                            "detected_at": iso_utc(entry.detected_at),
                            "surebet_profit_pct": profit,
                            "initial_odds": initial,
                            "sport": entry.sport,
                            "league": entry.league,
                            "event": event,
                            "period": entry.period,
                            "market": entry.market,
                            "line": entry.line,
                            "side": entry.side,
                            "sample_index": index,
                            "sample_time": iso_utc(moment),
                            "odds": decimal_text(odds),
                            "state": entry.state,
                            "history_id": entry.history_id,
                            "source_event_id": entry.source_event_id,
                        }
                    )
            self._csv_dirty = False
        try:
            path = _csv_path
            path.parent.mkdir(parents=True, exist_ok=True)
            temporary = path.with_suffix(path.suffix + ".tmp")
            with temporary.open("w", encoding="utf-8", newline="") as handle:
                writer = csv.DictWriter(
                    handle, fieldnames=CSV_FIELDS, lineterminator="\n"
                )
                writer.writeheader()
                writer.writerows(rows)
            temporary.replace(path)
        except OSError:
            logger.warning("tip history csv write failed", exc_info=True)


def _entry_from_rows(history_id: str, rows: list[dict]) -> _Entry | None:
    rows = sorted(rows, key=lambda row: int(row.get("sample_index") or 0))
    first = rows[0]
    detected_at = _parse_time(first.get("detected_at"))
    if detected_at is None:
        return None
    event = str(first.get("event") or "")
    home, separator, away = event.partition(" vs ")
    if not separator:
        home, away = event, ""
    samples = []
    for row in rows:
        moment = _parse_time(row.get("sample_time"))
        odds = parse_decimal(row.get("odds"))
        if moment is not None and odds is not None:
            samples.append((moment, odds))
    if not samples:
        return None
    profit_pct = parse_decimal(first.get("surebet_profit_pct"))
    profit = profit_pct / Decimal(100) if profit_pct is not None else None
    initial = parse_decimal(first.get("initial_odds"))
    if initial is None:
        initial = samples[0][1]
    return _Entry(
        history_id=history_id,
        tip_id=str(first.get("tip_id") or ""),
        detected_at=detected_at,
        sport=str(first.get("sport") or ""),
        league=str(first.get("league") or ""),
        home=home,
        away=away,
        period=str(first.get("period") or ""),
        market=str(first.get("market") or ""),
        line=str(first.get("line") or ""),
        side=str(first.get("side") or ""),
        source_event_id=str(first.get("source_event_id") or ""),
        profit=profit,
        initial_odds=initial,
        state=str(rows[-1].get("state") or "open"),
        last_odds=samples[-1][1],
        samples=samples,
    )


def _parse_time(value: object) -> datetime | None:
    if not value:
        return None
    text = str(value)
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        moment = datetime.fromisoformat(text)
    except ValueError:
        return None
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=timezone.utc)
    return moment.astimezone(timezone.utc)


def _entries_for_tip(tip: Surebet) -> list[_Entry]:
    entries = []
    detected = tip.detected_at.isoformat()
    for leg in tip.legs:
        if leg.book != "goldbet":
            continue
        period = leg.period or tip.period
        market = leg.market or tip.market
        line = _line_key(leg.line if leg.line is not None else tip.line)
        side = leg.side
        source_event_id = str(leg.source_event_id or "")
        history_id = f"{tip.id}|{detected}|{period}|{market}|{line}|{side}"
        entries.append(
            _Entry(
                history_id=history_id,
                tip_id=tip.id,
                detected_at=tip.detected_at,
                sport=tip.sport,
                league=tip.league,
                home=tip.home,
                away=tip.away,
                period=period,
                market=market,
                line=line,
                side=side,
                source_event_id=source_event_id,
                profit=tip.profit,
                initial_odds=leg.odds,
            )
        )
    return entries


def _event_for_entry(matches, entry: _Entry):
    for event in matches or ():
        source_ids = getattr(event, "source_ids", None) or {}
        if str(source_ids.get("goldbet", "")) == entry.source_event_id:
            return event
    if not entry.source_event_id:
        return None
    marker = f"goldbet:{entry.source_event_id}"
    for event in matches or ():
        if marker in str(getattr(event, "id", "")).split("|"):
            return event
    return None


def _exact_goldbet_quote(event, entry: _Entry):
    wanted = _line_variants(entry.line)
    found = [
        quote
        for quote in getattr(event, "quotes", ())
        if quote.book == "goldbet"
        and str(quote.source_event_id) == entry.source_event_id
        and quote.period == entry.period
        and quote.market == entry.market
        and quote.side == entry.side
        and line_token(quote.line) in wanted
    ]
    if not found:
        return None
    return max(found, key=lambda quote: (quote.received_at, quote.odds))


def _line_variants(line: str) -> set[str]:
    text = _line_key(line)
    if not text:
        return {""}
    variants = {text}
    number = parse_decimal(text)
    if number is not None and number != 0:
        variants.add(line_token(-number))
    return variants


def _line_key(value: object) -> str:
    text = str(value if value is not None else "").strip()
    if not text:
        return ""
    number = parse_decimal(text)
    return line_token(number) if number is not None else text
