import json
import unittest
from unittest import mock
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace

from surebet_scanner import expand
from surebet_scanner.config import Settings
from surebet_scanner.engine import SurebetEngine
from surebet_scanner.match import MatchedEvent
from surebet_scanner.models import (
    AWAY,
    DOUBLE_CHANCE,
    DRAW,
    DRAW_NO_BET,
    EUROPEAN_HANDICAP,
    HOME,
    MONEYLINE,
    ONE_X,
    SPREAD,
    X_TWO,
    Quote,
)
from surebet_scanner.page_filter import LiveFilter, keep
from surebet_scanner.pinnacle import parse_pinnacle
from surebet_scanner.scanner import Scanner

ROOT = Path(__file__).resolve().parent.parent
NOW = datetime(2026, 10, 20, 3, 0, tzinfo=timezone.utc)
D = Decimal


def q(**kwargs) -> Quote:
    base = dict(
        book="goldbet",
        sport="Soccer",
        source_event_id="1",
        league="Serie A",
        home="Juventus",
        away="Milan",
        period="FT",
        market=MONEYLINE,
        line=None,
        side=AWAY,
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
        id=f"{sport}|" + "|".join(f"{book}:1" for book in books),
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


def away_win():
    return q(book="pinnacle", market=MONEYLINE, side=AWAY, odds=D("2.5"))


def home_eh(line, odds="2.5", book="goldbet"):
    return q(book=book, market=EUROPEAN_HANDICAP, line=D(line), side=HOME, odds=D(odds))


class CrossMarketTests(unittest.TestCase):
    def test_away_win_with_european_home_plus_one_covers_every_margin(self):
        # Away wins at margin <= -1; Home +1 wins at margin >= 0. No overlap, no refund.
        # Stakes 0.5 / 0.5, payout 1.25 on either side, so profit 0.25.
        items = cross(run([away_win(), home_eh("1")]))
        self.assertEqual(len(items), 1)
        item = items[0]
        self.assertEqual(item.kind, "surebet")
        self.assertEqual(item.profit, D("0.25"))
        self.assertEqual(item.structure, "win+lose")
        self.assertEqual(item.middle_size, D("0"))
        self.assertEqual({leg.book for leg in item.legs}, {"pinnacle", "goldbet"})
        by_market = {leg.market: leg for leg in item.legs}
        self.assertEqual(by_market[MONEYLINE].side, AWAY)
        self.assertEqual(by_market[MONEYLINE].line, "")
        self.assertEqual(by_market[EUROPEAN_HANDICAP].side, HOME)
        self.assertEqual(by_market[EUROPEAN_HANDICAP].line, "1")
        self.assertEqual(by_market[EUROPEAN_HANDICAP].stake, D("0.5"))

    def test_overlap_reports_win_win_and_keeps_the_away_line_sign(self):
        # 1X wins at margin >= 0. European Away with key -1 wins at margin <= 0.
        # Margin 0 wins both: 1.25 + 1.25 - 1 = 1.5. Every other margin pays 1.25, profit 0.25.
        away_eh = q(book="goldbet", market=EUROPEAN_HANDICAP, line=D("-1"), side=AWAY, odds=D("2.5"))
        one_x = q(book="pinnacle", market=DOUBLE_CHANCE, side=ONE_X, odds=D("2.5"))
        items = cross(run([one_x, away_eh]))
        self.assertEqual(len(items), 1)
        item = items[0]
        self.assertEqual(item.kind, "surebet")
        self.assertEqual(item.profit, D("0.25"))
        self.assertEqual(item.structure, "win+win")
        self.assertEqual(item.middle, D("1.5"))
        self.assertEqual(item.middle_size, D("1"))
        by_market = {leg.market: leg for leg in item.legs}
        self.assertEqual(by_market[EUROPEAN_HANDICAP].side, AWAY)
        self.assertEqual(by_market[EUROPEAN_HANDICAP].line, "1")

    def test_a_margin_where_both_legs_lose_is_not_a_surebet(self):
        # Away wins at margin <= -1. Home 0 wins at margin >= 1. Margin 0 loses both.
        away = q(book="pinnacle", market=MONEYLINE, side=AWAY, odds=D("9"))
        result = run([away, home_eh("0", odds="9")])
        self.assertEqual(cross(result), [])
        self.assertEqual([v for v in result.compares if v.market == "CrossMarket"], [])

    def test_same_book_is_excluded(self):
        away = q(book="goldbet", market=MONEYLINE, side=AWAY, odds=D("2.5"))
        self.assertEqual(cross(run([away, home_eh("1")])), [])

    def test_no_profit_is_compared_but_not_opened(self):
        away = q(book="pinnacle", market=MONEYLINE, side=AWAY, odds=D("1.8"))
        result = run([away, home_eh("1", odds="1.8")])
        self.assertEqual(cross(result), [])
        views = [v for v in result.compares if v.market == "CrossMarket"]
        self.assertEqual(len(views), 1)
        self.assertLess(views[0].profit, 0)

    def test_stale_leg_is_excluded(self):
        old = NOW - timedelta(seconds=3600)
        away = q(book="pinnacle", market=MONEYLINE, side=AWAY, odds=D("2.5"), received_at=old)
        self.assertEqual(cross(run([away, home_eh("1")])), [])

    def test_half_line_european_handicap_covers_every_margin(self):
        # Away wins at margin <= -1. Home +0.5 wins at margin >= 0. A half line never
        # refunds. Stakes 0.5 / 0.5, payout 1.25, profit 0.25.
        items = cross(run([away_win(), home_eh("0.5")]))
        self.assertEqual(len(items), 1)
        self.assertEqual(items[0].kind, "surebet")
        self.assertEqual(items[0].profit, D("0.25"))
        self.assertEqual(items[0].structure, "win+lose")

    def test_double_chance_with_the_away_half_line_handicap(self):
        # 1X wins at margin >= 0. Away key +0.5 (shown -0.5) wins at margin <= -1.
        away_eh = q(book="goldbet", market=EUROPEAN_HANDICAP, line=D("0.5"), side=AWAY, odds=D("2.5"))
        one_x = q(book="pinnacle", market=DOUBLE_CHANCE, side=ONE_X, odds=D("2.5"))
        items = cross(run([one_x, away_eh]))
        self.assertEqual(len(items), 1)
        item = items[0]
        self.assertEqual(item.profit, D("0.25"))
        self.assertEqual(item.structure, "win+lose")
        by_market = {leg.market: leg for leg in item.legs}
        self.assertEqual(by_market[EUROPEAN_HANDICAP].line, "-0.5")

    def test_unverified_markets_and_lines_stay_out(self):
        spread = q(book="goldbet", market=SPREAD, line=D("0.5"), side=HOME, odds=D("2.5"))
        for other in (home_eh("0.25"), home_eh("0.75"), home_eh("-1.25"), spread):
            self.assertEqual(cross(run([away_win(), other])), [])

    def test_moneyline_with_double_chance_stays_on_the_engine_path(self):
        draw = q(book="pinnacle", market=MONEYLINE, side=DRAW, odds=D("5"))
        one_x = q(book="goldbet", market=DOUBLE_CHANCE, side=ONE_X, odds=D("5"))
        self.assertEqual(cross(run([draw, one_x])), [])

    def test_other_sports_are_not_candidates(self):
        quotes = [
            q(sport="Basketball", book="pinnacle", market=MONEYLINE, side=AWAY),
            q(sport="Basketball", book="goldbet", market=EUROPEAN_HANDICAP, line=D("1"), side=HOME),
        ]
        self.assertEqual(cross(run(quotes, sport="Basketball")), [])

    def test_page_filter_has_a_cross_market_group(self):
        item = cross(run([away_win(), home_eh("1")]))[0]
        self.assertTrue(keep(item, LiveFilter(), NOW))
        self.assertFalse(keep(item, LiveFilter(markets=frozenset({"total"})), NOW))
        self.assertTrue(keep(item, LiveFilter(hide_integer=True, hide_quarter=True), NOW))

def asian_away(line="0", odds="2.5"):
    return q(book="pinnacle", market=SPREAD, line=D(line), side=AWAY, odds=D(odds))


def asian_home(line="0", odds="2.5"):
    return q(book="pinnacle", market=SPREAD, line=D(line), side=HOME, odds=D(odds))


class EuropeanHandicapAsianTests(unittest.TestCase):
    def test_goldbet_european_home_plus_one_with_pinnacle_asian_away_zero(self):
        # EH Home +1 wins at margin >= 0. Asian Away 0 wins at margin < 0 and pushes at 0.
        # Stakes 0.5 / 0.5, payout 1.25, profit 0.25. Draw is win+push.
        items = cross(run([home_eh("1"), asian_away("0")]))
        self.assertEqual(len(items), 1)
        item = items[0]
        self.assertEqual(item.profit, D("0.25"))
        self.assertEqual(item.structure, "win+push")
        by_book = {leg.book: leg for leg in item.legs}
        self.assertEqual(by_book["goldbet"].market, EUROPEAN_HANDICAP)
        self.assertEqual(by_book["pinnacle"].market, SPREAD)
        self.assertEqual(by_book["pinnacle"].line, "0")

    def test_goldbet_asian_with_pinnacle_european_is_refused(self):
        # Direction is fixed: Goldbet EH / DNB against Pinnacle Asian only.
        gold_asian = q(book="goldbet", market=SPREAD, line=D("0"), side=AWAY, odds=D("2.5"))
        pin_eh = home_eh("1", book="pinnacle")
        self.assertEqual(cross(run([gold_asian, pin_eh])), [])

    def test_the_scanner_gate_keeps_the_pinnacle_asian_leg(self):
        quotes = [home_eh("1"), asian_away("0")]
        matched = MatchedEvent(
            id="Soccer|goldbet:1|pinnacle:1",
            sport="Soccer",
            league="Serie A",
            home="Juventus",
            away="Milan",
            quotes=quotes,
            scores={"goldbet": "0-0", "pinnacle": "0-0"},
        )
        scanner = Scanner(
            Settings(),
            [],
            None,
            SimpleNamespace(stats=SimpleNamespace(enabled=False)),
            None,
        )
        listed = scanner._allowed_matches([matched])
        self.assertEqual(len(listed), 1)
        self.assertEqual(
            {(quote.book, quote.market) for quote in listed[0].quotes},
            {("goldbet", EUROPEAN_HANDICAP), ("pinnacle", SPREAD)},
        )
        items = cross(SurebetEngine(Settings()).update(listed, NOW))
        self.assertEqual(len(items), 1)
        self.assertEqual(items[0].profit, D("0.25"))
        self.assertEqual(items[0].structure, "win+push")


class DrawNoBetAsianTests(unittest.TestCase):
    def test_goldbet_dnb_home_with_pinnacle_asian_away_zero(self):
        # Home win: DNB pays. Draw: both refund. Away: Asian pays. Stakes 0.5 / 0.5.
        dnb = q(book="goldbet", market=DRAW_NO_BET, side=HOME, odds=D("2.5"))
        items = cross(run([dnb, asian_away("0")]))
        self.assertEqual(len(items), 1)
        item = items[0]
        self.assertEqual(item.profit, D("0.25"))
        self.assertEqual(item.structure, "win+push")
        by_book = {leg.book: leg for leg in item.legs}
        self.assertEqual(by_book["goldbet"].market, DRAW_NO_BET)
        self.assertEqual(by_book["pinnacle"].market, SPREAD)
        self.assertEqual(by_book["pinnacle"].side, AWAY)
        self.assertEqual(by_book["pinnacle"].line, "0")

    def test_dnb_away_with_asian_home_zero(self):
        dnb = q(book="goldbet", market=DRAW_NO_BET, side=AWAY, odds=D("2.5"))
        items = cross(run([dnb, asian_home("0")]))
        self.assertEqual(len(items), 1)
        self.assertEqual(items[0].profit, D("0.25"))

    def test_dnb_with_non_zero_asian_stays_out(self):
        dnb = q(book="goldbet", market=DRAW_NO_BET, side=HOME, odds=D("2.5"))
        self.assertEqual(cross(run([dnb, asian_away("0.5")])), [])

    def test_same_side_dnb_and_asian_zero_is_not_a_surebet(self):
        dnb = q(book="goldbet", market=DRAW_NO_BET, side=HOME, odds=D("2.5"))
        self.assertEqual(cross(run([dnb, asian_home("0")])), [])


class DrawNoBetCrossTests(unittest.TestCase):
    # Home DNB at 3.0 and X2 at 2.2: stakes 11/26 and 15/26. Home win: 33/26 - 1 = 7/26.
    # Draw: 11/26 refund + 33/26 = 44/26, net 18/26. Away win: 33/26 - 1 = 7/26.
    def pair(self):
        dnb = q(book="goldbet", market=DRAW_NO_BET, side=HOME, odds=D("3"))
        x_two = q(book="pinnacle", market=DOUBLE_CHANCE, side=X_TWO, odds=D("2.2"))
        return [dnb, x_two]

    def test_pair_is_compared_but_not_opened_when_the_refund_is_unverified(self):
        with mock.patch.object(expand, "DNB_VERIFIED", False):
            result = run(self.pair())
        self.assertEqual(cross(result), [])
        views = [v for v in result.compares if v.market == "CrossMarket"]
        self.assertEqual(len(views), 1)
        self.assertAlmostEqual(float(views[0].profit), 7 / 26, places=9)
        self.assertEqual(views[0].middle, D("0"))
        self.assertEqual(views[0].structure, "win+push")

    def test_verified_refund_opens_the_strict_surebet(self):
        items = cross(run(self.pair()))
        self.assertEqual(len(items), 1)
        self.assertEqual(items[0].kind, "surebet")
        self.assertAlmostEqual(float(items[0].profit), 7 / 26, places=9)
        self.assertEqual(items[0].structure, "win+push")

    def test_a_draw_that_loses_the_other_leg_is_not_a_surebet(self):
        # Home DNB refunds on a draw, Away European 0 loses on a draw: net is stake - 1 < 0.
        dnb = q(book="goldbet", market=DRAW_NO_BET, side=HOME, odds=D("3"))
        away_eh = q(book="pinnacle", market=EUROPEAN_HANDICAP, line=D("0"), side=AWAY, odds=D("3"))
        result = run([dnb, away_eh])
        self.assertEqual(cross(result), [])
        views = [v for v in result.compares if v.market == "CrossMarket"]
        self.assertEqual(len(views), 1)
        self.assertLess(views[0].profit, 0)

class CrossFixtureTests(unittest.TestCase):
    def test_pinnacle_fixture_parses_and_the_cross_opens(self):
        # Fixture: Away at American +150 = 2.5. Goldbet European Home +1 at 2.5 is added.
        # Away wins at margin <= -1, Home +1 wins at margin >= 0. Stakes 0.5 / 0.5,
        # payout 1.25 on either side, profit 0.25.
        parsed = parse_pinnacle(
            json.loads((ROOT / "samples" / "cross_market.json").read_text(encoding="utf-8")),
            "Soccer",
            NOW,
        )
        self.assertFalse(parsed.stale)
        quotes = list(parsed.quotes) + [home_eh("1")]
        # The fixture also pairs X2 with the same handicap, so pick the Away pair.
        items = [item for item in cross(run(quotes)) if "Moneyline:Away" in item.line]
        self.assertEqual(len(items), 1)
        self.assertEqual(items[0].kind, "surebet")
        self.assertEqual(items[0].profit, D("0.25"))
        self.assertEqual(items[0].structure, "win+lose")
        self.assertEqual({leg.book for leg in items[0].legs}, {"pinnacle", "goldbet"})


class SinkLogTests(unittest.TestCase):
    def test_opened_cross_market_logs_its_kind_and_structure(self):
        import logging

        from surebet_scanner.board import QuoteBoard
        from surebet_scanner.sink import SurebetSink

        result = run([away_win(), home_eh("1")])
        with self.assertLogs("surebet", level=logging.INFO) as logs:
            SurebetSink().publish(result, QuoteBoard(), [], [])
        text = "\n".join(logs.output)
        self.assertIn("surebet Soccer Juventus vs Milan CrossMarket", text)
        self.assertIn("structure=win+lose", text)


if __name__ == "__main__":
    unittest.main()