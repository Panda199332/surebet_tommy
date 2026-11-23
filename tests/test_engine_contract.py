"""The market contract: what the screenshots offer is what is scanned.

A market outside the table is out of scope, not a lost surebet, so the engine
skips it without a drop count and says once which markets the board carries.
"""

import tempfile
import unittest
from datetime import datetime, timezone
from decimal import Decimal
from pathlib import Path

from surebet_scanner import diag
from surebet_scanner.config import Settings
from surebet_scanner.diag import DropStats
from surebet_scanner.engine import SurebetEngine, market_supported
from surebet_scanner.match import MatchedEvent
from surebet_scanner.models import (
    AWAY,
    DRAW,
    DRAW_NO_BET,
    EUROPEAN_HANDICAP,
    GAME_SPREAD,
    HOME,
    MONEYLINE,
    OVER,
    SET_SPREAD,
    SET_TOTAL,
    SPREAD,
    TOTAL,
    UNDER,
    Quote,
)
from surebet_scanner.page_filter import MARKET_GROUPS, SPORT_MARKETS, SPORT_PERIODS

NOW = datetime(2026, 10, 20, 3, 0, tzinfo=timezone.utc)

# The screenshots the client bets from, written out by hand.
SCREENSHOT = {
    ("Soccer", TOTAL): {"FT", "1H"},
    ("Soccer", DRAW_NO_BET): {"FT", "1H"},
    ("Soccer", MONEYLINE): {"FT", "1H"},
    ("Soccer", EUROPEAN_HANDICAP): {"FT", "1H"},
    ("Basketball", TOTAL): {"1H", "Q1", "Q2", "Q3"},
    ("Tennis", TOTAL): {"FT"},
    ("Tennis", SET_TOTAL): {"Set1", "Set2", "Set3", "Set4", "Set5"},
}


def q(**kwargs) -> Quote:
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
        odds=Decimal("2.10"),
        score="0-0",
        received_at=NOW,
    )
    base.update(kwargs)
    return Quote(**base)


def event(quotes, sport="Soccer"):
    return MatchedEvent(
        id=f"{sport}|goldbet:1|pinnacle:2",
        sport=sport,
        league="L",
        home="Inter",
        away="Milan",
        quotes=quotes,
        scores={"goldbet": "0-0", "pinnacle": "0-0"},
    )


def pair(sport="Soccer", market=TOTAL, period="FT", sides=(OVER, UNDER)):
    return [
        q(sport=sport, market=market, period=period, book="goldbet", side=sides[0], odds=Decimal("2.10")),
        q(
            sport=sport,
            market=market,
            period=period,
            book="pinnacle",
            side=sides[1],
            odds=Decimal("2.10"),
            source_event_id="2",
        ),
    ]


def triple(sport="Soccer", market=MONEYLINE, period="FT"):
    return [
        q(sport=sport, market=market, period=period, book="goldbet", side=HOME, odds=Decimal("3.10")),
        q(
            sport=sport,
            market=market,
            period=period,
            book="pinnacle",
            side=DRAW,
            odds=Decimal("4.00"),
            source_event_id="2",
        ),
        q(
            sport=sport,
            market=market,
            period=period,
            book="goldbet",
            side=AWAY,
            odds=Decimal("3.20"),
            source_event_id="3",
        ),
    ]


class ContractTableTests(unittest.TestCase):
    def test_the_table_is_exactly_the_screenshot_markets(self):
        for (sport, market), periods in SCREENSHOT.items():
            for period in sorted(periods):
                with self.subTest(sport=sport, market=market, period=period):
                    self.assertTrue(market_supported(sport, market, period))

    def test_no_other_market_or_period_is_supported(self):
        outside = [
            ("Soccer", SPREAD, "FT"),
            ("Soccer", TOTAL, "2H"),
            ("Soccer", TOTAL, "Q1"),
            ("Soccer", SET_TOTAL, "Set1"),
            ("Basketball", MONEYLINE, "FT"),
            ("Basketball", MONEYLINE, "Q1"),
            ("Basketball", TOTAL, "FT"),
            ("Basketball", TOTAL, "2H"),
            ("Basketball", TOTAL, "Q4"),
            ("Basketball", SPREAD, "FT"),
            ("Basketball", TOTAL, "Set1"),
            ("Tennis", MONEYLINE, "FT"),
            ("Tennis", MONEYLINE, "Set1"),
            ("Tennis", MONEYLINE, "1H"),
            ("Tennis", GAME_SPREAD, "FT"),
            ("Tennis", SET_SPREAD, "Set1"),
            ("Tennis", SET_TOTAL, "FT"),
            ("Tennis", TOTAL, "Set1"),
            ("Football", TOTAL, "FT"),
        ]
        for sport, market, period in outside:
            with self.subTest(sport=sport, market=market, period=period):
                self.assertFalse(market_supported(sport, market, period))

    def test_every_scanned_market_is_selectable_on_the_page(self):
        groups = {market: name for name, markets in MARKET_GROUPS.items() for market in markets}
        for (sport, market), _periods in SCREENSHOT.items():
            with self.subTest(sport=sport, market=market):
                self.assertIn(market, groups, "the page cannot filter this market")
                self.assertIn(groups[market], SPORT_MARKETS[sport])

    def test_every_scanned_period_is_selectable_on_the_page(self):
        for (sport, _market), periods in SCREENSHOT.items():
            for period in periods:
                with self.subTest(sport=sport, period=period):
                    self.assertIn(period, SPORT_PERIODS[sport])


class ContractScanTests(unittest.TestCase):
    def test_a_contract_market_opens_a_surebet(self):
        cases = [
            ("Soccer", TOTAL, "FT", pair("Soccer", TOTAL, "FT")),
            ("Soccer", TOTAL, "1H", pair("Soccer", TOTAL, "1H")),
            ("Soccer", DRAW_NO_BET, "1H", pair("Soccer", DRAW_NO_BET, "1H", (HOME, AWAY))),
            ("Soccer", MONEYLINE, "FT", triple()),
            ("Soccer", MONEYLINE, "1H", triple("Soccer", MONEYLINE, "1H")),
            ("Soccer", EUROPEAN_HANDICAP, "FT", triple("Soccer", EUROPEAN_HANDICAP, "FT")),
            ("Soccer", EUROPEAN_HANDICAP, "1H", triple("Soccer", EUROPEAN_HANDICAP, "1H")),
            ("Basketball", TOTAL, "Q3", pair("Basketball", TOTAL, "Q3")),
            ("Basketball", TOTAL, "1H", pair("Basketball", TOTAL, "1H")),
            ("Tennis", TOTAL, "FT", pair("Tennis", TOTAL, "FT")),
            ("Tennis", SET_TOTAL, "Set2", pair("Tennis", SET_TOTAL, "Set2")),
        ]
        for sport, market, period, quotes in cases:
            with self.subTest(sport=sport, market=market, period=period):
                result = SurebetEngine(Settings()).update([event(quotes, sport)], NOW)
                self.assertEqual(len(result.opened), 1)

    def test_a_market_outside_the_contract_opens_nothing(self):
        cases = [
            ("Soccer", SPREAD, "FT", q(market=SPREAD, side=HOME, odds=Decimal("2.10"))),
            ("Basketball", MONEYLINE, "Q1", q(sport="Basketball", market=MONEYLINE, period="Q1", side=HOME)),
            ("Basketball", TOTAL, "FT", q(sport="Basketball", market=TOTAL, period="FT", side=OVER)),
            ("Tennis", MONEYLINE, "Set1", q(sport="Tennis", market=MONEYLINE, period="Set1", side=HOME)),
            ("Tennis", GAME_SPREAD, "FT", q(sport="Tennis", market=GAME_SPREAD, side=HOME)),
        ]
        for sport, market, _period, first in cases:
            with self.subTest(sport=sport, market=market):
                quotes = [first, q(sport=sport, book="pinnacle", market=market, side=AWAY, source_event_id="2")]
                result = SurebetEngine(Settings()).update([event(quotes, sport)], NOW)
                self.assertEqual(result.opened, ())
                self.assertEqual(result.compares, ())


class ContractLogTests(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.path = Path(self.dir.name) / "drop.log"
        diag.reset_drop_log()
        diag.attach_drop_log(self.path)
        self.addCleanup(self.dir.cleanup)
        self.addCleanup(diag.reset_drop_log)

    def run_engine(self, rows, cycles=1):
        engine = SurebetEngine(Settings())
        engine.stats = DropStats(window=0)
        result = None
        for _ in range(cycles):
            result = engine.update(rows, NOW)
        return engine, result

    def text(self):
        for handler in diag.drop_logger.handlers:
            handler.flush()
        return self.path.read_text(encoding="utf-8")

    def test_an_out_of_scope_market_is_not_counted_as_a_defect(self):
        quotes = [
            q(sport="Tennis", market=GAME_SPREAD, side=HOME),
            q(sport="Tennis", market=GAME_SPREAD, side=AWAY, book="pinnacle", source_event_id="2"),
        ]
        self.run_engine([event(quotes, "Tennis")])
        text = self.text()
        self.assertNotIn("market_not_supported", text)
        self.assertIn("drop note markets outside the contract: Tennis GameSpread FT", text)

    def test_the_note_is_written_once_until_the_markets_change(self):
        quotes = [
            q(sport="Tennis", market=GAME_SPREAD, side=HOME),
            q(sport="Tennis", market=GAME_SPREAD, side=AWAY, book="pinnacle", source_event_id="2"),
        ]
        self.run_engine([event(quotes, "Tennis")], cycles=3)
        self.assertEqual(self.text().count("drop note markets outside"), 1)

    def test_a_contract_only_board_says_nothing_is_outside(self):
        self.run_engine([event(pair("Tennis", TOTAL, "FT"), "Tennis")])
        text = self.text()
        self.assertNotIn("market_not_supported", text)
        self.assertNotIn("outside the contract", text)

    def test_logging_never_changes_the_result(self):
        rows = [event(pair("Soccer", TOTAL, "FT"))]
        plain = SurebetEngine(Settings()).update(rows, NOW)
        _, logged = self.run_engine(rows)
        self.assertEqual([item.id for item in plain.opened], [item.id for item in logged.opened])


if __name__ == "__main__":
    unittest.main()
