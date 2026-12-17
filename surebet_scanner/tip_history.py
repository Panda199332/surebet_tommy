"""Wide CSV history of the Goldbet price of every generated tip leg.

The tracker follows the exact market line of the Goldbet leg that produced the
tip. It keeps a closed tip in the tracker until its event ends, so the price
movement after the tip disappears is still recorded. One CSV row holds one tip
and all of its odds samples as ``(HH:MM:SS:odds)`` cells.
"""

from __future__ import annotations

import csv
import logging
import re
import threading
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path

from .audit_common import decimal_text
from .models import Surebet, line_token, parse_decimal

TIP_HISTORY_CSV_PATH = Path("logs") / "tip-goldbet-odds.csv"
EVENT_END_GRACE = timedelta(seconds=60)

CSV_BASE_FIELDS = (
    "surebet_profit_pct",
    "initial_odds",
    "sport",
    "period",
    "market",
    "line",
    "side",
    "event",
)
_SAMPLE_COLUMN = re.compile(r"^sample_(\d+)$")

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
class _HistoryRow:
    profit: str
    initial_odds: str
    sport: str
    period: str
    market: str
    line: str
    side: str
    event: str
    samples: list[str]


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
        self._historical_rows: list[_HistoryRow] = []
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
                reader = csv.DictReader(handle)
                fields = reader.fieldnames or []
                if any(name not in fields for name in CSV_BASE_FIELDS):
                    return
                rows = list(reader)
        except (OSError, csv.Error):
            return
        sample_fields = [
            name for name in fields if _SAMPLE_COLUMN.match(name)
        ]
        sample_fields.sort(key=lambda name: int(_SAMPLE_COLUMN.match(name).group(1)))
        with self._lock:
            for row in rows:
                samples = [
                    str(row.get(name) or "").strip()
                    for name in sample_fields
                    if str(row.get(name) or "").strip()
                ]
                self._historical_rows.append(
                    _HistoryRow(
                        profit=str(row.get("surebet_profit_pct") or ""),
                        initial_odds=str(row.get("initial_odds") or ""),
                        sport=str(row.get("sport") or ""),
                        period=str(row.get("period") or ""),
                        market=str(row.get("market") or ""),
                        line=str(row.get("line") or ""),
                        side=str(row.get("side") or ""),
                        event=str(row.get("event") or ""),
                        samples=samples,
                    )
                )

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
            max_samples = max(
                [len(row.samples) for row in self._historical_rows]
                + [len(entry.samples) for entry in entries]
                + [0]
            )
            sample_fields = [
                f"sample_{index}" for index in range(1, max_samples + 1)
            ]
            rows = []
            for history in self._historical_rows:
                row = _history_base(history)
                for index, name in enumerate(sample_fields):
                    row[name] = history.samples[index] if index < len(history.samples) else ""
                rows.append(row)
            for entry in entries:
                profit = (
                    f"{entry.profit * Decimal(100):.4f}"
                    if entry.profit is not None
                    else ""
                )
                row = {
                    "surebet_profit_pct": profit,
                    "initial_odds": decimal_text(entry.initial_odds),
                    "sport": entry.sport,
                    "period": entry.period,
                    "market": entry.market,
                    "line": entry.line,
                    "side": entry.side,
                    "event": f"{entry.home} vs {entry.away}",
                }
                for index, name in enumerate(sample_fields):
                    if index < len(entry.samples):
                        moment, odds = entry.samples[index]
                        row[name] = f"({moment:%H:%M:%S}:{decimal_text(odds)})"
                    else:
                        row[name] = ""
                rows.append(row)
            fields = list(CSV_BASE_FIELDS) + sample_fields
            self._csv_dirty = False
        try:
            path = _csv_path
            path.parent.mkdir(parents=True, exist_ok=True)
            temporary = path.with_suffix(path.suffix + ".tmp")
            with temporary.open("w", encoding="utf-8", newline="") as handle:
                writer = csv.DictWriter(
                    handle, fieldnames=fields, lineterminator="\n"
                )
                writer.writeheader()
                writer.writerows(rows)
            temporary.replace(path)
        except OSError:
            logger.warning("tip history csv write failed", exc_info=True)


def _history_base(history: _HistoryRow) -> dict:
    return {
        "surebet_profit_pct": history.profit,
        "initial_odds": history.initial_odds,
        "sport": history.sport,
        "period": history.period,
        "market": history.market,
        "line": history.line,
        "side": history.side,
        "event": history.event,
    }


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
