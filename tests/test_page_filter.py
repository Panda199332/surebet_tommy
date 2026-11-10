import unittest
from datetime import datetime, timedelta, timezone
from decimal import Decimal

from surebet_scanner.models import AWAY, DRAW, HOME, OVER, UNDER, Leg, Surebet
from surebet_scanner.page_filter import LiveFilter, fraction_digits, keep, keep_any, parse_filter_specs
from surebet_scanner.web import latency_records, snapshot, tips

NOW = datetime(2026, 10, 22, 8, 0, tzinfo=timezone.utc)


def leg(book, odds, side=HOME, line=None):
    return Leg(
        book=book,
        side=side,
        odds=Decimal(odds),
        stake=Decimal("0.5"),
        received_at=NOW,
        source_event_id="1",
        home="Home",
        away="Away",
        line=line,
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
        quarter = surebet(line="2.75")
        half = surebet(line="2.5")
        self.assertFalse(keep(whole, LiveFilter(hide_integer=True), NOW))
        self.assertTrue(keep(whole, LiveFilter(hide_quarter=True), NOW))
        self.assertFalse(keep(quarter, LiveFilter(hide_quarter=True), NOW))
        self.assertTrue(keep(quarter, LiveFilter(hide_integer=True), NOW))
        self.assertTrue(keep(half, LiveFilter(hide_integer=True, hide_quarter=True), NOW))
        money = surebet(market="Moneyline", line="")
        self.assertTrue(keep(money, LiveFilter(hide_integer=True, hide_quarter=True), NOW))

    def test_middle_keeps_the_line_filters_off(self):
        whole = surebet(kind="middle", line="2-4", middle=Decimal("1.10"), middle_size=Decimal("2"))
        self.assertTrue(keep(whole, LiveFilter(hide_integer=True), NOW))
        self.assertTrue(keep(whole, LiveFilter(hide_quarter=True), NOW))
        half = surebet(kind="middle", line="2.5-3.5", middle=Decimal("1.10"), middle_size=Decimal("1"))
        self.assertTrue(keep(half, LiveFilter(hide_integer=True, hide_quarter=True), NOW))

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
        self.assertFalse(keep(item, LiveFilter(markets=frozenset({"1x2"})), NOW))
        self.assertTrue(keep(surebet(market="Moneyline", line=""), LiveFilter(markets=frozenset({"1x2"})), NOW))
        # Team totals are not offered on the page, so they never show.
        home = surebet(market="HomeTotal", line="0.5")
        self.assertFalse(keep(home, LiveFilter(), NOW))
        self.assertTrue(keep(surebet(sport="Tennis", period="Set1", market="SetTotal", line="8.5"), LiveFilter(markets=frozenset({"total"})), NOW))

    def test_each_sport_shows_only_its_own_markets_and_periods(self):
        every = LiveFilter()
        self.assertTrue(keep(surebet(market="Moneyline", line=""), every, NOW))
        self.assertTrue(keep(surebet(market="DrawNoBet", line=""), every, NOW))
        self.assertTrue(keep(surebet(period="2H"), every, NOW))
        self.assertFalse(keep(surebet(period="Q1"), every, NOW))
        self.assertFalse(keep(surebet(market="Spread", line="-1.5"), every, NOW))
        ball = dict(sport="Basketball", home="Lakers", away="Celtics")
        self.assertTrue(keep(surebet(period="Q1", **ball), every, NOW))
        self.assertTrue(keep(surebet(period="1H", **ball), every, NOW))
        self.assertFalse(keep(surebet(period="Set1", **ball), every, NOW))
        self.assertFalse(keep(surebet(market="Moneyline", line="", period="Q1", **ball), every, NOW))
        tennis = dict(sport="Tennis", home="A", away="B")
        self.assertTrue(keep(surebet(period="FT", **tennis), every, NOW))
        self.assertTrue(keep(surebet(period="Set2", **tennis), every, NOW))
        self.assertFalse(keep(surebet(period="1H", **tennis), every, NOW))
        self.assertFalse(keep(surebet(market="Moneyline", line="", **tennis), every, NOW))

    def test_cross_market_follows_handicap_and_draw_no_bet(self):
        item = surebet(market="CrossMarket", line="")
        self.assertTrue(keep(item, LiveFilter(markets=frozenset({"draw_no_bet"})), NOW))
        self.assertTrue(keep(item, LiveFilter(markets=frozenset({"european_handicap"})), NOW))
        self.assertFalse(keep(item, LiveFilter(markets=frozenset({"total", "1x2"})), NOW))
        self.assertFalse(keep(surebet(market="CrossMarket", line="", sport="Tennis"), LiveFilter(), NOW))

    def test_enabled_filters_combine_and_an_empty_list_rejects(self):
        soccer = LiveFilter(sports=frozenset({"Soccer"}))
        basketball = LiveFilter(sports=frozenset({"Basketball"}))
        foot = surebet()
        ball = surebet(sport="Basketball", period="1H", home="Lakers", away="Celtics")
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

    def test_handicap_away_leg_shows_the_opposite_line(self):
        item = surebet(
            market="Spread",
            line="1.5",
            legs=(leg("goldbet", "1.90", HOME), leg("pinnacle", "2.10", AWAY)),
        )
        body = snapshot((item,), now=NOW)
        shown = {row["side"]: row["line"] for row in body["surebets"][0]["legs"]}
        self.assertEqual(shown, {HOME: "1.5", AWAY: "-1.5"})
        self.assertEqual(body["surebets"][0]["line"], "1.5")
        self.assertEqual(body["surebets"][0]["legs"][0]["received_at"], NOW.isoformat())

        negative = surebet(
            market="SetSpread",
            line="-1.5",
            legs=(leg("goldbet", "1.90", HOME), leg("pinnacle", "2.10", AWAY)),
        )
        flipped = {row["side"]: row["line"] for row in snapshot((negative,), now=NOW)["surebets"][0]["legs"]}
        self.assertEqual(flipped, {HOME: "-1.5", AWAY: "1.5"})
        games = surebet(
            market="GameSpread",
            line="-1.5",
            legs=(leg("goldbet", "1.90", HOME), leg("pinnacle", "2.10", AWAY)),
        )
        shown_games = {row["side"]: row["line"] for row in snapshot((games,), now=NOW)["surebets"][0]["legs"]}
        self.assertEqual(shown_games, {HOME: "-1.5", AWAY: "1.5"})

        total = {row["side"]: row["line"] for row in snapshot((surebet(),), now=NOW)["surebets"][0]["legs"]}
        self.assertEqual(total, {OVER: "2.5", UNDER: "2.5"})

    def test_european_handicap_away_leg_shows_the_opposite_line(self):
        item = surebet(
            market="EuropeanHandicap",
            line="-1.5",
            legs=(
                leg("goldbet", "1.90", HOME),
                leg("pinnacle", "2.10", DRAW),
                leg("goldbet", "2.20", AWAY),
            ),
        )
        body = snapshot((item,), now=NOW)
        shown = {row["side"]: row["line"] for row in body["surebets"][0]["legs"]}
        self.assertEqual(shown, {HOME: "-1.5", DRAW: "-1.5", AWAY: "1.5"})
        self.assertEqual(body["surebets"][0]["line"], "-1.5")

        positive = surebet(
            market="EuropeanHandicap",
            line="1.5",
            legs=(leg("goldbet", "1.90", HOME), leg("pinnacle", "2.10", AWAY)),
        )
        flipped = {row["side"]: row["line"] for row in snapshot((positive,), now=NOW)["surebets"][0]["legs"]}
        self.assertEqual(flipped, {HOME: "1.5", AWAY: "-1.5"})

        zero = surebet(
            market="EuropeanHandicap",
            line="0",
            legs=(leg("goldbet", "1.90", HOME), leg("pinnacle", "2.10", AWAY)),
        )
        zeroed = {row["side"]: row["line"] for row in snapshot((zero,), now=NOW)["surebets"][0]["legs"]}
        self.assertEqual(zeroed, {HOME: "0", AWAY: "0"})

    def test_middle_payload_shows_its_kind_and_each_leg_line(self):
        middle = surebet(
            kind="middle",
            line="2.5-3.5",
            legs=(leg("goldbet", "2.10", OVER, "2.5"), leg("pinnacle", "2.10", UNDER, "3.5")),
        )
        row = snapshot((middle,), now=NOW)["surebets"][0]
        self.assertEqual(row["kind"], "middle")
        self.assertEqual(row["line"], "2.5-3.5")
        shown = {leg["side"]: leg["line"] for leg in row["legs"]}
        self.assertEqual(shown, {OVER: "2.5", UNDER: "3.5"})
        self.assertEqual(snapshot((surebet(),), now=NOW)["surebets"][0]["kind"], "surebet")

    def test_page_lag_is_paint_time_minus_each_fetch(self):
        gold_at = NOW
        pin_at = NOW + timedelta(milliseconds=400)
        published = NOW + timedelta(milliseconds=1200)
        painted = NOW + timedelta(milliseconds=1500)
        records = latency_records([
            {
                "sport": "Basketball",
                "home": "Kagawa",
                "away": "Tokyo",
                "period": "FT",
                "market": "Spread",
                "line": "16.5",
                "published_at": published.isoformat(),
                "painted_at": painted.isoformat(),
                "legs": [
                    {"book": "goldbet", "odds": "1.770", "received_at": gold_at.isoformat()},
                    {"book": "pinnacle", "odds": "2.090", "received_at": pin_at.isoformat()},
                ],
            }
        ])
        self.assertEqual(len(records), 1)
        row = records[0]
        self.assertEqual(row["goldbet_to_page_ms"], 1500)
        self.assertEqual(row["pinnacle_to_page_ms"], 1100)
        self.assertEqual(row["fetch_skew_ms"], 400)
        self.assertEqual(row["goldbet_to_publish_ms"], 1200)
        self.assertEqual(row["publish_to_page_ms"], 300)
        self.assertEqual(latency_records([{"legs": []}]), [])
        self.assertEqual(latency_records({}), [])


if __name__ == "__main__":
    unittest.main()
