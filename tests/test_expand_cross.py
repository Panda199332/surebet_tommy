import json
import unittest
from unittest import mock
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path

from surebet_scanner import expand
from surebet_scanner.config import Settings
from surebet_scanner.engine import SurebetEngine
from surebet_scanner.match import MatchedEvent
from surebet_scanner.models import (
    AWAY,
    DOUBLE_CHANCE,
    DRAW_NO_BET,
    EUROPEAN_HANDICAP,
    HOME,
    MONEYLINE,
    ONE_X,
    SPREAD,
    Quote,
)
from surebet_scanner.page_filter import LiveFilter, keep
from surebet_scanner.pinnacle import parse_pinnacle

ROOT = Path(__file__).resolve().parent.parent
NOW = datetime(2026, 10, 20, 3, 0, tzinfo=timezone.utc)
D = Decimal


def q(**kwargs):
    base = dict(
        book="goldbet",
        sport="Soccer",
        source_event_id="1",
        league="Serie A",
        home="Juventus",
        away="Milan",
        period="FT",
        market=EUROPEAN_HANDICAP,
        line=None,
        side=HOME,
        odds=D("2.5"),
        score="0-0",
        received_at=NOW,
    )
    base.update(kwargs)
    return Quote(**base)


def run(quotes, sport="Soccer"):
    books = []
    for quote in quotes:
        if quote.book not in books:
            books.append(quote.book)
    matched = MatchedEvent(
        id=f"{sport}|1",
        sport=sport,
        league="Serie A",
        home="Juventus",
        away="Milan",
        quotes=quotes,
        scores={book: "0-0" for book in books},
    )
    return SurebetEngine(Settings()).update([matched], NOW)


def cross(result):
    return [item for item in result.opened if item.market == "CrossMarket"]


def home_eh(line, odds="2.5", book="goldbet"):
    return q(book=book, market=EUROPEAN_HANDICAP, line=D(line), side=HOME, odds=D(odds))


def away_spread(line, odds="2.5", book="pinnacle", received_at=NOW):
    return q(
        book=book,
        market=SPREAD,
        line=D(line),
        side=AWAY,
        odds=D(odds),
        received_at=received_at,
    )


class CrossMarketTests(unittest.TestCase):
    def test_goldbet_european_home_plus_half_against_pinnacle_asian_away(self):
        # Home +0.5 wins when the margin is 0 or more. Away +0.0 wins when the
        # margin is below 0 and pushes on 0. Every margin is covered.
        item = cross(run([home_eh("0.5"), away_spread("0")]))[0]
        self.assertEqual(item.kind, "surebet")
        self.assertEqual(item.profit, D("0.25"))
        self.assertEqual(item.structure, "win+push")
        self.assertEqual(item.middle, D("0"))
        self.assertEqual(item.middle_size, D("0"))
        self.assertEqual({leg.book for leg in item.legs}, {"goldbet", "pinnacle"})
        by_market = {leg.market: leg for leg in item.legs}
        self.assertEqual(by_market[EUROPEAN_HANDICAP].side, HOME)
        self.assertEqual(by_market[EUROPEAN_HANDICAP].line, "0.5")
        self.assertEqual(by_market[SPREAD].side, AWAY)
        self.assertEqual(by_market[SPREAD].line, "0")

    def test_overlap_reports_a_middle_and_keeps_the_away_line_sign(self):
        # Home +1 wins when the margin is 0 or more. Away -1 wins when the margin
        # is 1 or less. Both win on 0, and the away leg shows its own line 1.
        item = cross(run([home_eh("1"), away_spread("-1")]))[0]
        self.assertEqual(item.kind, "surebet")
        self.assertEqual(item.profit, D("0.25"))
        self.assertEqual(item.middle, D("1.5"))
        self.assertEqual(item.middle_size, D("1"))
        self.assertEqual(item.structure, "win+push")
        by_market = {leg.market: leg for leg in item.legs}
        self.assertEqual(by_market[EUROPEAN_HANDICAP].line, "1")
        self.assertEqual(by_market[SPREAD].line, "1")

    def test_a_margin_where_both_lose_opens_nothing(self):
        # Home +0 loses when the margin is negative. Away +2 loses when the
        # margin is 2 or more. The margin 1 loses both legs.
        result = run([home_eh("0"), away_spread("2")])
        self.assertEqual(cross(result), [])
        self.assertEqual([item for item in result.compares if item.market == "CrossMarket"], [])

    def test_same_book_is_not_a_pair(self):
        result = run([home_eh("0.5"), away_spread("0", book="goldbet")])
        self.assertEqual(cross(result), [])

    def test_same_side_is_not_a_pair(self):
        result = run([home_eh("0.5"), q(book="pinnacle", market=SPREAD, line=D("0"), side=HOME)])
        self.assertEqual(cross(result), [])

    def test_no_profit_is_compared_but_not_opened(self):
        result = run([home_eh("0.5"), away_spread("0", odds="1.4")])
        self.assertEqual(cross(result), [])
        views = [item for item in result.compares if item.market == "CrossMarket"]
        self.assertEqual(len(views), 1)
        self.assertLess(views[0].profit, 0)

    def test_stale_leg_is_not_a_candidate(self):
        old = NOW - timedelta(seconds=60)
        result = run([home_eh("0.5"), away_spread("0", received_at=old)])
        self.assertEqual(cross(result), [])

    def test_half_line_never_refunds(self):
        # Home +0.5 and Away +0.5 both settle on whole or half goals only.
        item = cross(run([home_eh("0.5"), away_spread("0.5")]))[0]
        self.assertEqual(item.kind, "surebet")
        self.assertEqual(item.structure, "win+lose")

    def test_quarter_lines_are_not_candidates(self):
        for first, second in (
            (home_eh("0.25"), away_spread("0")),
            (home_eh("0.75"), away_spread("0")),
            (home_eh("-1.25"), away_spread("0")),
            (home_eh("0.5"), away_spread("0.25")),
            (home_eh("0.5"), away_spread("0.75")),
            (home_eh("0.5"), away_spread("-0.25")),
        ):
            with self.subTest(first=first.line, second=second.line):
                self.assertEqual(cross(run([first, second])), [])

    def test_european_handicap_against_draw_no_bet_is_not_a_pair(self):
        dnb = q(book="goldbet", market=DRAW_NO_BET, line=None, side=HOME)
        result = run([home_eh("1"), dnb])
        self.assertEqual(cross(result), [])

    def test_moneyline_and_double_chance_are_not_cross_market(self):
        quotes = [
            q(book="pinnacle", market=MONEYLINE, line=None, side=HOME),
            q(book="goldbet", market=DOUBLE_CHANCE, line=None, side=ONE_X),
        ]
        self.assertEqual(cross(run(quotes)), [])

    def test_other_sports_are_not_candidates(self):
        quotes = [
            q(sport="Basketball", book="goldbet", market=EUROPEAN_HANDICAP, line=D("1"), side=HOME),
            q(sport="Basketball", book="pinnacle", market=SPREAD, line=D("0"), side=AWAY),
        ]
        self.assertEqual(cross(run(quotes, sport="Basketball")), [])

    def test_page_filter_always_keeps_cross_market(self):
        item = cross(run([home_eh("0.5"), away_spread("0")]))[0]
        self.assertTrue(keep(item, LiveFilter(), NOW))
        self.assertTrue(keep(item, LiveFilter(markets=frozenset()), NOW))
        self.assertTrue(keep(item, LiveFilter(markets=frozenset({"total"})), NOW))
        self.assertTrue(keep(item, LiveFilter(hide_integer=True, hide_quarter=True), NOW))


class DrawNoBetCrossTests(unittest.TestCase):
    def test_draw_no_bet_against_asian_zero_opens(self):
        dnb = q(book="goldbet", market=DRAW_NO_BET, line=None, side=HOME)
        item = cross(run([dnb, away_spread("0")]))[0]
        self.assertEqual(item.kind, "surebet")
        self.assertEqual(item.structure, "win+push")
        self.assertEqual(item.middle, D("0"))
        self.assertEqual(item.middle_size, D("0"))
        by_market = {leg.market: leg for leg in item.legs}
        self.assertEqual(by_market[DRAW_NO_BET].side, HOME)
        self.assertEqual(by_market[SPREAD].side, AWAY)

    def test_draw_no_bet_against_other_asian_lines_is_not_a_pair(self):
        dnb = q(book="goldbet", market=DRAW_NO_BET, line=None, side=HOME)
        for line in ("0.5", "1", "-1"):
            with self.subTest(line=line):
                self.assertEqual(cross(run([dnb, away_spread(line)])), [])

    def test_draw_no_bet_can_be_turned_off_for_audit(self):
        dnb = q(book="goldbet", market=DRAW_NO_BET, line=None, side=HOME)
        with mock.patch.object(expand, "DNB_VERIFIED", False):
            result = run([dnb, away_spread("0")])
        self.assertEqual(cross(result), [])
        views = [item for item in result.compares if item.market == "CrossMarket"]
        self.assertEqual(len(views), 1)
        self.assertGreater(views[0].profit, 0)


class CrossFixtureTests(unittest.TestCase):
    def test_pinnacle_spread_fixture_parses_and_the_cross_opens(self):
        parsed = parse_pinnacle(
            json.loads((ROOT / "samples" / "cross_spread.json").read_text(encoding="utf-8")),
            "Soccer",
            NOW,
        )
        self.assertFalse(parsed.stale)
        quotes = list(parsed.quotes) + [home_eh("0.5")]
        items = cross(run(quotes))
        self.assertEqual(len(items), 1)
        self.assertEqual(items[0].kind, "surebet")
        self.assertEqual(items[0].profit, D("0.25"))
        self.assertEqual(items[0].structure, "win+push")


class SinkLogTests(unittest.TestCase):
    def test_opened_cross_is_logged(self):
        import logging

        from surebet_scanner.board import QuoteBoard
        from surebet_scanner.sink import SurebetSink

        result = run([home_eh("0.5"), away_spread("0")])
        with self.assertLogs("surebet", level=logging.INFO) as logs:
            SurebetSink().publish(result, QuoteBoard(), [], [])
        text = "\n".join(logs.output)
        self.assertIn("surebet Soccer Juventus vs Milan CrossMarket", text)
        self.assertIn("structure=win+push", text)


if __name__ == "__main__":
    unittest.main()
