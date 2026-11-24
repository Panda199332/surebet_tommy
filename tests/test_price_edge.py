"""Goldbet may enter a surebet only when it beats Pinnacle on the same selection."""

from __future__ import annotations

import unittest
from datetime import datetime, timedelta, timezone
from decimal import Decimal

from surebet_scanner.config import Settings
from surebet_scanner.engine import SurebetEngine
from surebet_scanner.match import MatchedEvent
from surebet_scanner.models import (
    AWAY,
    DOUBLE_CHANCE,
    DRAW,
    EUROPEAN_HANDICAP,
    HOME,
    MONEYLINE,
    OVER,
    TOTAL,
    UNDER,
    X_TWO,
    Quote,
)
from surebet_scanner.price_edge import goldbet_beats_pinnacle
from surebet_scanner.scanner import Scanner

NOW = datetime(2026, 11, 24, 12, 0, tzinfo=timezone.utc)
KEEP = timedelta(seconds=10)


def q(
    book="goldbet",
    *,
    side=OVER,
    odds="2.10",
    market=TOTAL,
    period="FT",
    line="2.5",
    received_at=NOW,
    source_event_id="1",
    sport="Soccer",
):
    return Quote(
        book=book,
        sport=sport,
        source_event_id=source_event_id,
        league="Serie A",
        home="Juventus",
        away="Milan",
        period=period,
        market=market,
        line=None if line is None else Decimal(line),
        side=side,
        odds=Decimal(odds),
        score="0-0",
        received_at=received_at,
    )


def event(*quotes, sport="Soccer"):
    return MatchedEvent(
        id=f"{sport}|goldbet:1|pinnacle:2",
        sport=sport,
        league="Serie A",
        home="Juventus",
        away="Milan",
        quotes=list(quotes),
        scores={"goldbet": "0-0", "pinnacle": "0-0"},
    )


class PriceEdgeFilterTests(unittest.TestCase):
    def test_goldbet_must_be_strictly_above_pinnacle(self):
        rows = [
            q(side=OVER, odds="1.95"),
            q(book="pinnacle", side=OVER, odds="1.95", source_event_id="2"),
            q(side=UNDER, odds="2.20"),
            q(book="pinnacle", side=UNDER, odds="1.90", source_event_id="2"),
        ]
        kept = goldbet_beats_pinnacle(rows, NOW, KEEP)
        books = {(quote.book, quote.side, str(quote.odds)) for quote in kept}
        self.assertEqual(
            books,
            {
                ("pinnacle", OVER, "1.95"),
                ("pinnacle", UNDER, "1.90"),
                ("goldbet", UNDER, "2.20"),
            },
        )

    def test_missing_or_stale_pinnacle_drops_goldbet(self):
        stale = NOW - timedelta(seconds=11)
        rows = [
            q(side=OVER, odds="2.50"),
            q(side=UNDER, odds="2.00"),
            q(book="pinnacle", side=UNDER, odds="1.90", source_event_id="2", received_at=stale),
            q(book="pinnacle", side=HOME, odds="2.00", market=MONEYLINE, line=None, source_event_id="2"),
        ]
        kept = goldbet_beats_pinnacle(rows, NOW, KEEP)
        self.assertTrue(all(quote.book == "pinnacle" for quote in kept))
        self.assertEqual({quote.side for quote in kept}, {UNDER, HOME})

    def test_line_period_market_and_side_must_all_match(self):
        rows = [
            q(side=OVER, odds="2.20", line="2.5"),
            q(book="pinnacle", side=OVER, odds="1.80", line="3.5", source_event_id="2"),
            q(side=HOME, odds="3.10", market=MONEYLINE, line=None),
            q(book="pinnacle", side=HOME, odds="2.90", market=MONEYLINE, line=None, source_event_id="2"),
            q(side=HOME, odds="2.50", market=MONEYLINE, line=None, period="1H"),
            q(
                book="pinnacle",
                side=HOME,
                odds="2.00",
                market=MONEYLINE,
                line=None,
                period="FT",
                source_event_id="2",
            ),
        ]
        kept = goldbet_beats_pinnacle(rows, NOW, KEEP)
        gold = [quote for quote in kept if quote.book == "goldbet"]
        self.assertEqual(len(gold), 1)
        self.assertEqual((gold[0].market, gold[0].period, gold[0].side), (MONEYLINE, "FT", HOME))


class PriceEdgeScanTests(unittest.TestCase):
    def test_equal_or_lower_goldbet_opens_nothing(self):
        engine = SurebetEngine(Settings())
        equal = event(
            q(side=OVER, odds="2.00"),
            q(book="pinnacle", side=OVER, odds="2.00", source_event_id="2"),
            q(side=UNDER, odds="2.00"),
            q(book="pinnacle", side=UNDER, odds="2.00", source_event_id="2"),
        )
        lower = event(
            q(side=OVER, odds="1.90"),
            q(book="pinnacle", side=OVER, odds="2.10", source_event_id="2"),
            q(side=UNDER, odds="1.90"),
            q(book="pinnacle", side=UNDER, odds="2.10", source_event_id="2"),
        )
        scanner = Scanner(Settings(), [], None, engine, None)
        for row in (equal, lower):
            listed = scanner._price_edge_matches([row], NOW)
            result = engine.update(listed, NOW)
            self.assertEqual(result.opened, ())
            self.assertEqual(result.compares, ())

    def test_higher_goldbet_still_opens(self):
        engine = SurebetEngine(Settings())
        scanner = Scanner(Settings(), [], None, engine, None)
        row = event(
            q(side=OVER, odds="2.20"),
            q(book="pinnacle", side=OVER, odds="1.90", source_event_id="2"),
            q(side=UNDER, odds="2.20"),
            q(book="pinnacle", side=UNDER, odds="1.90", source_event_id="2"),
        )
        listed = scanner._price_edge_matches([row], NOW)
        result = engine.update(listed, NOW)
        self.assertEqual(len(result.opened), 1)
        self.assertEqual({leg.book for leg in result.opened[0].legs}, {"goldbet", "pinnacle"})

    def test_moneyline_drops_only_the_losing_goldbet_sides(self):
        engine = SurebetEngine(Settings())
        scanner = Scanner(Settings(), [], None, engine, None)
        # Draw is at or below Pinnacle and is stripped; Home and Away still beat it.
        row = event(
            q(side=HOME, odds="3.20", market=MONEYLINE, line=None),
            q(book="pinnacle", side=HOME, odds="3.00", market=MONEYLINE, line=None, source_event_id="2"),
            q(side=DRAW, odds="3.10", market=MONEYLINE, line=None),
            q(book="pinnacle", side=DRAW, odds="3.40", market=MONEYLINE, line=None, source_event_id="2"),
            q(side=AWAY, odds="3.30", market=MONEYLINE, line=None),
            q(book="pinnacle", side=AWAY, odds="3.00", market=MONEYLINE, line=None, source_event_id="2"),
        )
        listed = scanner._price_edge_matches([row], NOW)
        gold_sides = {quote.side for quote in listed[0].quotes if quote.book == "goldbet"}
        self.assertEqual(gold_sides, {HOME, AWAY})
        result = engine.update(listed, NOW)
        self.assertEqual(len(result.opened), 1)
        self.assertNotIn(DRAW, {leg.side for leg in result.opened[0].legs if leg.book == "goldbet"})

    def test_moneyline_opens_nothing_when_every_goldbet_side_loses(self):
        engine = SurebetEngine(Settings())
        scanner = Scanner(Settings(), [], None, engine, None)
        row = event(
            q(side=HOME, odds="2.80", market=MONEYLINE, line=None),
            q(book="pinnacle", side=HOME, odds="3.00", market=MONEYLINE, line=None, source_event_id="2"),
            q(side=DRAW, odds="3.10", market=MONEYLINE, line=None),
            q(book="pinnacle", side=DRAW, odds="3.40", market=MONEYLINE, line=None, source_event_id="2"),
            q(side=AWAY, odds="2.90", market=MONEYLINE, line=None),
            q(book="pinnacle", side=AWAY, odds="3.00", market=MONEYLINE, line=None, source_event_id="2"),
        )
        listed = scanner._price_edge_matches([row], NOW)
        self.assertFalse(any(quote.book == "goldbet" for quote in listed[0].quotes))
        result = engine.update(listed, NOW)
        self.assertEqual(result.opened, ())
        self.assertEqual(result.compares, ())

    def test_double_chance_and_european_handicap_skip_the_pinnacle_bar(self):
        rows = [
            q(side=X_TWO, odds="1.80", market=DOUBLE_CHANCE, line=None),
            q(book="pinnacle", side=X_TWO, odds="2.00", market=DOUBLE_CHANCE, line=None, source_event_id="2"),
            q(side=HOME, odds="2.80", market=EUROPEAN_HANDICAP, line="1"),
            q(book="pinnacle", side=HOME, odds="3.00", market=EUROPEAN_HANDICAP, line="1", source_event_id="2"),
            q(side=OVER, odds="1.90"),
            q(book="pinnacle", side=OVER, odds="2.00", source_event_id="2"),
        ]
        kept = goldbet_beats_pinnacle(rows, NOW, KEEP)
        gold = {(quote.market, quote.side) for quote in kept if quote.book == "goldbet"}
        self.assertEqual(gold, {(DOUBLE_CHANCE, X_TWO), (EUROPEAN_HANDICAP, HOME)})

    def test_goldbet_double_chance_opens_against_pinnacle_moneyline(self):
        engine = SurebetEngine(Settings())
        scanner = Scanner(Settings(), [], None, engine, None)
        row = event(
            q(side=X_TWO, odds="2.20", market=DOUBLE_CHANCE, line=None),
            q(book="pinnacle", side=HOME, odds="2.20", market=MONEYLINE, line=None, source_event_id="2"),
            # Goldbet moneyline loses the price-edge bar and must not be required.
            q(side=HOME, odds="2.00", market=MONEYLINE, line=None),
            q(book="pinnacle", side=HOME, odds="2.50", market=MONEYLINE, line=None, source_event_id="2"),
        )
        listed = scanner._price_edge_matches([row], NOW)
        result = engine.update(listed, NOW)
        self.assertEqual({item.market for item in result.opened}, {"DC-01"})
        legs = result.opened[0].legs
        self.assertEqual({(leg.book, leg.market, leg.side) for leg in legs}, {
            ("goldbet", DOUBLE_CHANCE, X_TWO),
            ("pinnacle", MONEYLINE, HOME),
        })

    def test_european_handicap_opens_without_beating_pinnacle(self):
        engine = SurebetEngine(Settings())
        scanner = Scanner(Settings(), [], None, engine, None)
        row = event(
            q(side=HOME, odds="3.05", market=EUROPEAN_HANDICAP, line="1"),
            q(book="pinnacle", side=HOME, odds="3.20", market=EUROPEAN_HANDICAP, line="1", source_event_id="2"),
            q(side=DRAW, odds="3.40", market=EUROPEAN_HANDICAP, line="1"),
            q(book="pinnacle", side=DRAW, odds="3.10", market=EUROPEAN_HANDICAP, line="1", source_event_id="2"),
            q(side=AWAY, odds="3.30", market=EUROPEAN_HANDICAP, line="1"),
            q(book="pinnacle", side=AWAY, odds="3.00", market=EUROPEAN_HANDICAP, line="1", source_event_id="2"),
        )
        listed = scanner._price_edge_matches([row], NOW)
        result = engine.update(listed, NOW)
        self.assertEqual(len(result.opened), 1)
        self.assertEqual(result.opened[0].market, EUROPEAN_HANDICAP)
        # Goldbet Home stays on the board even below Pinnacle; the engine still
        # picks the best book per side for the three-way surebet.
        self.assertEqual(
            {(leg.book, leg.side) for leg in result.opened[0].legs},
            {("pinnacle", HOME), ("goldbet", DRAW), ("goldbet", AWAY)},
        )


if __name__ == "__main__":
    unittest.main()
