"""Latest snapshot per book.

A failed book keeps its previous quotes, and a stale sport is dropped from
calculation immediately. An empty successful snapshot means the sport has no
in-progress events. Snapshot replacement and single-quote updates happen under
the same lock.
"""

from __future__ import annotations

import threading
from dataclasses import dataclass, field, replace
from datetime import datetime, timedelta

from .diag import age_bucket
from .models import SPORTS, Quote, line_token


@dataclass(frozen=True)
class QuoteRef:
    source_event_id: str
    period: str
    market: str
    side: str
    line: str


# A quote that a periodic refresh did not restamp for this long is no longer offered.
MERGE_KEEP = timedelta(seconds=30)


@dataclass
class Snap:
    book: str
    sport: str
    quotes: list[Quote]
    last_success: datetime | None
    status: str
    excluded: bool


@dataclass
class QuoteBoard:
    _snaps: dict[tuple[str, str], Snap] = field(default_factory=dict)
    _lock: threading.Lock = field(default_factory=threading.Lock, repr=False, compare=False)

    def replace_sport(self, book: str, sport: str, quotes: list[Quote], now: datetime) -> None:
        with self._lock:
            self._snaps[(book, sport)] = Snap(
                book=book,
                sport=sport,
                quotes=list(quotes),
                last_success=now,
                status="ok",
                excluded=False,
            )


    def replace_event(self, book: str, sport: str, source_ids: set[str], quotes: list[Quote], now: datetime) -> None:
        ids = {str(item) for item in source_ids}
        with self._lock:
            snap = self._snaps.get((book, sport))
            if snap is not None and snap.excluded:
                return
            if snap is None:
                self._snaps[(book, sport)] = Snap(
                    book=book,
                    sport=sport,
                    quotes=list(quotes),
                    last_success=now,
                    status="ok",
                    excluded=False,
                )
                return
            kept = [quote for quote in snap.quotes if str(quote.source_event_id) not in ids]
            kept.extend(quotes)
            snap.quotes = kept
            snap.last_success = now
            snap.status = "ok"


    def merge_quotes(self, book: str, sport: str, quotes: list[Quote], now: datetime) -> None:
        """Adds quotes and refreshes the ones the board did not restamp after `now`.

        A quote the book pushed while a snapshot request was in flight is newer than that
        response, so it is kept instead of being overwritten by the older price.
        """
        with self._lock:
            snap = self._snaps.get((book, sport))
            if snap is None:
                self._snaps[(book, sport)] = Snap(
                    book=book,
                    sport=sport,
                    quotes=list(quotes),
                    last_success=now,
                    status="ok",
                    excluded=False,
                )
                return
            if snap.excluded:
                return
            incoming = list(quotes)
            incoming_keys = {_key(quote) for quote in incoming}
            kept: list[Quote] = []
            newer: set[tuple] = set()
            for quote in snap.quotes:
                key = _key(quote)
                if key not in incoming_keys:
                    if now - quote.received_at <= MERGE_KEEP:
                        kept.append(quote)
                    continue
                if quote.received_at > now:
                    kept.append(quote)
                    newer.add(key)
            kept.extend(quote for quote in incoming if _key(quote) not in newer)
            snap.quotes = kept
            snap.last_success = now
            snap.status = "ok"


    def replace_book(self, book: str, quotes: list[Quote], now: datetime, sports: tuple[str, ...] = SPORTS) -> None:
        grouped: dict[str, list[Quote]] = {sport: [] for sport in sports}
        for quote in quotes:
            if quote.sport in grouped:
                grouped[quote.sport].append(quote)
        for sport, items in grouped.items():
            self.replace_sport(book, sport, items, now)

    def patch_odds(self, book: str, sport: str, ref: QuoteRef, odds, now: datetime) -> bool:
        with self._lock:
            snap = self._snaps.get((book, sport))
            if snap is None or snap.excluded:
                return False
            changed = False
            for index, quote in enumerate(snap.quotes):
                if _matches(quote, ref):
                    snap.quotes[index] = replace(quote, odds=odds, received_at=now)
                    changed = True
            return changed


    def remove_quote(self, book: str, sport: str, ref: QuoteRef) -> bool:
        with self._lock:
            snap = self._snaps.get((book, sport))
            if snap is None or snap.excluded:
                return False
            kept = [quote for quote in snap.quotes if not _matches(quote, ref)]
            if len(kept) == len(snap.quotes):
                return False
            snap.quotes = kept
            return True


    def exclude_sport(self, book: str, sport: str) -> None:
        with self._lock:
            snap = self._snaps.get((book, sport))
            if snap is None:
                return
            snap.status = "stale"
            snap.excluded = True


    def fail_sport(self, book: str, sport: str) -> None:
        with self._lock:
            snap = self._snaps.get((book, sport))
            if snap is None:
                self._snaps[(book, sport)] = Snap(
                    book=book,
                    sport=sport,
                    quotes=[],
                    last_success=None,
                    status="failed",
                    excluded=False,
                )
                return
            snap.status = "failed"


    def fail_book(self, book: str, sports: tuple[str, ...] = SPORTS) -> None:
        for sport in sports:
            self.fail_sport(book, sport)

    def active(self, now: datetime, max_age: timedelta) -> list[Quote]:
        with self._lock:
            out: list[Quote] = []
            for snap in self._snaps.values():
                if snap.excluded or snap.last_success is None:
                    continue
                if now - snap.last_success > max_age:
                    continue
                for quote in snap.quotes:
                    if now - quote.received_at <= max_age:
                        out.append(quote)
            return out

    def diagnose(self, now: datetime, max_age: timedelta, stats) -> None:
        """Counts what active() leaves out and why, and measures how old the kept quotes are."""
        ages: dict[str, list] = {}
        with self._lock:
            for snap in self._snaps.values():
                label = f"{snap.book}.{snap.sport}"
                if snap.excluded:
                    stats.count("board", f"snapshot_excluded_{snap.book}", snap.sport, unit=label)
                    continue
                if snap.last_success is None:
                    stats.count("board", f"snapshot_never_succeeded_{snap.book}", snap.sport, unit=label)
                    continue
                snap_age = (now - snap.last_success).total_seconds()
                stats.gauge(f"snapshot_age_{label}", 1, snap_age, snap_age)
                if snap.status != "ok":
                    stats.count("board", f"snapshot_{snap.status}_{snap.book}", snap.sport, unit=label)
                if now - snap.last_success > max_age:
                    stats.count("board", f"snapshot_stale_{snap.book}", snap.sport, unit=label)
                    continue
                for quote in snap.quotes:
                    age = (now - quote.received_at).total_seconds()
                    if now - quote.received_at <= max_age:
                        entry = ages.setdefault(snap.book, [0, 0.0, 0.0])
                        entry[0] += 1
                        entry[1] += age
                        entry[2] = max(entry[2], age)
                        continue
                    stats.count(
                        "board",
                        f"quote_stale_{snap.book}_{age_bucket(age)}",
                        quote.sport,
                        quote.period,
                        quote.market,
                        f"{snap.book}:{quote.source_event_id}",
                    )
        for book, (count, total, maximum) in ages.items():
            stats.gauge(f"quote_age_{book}", count, total, maximum)

    def status_lines(self) -> list[str]:
        with self._lock:
            lines = []
            for key in sorted(self._snaps):
                snap = self._snaps[key]
                ts = snap.last_success.isoformat() if snap.last_success else "-"
                lines.append(f"{snap.book}.{snap.sport}={snap.status} last_success={ts}")
            return lines


def _matches(quote: Quote, ref: QuoteRef) -> bool:
    return (
        quote.source_event_id == ref.source_event_id
        and quote.period == ref.period
        and quote.market == ref.market
        and quote.side == ref.side
        and line_token(quote.line) == ref.line
    )


def _key(quote: Quote) -> tuple[str, str, str, str, str]:
    return (
        quote.source_event_id,
        quote.period,
        quote.market,
        quote.side,
        line_token(quote.line),
    )
