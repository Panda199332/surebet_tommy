"""한 주기: 수집, 매칭, 계산, 출력."""

from __future__ import annotations

import logging
from datetime import datetime, timezone

from .board import QuoteBoard
from .config import Settings
from .engine import SurebetEngine
from .goldbet import GoldbetFileSource
from .goldbet_live import GoldbetLiveSource
from .match import AliasBook, EventMatcher
from .models import CycleResult
from .pinnacle import PinnacleApi, PinnacleSource
from .sink import SurebetSink

logger = logging.getLogger("surebet")


class Scanner:
    def __init__(self, settings, sources, matcher, engine, sink, clock=None):
        self.settings = settings
        self.sources = sources
        self.matcher = matcher
        self.engine = engine
        self.sink = sink
        self.board = QuoteBoard()
        self.clock = clock or (lambda: datetime.now(timezone.utc))

    def run_once(self) -> CycleResult:
        now = self.clock()
        for source in self.sources:
            book = getattr(source, "book", "")
            try:
                source.poll(self.board, now)
            except Exception:
                logger.exception("소스 실패 %s", book)
                if book:
                    self.board.fail_book(book)
        quotes = self.board.active(now, self.settings.max_leg_age)
        matches = self.matcher.match(quotes)
        matched = matched_goldbet_ids(matches)
        for source in self.sources:
            mark = getattr(source, "set_matched_ids", None)
            if mark:
                mark(matched)
        result = self.engine.update(matches, now)
        self.sink.publish(result, self.board, matches, self.matcher.pending)
        return result

    def sleep_seconds(self) -> float:
        return self.settings.loop_interval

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


def build(settings: Settings) -> Scanner:
    sources = []
    if "goldbet" in settings.books:
        if settings.goldbet_path:
            sources.append(GoldbetFileSource(settings.goldbet_path))
        else:
            sources.append(
                GoldbetLiveSource(proxy=settings.goldbet_proxy, interval=settings.goldbet_interval)
            )
    if "pinnacle" in settings.books:
        if settings.pinnacle_key:
            api = PinnacleApi(settings.pinnacle_base, settings.pinnacle_key)
            sources.append(PinnacleSource(api, rps=settings.pinnacle_rps))
        else:
            logger.warning("PINNAPI_KEY 가 없어 pinnacle 을 시작하지 않는다")
    matcher = EventMatcher(AliasBook.load(settings.alias_path))
    scanner = Scanner(settings, sources, matcher, SurebetEngine(settings), SurebetSink())
    for source in sources:
        start = getattr(source, "start", None)
        if start:
            start(scanner.board)
    return scanner
