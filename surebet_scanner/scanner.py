"""One cycle: collect, match, compute, output."""

from __future__ import annotations

import logging
import time
from dataclasses import replace
from datetime import datetime, timezone

from . import markets
from .board import QuoteBoard
from .config import Settings
from .engine import SurebetEngine
from .goldbet import GoldbetFileSource
from .goldbet_live import GoldbetLiveSource
from .match import AliasBook, EventMatcher
from .models import MONEYLINE, CycleResult
from .page_filter import TipGate
from .pinnacle import PinnacleApi, PinnacleSource
from .sink import SurebetSink

logger = logging.getLogger("surebet")
_QUARTER_PERIODS = frozenset({"Q1", "Q2", "Q3", "Q4"})
# Which sports say where their events went, and how often at most.
FUNNEL_SPORTS = frozenset({"Basketball"})
FUNNEL_SECONDS = 10.0


class Scanner:
    def __init__(self, settings, sources, matcher, engine, sink, clock=None):
        self.settings = settings
        self.sources = sources
        self.matcher = matcher
        self.engine = engine
        self.sink = sink
        self.board = QuoteBoard()
        self.clock = clock or (lambda: datetime.now(timezone.utc))
        self._quarter_seen: dict[tuple, str] = {}
        self._refused: set[tuple[str, str, str]] = set()
        self._funnel_at: dict[str, object] = {}

    def run_once(self) -> CycleResult:
        now = self.clock()
        clock = time.monotonic
        started = clock()
        for source in self.sources:
            book = getattr(source, "book", "")
            try:
                source.poll(self.board, now)
            except Exception:
                logger.exception("source failed %s", book)
                if book:
                    self.board.fail_book(book)
        self._count_protected()
        self.board.diagnose(now, self.settings.max_leg_age, self.engine.stats)
        collected = clock()
        quotes = self.board.active(now, self.settings.max_leg_age)
        matches = self.matcher.match(quotes)
        self._count_unmatched(matches)
        self._log_match_funnel(quotes, matches)
        matched_at = clock()
        matched = matched_goldbet_ids(matches)
        for source in self.sources:
            mark = getattr(source, "set_matched_ids", None)
            if mark:
                mark(matched)
        listed = self._allowed_matches(matches)
        result = self.engine.update(listed, now, getattr(self.sink, "specs", ()))
        computed = clock()
        self._log_quarter_moneyline(quotes, matches, result)
        self.sink.publish(result, self.board, matches, self.matcher.pending)
        self._count_stages(started, collected, matched_at, computed, clock())
        return result

    def _allowed_matches(self, matches) -> list:
        """The events with only the markets the boards may offer.

        The matcher still sees every quote, so events stay matched and their details
        are still read. Only the comparison and everything after it are narrowed, so
        a market outside `markets.ALLOWED` can never reach the sink or the page.
        """
        listed = []
        for event in matches:
            usable = []
            for quote in event.quotes:
                if markets.allowed(quote.sport, quote.market, quote.period):
                    usable.append(quote)
                else:
                    self._note_refused(quote)
            if usable:
                listed.append(replace(event, quotes=usable))
        return listed

    def _note_refused(self, quote) -> None:
        """Says once per sport, market and period which market was left out."""
        key = (quote.sport, quote.market, quote.period)
        if key in self._refused:
            return
        self._refused.add(key)
        logger.info(
            "market out of scope sport=%s market=%s period=%s book=%s label=%s",
            quote.sport,
            quote.market,
            quote.period,
            quote.book,
            quote.label or "-",
        )
        stats = self.engine.stats
        if stats.enabled:
            stats.count("market", "market_out_of_scope", quote.sport, quote.period, quote.market)

    def _count_stages(self, started, collected, matched_at, computed, finished) -> None:
        """Where the cycle time goes, so the next speed change is chosen from data."""
        stats = self.engine.stats
        if not stats.enabled:
            return
        stages = (
            ("stage_collect_s", collected - started),
            ("stage_match_s", matched_at - collected),
            ("stage_compute_s", computed - matched_at),
            ("stage_publish_s", finished - computed),
            ("stage_cycle_s", finished - started),
        )
        for name, seconds in stages:
            stats.gauge(name, 1, seconds, seconds)

    def _count_protected(self) -> None:
        """How many prices the protection window kept from an older snapshot."""
        stats = self.engine.stats
        for source in self.sources:
            take = getattr(source, "take_protected", None)
            if take is None:
                continue
            count = take()
            if count and stats.enabled:
                stats.gauge("pinnacle_rest_protected", count, float(count), float(count))

    def _log_match_funnel(self, quotes, matches) -> None:
        """Says, at most every ten seconds, how many events each book offered a sport.

        A sport that brings nothing on one book is read straight from this line, so a
        silent sport is not confused with a broken parser.
        """
        if not FUNNEL_SPORTS:
            return
        now = self.clock()
        events: dict[tuple[str, str], set[str]] = {}
        for quote in quotes:
            if quote.sport in FUNNEL_SPORTS:
                events.setdefault((quote.sport, quote.book), set()).add(quote.source_event_id)
        matched: dict[str, int] = {}
        for event in matches:
            if event.sport in FUNNEL_SPORTS:
                matched[event.sport] = matched.get(event.sport, 0) + 1
        for sport in sorted(FUNNEL_SPORTS):
            last = self._funnel_at.get(sport)
            if last is not None and (now - last).total_seconds() < FUNNEL_SECONDS:
                continue
            self._funnel_at[sport] = now
            logger.info(
                "match funnel sport=%s goldbet_events=%s pinnacle_events=%s matched=%s",
                sport,
                len(events.get((sport, "goldbet"), ())),
                len(events.get((sport, "pinnacle"), ())),
                matched.get(sport, 0),
            )

    def _count_unmatched(self, matches) -> None:
        """Counts the events one book did not match, and says why for each of them.

        The matcher already knows the closest candidate of every event it did not
        take, so the detail line names the name pair and its score instead of only
        saying that a match is missing.
        """
        stats = self.engine.stats
        if not stats.enabled:
            return
        for row in self.matcher.unmatched:
            event = row.event
            stats.count("match", f"event_unmatched_{event.book}", event.sport, unit=event.uid)
            stats.count("match", f"event_unmatched_{row.reason}", event.sport, unit=event.uid)
            stats.detail(("unmatched", event.uid), row.text)
        stats.gauge("matched_events", len(matches), float(len(matches)), float(len(matches)))


    def sleep_seconds(self) -> float:
        return self.settings.loop_interval
    def _log_quarter_moneyline(self, quotes, matches, result) -> None:
        """Logs only basketball quarter moneylines from the live board, per stage when the content changes."""
        current: dict[tuple, str] = {}
        for quote in quotes:
            if not _is_quarter_moneyline(quote):
                continue
            key = ("parse", quote.book, quote.source_event_id, quote.period, quote.side)
            current[key] = (
                f"step={quote.book}-parse #{quote.source_event_id} {quote.home}/{quote.away} "
                f"{quote.period} {quote.market} {quote.side} {quote.odds} score={quote.score}"
            )
        for event in matches:
            rows = [quote for quote in event.quotes if _is_quarter_moneyline(quote)]
            if not rows:
                continue
            key = ("match", event.id)
            current[key] = (
                f"step=match {event.id} {event.home}/{event.away} scores={event.scores} "
                f"quotes={len(rows)}"
            )
            for quote in rows:
                quote_key = ("match-quote", event.id, quote.book, quote.period, quote.side)
                current[quote_key] = (
                    f"step=match #{quote.source_event_id} {quote.book} {quote.home}/{quote.away} "
                    f"{quote.period} {quote.market} {quote.side} {quote.odds} score={quote.score}"
                )
        for row in result.compares:
            if row.sport != "Basketball" or row.market != MONEYLINE or row.period not in _QUARTER_PERIODS:
                continue
            legs = ",".join(f"{leg.book} {leg.side} {leg.odds}" for leg in row.legs)
            current[("compare", row.id)] = (
                f"step=compare {row.period} {row.market} profit={row.profit} legs={legs}"
            )
        for row in result.opened:
            if row.sport != "Basketball" or row.market != MONEYLINE or row.period not in _QUARTER_PERIODS:
                continue
            current[("open", row.id)] = f"step=open {row.period} {row.market} profit={row.profit}"
        for key, line in current.items():
            if self._quarter_seen.get(key) != line:
                logger.info("%s", line)
        self._quarter_seen = current


    def close(self) -> None:
        for source in self.sources:
            stop = getattr(source, "stop", None)
            if stop:
                stop()


def matched_goldbet_ids(matches) -> set[str]:
    found: set[str] = set()
    for event in matches:
        for quote in event.quotes:
            if quote.book == "goldbet":
                found.add(quote.source_event_id)
    return found


def _is_quarter_moneyline(quote) -> bool:
    return quote.sport == "Basketball" and quote.market == MONEYLINE and quote.period in _QUARTER_PERIODS


def build(settings: Settings) -> Scanner:
    sources = []
    pinnacle_source = None
    if "goldbet" in settings.books:
        if settings.goldbet_path:
            sources.append(GoldbetFileSource(settings.goldbet_path))
        else:
            sources.append(
                GoldbetLiveSource(
                    proxy=settings.goldbet_proxy,
                    interval=settings.goldbet_interval,
                    fetch_mode=settings.goldbet_fetch,
                    impersonate=settings.goldbet_tls_impersonate,
                )
            )
    if "pinnacle" in settings.books:
        if settings.pinnacle_key:
            api = PinnacleApi(settings.pinnacle_base, settings.pinnacle_key)
            pinnacle_source = PinnacleSource(
                api,
                rps=settings.pinnacle_rps,
                refresh_interval=settings.pinnacle_refresh,
                protect=settings.pinnacle_protect,
            )
            sources.append(pinnacle_source)
        else:
            logger.warning("PINNAPI_KEY is missing so pinnacle will not start")
    matcher = EventMatcher(AliasBook.load(settings.alias_path))
    sink = SurebetSink()
    sink.gate = tip_gate(settings, pinnacle_source)
    scanner = Scanner(settings, sources, matcher, SurebetEngine(settings), sink)
    for source in sources:
        start = getattr(source, "start", None)
        if start:
            start(scanner.board)
    return scanner


def tip_gate(settings: Settings, pinnacle_source):
    """What the tips endpoint must refuse, from the settings and the live socket.

    With `SUREBET_PINNACLE_CONFIRM=0` the reference checks are off and only the
    goldbet selection is still checked, so a bad switch cannot hide a tip the
    client would drop without a word.
    """
    silent = getattr(pinnacle_source, "silent_seconds", None) if pinnacle_source else None
    if not settings.pinnacle_confirm:
        return TipGate(max_age=None, ws_max_silence=None, silent_seconds=None)
    return TipGate(
        max_age=settings.pinnacle_leg_max_age,
        ws_max_silence=settings.pinnacle_ws_max_silence.total_seconds(),
        silent_seconds=silent,
    )

