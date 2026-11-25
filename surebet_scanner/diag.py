"""Drop diagnostics: where a quote, an event or a candidate is lost.

Every place that discards something calls this module with a reason, so the log
shows exactly which step removed it. Nothing here changes a result.

DropStats stays in memory for ValueEngine and tip gating. Funnel and tip_drop
rows go through app_log JSONL channels.

A scope is "all" without page filters, "filterN" for the Nth enabled filter and
"tips" for the tips endpoint.
"""

from __future__ import annotations

import logging
import threading
import time

drop_logger = logging.getLogger("surebet.drop")
drop_logger.propagate = False
_quiet_lock = threading.Lock()
_quiet_seen: set[tuple[str, str]] = set()


def log_drop(logger: logging.Logger, name: str, message: str, *args) -> None:
    """Says a dropped market once per name, and keeps it out of the status output.

    A live feed repeats the same unsupported market on every poll, so one line per
    name is enough to find it. DEBUG keeps the terminal for the cycle and interval
    lines that are read while the scanner runs.
    """
    key = (logger.name, name)
    with _quiet_lock:
        if key in _quiet_seen:
            return
        _quiet_seen.add(key)
    logger.debug(message, *args)


def age_bucket(seconds: float) -> str:
    """How old a stale quote is. The name is the upper bound of its age."""
    if seconds <= 10:
        return "to10s"
    if seconds <= 15:
        return "to15s"
    if seconds <= 30:
        return "to30s"
    if seconds <= 60:
        return "to60s"
    return "over60s"


def describe(item, now=None) -> str:
    legs = ", ".join(
        f"{leg.book} {leg.side} {leg.line if leg.line is not None else item.line} "
        f"@{leg.odds} ({leg.stake:.4f})"
        for leg in item.legs
    )
    text = (
        f"{item.kind} {item.sport} {item.home} vs {item.away} {item.period} {item.market} "
        f"{item.line} profit={float(item.profit) * 100:+.2f}% {legs}"
    )
    if now is not None:
        ages = ",".join(
            f"{leg.book}:{(now - leg.received_at).total_seconds():.1f}s" for leg in item.legs
        )
        text += f" ages={ages}"
    return text


def _range(low, high) -> str:
    return f"{'' if low is None else low}..{'' if high is None else high}"


class DropStats:
    def __init__(self, enabled: bool = True, window: float = 30.0, max_details: int = 200, clock=time.monotonic):
        self.enabled = enabled
        self.window = window
        self.max_details = max_details
        self.clock = clock
        self.scope = "all"
        self.now = None
        self._lock = threading.Lock()
        self._counts: dict[tuple, list] = {}
        self._gauges: dict[str, list] = {}
        self._seen: set = set()
        self._previous: set = set()
        self._details = 0
        self._suppressed = 0
        self._cycles = 0
        self._started = clock()
        self._filters: tuple | None = None
        self.reasons: dict[str, str] = {}
        self.drops: dict[tuple, str] = {}

    def count(self, stage: str, reason: str, sport: str = "", period: str = "", market: str = "", unit: str = "", scope: str | None = None) -> None:
        if not self.enabled:
            return
        key = (scope or self.scope, stage, reason, sport, period, market)
        with self._lock:
            entry = self._counts.get(key)
            if entry is None:
                entry = self._counts[key] = [0, set()]
            entry[0] += 1
            if unit:
                entry[1].add(unit)

    def drop(self, stage: str, reason: str, event, period: str = "", market: str = "", scope: str | None = None) -> None:
        self.count(stage, reason, event.sport, period, market, event.id, scope)
        if stage == "scan":
            self.drops[(event.id, period, market)] = reason

    def item(self, stage: str, reason: str, item, detail: bool = True, scope: str | None = None) -> None:
        """Count a surebet candidate that stopped here and, once, describe it."""
        if not self.enabled:
            return
        self.count(stage, reason, item.sport, item.period, item.market, item.id, scope)
        self.reasons[item.id] = f"{stage}:{reason}"
        if (scope or self.scope) == "tips":
            from . import app_log

            app_log.emit_tip_drop(
                {
                    "stage": stage,
                    "reason": reason,
                    "tip_id": item.id,
                    "sport": item.sport,
                    "home": item.home,
                    "away": item.away,
                    "period": item.period,
                    "market": item.market,
                    "line": str(item.line) if item.line is not None else None,
                }
            )
        if detail:
            self.detail(
                (stage, reason, item.id),
                lambda: f"stage={stage} reason={reason} {describe(item, self.now)}",
                scope,
            )

    def detail(self, key: tuple, make, scope: str | None = None) -> None:
        if not self.enabled:
            return
        name = scope or self.scope
        full = (name,) + key
        with self._lock:
            if full in self._previous:
                self._seen.add(full)
                return
            if self._details >= self.max_details:
                self._suppressed += 1
                return
            self._seen.add(full)
            self._details += 1
        drop_logger.info("drop detail scope=%s %s", name, make())

    def gauge(self, name: str, count: int, total: float, maximum: float) -> None:
        if not self.enabled or count <= 0:
            return
        with self._lock:
            entry = self._gauges.get(name)
            if entry is None:
                self._gauges[name] = [count, total, maximum]
            else:
                entry[0] += count
                entry[1] += total
                entry[2] = max(entry[2], maximum)

    def why_gone(self, item_id: str) -> str | None:
        """The reason recorded for the candidate, its market or its whole event this cycle."""
        found = self.reasons.get(item_id)
        if found:
            return found
        for (event_id, period, market), reason in self.drops.items():
            if item_id.startswith(f"{event_id}|{period}|{market}|") or (
                not period and not market and item_id.startswith(event_id + "|")
            ):
                return "scan:" + reason
        return None

    def begin(self, now) -> None:
        self.now = now
        self.reasons = {}
        self.drops = {}

    def note(self, text: str) -> None:
        if self.enabled:
            drop_logger.info("drop note %s", text)

    def describe_filters(self, specs) -> None:
        """Writes the enabled filters once, and again whenever they change."""
        if not self.enabled:
            return
        current = tuple(specs)
        if current == self._filters:
            return
        self._filters = current
        if not current:
            self.note("filters none enabled, scanning all quotes")
            return
        for index, spec in enumerate(current):
            self.note(
                f"filter{index} sports={sorted(spec.sports)} periods={sorted(spec.periods)} "
                f"markets={sorted(spec.markets)} books={sorted(spec.books)} required={sorted(spec.required)} "
                f"profit={_range(spec.min_profit, spec.max_profit)} min_ev={'' if getattr(spec, 'min_ev', None) is None else spec.min_ev} "
                f"odds={_range(spec.min_odds, spec.max_odds)} "
                f"age={_range(spec.min_age, spec.max_age)} hide_integer={spec.hide_integer} "
                f"hide_quarter={spec.hide_quarter}"
            )

    def end_cycle(self) -> None:
        if not self.enabled:
            return
        with self._lock:
            self._previous = self._seen
            self._seen = set()
            self._details = 0
            self._cycles += 1
        if self.clock() - self._started >= self.window:
            self.flush()

    def flush(self) -> None:
        with self._lock:
            counts, self._counts = self._counts, {}
            gauges, self._gauges = self._gauges, {}
            cycles, self._cycles = self._cycles, 0
            suppressed, self._suppressed = self._suppressed, 0
            elapsed = self.clock() - self._started
            self._started = self.clock()
        drop_logger.info("drop summary window=%.1fs cycles=%s suppressed_details=%s", elapsed, cycles, suppressed)
        from . import app_log

        funnel_rows = []
        order = sorted(counts, key=lambda key: (key[0], key[1], -counts[key][0], key[2:]))
        for key in order:
            scope, stage, reason, sport, period, market = key
            total, units = counts[key]
            drop_logger.info(
                "drop count scope=%s stage=%s reason=%s sport=%s period=%s market=%s n=%s units=%s",
                scope, stage, reason, sport or "-", period or "-", market or "-", total, len(units),
            )
            funnel_rows.append(
                {
                    "scope": scope,
                    "stage": stage,
                    "reason": reason,
                    "sport": sport or "-",
                    "period": period or "-",
                    "market": market or "-",
                    "n": total,
                    "units": len(units),
                }
            )
            if scope == "tips":
                app_log.emit_tip_drop(
                    {
                        "kind": "count",
                        "scope": scope,
                        "stage": stage,
                        "reason": reason,
                        "sport": sport or "-",
                        "period": period or "-",
                        "market": market or "-",
                        "n": total,
                        "units": len(units),
                    }
                )
        gauge_rows = []
        for name in sorted(gauges):
            count, total, maximum = gauges[name]
            drop_logger.info("drop gauge name=%s n=%s avg=%.2f max=%.2f", name, count, total / count, maximum)
            gauge_rows.append({"name": name, "n": count, "avg": total / count, "max": maximum})
        app_log.emit_funnel(
            {
                "kind": "drop_window",
                "window_s": round(elapsed, 1),
                "cycles": cycles,
                "suppressed_details": suppressed,
                "counts": funnel_rows,
                "gauges": gauge_rows,
            }
        )


NULL_STATS = DropStats(enabled=False)

