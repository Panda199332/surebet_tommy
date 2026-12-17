import unittest
from datetime import datetime, timedelta, timezone
from decimal import Decimal

from surebet_scanner.match import MatchedEvent
from surebet_scanner.models import (
    AWAY,
    DRAW,
    EUROPEAN_HANDICAP,
    GoldbetPick,
    HOME,
    OVER,
    Quote,
    SPREAD,
    TOTAL,
    UNDER,
    Leg,
    Surebet,
)
from surebet_scanner.page_filter import (
    LiveFilter,
    TipGate,
    fraction_digits,
    keep,
    keep_any,
    parse_filter_specs,
)
from surebet_scanner.web import latency_records, snapshot, tip_status, tips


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
        # Tennis totals are offered on the live page/feeds.
        self.assertTrue(
            keep(
                surebet(sport="Tennis", period="Set1", market="SetTotal", line="8.5"),
                LiveFilter(markets=frozenset({"total"})),
                NOW,
            )
        )

    def test_each_sport_shows_only_its_own_markets_and_periods(self):
        every = LiveFilter()
        self.assertTrue(keep(surebet(market="Moneyline", line=""), every, NOW))
        self.assertTrue(keep(surebet(market="DrawNoBet", line=""), every, NOW))
        self.assertTrue(keep(surebet(period="1H"), every, NOW))
        self.assertFalse(keep(surebet(period="2H"), every, NOW))
        self.assertFalse(keep(surebet(period="Q1"), every, NOW))
        self.assertFalse(keep(surebet(market="Spread", line="-1.5"), every, NOW))
        ball = dict(sport="Basketball", home="Lakers", away="Celtics")
        self.assertTrue(keep(surebet(period="Q1", **ball), every, NOW))
        self.assertTrue(keep(surebet(period="Q2", **ball), every, NOW))
        self.assertTrue(keep(surebet(period="1H", **ball), every, NOW))
        self.assertFalse(keep(surebet(period="Q4", **ball), every, NOW))
        self.assertFalse(keep(surebet(period="2H", **ball), every, NOW))
        self.assertFalse(keep(surebet(period="FT", **ball), every, NOW))
        self.assertFalse(keep(surebet(period="Set1", **ball), every, NOW))
        self.assertFalse(keep(surebet(market="Moneyline", line="", period="Q1", **ball), every, NOW))
        tennis = dict(sport="Tennis", home="A", away="B")
        self.assertTrue(keep(surebet(period="FT", **tennis), every, NOW))
        self.assertTrue(keep(surebet(period="Set2", **tennis), every, NOW))
        self.assertFalse(keep(surebet(period="Q1", **tennis), every, NOW))

    def test_double_chance_and_cross_market_are_always_allowed(self):
        for market in ("DC-01", "DC-03", "DC-05", "CrossMarket"):
            with self.subTest(market=market):
                item = surebet(market=market, line="")
                self.assertTrue(keep(item, LiveFilter(markets=frozenset()), NOW))
                self.assertTrue(keep(item, LiveFilter(markets=frozenset({"total"})), NOW))
        for market in ("DC-02", "DC-04", "DC-06"):
            with self.subTest(market=market):
                self.assertFalse(keep(surebet(market=market, line=""), LiveFilter(), NOW))
        self.assertFalse(
            keep(surebet(market="CrossMarket", line="", sport="Tennis"), LiveFilter(), NOW)
        )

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
        # No enabled filter: every opened surebet is tip-eligible (gate still applies).
        self.assertEqual(
            [item["sport"] for item in tips((foot, ball), [], NOW)["surebets"]],
            ["Soccer", "Basketball"],
        )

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



def gold_leg(age=0.0, book="goldbet", pick=None, side=OVER, odds="2.10"):
    """A leg whose goldbet selection is complete unless the test says otherwise."""
    return Leg(
        book=book,
        side=side,
        odds=Decimal(odds),
        stake=Decimal("0.5"),
        received_at=NOW - timedelta(seconds=age),
        source_event_id="1",
        home="Sinner",
        away="Alcaraz",
        goldbet=GoldbetPick(sel_id="s1", event_id="e1", discipline_id="d1") if pick is None else pick,
    )


def gated_tip(ages=((0.0, "goldbet"), (0.0, "pinnacle")), pick=None):
    legs = tuple(gold_leg(age, book, pick) for age, book in ages)
    return Surebet(
        id="tennis|1",
        sport="Tennis",
        league="ATP",
        home="Sinner",
        away="Alcaraz",
        period="FT",
        market="Total",
        line="22.5",
        legs=legs,
        profit=Decimal("0.05"),
        detected_at=NOW,
        flags=(),
    )


def _pin_quote(odds, side=OVER, line="22.5", market=TOTAL, period="FT"):
    return Quote(
        book="pinnacle",
        sport="Tennis",
        source_event_id="1",
        league="ATP",
        home="Sinner",
        away="Alcaraz",
        period=period,
        market=market,
        line=Decimal(line) if line not in (None, "") else None,
        side=side,
        odds=Decimal(odds),
        score="0-0",
        received_at=NOW,
    )


def _matched(*quotes):
    return MatchedEvent(
        id="tennis",
        sport="Tennis",
        league="ATP",
        home="Sinner",
        away="Alcaraz",
        quotes=list(quotes),
        scores={"goldbet": "0-0", "pinnacle": "0-0"},
    )


def _longer_board():
    """Live board where Goldbet 2.10 beats same-side Pinnacle."""
    return (_matched(_pin_quote("1.90")),)


class TipGateTests(unittest.TestCase):
    """What the client cannot check, the tips endpoint refuses."""

    def test_a_current_tip_passes(self):
        self.assertIsNone(TipGate().reason(gated_tip(), NOW, _longer_board()))

    def test_tennis_total_without_a_live_board_is_refused(self):
        self.assertEqual(TipGate().reason(gated_tip(), NOW), "pinnacle_same_side_missing")
        self.assertEqual(TipGate().reason(gated_tip(), NOW, ()), "pinnacle_same_side_missing")

    def test_tennis_extreme_odds_are_refused(self):
        # Late-match totals often print dead prices like Over 5.88; refuse the tip.
        row = Surebet(
            id="tennis|extreme",
            sport="Tennis",
            league="ATP",
            home="Sinner",
            away="Alcaraz",
            period="FT",
            market="Total",
            line="22.5",
            legs=(
                gold_leg(0.0, "goldbet", odds="5.88"),
                gold_leg(0.0, "pinnacle", odds="1.20", side=UNDER),
            ),
            profit=Decimal("0.05"),
            detected_at=NOW,
            flags=(),
        )
        self.assertEqual(TipGate().reason(row, NOW, _longer_board()), "extreme_odds")
        # Cap at 4.00 inclusive: equal still passes the extreme check.
        ok = Surebet(
            id="tennis|cap",
            sport="Tennis",
            league="ATP",
            home="Sinner",
            away="Alcaraz",
            period="FT",
            market="Total",
            line="22.5",
            legs=(
                gold_leg(0.0, "goldbet", odds="4.00"),
                gold_leg(0.0, "pinnacle", odds="1.30", side=UNDER),
            ),
            profit=Decimal("0.05"),
            detected_at=NOW,
            flags=(),
        )
        board = (_matched(_pin_quote("3.50")),)
        self.assertIsNone(TipGate().reason(ok, NOW, board))
        self.assertIsNone(
            TipGate(extreme_odds_cap=None).reason(row, NOW, _longer_board())
        )

    def test_soccer_extreme_odds_are_not_blocked_by_tennis_cap(self):
        pick = GoldbetPick(sel_id="s1", event_id="e1", discipline_id="d1")
        gold = Leg(
            book="goldbet",
            side=OVER,
            odds=Decimal("5.50"),
            stake=Decimal("0.5"),
            received_at=NOW,
            source_event_id="1",
            home="Juventus",
            away="Milan",
            goldbet=pick,
        )
        pin = Leg(
            book="pinnacle",
            side=UNDER,
            odds=Decimal("1.25"),
            stake=Decimal("0.5"),
            received_at=NOW,
            source_event_id="2",
            home="Juventus",
            away="Milan",
        )
        row = surebet(legs=(gold, pin), profit=Decimal("0.05"), detected_at=NOW)
        self.assertIsNone(TipGate(require_goldbet_longer=False).reason(row, NOW))

    def test_goldbet_must_be_longer_than_same_side_pinnacle(self):
        row = gated_tip()
        # Tennis needs Gold 2.10 >= Pin + 0.12, so Pin 1.98 clears and 2.00 does not.
        matches = (_matched(_pin_quote("1.98")),)
        self.assertIsNone(TipGate().reason(row, NOW, matches))
        thin = (_matched(_pin_quote("2.00")),)
        self.assertEqual(TipGate().reason(row, NOW, thin), "goldbet_not_longer")
        short = (_matched(_pin_quote("2.20")),)
        self.assertEqual(TipGate().reason(row, NOW, short), "goldbet_not_longer")
        tied = (_matched(_pin_quote("2.10")),)
        self.assertEqual(TipGate().reason(row, NOW, tied), "goldbet_not_longer")
        self.assertEqual(
            TipGate().reason(row, NOW, (_matched(),)),
            "pinnacle_same_side_missing",
        )
        self.assertIsNone(TipGate(require_goldbet_longer=False).reason(row, NOW, short))

    def test_tennis_longer_margin_is_twelve_points(self):
        row = gated_tip()
        # Exactly 0.12 clears; 0.11 does not.
        self.assertIsNone(TipGate().reason(row, NOW, (_matched(_pin_quote("1.98")),)))
        self.assertEqual(
            TipGate().reason(row, NOW, (_matched(_pin_quote("1.99")),)),
            "goldbet_not_longer",
        )

    def test_middle_tips_are_allowed(self):
        row = gated_tip()
        # Gold leg keeps its own line so the longer bar can still find same-side Pin.
        legs = tuple(
            Leg(
                book=item.book,
                side=item.side,
                odds=item.odds,
                stake=item.stake,
                received_at=item.received_at,
                source_event_id=item.source_event_id,
                home=item.home,
                away=item.away,
                goldbet=item.goldbet,
                line="22.5",
                market=TOTAL,
                period="FT",
            )
            for item in row.legs
        )
        middle = Surebet(
            id=row.id,
            sport=row.sport,
            league=row.league,
            home=row.home,
            away=row.away,
            period=row.period,
            market=row.market,
            line="22.5-23.5",
            legs=legs,
            profit=row.profit,
            detected_at=row.detected_at,
            flags=(),
            kind="middle",
            middle=Decimal("0.10"),
            middle_size=Decimal("1"),
        )
        board = _longer_board()
        self.assertIsNone(TipGate().reason(middle, NOW, board))
        self.assertEqual(
            TipGate(block_middle=True).reason(middle, NOW, board), "middle_blocked"
        )
        # Empty filter list = gate only (Tennis is no longer a page sport).
        payload = tips((middle,), [], NOW, None, TipGate(), board)
        self.assertEqual(len(payload["surebets"]), 1)
        self.assertEqual(payload["surebets"][0]["kind"], "middle")

    def test_double_chance_and_european_handicap_skip_the_longer_bar(self):
        short = (_matched(_pin_quote("9.00")),)
        for market in ("DC-01", "EuropeanHandicap"):
            with self.subTest(market=market):
                row = Surebet(
                    id="soccer|1",
                    sport="Soccer",
                    league="Serie A",
                    home="Juventus",
                    away="Milan",
                    period="FT",
                    market=market,
                    line="-1" if market == "EuropeanHandicap" else "",
                    legs=(
                        gold_leg(side=HOME, odds="2.00"),
                        Leg(
                            book="pinnacle",
                            side=AWAY if market == "DC-01" else DRAW,
                            odds=Decimal("2.20"),
                            stake=Decimal("0.5"),
                            received_at=NOW,
                            source_event_id="2",
                            home="Juventus",
                            away="Milan",
                        ),
                    ),
                    profit=Decimal("0.05"),
                    detected_at=NOW,
                    flags=(),
                )
                self.assertIsNone(TipGate().reason(row, NOW, short))

    def test_cross_market_eh_surebet_skips_the_longer_bar(self):
        # Goldbet EH has no same-side Pinnacle EH face; longer must not kill the tip.
        empty = (_matched(),)
        short_spread = (
            _matched(
                _pin_quote("1.50", side=HOME, line="-0.5", market=SPREAD),
            ),
        )
        gold = Leg(
            book="goldbet",
            side=AWAY,
            odds=Decimal("3.35"),
            stake=Decimal("0.4"),
            received_at=NOW,
            source_event_id="1",
            home="Chanthaburi",
            away="Pattaya United",
            goldbet=GoldbetPick(sel_id="s1", event_id="e1", discipline_id="d1"),
            line="1",
            market=EUROPEAN_HANDICAP,
            period="FT",
        )
        pin = Leg(
            book="pinnacle",
            side=HOME,
            odds=Decimal("2.43"),
            stake=Decimal("0.6"),
            received_at=NOW,
            source_event_id="2",
            home="Chanthaburi",
            away="Pattaya United",
            line="-0.5",
            market=SPREAD,
            period="FT",
        )
        row = Surebet(
            id="soccer|cross|1",
            sport="Soccer",
            league="Thai L2",
            home="Chanthaburi",
            away="Pattaya United",
            period="FT",
            market="CrossMarket",
            line="",
            legs=(gold, pin),
            profit=Decimal("0.40"),
            detected_at=NOW,
            flags=(),
        )
        self.assertIsNone(TipGate().reason(row, NOW, empty))
        self.assertIsNone(TipGate().reason(row, NOW, short_spread))
        kept = tips((row,), [], NOW, None, TipGate(), empty)["surebets"]
        self.assertEqual(len(kept), 1)
        self.assertEqual(kept[0]["market"], "CrossMarket")

    def test_tennis_total_still_requires_goldbet_longer_than_pinnacle(self):
        row = gated_tip()
        short = (_matched(_pin_quote("2.20")),)
        self.assertEqual(TipGate().reason(row, NOW, short), "goldbet_not_longer")
        longer = (_matched(_pin_quote("1.90")),)
        self.assertIsNone(TipGate().reason(row, NOW, longer))

    def test_tips_endpoint_holds_when_goldbet_is_not_longer(self):
        row = gated_tip()
        short = (_matched(_pin_quote("2.20")),)
        payload = tips((row,), [], NOW, None, TipGate(), short)
        self.assertEqual(payload["surebets"], [])
        longer = (_matched(_pin_quote("1.90")),)
        self.assertEqual(len(tips((row,), [], NOW, None, TipGate(), longer)["surebets"]), 1)

    def test_a_stale_reference_leg_is_refused(self):
        reason = TipGate().reason(
            gated_tip(ages=((0.0, "goldbet"), (11.0, "pinnacle"))), NOW, _longer_board()
        )
        self.assertEqual(reason, "pinnacle_stale")

    def test_a_stale_goldbet_leg_is_refused(self):
        # Tennis soft age is 5s; older Goldbet prices are held as goldbet_stale.
        reason = TipGate().reason(
            gated_tip(ages=((5.1, "goldbet"), (0.0, "pinnacle"))), NOW, _longer_board()
        )
        self.assertEqual(reason, "goldbet_stale")

    def test_a_goldbet_leg_inside_the_soft_limit_is_sent(self):
        self.assertIsNone(
            TipGate().reason(
                gated_tip(ages=((5.0, "goldbet"), (0.0, "pinnacle"))), NOW, _longer_board()
            )
        )

    def test_dual_leg_freshness_both_must_pass(self):
        # Either soft or reference aging out alone kills the tip before longer runs.
        soft = gated_tip(ages=((5.1, "goldbet"), (0.0, "pinnacle")))
        ref = gated_tip(ages=((0.0, "goldbet"), (11.0, "pinnacle")))
        self.assertEqual(TipGate().reason(soft, NOW, _longer_board()), "goldbet_stale")
        self.assertEqual(TipGate().reason(ref, NOW, _longer_board()), "pinnacle_stale")

    def test_a_stale_reference_on_a_third_book_is_refused_too(self):
        reason = TipGate().reason(
            gated_tip(ages=((0.0, "goldbet"), (11.0, "bet365"))), NOW, _longer_board()
        )
        self.assertEqual(reason, "pinnacle_stale")

    def test_a_leg_exactly_at_the_limit_is_still_sent(self):
        self.assertIsNone(
            TipGate().reason(
                gated_tip(ages=((0.0, "goldbet"), (10.0, "pinnacle"))), NOW, _longer_board()
            )
        )

    def test_a_quiet_socket_refuses_every_tip(self):
        gate = TipGate(ws_max_silence=20.0, silent_seconds=lambda now: 25.0)
        self.assertEqual(gate.reason(gated_tip(), NOW, _longer_board()), "pinnacle_silent")

    def test_a_socket_that_never_opened_is_not_a_silence(self):
        gate = TipGate(ws_max_silence=20.0, silent_seconds=lambda now: None)
        self.assertIsNone(gate.reason(gated_tip(), NOW, _longer_board()))

    def test_an_incomplete_goldbet_pick_is_refused(self):
        empty = GoldbetPick(sel_id="", event_id="e1", discipline_id="d1")
        self.assertEqual(TipGate().reason(gated_tip(pick=empty), NOW), "goldbet_pick_incomplete")
        no_event = GoldbetPick(sel_id="s1", event_id="", discipline_id="d1")
        self.assertEqual(TipGate().reason(gated_tip(pick=no_event), NOW), "goldbet_pick_incomplete")

    def test_a_tip_without_a_goldbet_selection_is_refused(self):
        row = gated_tip(ages=((0.0, "pinnacle"), (0.0, "bet365")))
        self.assertEqual(TipGate().reason(row, NOW), "goldbet_pick_incomplete")

    def test_the_switch_turns_only_the_reference_checks_off(self):
        gate = TipGate(max_age=None, ws_max_silence=None, silent_seconds=lambda now: 25.0)
        stale = gated_tip(ages=((0.0, "goldbet"), (9.0, "pinnacle")))
        self.assertIsNone(gate.reason(stale, NOW, _longer_board()))
        empty = GoldbetPick(sel_id="", event_id="e1", discipline_id="d1")
        self.assertEqual(gate.reason(gated_tip(pick=empty), NOW), "goldbet_pick_incomplete")


class GatedTipsTests(unittest.TestCase):
    def test_a_stale_tip_is_held_back(self):
        stale = gated_tip(ages=((0.0, "goldbet"), (11.0, "pinnacle")))
        payload = tips((stale,), [], NOW, None, TipGate(), _longer_board())
        self.assertEqual(payload["surebets"], [])

    def test_a_current_tip_is_sent(self):
        payload = tips((gated_tip(),), [], NOW, None, TipGate(), _longer_board())
        self.assertEqual(len(payload["surebets"]), 1)

    def test_without_a_gate_nothing_changes(self):
        stale = gated_tip(ages=((0.0, "goldbet"), (11.0, "pinnacle")))
        self.assertEqual(len(tips((stale,), [], NOW)["surebets"]), 1)

    def test_gate_only_skips_the_filter_but_keeps_the_gate(self):
        self.assertEqual(
            len(
                tips(
                    (gated_tip(),), [], NOW, None, TipGate(), _longer_board(), gate_only=True
                )["surebets"]
            ),
            1,
        )
        stale = gated_tip(ages=((0.0, "goldbet"), (11.0, "pinnacle")))
        self.assertEqual(
            tips((stale,), [], NOW, None, TipGate(), _longer_board(), gate_only=True)["surebets"],
            [],
        )


class TipStatusTests(unittest.TestCase):
    """The last question the client asks: may this tip still be bet?"""

    def answer(self, odds="2.10", rows=None, gate=None, tip_id="tennis|1", matches=None):
        return tip_status(
            rows or (gated_tip(),),
            tip_id,
            odds,
            NOW,
            gate if gate is not None else TipGate(),
            matches,
        )

    def test_an_open_fresh_tip_is_valid(self):
        status = self.answer(matches=_longer_board())
        self.assertTrue(status["valid"])
        self.assertEqual(status["reason"], "open")

    def test_bet_time_without_a_live_board_refuses_tennis(self):
        self.assertEqual(
            self.answer(),
            {"valid": False, "reason": "pinnacle_same_side_missing"},
        )

    def test_a_tip_the_engine_closed_is_not_open(self):
        self.assertEqual(self.answer(tip_id="gone")["reason"], "not_open")

    def test_a_stale_reference_closes_the_tip(self):
        stale = gated_tip(ages=((0.0, "goldbet"), (11.0, "pinnacle")))
        status = self.answer(rows=(stale,), matches=_longer_board())
        self.assertFalse(status["valid"])
        self.assertEqual(status["reason"], "pinnacle_stale")

    def test_a_moved_goldbet_price_closes_the_tip(self):
        self.assertEqual(
            self.answer(odds="2.20", matches=_longer_board())["reason"], "goldbet_moved"
        )

    def test_the_price_is_compared_the_way_the_client_compares_it(self):
        for sent in ("2.1", "2.100", "2.104"):
            with self.subTest(sent=sent):
                self.assertTrue(self.answer(odds=sent, matches=_longer_board())["valid"])
        for sent in ("2.11", "2.094"):
            with self.subTest(sent=sent):
                self.assertEqual(
                    self.answer(odds=sent, matches=_longer_board())["reason"], "goldbet_moved"
                )

    def test_a_missing_price_still_answers(self):
        self.assertTrue(self.answer(odds="", matches=_longer_board())["valid"])

    def test_a_broken_price_still_answers(self):
        self.assertTrue(self.answer(odds="soon", matches=_longer_board())["valid"])

    def test_an_incomplete_pick_is_refused_even_with_the_switch_off(self):
        empty = GoldbetPick(sel_id="", event_id="e1", discipline_id="d1")
        gate = TipGate(max_age=None, ws_max_silence=None)
        self.assertEqual(
            self.answer(rows=(gated_tip(pick=empty),), gate=gate)["reason"],
            "goldbet_pick_incomplete",
        )

    def test_bet_time_rechecks_tennis_longer_against_current_pinnacle(self):
        # Tip opened when Goldbet was longer; at click Pin has caught up → refuse.
        row = gated_tip()
        short = (_matched(_pin_quote("2.20")),)
        status = self.answer(rows=(row,), matches=short)
        self.assertEqual(status["valid"], False)
        self.assertEqual(status["reason"], "goldbet_not_longer")
        longer = (_matched(_pin_quote("1.90")),)
        ok = self.answer(rows=(row,), matches=longer)
        self.assertEqual(ok["valid"], True)
        self.assertEqual(ok["reason"], "open")

    def test_bet_time_rechecks_stale_goldbet_before_click(self):
        stale = gated_tip(ages=((9.0, "goldbet"), (0.0, "pinnacle")))
        status = self.answer(rows=(stale,), matches=(_matched(_pin_quote("1.90")),))
        self.assertEqual(status["valid"], False)
        self.assertEqual(status["reason"], "goldbet_stale")

    def test_bet_time_refuses_extreme_tennis_odds(self):
        row = Surebet(
            id="tennis|extreme|bet",
            sport="Tennis",
            league="ATP",
            home="Sinner",
            away="Alcaraz",
            period="FT",
            market="Total",
            line="22.5",
            legs=(
                gold_leg(0.0, "goldbet", odds="5.88"),
                gold_leg(0.0, "pinnacle", odds="1.20", side=UNDER),
            ),
            profit=Decimal("0.05"),
            detected_at=NOW,
            flags=(),
        )
        status = tip_status((row,), row.id, "5.88", NOW, TipGate(), _longer_board())
        self.assertEqual(status["valid"], False)
        self.assertEqual(status["reason"], "extreme_odds")

    def test_cross_market_still_valid_at_bet_time_without_same_side_pin(self):
        gold = Leg(
            book="goldbet",
            side=AWAY,
            odds=Decimal("3.35"),
            stake=Decimal("0.4"),
            received_at=NOW,
            source_event_id="1",
            home="A",
            away="B",
            goldbet=GoldbetPick(sel_id="s1", event_id="e1", discipline_id="d1"),
            line="1",
            market=EUROPEAN_HANDICAP,
            period="FT",
        )
        pin = Leg(
            book="pinnacle",
            side=HOME,
            odds=Decimal("2.43"),
            stake=Decimal("0.6"),
            received_at=NOW,
            source_event_id="2",
            home="A",
            away="B",
            line="-0.5",
            market=SPREAD,
            period="FT",
        )
        row = Surebet(
            id="soccer|cross|bet",
            sport="Soccer",
            league="L",
            home="A",
            away="B",
            period="FT",
            market="CrossMarket",
            line="",
            legs=(gold, pin),
            profit=Decimal("0.40"),
            detected_at=NOW,
            flags=(),
        )
        status = tip_status((row,), row.id, "3.35", NOW, TipGate(), (_matched(),))
        self.assertEqual(status["valid"], True)
        self.assertEqual(status["reason"], "open")


if __name__ == "__main__":
    unittest.main()
