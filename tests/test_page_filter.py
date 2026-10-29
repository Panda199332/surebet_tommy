import unittest
from datetime import datetime, timedelta, timezone
from decimal import Decimal

from surebet_scanner.models import HOME, OVER, UNDER, Leg, Surebet
from surebet_scanner.page_filter import LiveFilter, fraction_digits, keep, keep_any, parse_filter_specs
from surebet_scanner.web import tips

NOW = datetime(2026, 10, 22, 8, 0, tzinfo=timezone.utc)


def leg(book, odds, side=HOME):
    return Leg(
        book=book,
        side=side,
        odds=Decimal(odds),
        stake=Decimal("0.5"),
        received_at=NOW,
        source_event_id="1",
        home="Home",
        away="Away",
    )


def surebet(**kwargs):
    base = dict(
        id="id",
        sport="Soccer",
        league="Serie A",
        home="Juventus",
        away="Milan",
        period="FT",
        market="Total",
        line="2.5",
        legs=(leg("goldbet", "1.90", OVER), leg("pinnacle", "2.10", UNDER)),
        profit=Decimal("0.02"),
        detected_at=NOW - timedelta(seconds=10),
        flags=(),
    )
    base.update(kwargs)
    return Surebet(**base)


class PageFilterTests(unittest.TestCase):
    def test_integer_and_quarter_lines(self):
        self.assertEqual(fraction_digits("3"), "0")
        self.assertEqual(fraction_digits("-2"), "0")
        self.assertEqual(fraction_digits("-1.25"), "25")
        self.assertEqual(fraction_digits("1.75"), "75")
        self.assertEqual(fraction_digits("2.5"), "5")
        whole = surebet(line="3")
        quarter = surebet(market="Spread", line="-1.25")
        half = surebet(line="2.5")
        self.assertFalse(keep(whole, LiveFilter(hide_integer=True), NOW))
        self.assertTrue(keep(whole, LiveFilter(hide_quarter=True), NOW))
        self.assertFalse(keep(quarter, LiveFilter(hide_quarter=True), NOW))
        self.assertTrue(keep(quarter, LiveFilter(hide_integer=True), NOW))
        self.assertTrue(keep(half, LiveFilter(hide_integer=True, hide_quarter=True), NOW))
        money = surebet(market="Moneyline", line="")
        self.assertTrue(keep(money, LiveFilter(hide_integer=True, hide_quarter=True), NOW))

    def test_required_book_must_be_a_leg(self):
        item = surebet()
        self.assertTrue(keep(item, LiveFilter(required=frozenset({"pinnacle"})), NOW))
        self.assertFalse(keep(item, LiveFilter(required=frozenset({"bet365"})), NOW))
        self.assertFalse(keep(item, LiveFilter(books=frozenset({"goldbet", "bet365"})), NOW))

    def test_age_bounds_keep_the_equal_second(self):
        item = surebet()
        self.assertTrue(keep(item, LiveFilter(min_age=Decimal("10"), max_age=Decimal("10")), NOW))
        self.assertFalse(keep(item, LiveFilter(min_age=Decimal("11")), NOW))
        self.assertFalse(keep(item, LiveFilter(max_age=Decimal("9")), NOW))

    def test_odds_bounds_keep_the_equal_price(self):
        item = surebet(legs=(leg("goldbet", "1.6", OVER), leg("pinnacle", "5", UNDER)))
        self.assertTrue(keep(item, LiveFilter(min_odds=Decimal("1.6"), max_odds=Decimal("5")), NOW))
        low = surebet(legs=(leg("goldbet", "1.599", OVER), leg("pinnacle", "5", UNDER)))
        high = surebet(legs=(leg("goldbet", "1.6", OVER), leg("pinnacle", "5.001", UNDER)))
        self.assertFalse(keep(low, LiveFilter(min_odds=Decimal("1.6")), NOW))
        self.assertFalse(keep(high, LiveFilter(max_odds=Decimal("5")), NOW))

    def test_profit_sport_period_and_market(self):
        item = surebet(profit=Decimal("0.01"))
        self.assertTrue(keep(item, LiveFilter(min_profit=Decimal("1"), max_profit=Decimal("1")), NOW))
        self.assertFalse(keep(item, LiveFilter(min_profit=Decimal("1.01")), NOW))
        self.assertFalse(keep(item, LiveFilter(sports=frozenset({"Tennis"})), NOW))
        self.assertFalse(keep(item, LiveFilter(periods=frozenset({"1H"})), NOW))
        self.assertFalse(keep(item, LiveFilter(markets=frozenset({"ml"})), NOW))
        self.assertTrue(keep(surebet(market="Moneyline", line=""), LiveFilter(markets=frozenset({"ml"})), NOW))

    def test_enabled_filters_combine_and_an_empty_list_rejects(self):
        soccer = LiveFilter(sports=frozenset({"Soccer"}))
        basketball = LiveFilter(sports=frozenset({"Basketball"}))
        foot = surebet()
        ball = surebet(sport="Basketball", home="Lakers", away="Celtics")
        self.assertTrue(keep_any(foot, [soccer, basketball], NOW))
        self.assertTrue(keep_any(ball, [soccer, basketball], NOW))
        self.assertFalse(keep_any(ball, [soccer], NOW))
        self.assertFalse(keep_any(foot, [], NOW))
        self.assertFalse(keep_any(ball, [], NOW))

    def test_page_spec_json_feeds_only_matching_tips(self):
        specs = parse_filter_specs([
            {
                "minProfit": "",
                "maxProfit": "",
                "minAge": "",
                "maxAge": "",
                "minOdds": "",
                "maxOdds": "",
                "books": ["goldbet", "pinnacle"],
                "required": [],
                "sports": ["Soccer"],
                "periods": ["FT"],
                "markets": ["total"],
                "hideInteger": False,
                "hideQuarter": False,
            }
        ])
        self.assertEqual(len(specs), 1)
        self.assertIsNone(specs[0].min_profit)
        self.assertEqual(specs[0].sports, frozenset({"Soccer"}))
        self.assertEqual(parse_filter_specs({"filters": []}), [])
        self.assertEqual(parse_filter_specs([]), [])
        foot = surebet()
        ball = surebet(sport="Basketball", home="Lakers", away="Celtics")
        body = tips((foot, ball), specs, NOW)
        self.assertEqual([item["sport"] for item in body["surebets"]], ["Soccer"])
        self.assertEqual(body["compares"], [])
        self.assertEqual(tips((foot, ball), [], NOW)["surebets"], [])


if __name__ == "__main__":
    unittest.main()
