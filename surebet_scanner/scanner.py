"""One cycle: collect, match, compute, output."""

from __future__ import annotations

import logging
import time
from collections import Counter
from dataclasses import dataclass, replace
from datetime import datetime, timedelta, timezone

from . import markets
from .board import QuoteBoard
from .config import PINNACLE_SOURCE_HUB, Settings
from .engine import SurebetEngine
from .event_board import build_event_board
from .ev import annotate
from .goldbet import GoldbetFileSource
from .goldbet_live import GoldbetLiveSource
from .alias_ai import AliasResolver
from .match import AliasBook, EventMatcher, MatchedEvent, RawEvent, refresh_match
from .match_compare import log_match_comparisons, log_pinnacle_comparisons
from .models import MONEYLINE, OVER, TOTAL, UNDER, CycleResult
from .page_filter import TipGate
from .pinnacle import PinnacleApi, PinnacleSource, is_placeholder_name
from .price_edge import goldbet_beats_pinnacle
from .sink import SurebetSink
from .tip_history import TipHistoryTracker

logger = logging.getLogger("surebet")
_QUARTER_PERIODS = frozenset({"Q1", "Q2", "Q3", "Q4"})
# Soccer only: where events went, and a short cause line when surebets die.
FUNNEL_SPORTS = frozenset({"Soccer"})
FUNNEL_SECONDS = 10.0
_SOCCER = "Soccer"
MATCH_GRACE = timedelta(seconds=20)
PINNACLE_EVENT_GRACE = timedelta(seconds=60)
GOLDBET_MISS_LIMIT = 3


@dataclass
class _TrackedEvent:
    event: RawEvent
    last_seen: datetime
    misses: int = 0

    @property
    def key(self) -> tuple[str, str]:
        return (self.event.sport, str(self.event.source_event_id))



class Scanner:
    def __init__(
        self, settings, sources, matcher, engine, sink, clock=None, resolver=None, tip_history=None
    ):
        self.settings = settings
        self.sources = sources
        self.matcher = matcher
        self.engine = engine
        self.sink = sink
        self.resolver = resolver
        self.tip_history = tip_history or TipHistoryTracker()
        self.board = QuoteBoard()
        self.clock = clock or (lambda: datetime.now(timezone.utc))
        self._quarter_seen: dict[tuple, str] = {}
        self._refused: set[tuple[str, str, str]] = set()
        self._funnel_at: dict[str, object] = {}
        self._health_ok_at: float | None = None
        self._last_recover_at: float = 0.0
        self._book_dead_at: dict[str, float] = {}
        self._registered_matches: dict[str, MatchedEvent] = {}
        self._match_seen: dict[str, datetime] = {}
        self._overview_marker = None
        self._detail_ids_by_source: dict[int, set[str]] = {}
        self._live_goldbet_events: dict[tuple[str, str], _TrackedEvent] = {}
        self._live_pinnacle_events: dict[tuple[str, str], _TrackedEvent] = {}
        self._goldbet_unmatched: dict[tuple[str, str], _TrackedEvent] = {}
        self._pinnacle_unmatched: dict[tuple[str, str], _TrackedEvent] = {}
        self._g2p: dict[tuple[str, str], tuple[str, str]] = {}
        self._p2g: dict[tuple[str, str], tuple[str, str]] = {}
        self._live_match_dirty = False
        self._logged_match_ids: set[str] = set()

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
        marker = self._overview_marker_now()
        if marker is None:
            matches = self._match_for_cycle(quotes, now, full=True)
            log_match_comparisons(
                self.matcher.comparisons,
                self.matcher.compared_goldbet.values(),
                now,
                "full match",
            )
        else:
            self.sink.match_diff_logging = False
            overview_changed = marker != self._overview_marker
            self._overview_marker = marker
            self._sync_live_events(quotes, now, overview_changed)
            if self._live_match_dirty:
                self._match_live_events(now)
                self._live_match_dirty = False
            matches = self._refresh_registered_matches(quotes, now)
        events = build_event_board(quotes, matches)
        self._count_unmatched(self.matcher.unmatched)
        self._log_match_funnel(quotes, matches)
        self._warn_duplicate_matches(matches)
        self._drain_aliases()
        matched_at = clock()
        wanted = wanted_goldbet_ids(matches, self.matcher.unmatched)
        detail_ids = self._registered_goldbet_ids(quotes)
        for source in self.sources:
            mark = getattr(source, "set_wanted_ids", None) or getattr(source, "set_matched_ids", None)
            if mark:
                mark(wanted)
            register = getattr(source, "set_detail_ids", None)
            if register:
                register(detail_ids)
        allowed = self._allowed_matches(matches)
        specs = getattr(self.sink, "specs", ())
        listed = allowed if specs else self._price_edge_matches(allowed, now)
        result = self.engine.update(listed, now, specs or None)
        result = annotate(result, listed, now, self.settings.max_leg_age)
        try:
            self.tip_history.observe(result.opened, result.closed, matches, now)
        except Exception:
            logger.exception("tip history failed")
        computed = clock()
        self._log_soccer_cause(quotes, matches, allowed, listed, result)
        self._log_quarter_moneyline(quotes, matches, result)
        self._log_line_ladder(listed)
        self.sink.publish(result, self.board, matches, self.matcher.pending, events)
        self._sample_clv(matches, now)
        self._watch_health(quotes, now)
        self._count_stages(started, collected, matched_at, computed, clock())
        return result

    def _overview_marker_now(self):
        parts = []
        for source in self.sources:
            getter = getattr(source, "overview_generation", None)
            if not callable(getter):
                continue
            try:
                parts.append((id(source), getter()))
            except Exception:
                return None
        return tuple(parts) if parts else None

    def _match_for_cycle(self, quotes, now, *, full: bool) -> list[MatchedEvent]:
        if full:
            matches = self.matcher.match(quotes)
            self._registered_matches = {match.id: match for match in matches}
            self._match_seen = {match.id: now for match in matches}
            return matches
        current = {(quote.book, str(quote.source_event_id)) for quote in quotes}
        current.update(("goldbet", event_id) for event_id in self._goldbet_overview_ids())
        for key, match in list(self._registered_matches.items()):
            keys = {(book, str(source_id)) for book, source_id in match.source_ids.items()}
            if keys and keys <= current:
                self._match_seen[key] = now
            elif now - self._match_seen.get(key, now) > MATCH_GRACE:
                self._registered_matches.pop(key, None)
                self._match_seen.pop(key, None)
        mapped = {
            (book, str(source_id))
            for match in self._registered_matches.values()
            for book, source_id in match.source_ids.items()
        }
        new_quotes = [
            quote
            for quote in self._matching_quotes(quotes)
            if (quote.book, str(quote.source_event_id)) not in mapped
        ]
        for match in self.matcher.match(new_quotes):
            self._registered_matches[match.id] = match
            self._match_seen[match.id] = now
        return self._refresh_registered_matches(quotes, now)

    def _sync_live_events(self, quotes, now, overview_changed: bool) -> None:
        current = self._raw_events(self._matching_quotes(quotes))
        current_gold = {
            (event.sport, str(event.source_event_id)): event
            for (book, _sport, _event_id), event in current.items()
            if book == "goldbet"
        }
        current_pin = {
            (event.sport, str(event.source_event_id)): event
            for (book, _sport, _event_id), event in current.items()
            if book == "pinnacle"
        }
        for key, event in current_gold.items():
            tracked = self._live_goldbet_events.get(key)
            if tracked is None:
                tracked = _TrackedEvent(event, now)
                self._live_goldbet_events[key] = tracked
                self._goldbet_unmatched[key] = tracked
                self._live_match_dirty = True
            else:
                tracked.event = event
                tracked.last_seen = now
                tracked.misses = 0
        for key, event in current_pin.items():
            tracked = self._live_pinnacle_events.get(key)
            if tracked is None:
                tracked = _TrackedEvent(event, now)
                self._live_pinnacle_events[key] = tracked
                self._pinnacle_unmatched[key] = tracked
                self._live_match_dirty = True
            else:
                tracked.event = event
                tracked.last_seen = now
        if overview_changed:
            for key, tracked in list(self._live_goldbet_events.items()):
                if key in current_gold:
                    continue
                tracked.misses += 1
                if tracked.misses >= GOLDBET_MISS_LIMIT:
                    self._drop_live_event("goldbet", key)
        for key, tracked in list(self._live_pinnacle_events.items()):
            if key in current_pin:
                continue
            if now - tracked.last_seen > PINNACLE_EVENT_GRACE:
                self._drop_live_event("pinnacle", key)

    def _raw_events(self, quotes) -> dict[tuple[str, str, str], RawEvent]:
        grouped: dict[tuple[str, str, str], list] = {}
        for quote in quotes:
            if quote.book == "pinnacle" and (
                is_placeholder_name(quote.home) or is_placeholder_name(quote.away)
            ):
                continue
            grouped.setdefault(
                (quote.book, quote.sport, str(quote.source_event_id)), []
            ).append(quote)
        found = {}
        for (book, sport, event_id), rows in grouped.items():
            head = rows[0]
            score = next((row.score for row in rows if row.score.strip()), "")
            found[(book, sport, event_id)] = RawEvent(
                book, sport, event_id, head.league, head.home, head.away, score, rows
            )
        return found

    def _drop_live_event(self, book: str, key: tuple[str, str]) -> None:
        if book == "goldbet":
            self._live_goldbet_events.pop(key, None)
            self._goldbet_unmatched.pop(key, None)
            match_key = self._g2p.pop(key, None)
        else:
            self._live_pinnacle_events.pop(key, None)
            self._pinnacle_unmatched.pop(key, None)
            match_key = self._p2g.pop(key, None)
        if match_key is None:
            return
        if book == "goldbet":
            self._p2g.pop(match_key, None)
            other = self._live_pinnacle_events.get(match_key)
            if other is not None:
                self._pinnacle_unmatched[match_key] = other
                self._live_match_dirty = True
        else:
            self._g2p.pop(match_key, None)
            other = self._live_goldbet_events.get(match_key)
            if other is not None:
                self._goldbet_unmatched[match_key] = other
                self._live_match_dirty = True
        for match_id, match in list(self._registered_matches.items()):
            source_id = match.source_ids.get(book)
            if source_id is not None and (match.sport, str(source_id)) == key:
                self._registered_matches.pop(match_id, None)
                self._match_seen.pop(match_id, None)
                self._logged_match_ids.discard(match_id)
                break

    def _match_live_events(self, now) -> None:
        self.matcher.candidates = []
        sports = sorted({key[0] for key in self._pinnacle_unmatched})
        for sport in sports:
            pin_items = [
                (key, tracked)
                for key, tracked in self._pinnacle_unmatched.items()
                if key[0] == sport
            ]
            for pin_key, pin_tracked in pin_items:
                gold_items = [
                    tracked
                    for key, tracked in self._goldbet_unmatched.items()
                    if key[0] == sport
                ]
                match, comparisons = self.matcher.match_pinnacle_event(
                    pin_tracked.event, [tracked.event for tracked in gold_items]
                )
                log_pinnacle_comparisons(pin_tracked.event, comparisons, now, "new events")
                if match is None:
                    continue
                gold_key = (match.sport, str(match.source_ids["goldbet"]))
                self._pinnacle_unmatched.pop(pin_key, None)
                self._goldbet_unmatched.pop(gold_key, None)
                self._g2p[gold_key] = pin_key
                self._p2g[pin_key] = gold_key
                self._registered_matches[match.id] = match
                self._match_seen[match.id] = now
                if match.id not in self._logged_match_ids:
                    log_match = getattr(self.sink, "log_match_once", None)
                    if log_match is not None:
                        log_match(match)
                    self._logged_match_ids.add(match.id)

    def _matching_quotes(self, active_quotes) -> list:
        seen = {
            (quote.book, str(quote.source_event_id), quote.period, quote.market, quote.side, str(quote.line))
            for quote in active_quotes
        }
        quotes = list(active_quotes)
        for source in self.sources:
            getter = getattr(source, "current_quotes", None)
            if not callable(getter):
                continue
            try:
                extras = getter()
            except Exception:
                continue
            for quote in extras or ():
                key = (quote.book, str(quote.source_event_id), quote.period, quote.market, quote.side, str(quote.line))
                if key in seen:
                    continue
                seen.add(key)
                quotes.append(quote)
        return quotes

    def _refresh_registered_matches(self, quotes, now) -> list[MatchedEvent]:
        fresh: list[MatchedEvent] = []
        for key, match in list(self._registered_matches.items()):
            updated = refresh_match(match, quotes)
            if updated is None:
                continue
            self._registered_matches[key] = updated
            self._match_seen[key] = now
            fresh.append(updated)
        return fresh

    def _goldbet_overview_ids(self) -> set[str]:
        found: set[str] = set()
        for source in self.sources:
            getter = getattr(source, "overview_event_ids", None)
            if not callable(getter):
                continue
            try:
                found.update(str(item) for item in getter())
            except Exception:
                continue
        return found

    def _registered_goldbet_ids(self, quotes=None) -> set[str]:
        found: set[str] = set()
        for match in self._registered_matches.values():
            source_id = match.source_ids.get("goldbet")
            if source_id:
                found.add(str(source_id))
        return found

    def _allowed_matches(self, matches) -> list:
        """The events with only the markets the boards may offer.

        The matcher still sees every quote, so events stay matched and their details
        are still read. Only the comparison and everything after it are narrowed, so
        a market outside `markets.quote_allowed` can never reach the sink or the page.
        """
        listed = []
        for event in matches:
            usable = []
            for quote in event.quotes:
                if markets.quote_allowed(quote.sport, quote.market, quote.period):
                    usable.append(quote)
                else:
                    self._note_refused(quote)
            if usable:
                listed.append(replace(event, quotes=usable))
        return listed

    def _price_edge_matches(self, matches, now: datetime) -> list:
        """Drops goldbet prices that do not beat a fresh Pinnacle price on the same selection.

        Matching still used every quote. The engine and the EV attach only see the
        ones that clear this bar, so a goldbet leg at or below Pinnacle can never
        open a same-line surebet or middle. Soccer double chance and European
        handicap skip the bar and still reach the engine.
        """
        listed = []
        for event in matches:
            usable = goldbet_beats_pinnacle(event.quotes, now, self.settings.max_leg_age)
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

    def _log_soccer_cause(self, quotes, matches, allowed, listed, result) -> None:
        """One short Soccer line naming where candidates died this cycle.

        Counts stay small on purpose: book events → match → price-edge goldbet quotes
        → compares/open, plus the top unmatched and scan drop reasons.
        """
        now = self.clock()
        last = self._funnel_at.get("soccer_cause")
        if last is not None and (now - last).total_seconds() < FUNNEL_SECONDS:
            return
        self._funnel_at["soccer_cause"] = now

        books: dict[str, set[str]] = {}
        for quote in quotes:
            if quote.sport == _SOCCER:
                books.setdefault(quote.book, set()).add(quote.source_event_id)

        matched_n = sum(1 for event in matches if event.sport == _SOCCER)
        edge_n = sum(1 for event in listed if event.sport == _SOCCER)
        gold_before = sum(
            1
            for event in allowed
            if event.sport == _SOCCER
            for quote in event.quotes
            if quote.book == "goldbet"
        )
        gold_after = sum(
            1
            for event in listed
            if event.sport == _SOCCER
            for quote in event.quotes
            if quote.book == "goldbet"
        )
        compares_n = sum(1 for item in result.compares if item.sport == _SOCCER)
        open_n = sum(1 for item in result.opened if item.sport == _SOCCER)

        unmatched = Counter()
        for row in getattr(self.matcher, "unmatched", ()) or ():
            event = getattr(row, "event", None)
            if event is not None and getattr(event, "sport", "") == _SOCCER:
                unmatched[getattr(row, "reason", "unknown")] += 1

        drops = Counter()
        stats = self.engine.stats
        for (event_id, _period, _market), reason in getattr(stats, "drops", {}).items():
            if str(event_id).startswith(f"{_SOCCER}|"):
                drops[reason] += 1
        for item_id, reason in getattr(stats, "reasons", {}).items():
            if str(item_id).startswith(f"{_SOCCER}|"):
                drops[str(reason).split(":", 1)[-1]] += 1

        logger.info(
            "soccer cause goldbet=%s pinnacle=%s matched=%s edge=%s gold=%s->%s "
            "compares=%s open=%s unmatched=%s drops=%s",
            len(books.get("goldbet", ())),
            len(books.get("pinnacle", ())),
            matched_n,
            edge_n,
            gold_before,
            gold_after,
            compares_n,
            open_n,
            dict(unmatched.most_common(5)) or "-",
            dict(drops.most_common(6)) or "-",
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


    def _warn_duplicate_matches(self, matches) -> None:
        """One goldbet event that reached two families is a wrong name link.

        The matcher gives every event one family per book, so a duplicate can only come
        from a name that was learned twice under two canonicals. It is said loudly
        because a wrong link turns into a wrong surebet.
        """
        seen: dict[str, str] = {}
        for event in matches:
            for quote in event.quotes:
                if quote.book != "goldbet":
                    continue
                other = seen.get(quote.source_event_id)
                if other is not None and other != event.id:
                    logger.warning(
                        "goldbet event %s is in two families %s and %s, check the aliases",
                        quote.source_event_id,
                        other,
                        event.id,
                    )
                else:
                    seen[quote.source_event_id] = event.id

    def _drain_aliases(self) -> None:
        """Applies what the resolver learned, then hands it this cycle's undecided pairs."""
        resolver = self.resolver
        if resolver is None:
            return
        learned = resolver.drain()
        if learned:
            self._live_match_dirty = True
        queued = resolver.submit(self.matcher.candidates)
        self.matcher.candidates = []
        stats = self.engine.stats
        if stats.enabled and (learned or queued):
            stats.gauge("alias_learned", learned, float(learned), float(learned))
            stats.gauge("alias_queued", queued, float(queued), float(queued))

    def _log_line_ladder(self, matches) -> None:
        """Counts whether the two sides of a Total sit on the same line.

        A side that is entirely absent is already a `missing_side` drop. This says the
        other case, where both sides exist but on different lines, and writes the
        lines once per event, so the next step is chosen from data.
        """
        stats = self.engine.stats
        if not stats.enabled:
            return
        for event in matches:
            lines: dict[tuple[str, str], set] = {}
            for quote in event.quotes:
                if quote.market != TOTAL:
                    continue
                lines.setdefault((quote.period, quote.side), set()).add(quote.line)
            for period in sorted({period for period, _side in lines}):
                over = lines.get((period, OVER), set())
                under = lines.get((period, UNDER), set())
                if not over or not under:
                    continue
                if over & under:
                    stats.count("line", "line_pair", event.sport, period, TOTAL)
                    continue
                stats.count("line", "line_split", event.sport, period, TOTAL)
                stats.detail(
                    ("line", event.id, period),
                    lambda event=event, period=period, over=over, under=under: (
                        f"stage=line {event.id} {period} {event.sport} "
                        f"over={sorted(str(line) for line in over)} "
                        f"under={sorted(str(line) for line in under)}"
                    ),
                )

    def sleep_seconds(self) -> float:
        return self.settings.loop_interval

    def _sample_clv(self, matches, now: datetime) -> None:
        book = getattr(self.sink, "clv", None)
        if book is None:
            return
        try:
            book.sample(matches, now, self.settings.clv_sample_after)
        except Exception:
            logger.exception("clv sample failed")

    def _watch_health(self, quotes, now: datetime) -> None:
        """Restarts a dead book feed when quotes stay empty past the watchdog window.

        A quiet night with few live events is not treated as death: only a configured
        book that loses every active quote (or whose socket stays silent) is recovered.
        Cooldown stops a flapping feed from being kicked every cycle.
        """
        settings = self.settings
        if not settings.watchdog_enabled:
            return
        mono = time.monotonic()
        dead_after = settings.watchdog_dead.total_seconds()
        cooldown = settings.watchdog_cooldown.total_seconds()
        counts = {"goldbet": 0, "pinnacle": 0}
        for quote in quotes:
            if quote.book in counts:
                counts[quote.book] += 1
        needed = [book for book in settings.books if book in counts]
        recover: list[str] = []
        for book in needed:
            if counts[book] > 0:
                self._book_dead_at.pop(book, None)
                continue
            started = self._book_dead_at.get(book)
            if started is None:
                self._book_dead_at[book] = mono
                continue
            if mono - started >= dead_after:
                recover.append(book)
        silence = None
        for source in self.sources:
            probe = getattr(source, "silent_seconds", None)
            if probe is None:
                continue
            silence = probe(now)
            break
        silence_limit = max(settings.pinnacle_ws_max_silence.total_seconds() * 3, dead_after)
        if (
            "pinnacle" in needed
            and silence is not None
            and silence >= silence_limit
            and "pinnacle" not in recover
        ):
            recover.append("pinnacle")
        if not recover:
            if all(counts.get(book, 0) > 0 for book in needed):
                self._health_ok_at = mono
            return
        if mono - self._last_recover_at < cooldown:
            return
        self._last_recover_at = mono
        logger.warning(
            "watchdog recover books=%s goldbet_quotes=%s pinnacle_quotes=%s silence=%s",
            ",".join(recover),
            counts.get("goldbet", 0),
            counts.get("pinnacle", 0),
            None if silence is None else round(silence, 1),
        )
        stats = self.engine.stats
        if stats.enabled:
            for book in recover:
                stats.count("watchdog", f"recover_{book}", unit=book)
        for source in self.sources:
            book = getattr(source, "book", "")
            if book not in recover:
                continue
            recover_fn = getattr(source, "force_recover", None)
            if recover_fn is None:
                continue
            try:
                if book == "pinnacle":
                    recover_fn(self.board, now)
                else:
                    recover_fn()
            except Exception:
                logger.exception("watchdog recover failed %s", book)
            self._book_dead_at[book] = mono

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
        if self.resolver is not None:
            self.resolver.stop()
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


def wanted_goldbet_ids(matches, unmatched=()) -> set[str]:
    """The goldbet events worth a detail request: matched, and nearly matched.

    A pair the score refused for the names alone may still be one fixture, and the
    detail payload carries the live score, so reading it is how such a pair becomes
    linkable on the next cycle.
    """
    found = matched_goldbet_ids(matches)
    for row in unmatched or ():
        if row.reason not in {"name_below_review", "pending_alias"}:
            continue
        if row.event.book == "goldbet":
            found.add(row.event.source_event_id)
        if row.nearest is not None and row.nearest.book == "goldbet":
            found.add(row.nearest.source_event_id)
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
        if settings.pinnacle_source == PINNACLE_SOURCE_HUB:
            from .market_contract import contract_hash
            from .pinnacle_client import PinnacleHubSource

            pinnacle_source = PinnacleHubSource(
                settings.pinnacle_hub_url,
                contract=contract_hash(),
                token=settings.pinnacle_hub_token,
            )
            sources.append(pinnacle_source)
        elif settings.pinnacle_key:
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
    matcher = EventMatcher(
        AliasBook.load(settings.alias_path),
        score_tolerances=settings.score_tolerances_map(),
    )
    resolver = AliasResolver(
        matcher.aliases,
        enabled=settings.llm_enabled,
        api_key=settings.llm_key,
        model=settings.llm_model,
        timeout=settings.llm_timeout,
        max_per_hour=settings.llm_max_per_hour,
        workers=settings.llm_workers,
        retry_max=settings.llm_retry_max,
        dry_run=settings.llm_dry_run,
        min_confidence=settings.llm_min_confidence,
        endpoint=settings.llm_endpoint,
        headers=settings.llm_headers,
        provider=settings.llm_provider,
    )
    from .clv import ClvBook

    sink = SurebetSink()
    sink.gate = tip_gate(settings, pinnacle_source)
    sink.aliases = matcher.aliases
    sink.ev_max_age = settings.max_leg_age
    sink.clv = ClvBook()
    scanner = Scanner(settings, sources, matcher, SurebetEngine(settings), sink, resolver=resolver)
    for source in sources:
        start = getattr(source, "start", None)
        if start:
            start(scanner.board)
    resolver.start()
    return scanner


def tip_gate(settings: Settings, pinnacle_source):
    """What the tips endpoint must refuse, from the settings and the live socket.

    With `SUREBET_PINNACLE_CONFIRM=0` the reference checks are off and only the
    goldbet selection is still checked, so a bad switch cannot hide a tip the
    client would drop without a word.
    """
    silent = getattr(pinnacle_source, "silent_seconds", None) if pinnacle_source else None
    block_integer = bool(getattr(settings, "block_integer_tips", True))
    goldbet_age = getattr(settings, "goldbet_leg_max_age", timedelta(seconds=3))
    require_longer = bool(getattr(settings, "require_goldbet_longer", True))
    if not settings.pinnacle_confirm:
        return TipGate(
            max_age=None,
            goldbet_max_age=goldbet_age,
            ws_max_silence=None,
            silent_seconds=None,
            block_integer=block_integer,
            require_goldbet_longer=require_longer,
        )
    return TipGate(
        max_age=settings.pinnacle_leg_max_age,
        goldbet_max_age=goldbet_age,
        ws_max_silence=settings.pinnacle_ws_max_silence.total_seconds(),
        silent_seconds=silent,
        block_integer=block_integer,
        require_goldbet_longer=require_longer,
    )

