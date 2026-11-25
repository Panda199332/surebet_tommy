"""In-process tip list and match/cycle logging."""

from __future__ import annotations

import logging
from collections import Counter
from datetime import datetime, timezone

from . import app_log
from .board import QuoteBoard
from .diag import NULL_STATS
from .match import MatchedEvent, Pending
from .models import CycleResult

logger = logging.getLogger("surebet")


class SurebetSink:
    def __init__(self) -> None:
        self.open_ids: set[str] = set()
        self.announced_ids: set[str] = set()
        self.surebets: tuple = ()
        self.compares: tuple = ()
        self.specs: tuple = ()
        self.gate = None
        self.stats = NULL_STATS
        self.matches: tuple = ()
        self.ev_max_age = None
        self._match_ids: set[str] = set()
        self._pending_keys: set[tuple] = set()
        self._compare_lines: dict[str, str] = {}
        self._match_at: dict[str, str] = {}

    def publish(
        self,
        result: CycleResult,
        board: QuoteBoard,
        matches: list[MatchedEvent],
        pending: list[Pending],
    ) -> None:
        current = {item.id for item in result.opened}
        self._log_matches(matches)
        self._log_pending(pending)
        self._log_compares(result.compares)
        for item in result.opened:
            if item.id not in self.open_ids:
                app_log.emit_tip(_tip_open_record(item, self._match_at.get(_event_id_of(item))))
        linked = Counter(match.sport for match in matches)
        status = " ".join(board.status_lines())
        logger.info(
            "cycle matched=%s open_tips=%s Soccer=%s Basketball=%s Tennis=%s compared=%s pending=%s %s",
            len(matches),
            len(result.opened),
            linked.get("Soccer", 0),
            linked.get("Basketball", 0),
            linked.get("Tennis", 0),
            result.compared,
            len(pending),
            status,
        )
        app_log.emit_funnel(
            {
                "kind": "cycle",
                "matched": len(matches),
                "open_tips": len(result.opened),
                "soccer": linked.get("Soccer", 0),
                "basketball": linked.get("Basketball", 0),
                "tennis": linked.get("Tennis", 0),
                "compared": result.compared,
                "pending": len(pending),
            }
        )
        self.open_ids = current
        self.surebets = result.opened
        self.compares = result.compares
        self.matches = tuple(matches)

    def match_ts(self, event_id: str) -> str | None:
        return self._match_at.get(event_id)

    def _log_compares(self, compares: tuple) -> None:
        current = {item.id: item for item in compares}
        for key in sorted(set(current) - set(self._compare_lines)):
            item = current[key]
            text = _compare_text(item)
            self._compare_lines[key] = text
            app_log.emit_match({"kind": "compare", "compare_id": key, "text": text, **_compare_record(item)})
        for key in sorted(set(self._compare_lines) & set(current)):
            text = _compare_text(current[key])
            if self._compare_lines[key] != text:
                self._compare_lines[key] = text
                app_log.emit_match(
                    {"kind": "compare", "compare_id": key, "text": text, **_compare_record(current[key])}
                )
        for key in sorted(set(self._compare_lines) - set(current)):
            app_log.emit_match({"kind": "compare_removed", "compare_id": key})
        self._compare_lines = {key: _compare_text(item) for key, item in current.items()}

    def _log_matches(self, matches: list[MatchedEvent]) -> None:
        current = {item.id: item for item in matches}
        now = datetime.now(timezone.utc).isoformat()
        for key in sorted(set(current) - self._match_ids):
            match = current[key]
            self._match_at[key] = now
            record = _match_record(match, now)
            app_log.emit_match(record)
            app_log.emit_feed_timing(_feed_from_match(match, now))
        for key in sorted(self._match_ids - set(current)):
            self._match_at.pop(key, None)
            app_log.emit_match({"kind": "match_removed", "event_id": key})
        self._match_ids = set(current)

    def _log_pending(self, pending: list[Pending]) -> None:
        current = {_pending_key(row): row for row in pending}
        for key in sorted(set(current) - self._pending_keys):
            row = current[key]
            app_log.emit_match(
                {
                    "kind": "pending",
                    "sport": row.sport,
                    "left": row.left,
                    "right": row.right,
                    "score": row.score,
                }
            )
        for key in sorted(self._pending_keys - set(current)):
            app_log.emit_match(
                {"kind": "pending_removed", "sport": key[0], "left": key[1], "right": key[2]}
            )
        self._pending_keys = set(current)


def _match_record(match: MatchedEvent, ts: str) -> dict:
    books = {}
    for quote in match.quotes:
        books.setdefault(
            quote.book,
            {
                "home": quote.home,
                "away": quote.away,
                "score": quote.score,
                "source_event_id": quote.source_event_id,
                "league": quote.league,
            },
        )
    return {
        "ts": ts,
        "event_id": match.id,
        "sport": match.sport,
        "league": match.league,
        "home": match.home,
        "away": match.away,
        "scores": dict(match.scores),
        "books": books,
    }


def _feed_from_match(match: MatchedEvent, ts: str) -> dict:
    """Per matched event: latest Gold overview/detail quote ages when known."""
    overview_ts = None
    detail_ts = None
    for quote in match.quotes:
        if quote.book != "goldbet" or quote.received_at is None:
            continue
        stamp = quote.received_at.astimezone(timezone.utc).isoformat()
        # Quotes without a detail pass still carry overview received_at.
        if overview_ts is None or stamp < overview_ts:
            overview_ts = stamp
        if detail_ts is None or stamp > detail_ts:
            detail_ts = stamp
    ms = None
    if overview_ts and detail_ts and overview_ts != detail_ts:
        try:
            start = datetime.fromisoformat(overview_ts)
            end = datetime.fromisoformat(detail_ts)
            ms = int((end - start).total_seconds() * 1000)
        except ValueError:
            ms = None
    return {
        "ts": ts,
        "event_id": match.id,
        "sport": match.sport,
        "overview_ts": overview_ts,
        "detail_ts": detail_ts,
        "overview_to_detail_ms": ms,
    }


def _match_text(match: MatchedEvent) -> str:
    sides: dict[str, str] = {}
    for quote in match.quotes:
        sides.setdefault(
            quote.book,
            f"{quote.home}/{quote.away} {quote.score} #{quote.source_event_id}",
        )
    books = " = ".join(f"{book} {sides[book]}" for book in sorted(sides))
    return f"match {match.sport} {books}"


def _compare_text(item) -> str:
    legs = ", ".join(f"{leg.book} {leg.side} {leg.odds}" for leg in item.legs)
    percent = item.profit * 100
    return (
        f"compare {item.sport} {item.home} vs {item.away} {item.period} {item.market} "
        f"{legs} = {percent:+.2f}%"
    )


def _compare_record(item) -> dict:
    return {
        "sport": item.sport,
        "home": item.home,
        "away": item.away,
        "period": item.period,
        "market": item.market,
        "line": item.line,
        "profit": format(item.profit, "f"),
        "legs": [
            {"book": leg.book, "side": leg.side, "odds": format(leg.odds, "f")} for leg in item.legs
        ],
    }


def _pending_key(row: Pending) -> tuple:
    return (row.sport, row.left, row.right, round(row.score, 3))


def _event_id_of(item) -> str:
    parts = item.id.split("|")
    return "|".join(parts[:3]) if len(parts) >= 3 else item.id


def _tip_open_record(item, match_ts: str | None) -> dict:
    gold = next((leg for leg in item.legs if leg.book == "goldbet"), None)
    pin = next((leg for leg in item.legs if leg.book == "pinnacle"), None)
    ev = getattr(item, "ev", None)
    return {
        "kind": "tip_open",
        "tip_id": item.id,
        "sport": item.sport,
        "league": item.league,
        "home": item.home,
        "away": item.away,
        "period": item.period,
        "market": item.market,
        "line": item.line,
        "structure": item.structure,
        "tip_create_ts": item.detected_at.isoformat() if item.detected_at else None,
        "match_ts": match_ts,
        "detail_ts": gold.received_at.isoformat() if gold is not None else None,
        "goldbet_odds": format(gold.odds, "f") if gold is not None else None,
        "pinnacle_odds": format(pin.odds, "f") if pin is not None else None,
        "goldbet_home_away": {
            leg.side: format(leg.odds, "f") for leg in item.legs if leg.book == "goldbet"
        },
        "pinnacle_home_away": {
            leg.side: format(leg.odds, "f") for leg in item.legs if leg.book == "pinnacle"
        },
        "ev": None if ev is None or ev.ev_percent is None else format(ev.ev_percent, "f"),
        "ev_status": None if ev is None else ev.status,
        "ev_reason": None if ev is None else ev.reason,
    }
