import unittest
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path

from surebet_scanner import markets
from surebet_scanner.match import MatchedEvent
from surebet_scanner.models import (
    AWAY,
    DC_CODES,
    DRAW,
    GoldbetPick,
    HOME,
    OVER,
    Quote,
    TOTAL,
    UNDER,
    Leg,
    Surebet,
)
from surebet_scanner.page_filter import (
    GROUP_PERIODS,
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
        self.assertTrue(keep(surebet(sport="Tennis", period="Set1", market="SetTotal", line="8.5"), LiveFilter(markets=frozenset({"total"})), NOW))

    def test_each_sport_shows_only_its_own_markets_and_periods(self):
        every = LiveFilter()
        self.assertTrue(keep(surebet(market="Moneyline", line=""), every, NOW))
        self.assertTrue(keep(surebet(market="DrawNoBet", line=""), every, NOW))
        self.assertFalse(keep(surebet(period="2H"), every, NOW))
        self.assertFalse(keep(surebet(period="Q1"), every, NOW))
        self.assertFalse(keep(surebet(market="Spread", line="-1.5"), every, NOW))
        ball = dict(sport="Basketball", home="Lakers", away="Celtics")
        self.assertTrue(keep(surebet(period="Q1", **ball), every, NOW))
        self.assertTrue(keep(surebet(period="1H", **ball), every, NOW))
        self.assertFalse(keep(surebet(period="FT", **ball), every, NOW))
        self.assertFalse(keep(surebet(period="Q4", **ball), every, NOW))
        self.assertFalse(keep(surebet(market="Moneyline", line="", period="FT", **ball), every, NOW))
        self.assertFalse(keep(surebet(period="Set1", **ball), every, NOW))
        tennis = dict(sport="Tennis", home="A", away="B")
        self.assertTrue(keep(surebet(period="FT", **tennis), every, NOW))
        self.assertTrue(keep(surebet(market="SetTotal", period="Set2", **tennis), every, NOW))
        self.assertFalse(keep(surebet(market="Moneyline", line="", **tennis), every, NOW))
        self.assertFalse(keep(surebet(market="Moneyline", line="", period="Set1", **tennis), every, NOW))
        self.assertFalse(keep(surebet(period="1H", **tennis), every, NOW))
        # A match total never sits in a set, a set total never at full time.
        self.assertFalse(keep(surebet(market="Total", period="Set2", **tennis), every, NOW))
        self.assertFalse(keep(surebet(market="SetTotal", period="FT", **tennis), every, NOW))

    def test_a_chosen_filter_shows_only_its_markets_and_periods(self):
        ball = dict(sport="Basketball", home="Lakers", away="Celtics")
        items = {
            "soccer_ft_total": surebet(),
            "soccer_1h_total": surebet(period="1H"),
            "soccer_ft_1x2": surebet(market="Moneyline", line=""),
            "soccer_ft_dc": surebet(market="DC-01", line=""),
            "ball_ft_total": surebet(**ball),
            "ball_q2_total": surebet(period="Q2", **ball),
            "ball_ft_ml": surebet(market="Moneyline", line="", **ball),
        }
        cases = [
            (LiveFilter(markets=frozenset({"total"}), periods=frozenset({"FT"})), {"soccer_ft_total"}),
            (LiveFilter(markets=frozenset({"total"}), periods=frozenset({"1H", "Q2"})), {"soccer_1h_total", "ball_q2_total"}),
            (LiveFilter(markets=frozenset({"1x2"})), {"soccer_ft_1x2"}),
            (
                LiveFilter(markets=frozenset({"1x2"}), sports=frozenset({"Basketball"})),
                set(),
            ),
            (LiveFilter(markets=frozenset({"double_chance"})), {"soccer_ft_dc"}),
        ]
        for spec, wanted in cases:
            with self.subTest(markets=sorted(spec.markets), periods=sorted(spec.periods)):
                kept = {name for name, item in items.items() if keep(item, spec, NOW)}
                self.assertEqual(kept, wanted)

    def test_an_unknown_market_is_never_shown(self):
        for market in ("Corners", "HomeTotal", "Spread", "Bookings"):
            with self.subTest(market=market):
                self.assertFalse(keep(surebet(market=market), LiveFilter(), NOW))

    def test_the_page_script_mirrors_the_contract(self):
        page = (Path(__file__).resolve().parents[1] / "surebet_scanner" / "live_page.html").read_text(encoding="utf-8")
        start = page.index("const MARKET_PERIODS = {")
        block = page[start : page.index("\n};", start)]
        named = {
            "SOCCER_PERIODS": ["FT", "1H"],
            "SETS": ["Set1", "Set2", "Set3", "Set4", "Set5"],
            "...SETS": ["Set1", "Set2", "Set3", "Set4", "Set5"],
        }
        script: dict[str, dict[str, frozenset[str]]] = {}
        sport = None
        for raw in block.splitlines()[1:]:
            line = raw.strip().rstrip(",")
            if line.endswith(": {"):
                sport = line[: -len(": {")]
                script[sport] = {}
                continue
            if ":" not in line or sport is None:
                continue
            group, value = (part.strip() for part in line.split(":", 1))
            group = group.strip('"')
            periods: list[str] = []
            for token in value.strip("[]").split(","):
                token = token.strip()
                if not token:
                    continue
                periods.extend(named.get(token, [token.strip('"')]))
            script[sport][group] = frozenset(periods)
        # The page expands DoubleChance into the DC-01..06 codes it shows.
        contract = {
            sport: {market: periods for market, periods in table.items() if market not in DC_CODES}
            for sport, table in markets.CONTRACT.items()
        }
        self.assertEqual(script, contract)

    def test_a_tennis_match_total_and_a_set_total_never_share_a_period(self):
        tennis = dict(sport="Tennis", home="A", away="B")
        totals = LiveFilter(markets=frozenset({"total"}))
        self.assertTrue(keep(surebet(market="Total", period="FT", **tennis), totals, NOW))
        self.assertTrue(keep(surebet(market="SetTotal", period="Set1", **tennis), totals, NOW))
        self.assertFalse(keep(surebet(market="Total", period="Set1", **tennis), totals, NOW))
        self.assertFalse(keep(surebet(market="SetTotal", period="FT", **tennis), totals, NOW))

    def test_group_periods_follow_the_contract(self):
        self.assertNotIn("1x2", GROUP_PERIODS["Basketball"])
        self.assertEqual(GROUP_PERIODS["Basketball"]["total"], frozenset({"1H", "Q1", "Q2", "Q3"}))
        self.assertEqual(GROUP_PERIODS["Tennis"]["total"], frozenset({"FT", "Set1", "Set2", "Set3", "Set4", "Set5"}))
        self.assertNotIn("cross_market", GROUP_PERIODS["Tennis"])
        self.assertEqual(GROUP_PERIODS["Soccer"]["cross_market"], frozenset({"FT", "1H"}))

    def test_cross_market_follows_european_handicap_and_draw_no_bet(self):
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


class TipGateTests(unittest.TestCase):
    """What the client cannot check, the tips endpoint refuses."""

    def test_a_current_tip_passes(self):
        self.assertIsNone(TipGate().reason(gated_tip(), NOW))

    def test_goldbet_must_be_longer_than_same_side_pinnacle(self):
        row = gated_tip()
        matches = (_matched(_pin_quote("2.00")),)
        self.assertIsNone(TipGate().reason(row, NOW, matches))
        short = (_matched(_pin_quote("2.20")),)
        self.assertEqual(TipGate().reason(row, NOW, short), "goldbet_not_longer")
        tied = (_matched(_pin_quote("2.10")),)
        self.assertEqual(TipGate().reason(row, NOW, tied), "goldbet_not_longer")
        self.assertEqual(
            TipGate().reason(row, NOW, (_matched(),)),
            "pinnacle_same_side_missing",
        )
        self.assertIsNone(TipGate(require_goldbet_longer=False).reason(row, NOW, short))

    def test_tips_endpoint_holds_when_goldbet_is_not_longer(self):
        row = gated_tip()
        short = (_matched(_pin_quote("2.20")),)
        payload = tips((row,), [LiveFilter()], NOW, None, TipGate(), short)
        self.assertEqual(payload["surebets"], [])
        longer = (_matched(_pin_quote("1.90")),)
        self.assertEqual(len(tips((row,), [LiveFilter()], NOW, None, TipGate(), longer)["surebets"]), 1)

    def test_a_stale_reference_leg_is_refused(self):
        reason = TipGate().reason(gated_tip(ages=((0.0, "goldbet"), (11.0, "pinnacle"))), NOW)
        self.assertEqual(reason, "pinnacle_stale")

    def test_a_stale_goldbet_leg_is_refused(self):
        # Soft-book prices move fast on site; tips hold back when Goldbet is older than 8s.
        reason = TipGate().reason(gated_tip(ages=((9.0, "goldbet"), (0.0, "pinnacle"))), NOW)
        self.assertEqual(reason, "goldbet_stale")

    def test_a_goldbet_leg_inside_the_soft_limit_is_sent(self):
        self.assertIsNone(TipGate().reason(gated_tip(ages=((8.0, "goldbet"), (0.0, "pinnacle"))), NOW))

    def test_a_stale_reference_on_a_third_book_is_refused_too(self):
        reason = TipGate().reason(gated_tip(ages=((0.0, "goldbet"), (11.0, "bet365"))), NOW)
        self.assertEqual(reason, "pinnacle_stale")

    def test_a_leg_exactly_at_the_limit_is_still_sent(self):
        self.assertIsNone(TipGate().reason(gated_tip(ages=((0.0, "goldbet"), (10.0, "pinnacle"))), NOW))

    def test_a_quiet_socket_refuses_every_tip(self):
        gate = TipGate(ws_max_silence=20.0, silent_seconds=lambda now: 25.0)
        self.assertEqual(gate.reason(gated_tip(), NOW), "pinnacle_silent")

    def test_a_socket_that_never_opened_is_not_a_silence(self):
        gate = TipGate(ws_max_silence=20.0, silent_seconds=lambda now: None)
        self.assertIsNone(gate.reason(gated_tip(), NOW))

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
        self.assertIsNone(gate.reason(stale, NOW))
        empty = GoldbetPick(sel_id="", event_id="e1", discipline_id="d1")
        self.assertEqual(gate.reason(gated_tip(pick=empty), NOW), "goldbet_pick_incomplete")


class GatedTipsTests(unittest.TestCase):
    def test_a_stale_tip_is_held_back(self):
        stale = gated_tip(ages=((0.0, "goldbet"), (11.0, "pinnacle")))
        payload = tips((stale,), [LiveFilter()], NOW, None, TipGate())
        self.assertEqual(payload["surebets"], [])

    def test_a_current_tip_is_sent(self):
        payload = tips((gated_tip(),), [LiveFilter()], NOW, None, TipGate())
        self.assertEqual(len(payload["surebets"]), 1)

    def test_without_a_gate_nothing_changes(self):
        stale = gated_tip(ages=((0.0, "goldbet"), (11.0, "pinnacle")))
        self.assertEqual(len(tips((stale,), [LiveFilter()], NOW)["surebets"]), 1)

    def test_gate_only_skips_the_filter_but_keeps_the_gate(self):
        self.assertEqual(
            len(tips((gated_tip(),), [], NOW, None, TipGate(), gate_only=True)["surebets"]),
            1,
        )
        stale = gated_tip(ages=((0.0, "goldbet"), (11.0, "pinnacle")))
        self.assertEqual(
            tips((stale,), [], NOW, None, TipGate(), gate_only=True)["surebets"], []
        )


class TipStatusTests(unittest.TestCase):
    """The last question the client asks: may this tip still be bet?"""

    def answer(self, odds="2.10", rows=None, gate=None, tip_id="tennis|1"):
        return tip_status(rows or (gated_tip(),), tip_id, odds, NOW, gate if gate is not None else TipGate())

    def test_an_open_fresh_tip_is_valid(self):
        self.assertEqual(self.answer(), {"valid": True, "reason": "open"})

    def test_a_tip_the_engine_closed_is_not_open(self):
        self.assertEqual(self.answer(tip_id="gone")["reason"], "not_open")

    def test_a_stale_reference_closes_the_tip(self):
        stale = gated_tip(ages=((0.0, "goldbet"), (11.0, "pinnacle")))
        self.assertEqual(self.answer(rows=(stale,)), {"valid": False, "reason": "pinnacle_stale"})

    def test_a_moved_goldbet_price_closes_the_tip(self):
        self.assertEqual(self.answer(odds="2.20")["reason"], "goldbet_moved")

    def test_the_price_is_compared_the_way_the_client_compares_it(self):
        for sent in ("2.1", "2.100", "2.104"):
            with self.subTest(sent=sent):
                self.assertTrue(self.answer(odds=sent)["valid"])
        for sent in ("2.11", "2.094"):
            with self.subTest(sent=sent):
                self.assertEqual(self.answer(odds=sent)["reason"], "goldbet_moved")

    def test_a_missing_price_still_answers(self):
        self.assertTrue(self.answer(odds="")["valid"])

    def test_a_broken_price_still_answers(self):
        self.assertTrue(self.answer(odds="soon")["valid"])

    def test_an_incomplete_pick_is_refused_even_with_the_switch_off(self):
        empty = GoldbetPick(sel_id="", event_id="e1", discipline_id="d1")
        gate = TipGate(max_age=None, ws_max_silence=None)
        self.assertEqual(self.answer(rows=(gated_tip(pick=empty),), gate=gate)["reason"], "goldbet_pick_incomplete")


if __name__ == "__main__":
    unittest.main()
