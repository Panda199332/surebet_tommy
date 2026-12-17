"""Log and in-process list."""

from __future__ import annotations

import logging
import re
import threading
from collections import Counter
from datetime import datetime, timezone
from pathlib import Path

from .board import QuoteBoard
from .diag import NULL_STATS
from .match import MatchedEvent, Pending
from .models import CycleResult

logger = logging.getLogger("surebet")
MATCH_LOG_PATH = Path("logs") / "match.log"
_match_lock = threading.Lock()
_match_handler: logging.Handler | None = None


class _MatchLine(logging.Filter):
    def filter(self, record: logging.LogRecord) -> bool:
        message = record.getMessage()
        return bool(re.match(r"^\d{2}:\d{2}:\d{2} \| ", message))


def attach_match_log(path: Path | None = None) -> None:
    """Writes only match/removal/pending lines to the file. The cycle summary stays on the terminal only."""
    global _match_handler
    target = path or MATCH_LOG_PATH
    with _match_lock:
        if _match_handler is not None:
            return
        target.parent.mkdir(parents=True, exist_ok=True)
        handler = logging.FileHandler(target, encoding="utf-8")
        handler.setFormatter(logging.Formatter("%(message)s"))
        handler.addFilter(_MatchLine())
        logger.addHandler(handler)
        _match_handler = handler


def reset_match_log() -> None:
    global _match_handler
    with _match_lock:
        if _match_handler is None:
            return
        logger.removeHandler(_match_handler)
        _match_handler.close()
        _match_handler = None


class SurebetSink:
    def __init__(self) -> None:
        self.open_ids: set[str] = set()
        self.surebets: tuple = ()
        self.compares: tuple = ()
        # Enabled page filters. Empty until the page sends them; the scanner
        # still builds every surebet, and the filter only narrows the tips.
        self.specs: tuple = ()
        # What the tips endpoint must refuse because the client cannot see it.
        self.gate = None
        self.stats = NULL_STATS
        # The latest matched events, so the tips endpoint can recompute EV from
        # the current Pinnacle and goldbet prices without changing a signal.
        self.matches: tuple = ()
        # Raw per-book event lists and the pairs the matcher linked, for the page.
        self.event_board: dict = {"goldbet": [], "pinnacle": [], "matched": []}
        self.ev_max_age = None
        self._match_ids: set[str] = set()
        self.match_diff_logging = True
        self._pending_keys: set[tuple] = set()
        self._compare_lines: dict[str, str] = {}

    def publish(
        self,
        result: CycleResult,
        board: QuoteBoard,
        matches: list[MatchedEvent],
        pending: list[Pending],
        events: dict | None = None,
    ) -> None:
        current = {item.id for item in result.opened}
        for item in result.opened:
            if item.id not in self.open_ids:
                legs = ", ".join(
                    f"{leg.book} {leg.side} {leg.odds} ({leg.stake:.4f})" for leg in item.legs
                )
                logger.info(
                    "%s %s %s vs %s %s profit=%.4f %s%s",
                    item.kind,
                    item.sport,
                    item.home,
                    item.away,
                    item.market if not item.line else f"{item.market} {item.line}",
                    float(item.profit),
                    legs,
                    _extra_text(item),
                )
        for item in result.closed:
            logger.info("surebet closed %s %s vs %s %s", item.sport, item.home, item.away, item.market)
        self._log_matches(matches)
        self._log_pending(pending)
        self._log_compares(result.compares)
        linked = Counter(match.sport for match in matches)
        status = " ".join(board.status_lines())
        logger.info(
            "cycle linked Soccer=%s Basketball=%s Tennis=%s compared=%s open=%s pending=%s %s",
            linked.get("Soccer", 0),
            linked.get("Basketball", 0),
            linked.get("Tennis", 0),
            result.compared,
            len(result.opened),
            len(pending),
            status,
        )
        self.open_ids = current
        self.surebets = result.opened
        self.compares = result.compares
        self.matches = tuple(matches)
        if events is not None:
            self.event_board = events

    def _log_compares(self, compares: tuple) -> None:
        current = {item.id: _compare_text(item) for item in compares}
        for key in sorted(set(current) - set(self._compare_lines)):
            logger.info("%s", current[key])
        for key in sorted(set(self._compare_lines) & set(current)):
            if self._compare_lines[key] != current[key]:
                logger.info("%s", current[key])
        for key in sorted(set(self._compare_lines) - set(current)):
            logger.info("compare removed %s", key)
        self._compare_lines = current

    def log_match_once(self, match: MatchedEvent) -> None:
        logger.info("%s", _match_text(match))

    def _log_matches(self, matches: list[MatchedEvent]) -> None:
        current = {item.id: item for item in matches}
        if self.match_diff_logging:
            for key in sorted(set(current) - self._match_ids):
                logger.info("%s", _match_text(current[key]))
            for key in sorted(self._match_ids - set(current)):
                logger.info("match removed %s", key)
        self._match_ids = set(current)

    def _log_pending(self, pending: list[Pending]) -> None:
        current = {_pending_key(row): row for row in pending}
        for key in sorted(set(current) - self._pending_keys):
            row = current[key]
            logger.info("match pending %s %s %s %.3f", row.sport, row.left, row.right, row.score)
        for key in sorted(self._pending_keys - set(current)):
            logger.info("match pending removed %s %s %s", key[0], key[1], key[2])
        self._pending_keys = set(current)


def _match_text(match: MatchedEvent) -> str:
    stamp = datetime.now(timezone.utc).strftime("%H:%M:%S")
    sides = {
        book: f"{names[0]} vs {names[1]}"
        for book, names in getattr(match, "raw_names", {}).items()
    }
    for quote in match.quotes:
        sides.setdefault(quote.book, f"{quote.home} vs {quote.away}")
    goldbet = sides.get("goldbet", "-")
    pinnacle = sides.get("pinnacle", "-")
    return f"{stamp} | {match.sport} | {goldbet} | {pinnacle}"


def _compare_text(item) -> str:
    legs = ", ".join(f"{leg.book} {leg.side} {leg.odds}" for leg in item.legs)
    percent = item.profit * 100
    return (
        f"compare {item.sport} {item.home} vs {item.away} {item.period} {item.market} "
        f"{legs} = {percent:+.2f}%"
    )


def _extra_text(item) -> str:
    """Structure, middle and shadow EV details, empty for a plain surebet."""
    parts = []
    if item.structure:
        parts.append(f"structure={item.structure}")
    if item.middle_size:
        parts.append(f"middle={float(item.middle):.4f} size={item.middle_size}")
    ev = getattr(item, "ev", None)
    if ev is not None:
        if ev.ev_percent is None:
            parts.append(f"ev=- status={ev.status} reason={ev.reason}")
        else:
            parts.append(
                f"ev={float(ev.ev_percent):+.2f}% status={ev.status} basis={ev.ev_basis or '-'}"
            )
    return (" " + " ".join(parts)) if parts else ""


def _pending_key(row: Pending) -> tuple:
    return (row.sport, row.left, row.right, round(row.score, 3))
