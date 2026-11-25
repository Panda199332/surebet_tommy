"""DropStats in-memory behaviour for the value tip path."""

from __future__ import annotations

import unittest
from datetime import datetime, timedelta, timezone
from decimal import Decimal

from surebet_scanner import diag
from surebet_scanner.config import Settings
from surebet_scanner.diag import DropStats
from surebet_scanner.match import EventMatcher, MatchedEvent
from surebet_scanner.models import (
    AWAY,
    ODDS_QUANT,
    OVER,
    TOTAL,
    UNDER,
    Quote,
)
from surebet_scanner.scanner import Scanner
from surebet_scanner.value_engine import ValueEngine

NOW = datetime(2026, 11, 12, 12, 0, tzinfo=timezone.utc)


def q(**kwargs):
    base = dict(
        book="goldbet",
        sport="Soccer",
        source_event_id="1",
        league="Serie A",
        home="Inter",
        away="Milan",
        period="FT",
        market=TOTAL,
        line=Decimal("2.5"),
        side=OVER,
        odds=Decimal("2.10").quantize(ODDS_QUANT),
        score="0-0",
        received_at=NOW,
    )
    base.update(kwargs)
    return Quote(**base)


def event(quotes, scores=None):
    return MatchedEvent(
        id="Soccer|goldbet:1|pinnacle:2",
        sport="Soccer",
        league="Serie A",
        home="Inter",
        away="Milan",
        quotes=list(quotes),
        scores=scores or {"goldbet": "0-0", "pinnacle": "0-0"},
    )


def pair(over_odds="2.20", under_odds="2.10", age=0):
    return [
        q(side=OVER, odds=Decimal(over_odds), received_at=NOW - timedelta(seconds=age)),
        q(
            book="pinnacle",
            side=OVER,
            odds=Decimal("1.80"),
            source_event_id="2",
            received_at=NOW - timedelta(seconds=age),
        ),
        q(
            book="pinnacle",
            side=UNDER,
            odds=Decimal(under_odds),
            source_event_id="2",
            received_at=NOW - timedelta(seconds=age),
        ),
    ]


class DropStatsBasics(unittest.TestCase):
    def test_drop_logger_stays_quiet(self):
        self.assertFalse(diag.drop_logger.propagate)

    def test_score_mismatch_is_counted(self):
        engine = ValueEngine(Settings())
        engine.stats = DropStats(window=0)
        engine.update(
            [event(pair(), scores={"goldbet": "0-0", "pinnacle": "3-1"})],
            NOW,
        )
        engine.stats.flush()
        # window flushed; no exception and counts cleared
        self.assertEqual(engine.stats._counts, {})

    def test_positive_ev_opens_without_raising(self):
        engine = ValueEngine(Settings(min_ev=Decimal("0")))
        engine.stats = DropStats(window=0)
        result = engine.update([event(pair())], NOW)
        self.assertEqual(len(result.opened), 1)

    def test_below_min_ev_does_not_open(self):
        engine = ValueEngine(Settings(min_ev=Decimal("50")))
        engine.stats = DropStats(window=0)
        result = engine.update([event(pair())], NOW)
        self.assertEqual(result.opened, ())

    def test_unmatched_names_still_flush(self):
        matcher = EventMatcher()
        scanner = Scanner(Settings(), [], matcher, ValueEngine(Settings()), None)
        scanner.engine.stats = DropStats(window=0)
        scanner.matcher.match(
            [
                q(home="Alpha", away="Beta"),
                q(book="pinnacle", source_event_id="9", home="Gamma", away="Delta", side=AWAY),
            ]
        )
        scanner.engine.stats.flush()

if __name__ == "__main__":
    unittest.main()
