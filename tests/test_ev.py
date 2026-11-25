"""Shadow-mode EV validation: Pinnacle probabilities against the goldbet price."""

import unittest
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from decimal import Decimal

from surebet_scanner.config import Settings
from surebet_scanner.value_engine import ValueEngine
from surebet_scanner.ev import (
    INTEGER_CONDITIONAL,
    UNAVAILABLE,
    EvResult,
    annotate,
    calculate,
    expected_value,
    line_kind,
    no_vig_probabilities,
    no_vig_probability,
    refresh_ev,
)
from surebet_scanner.match import MatchedEvent
from surebet_scanner.models import (
    AWAY,
    DRAW,
    DRAW_NO_BET,
    EUROPEAN_HANDICAP,
    HOME,
    MONEYLINE,
    ODDS_QUANT,
    OVER,
    SET_TOTAL,
    TOTAL,
    UNDER,
    CycleResult,
    GoldbetPick,
    Leg,
    Quote,
    Surebet,
)
from surebet_scanner.page_filter import LiveFilter
from surebet_scanner.web import tip_status, tips

NOW = datetime(2026, 11, 12, 12, 0, tzinfo=timezone.utc)
EVENT_ID = "Soccer|goldbet:1|pinnacle:2"


def q(book, side, odds, line="2.5", period="FT", market=TOTAL, source="1", at=NOW):
    return Quote(
        book=book,
        sport="Soccer",
        source_event_id=source,
        league="Serie A",
        home="Inter",
        away="Milan",
        period=period,
        market=market,
        line=Decimal(line) if line is not None else None,
        side=side,
        odds=Decimal(odds).quantize(ODDS_QUANT),
        score="0-0",
        received_at=at,
    )


def event(quotes, event_id=EVENT_ID):
    return MatchedEvent(
        id=event_id,
        sport="Soccer",
        league="Serie A",
        home="Inter",
        away="Milan",
        quotes=list(quotes),
        scores={"goldbet": "0-0", "pinnacle": "0-0"},
    )


def item_for(
    matched,
    *,
    side=OVER,
    line="2.5",
    market=TOTAL,
    kind="surebet",
    goldbet_odds="2.10",
    period="FT",
    display_line=None,
    item_id=None,
    pick=None,
):
    gold_line = line if kind == "middle" else None
    gold = Leg(
        book="goldbet",
        side=side,
        odds=Decimal(goldbet_odds),
        stake=Decimal("0.5"),
        received_at=NOW,
        source_event_id="1",
        home="Inter",
        away="Milan",
        goldbet=pick,
        line=gold_line,
        market=market if kind == "middle" else None,
        period=period if kind == "middle" else None,
    )
    shown = display_line if display_line is not None else line
    return Surebet(
        id=item_id or f"{matched.id}|{period}|{market}|{shown}",
        sport=matched.sport,
        league=matched.league,
        home=matched.home,
        away=matched.away,
        period=period,
        market=market,
        line=shown,
        legs=(gold,),
        profit=Decimal("0.01"),
        detected_at=NOW,
        flags=(),
        kind=kind,
    )


class NoVigTests(unittest.TestCase):
    def test_probabilities_are_normalized_to_one(self):
        p_over, p_under = no_vig_probability(Decimal("1.80"), Decimal("2.10"))
        self.assertAlmostEqual(float(p_over), 0.538461538, places=9)
        self.assertAlmostEqual(float(p_under), 0.461538462, places=9)
        self.assertAlmostEqual(float(p_over + p_under), 1.0, places=12)

    def test_even_prices_split_evenly(self):
        p_over, p_under = no_vig_probability(Decimal("2.00"), Decimal("2.00"))
        self.assertEqual(p_over, Decimal("0.5"))
        self.assertEqual(p_under, Decimal("0.5"))

    def test_a_price_at_or_below_one_cannot_be_read(self):
        self.assertIsNone(no_vig_probability(Decimal("1.00"), Decimal("2.00")))
        self.assertIsNone(no_vig_probability(None, Decimal("2.00")))


class EvTests(unittest.TestCase):
    def setUp(self):
        self.matched = event(
            [
                q("goldbet", OVER, "2.10"),
                q("pinnacle", OVER, "1.80", source="2"),
                q("pinnacle", UNDER, "2.10", source="2"),
            ]
        )

    def test_positive_ev_follows_the_no_vig_probability(self):
        result = calculate(item_for(self.matched), self.matched, NOW)
        p_over, _ = no_vig_probability(Decimal("1.80"), Decimal("2.10"))
        self.assertEqual(result.status, "ok")
        self.assertEqual(result.ev_basis, "unconditional")
        self.assertEqual(result.reference_side, OVER)
        self.assertEqual(result.reference_probability, p_over)
        self.assertAlmostEqual(
            float(result.ev_percent), float((p_over * Decimal("2.10") - 1) * 100), places=9
        )
        self.assertGreater(result.ev_percent, 0)

    def test_negative_ev_is_reported_not_hidden(self):
        matched = event(
            [
                q("goldbet", OVER, "1.70"),
                q("pinnacle", OVER, "1.80", source="2"),
                q("pinnacle", UNDER, "2.10", source="2"),
            ]
        )
        result = calculate(item_for(matched, goldbet_odds="1.70"), matched, NOW)
        self.assertEqual(result.status, "ok")
        self.assertLess(result.ev_percent, 0)

    def test_exact_line_is_used_when_other_lines_exist(self):
        matched = event(
            [
                q("goldbet", OVER, "2.10", line="2.5"),
                q("pinnacle", OVER, "1.80", line="2.5", source="2"),
                q("pinnacle", UNDER, "2.10", line="2.5", source="2"),
                q("pinnacle", OVER, "2.50", line="3.5", source="2"),
                q("pinnacle", UNDER, "1.60", line="3.5", source="2"),
            ]
        )
        result = calculate(item_for(matched, line="2.5"), matched, NOW)
        self.assertEqual(result.pinnacle_over_odds, Decimal("1.800"))
        self.assertEqual(result.pinnacle_under_odds, Decimal("2.100"))

    def test_event_period_market_and_line_mismatches_are_refused(self):
        wrong_event = calculate(
            item_for(self.matched, item_id="Soccer|other|FT|Total|2.5"),
            self.matched,
            NOW,
        )
        self.assertEqual(wrong_event.status, UNAVAILABLE)
        self.assertEqual(wrong_event.reason, "event_mismatch")

        wrong_period = event(
            [
                q("goldbet", OVER, "2.10", period="FT"),
                q("pinnacle", OVER, "1.80", period="1H", source="2"),
                q("pinnacle", UNDER, "2.10", period="1H", source="2"),
            ]
        )
        period = calculate(item_for(wrong_period, period="FT"), wrong_period, NOW)
        self.assertEqual(period.reason, "period_mismatch")

        wrong_market = event(
            [
                q("goldbet", OVER, "2.10", market=TOTAL),
                q("pinnacle", OVER, "1.80", market=SET_TOTAL, source="2"),
                q("pinnacle", UNDER, "2.10", market=SET_TOTAL, source="2"),
            ]
        )
        market = calculate(item_for(wrong_market), wrong_market, NOW)
        self.assertEqual(market.reason, "market_mismatch")

        wrong_line = event(
            [
                q("goldbet", OVER, "2.10", line="2.5"),
                q("pinnacle", OVER, "1.80", line="3.5", source="2"),
                q("pinnacle", UNDER, "2.10", line="3.5", source="2"),
            ]
        )
        line = calculate(item_for(wrong_line, line="2.5"), wrong_line, NOW)
        self.assertEqual(line.reason, "line_mismatch")

    def test_stale_and_missing_odds_are_unavailable(self):
        old = NOW - timedelta(seconds=20)
        stale = event(
            [
                q("goldbet", OVER, "2.10", at=old),
                q("pinnacle", OVER, "1.80", source="2", at=old),
                q("pinnacle", UNDER, "2.10", source="2", at=old),
            ]
        )
        self.assertEqual(
            calculate(item_for(stale), stale, NOW, timedelta(seconds=10)).reason,
            "goldbet_stale",
        )

        stale_reference = event(
            [
                q("goldbet", OVER, "2.10"),
                q("pinnacle", OVER, "1.80", source="2", at=old),
                q("pinnacle", UNDER, "2.10", source="2", at=old),
            ]
        )
        self.assertEqual(
            calculate(
                item_for(stale_reference), stale_reference, NOW, timedelta(seconds=10)
            ).reason,
            "pinnacle_stale",
        )

        missing_over = event(
            [
                q("goldbet", OVER, "2.10"),
                q("pinnacle", UNDER, "2.10", source="2"),
            ]
        )
        self.assertEqual(
            calculate(item_for(missing_over), missing_over, NOW).reason,
            "missing_pinnacle_over",
        )

        no_reference = event([q("goldbet", OVER, "2.10")])
        result = calculate(item_for(no_reference), no_reference, NOW)
        self.assertEqual(result.reason, "pinnacle_missing")
        self.assertIsNone(result.ev_percent)


class PushAndQuarterTests(unittest.TestCase):
    def test_integer_line_reports_only_the_conditional_ev(self):
        matched = event(
            [
                q("goldbet", OVER, "2.10", line="2"),
                q("pinnacle", OVER, "1.90", line="2", source="2"),
                q("pinnacle", UNDER, "1.90", line="2", source="2"),
            ]
        )
        result = calculate(item_for(matched, line="2"), matched, NOW)
        self.assertEqual(result.status, INTEGER_CONDITIONAL)
        self.assertEqual(result.reason, "push_probability_unavailable")
        self.assertEqual(result.ev_basis, "conditional_no_push")
        self.assertIsNone(result.push_probability)
        self.assertEqual(result.ev_percent, Decimal("5.00"))

    def test_integer_line_uses_a_supplied_push_probability(self):
        matched = event(
            [
                q("goldbet", OVER, "2.10", line="2"),
                q("pinnacle", OVER, "1.90", line="2", source="2"),
                q("pinnacle", UNDER, "1.90", line="2", source="2"),
            ]
        )
        result = calculate(
            item_for(matched, line="2"), matched, NOW, push_probability=Decimal("0.10")
        )
        self.assertEqual(result.status, "ok")
        self.assertEqual(result.ev_basis, "unconditional")
        self.assertEqual(result.push_probability, Decimal("0.10"))
        self.assertEqual(result.ev_percent, Decimal("4.50"))

    def test_expected_value_switches_basis_when_push_is_known(self):
        conditional = expected_value(Decimal("0.5"), Decimal("2.10"))
        self.assertEqual(conditional, (Decimal("0.05"), "conditional_no_push"))
        unconditional = expected_value(
            Decimal("0.5"), Decimal("2.10"), Decimal("0.10")
        )
        self.assertEqual(unconditional, (Decimal("0.045"), "unconditional"))

    def test_quarter_line_is_rejected_until_split_settlement_exists(self):
        matched = event(
            [
                q("goldbet", OVER, "2.10", line="2.25"),
                q("pinnacle", OVER, "1.80", line="2.25", source="2"),
                q("pinnacle", UNDER, "2.10", line="2.25", source="2"),
            ]
        )
        result = calculate(item_for(matched, line="2.25"), matched, NOW)
        self.assertEqual(result.status, UNAVAILABLE)
        self.assertEqual(result.reason, "quarter_line_unsupported")
        self.assertIsNone(result.ev_percent)

    def test_line_kinds(self):
        self.assertEqual(line_kind(Decimal("2")), "integer")
        self.assertEqual(line_kind(Decimal("2.5")), "half")
        self.assertEqual(line_kind(Decimal("2.25")), "quarter")


class MiddleReferenceTests(unittest.TestCase):
    def test_the_goldbet_middle_leg_uses_its_own_line(self):
        matched = event(
            [
                q("goldbet", OVER, "2.10", line="2.5"),
                q("pinnacle", OVER, "1.80", line="2.5", source="2"),
                q("pinnacle", UNDER, "2.10", line="2.5", source="2"),
                q("pinnacle", OVER, "2.60", line="3.5", source="2"),
                q("pinnacle", UNDER, "1.55", line="3.5", source="2"),
            ]
        )
        middle = item_for(
            matched,
            kind="middle",
            line="2.5",
            display_line="2.5-3.5",
        )
        result = calculate(middle, matched, NOW)
        self.assertEqual(result.status, "ok")
        self.assertEqual(result.line, "2.5")
        self.assertEqual(result.pinnacle_over_odds, Decimal("1.800"))
        self.assertEqual(result.pinnacle_under_odds, Decimal("2.100"))
        self.assertNotEqual(result.pinnacle_over_odds, Decimal("2.600"))

    def test_an_under_middle_leg_reads_the_under_line(self):
        matched = event(
            [
                q("goldbet", UNDER, "2.20", line="3.5"),
                q("pinnacle", OVER, "2.60", line="3.5", source="2"),
                q("pinnacle", UNDER, "1.55", line="3.5", source="2"),
            ]
        )
        middle = item_for(
            matched,
            kind="middle",
            side=UNDER,
            line="3.5",
            goldbet_odds="2.20",
            display_line="2.5-3.5",
        )
        result = calculate(middle, matched, NOW)
        self.assertEqual(result.line, "3.5")
        self.assertEqual(result.reference_side, UNDER)
        self.assertEqual(result.pinnacle_under_odds, Decimal("1.550"))
        _, p_under = no_vig_probability(Decimal("2.60"), Decimal("1.55"))
        self.assertEqual(result.reference_probability, p_under)


class SignalIntegrationTests(unittest.TestCase):
    def test_annotate_attaches_ev_without_changing_the_signal(self):
        matched = event(
            [
                q("goldbet", OVER, "2.10"),
                q("pinnacle", OVER, "1.80", source="2"),
                q("pinnacle", UNDER, "2.10", source="2"),
            ]
        )
        result = ValueEngine(Settings()).update([matched], NOW)
        self.assertEqual(len(result.opened), 1)
        annotated = annotate(result, [matched], NOW)
        self.assertEqual([row.id for row in annotated.opened], [row.id for row in result.opened])
        self.assertIsNotNone(annotated.opened[0].ev)
        self.assertEqual(annotated.opened[0].ev.status, "ok")
        self.assertGreater(annotated.opened[0].ev.ev_percent, 0)

    def test_unsupported_markets_are_marked_unavailable_instead_of_guessed(self):
        matched = event([q("goldbet", "Home", "2.10", market="Spread", line="1.5")])
        item = item_for(matched, market="Spread", side="Home", line="1.5")
        result = calculate(item, matched, NOW)
        self.assertEqual(result.status, UNAVAILABLE)
        self.assertEqual(result.reason, "market_not_supported")

        moneyline = event([q("goldbet", HOME, "2.10", market=MONEYLINE, line=None)])
        incomplete = calculate(
            item_for(moneyline, market=MONEYLINE, side=HOME, line=None),
            moneyline,
            NOW,
        )
        self.assertEqual(incomplete.status, UNAVAILABLE)
        self.assertEqual(incomplete.reason, "pinnacle_missing")


class ApiTests(unittest.TestCase):
    def setUp(self):
        self.matched = event(
            [
                q("goldbet", OVER, "2.10"),
                q("pinnacle", OVER, "1.80", source="2"),
                q("pinnacle", UNDER, "2.10", source="2"),
            ]
        )
        pick = GoldbetPick(sel_id="s1", event_id="e1", discipline_id="d1")
        self.item = item_for(self.matched, pick=pick)
        self.specs = [LiveFilter(sports=frozenset({"Soccer"}))]

    def test_tips_keeps_every_existing_field_and_adds_ev_when_it_can(self):
        plain = tips((self.item,), self.specs, NOW)
        row = plain["surebets"][0]
        for key in (
            "id",
            "sport",
            "league",
            "home",
            "away",
            "period",
            "market",
            "line",
            "profit",
            "detected_at",
            "kind",
            "middle",
            "middle_size",
            "structure",
            "legs",
        ):
            self.assertIn(key, row)
        self.assertNotIn("ev", row)

        with_ev = tips((self.item,), self.specs, NOW, matches=(self.matched,))
        ev = with_ev["surebets"][0]["ev"]
        self.assertEqual(ev["status"], "ok")
        self.assertEqual(ev["goldbet_odds"], "2.100")
        self.assertEqual(ev["pinnacle_over_odds"], "1.800")
        self.assertEqual(ev["pinnacle_under_odds"], "2.100")
        self.assertIsNotNone(ev["reference_probability"])
        self.assertIsNotNone(ev["ev_percent"])
        self.assertIsNotNone(ev["calculated_at"])

    def test_tip_recalculates_ev_and_stays_backward_compatible(self):
        plain = tip_status((self.item,), self.item.id, "2.10", NOW)
        self.assertEqual(plain, {"valid": True, "reason": "open"})

        current = tip_status(
            (self.item,), self.item.id, "2.10", NOW, matches=(self.matched,)
        )
        self.assertTrue(current["valid"])
        self.assertEqual(current["reason"], "open")
        self.assertEqual(current["ev"]["status"], "ok")
        self.assertEqual(current["ev"]["goldbet_odds"], "2.100")

    def test_unavailable_ev_reports_its_reason(self):
        matched = event([q("goldbet", OVER, "2.10")])
        item = item_for(matched)
        payload = tips((item,), self.specs, NOW, matches=(matched,))
        ev = payload["surebets"][0]["ev"]
        self.assertEqual(ev["status"], UNAVAILABLE)
        self.assertEqual(ev["reason"], "pinnacle_missing")
        self.assertIsNone(ev["ev_percent"])


class PinnacleSynchronizationTests(unittest.TestCase):
    def test_over_and_under_within_three_seconds_are_accepted(self):
        matched = event(
            [
                q("goldbet", OVER, "2.10"),
                q("pinnacle", OVER, "1.80", source="2"),
                q("pinnacle", UNDER, "2.10", source="2", at=NOW - timedelta(seconds=2)),
            ]
        )
        result = calculate(item_for(matched), matched, NOW)
        self.assertEqual(result.status, "ok")
        self.assertEqual(result.ev_basis, "unconditional")

    def test_over_and_under_apart_more_than_three_seconds_are_unavailable(self):
        matched = event(
            [
                q("goldbet", OVER, "2.10"),
                q("pinnacle", OVER, "1.80", source="2"),
                q("pinnacle", UNDER, "2.10", source="2", at=NOW - timedelta(seconds=4)),
            ]
        )
        result = calculate(item_for(matched), matched, NOW)
        self.assertEqual(result.status, UNAVAILABLE)
        self.assertEqual(result.reason, "pinnacle_quote_time_mismatch")
        self.assertIsNone(result.ev_percent)
        self.assertEqual(result.pinnacle_over_odds, Decimal("1.800"))
        self.assertEqual(result.pinnacle_under_odds, Decimal("2.100"))

    def test_three_seconds_exactly_is_still_accepted(self):
        matched = event(
            [
                q("goldbet", OVER, "2.10"),
                q("pinnacle", OVER, "1.80", source="2"),
                q("pinnacle", UNDER, "2.10", source="2", at=NOW - timedelta(seconds=3)),
            ]
        )
        result = calculate(item_for(matched), matched, NOW)
        self.assertEqual(result.status, "ok")


class MissingEventTests(unittest.TestCase):
    def setUp(self):
        self.matched = event(
            [
                q("goldbet", OVER, "2.10"),
                q("pinnacle", OVER, "1.80", source="2"),
                q("pinnacle", UNDER, "2.10", source="2"),
            ]
        )
        self.item = item_for(self.matched)
        self.specs = [LiveFilter(sports=frozenset({"Soccer"}))]
        self.old_ev = EvResult(
            status="ok",
            reason=None,
            calculated_at=NOW - timedelta(minutes=5),
            goldbet_odds=Decimal("2.100"),
            pinnacle_over_odds=Decimal("1.800"),
            pinnacle_under_odds=Decimal("2.100"),
            reference_side=OVER,
            reference_probability=Decimal("0.5"),
            ev_percent=Decimal("5.00"),
            line="2.5",
            line_kind="half",
            ev_basis="unconditional",
            push_probability=Decimal(0),
        )

    def test_refresh_reports_the_missing_event(self):
        result = refresh_ev(self.item, (), NOW)
        self.assertEqual(result.status, UNAVAILABLE)
        self.assertEqual(result.reason, "matched_event_unavailable")

    def test_annotate_replaces_an_old_ev_with_unavailable(self):
        old = replace(self.item, ev=self.old_ev)
        cycle = CycleResult(opened=(old,), closed=(), compared=1, compares=(old,))
        annotated = annotate(cycle, (), NOW)
        for row in annotated.opened + annotated.compares:
            self.assertEqual(row.ev.status, UNAVAILABLE)
            self.assertEqual(row.ev.reason, "matched_event_unavailable")
            self.assertIsNone(row.ev.ev_percent)

    def test_tips_does_not_present_the_old_ev_as_current(self):
        old = replace(self.item, ev=self.old_ev)
        payload = tips((old,), self.specs, NOW, matches=())
        ev = payload["surebets"][0]["ev"]
        self.assertEqual(ev["status"], UNAVAILABLE)
        self.assertEqual(ev["reason"], "matched_event_unavailable")
        self.assertIsNone(ev["ev_percent"])
        self.assertEqual(ev["calculated_at"], NOW.isoformat())

    def test_tip_status_keeps_its_answer_and_drops_the_old_ev(self):
        old = replace(self.item, ev=self.old_ev)
        response = tip_status(
            (old,), old.id, "2.10", NOW, matches=()
        )
        self.assertTrue(response["valid"])
        self.assertEqual(response["reason"], "open")
        self.assertEqual(response["ev"]["status"], UNAVAILABLE)
        self.assertEqual(response["ev"]["reason"], "matched_event_unavailable")
        self.assertIsNone(response["ev"]["ev_percent"])


class RecalculationTests(unittest.TestCase):
    def test_ev_is_recalculated_from_the_current_odds(self):
        first_event = event(
            [
                q("goldbet", OVER, "2.10"),
                q("pinnacle", OVER, "1.80", source="2"),
                q("pinnacle", UNDER, "2.10", source="2"),
            ]
        )
        item = item_for(first_event)
        first = refresh_ev(item, (first_event,), NOW)
        self.assertEqual(first.status, "ok")
        self.assertEqual(first.goldbet_odds, Decimal("2.100"))

        later = NOW + timedelta(seconds=1)
        second_event = event(
            [
                q("goldbet", OVER, "2.20", at=later),
                q("pinnacle", OVER, "1.90", source="2", at=later),
                q("pinnacle", UNDER, "2.00", source="2", at=later),
            ]
        )
        second = refresh_ev(item, (second_event,), later)
        self.assertEqual(second.status, "ok")
        self.assertEqual(second.calculated_at, later)
        self.assertEqual(second.goldbet_odds, Decimal("2.200"))
        self.assertEqual(second.pinnacle_over_odds, Decimal("1.900"))
        self.assertNotEqual(second.ev_percent, first.ev_percent)


class ShadowModeTests(unittest.TestCase):
    def test_negative_ev_does_not_remove_an_existing_signal(self):
        matched = event(
            [
                q("goldbet", OVER, "1.60"),
                q("pinnacle", OVER, "2.50", source="2"),
                q("pinnacle", UNDER, "3.00", source="2"),
            ]
        )
        # Annotate never drops an already-opened tip, even when EV is negative.
        item = item_for(matched, goldbet_odds="1.60")
        result = CycleResult((item,), (), 1, ())
        self.assertEqual(len(result.opened), 1)
        annotated = annotate(result, [matched], NOW)
        self.assertEqual(len(annotated.opened), 1)
        self.assertEqual([row.id for row in annotated.opened], [row.id for row in result.opened])
        self.assertLess(annotated.opened[0].ev.ev_percent, 0)

        payload = tips(
            annotated.opened,
            [LiveFilter(sports=frozenset({"Soccer"}))],
            NOW,
            matches=(matched,),
        )
        self.assertEqual(len(payload["surebets"]), 1)
        self.assertEqual(payload["surebets"][0]["id"], annotated.opened[0].id)
        self.assertLess(Decimal(payload["surebets"][0]["ev"]["ev_percent"]), 0)


class TwoAndThreeWayEvTests(unittest.TestCase):
    def test_no_vig_probabilities_normalize_three_ways(self):
        probs = no_vig_probabilities(
            {HOME: Decimal("2.10"), DRAW: Decimal("3.40"), AWAY: Decimal("3.60")}
        )
        self.assertIsNotNone(probs)
        self.assertAlmostEqual(float(sum(probs.values())), 1.0, places=12)
        self.assertEqual(set(probs), {HOME, DRAW, AWAY})

    def test_draw_no_bet_uses_home_away_fair_price(self):
        matched = event(
            [
                q("goldbet", HOME, "2.20", line=None, market=DRAW_NO_BET),
                q("pinnacle", HOME, "1.90", line=None, market=DRAW_NO_BET, source="2"),
                q("pinnacle", AWAY, "1.95", line=None, market=DRAW_NO_BET, source="2"),
            ]
        )
        result = calculate(
            item_for(matched, side=HOME, line=None, market=DRAW_NO_BET, goldbet_odds="2.20"),
            matched,
            NOW,
        )
        probs = no_vig_probabilities({HOME: Decimal("1.90"), AWAY: Decimal("1.95")})
        self.assertEqual(result.status, "ok")
        self.assertEqual(result.ev_basis, "conditional_no_draw")
        self.assertEqual(result.reference_side, HOME)
        self.assertEqual(result.reference_probability, probs[HOME])
        self.assertEqual(result.pinnacle_home_odds, Decimal("1.900"))
        self.assertEqual(result.pinnacle_away_odds, Decimal("1.950"))
        self.assertAlmostEqual(
            float(result.ev_percent),
            float((probs[HOME] * Decimal("2.20") - 1) * 100),
            places=9,
        )

    def test_moneyline_three_way_ev(self):
        matched = event(
            [
                q("goldbet", HOME, "2.50", line=None, market=MONEYLINE),
                q("pinnacle", HOME, "2.20", line=None, market=MONEYLINE, source="2"),
                q("pinnacle", DRAW, "3.40", line=None, market=MONEYLINE, source="2"),
                q("pinnacle", AWAY, "3.50", line=None, market=MONEYLINE, source="2"),
            ]
        )
        result = calculate(
            item_for(matched, side=HOME, line=None, market=MONEYLINE, goldbet_odds="2.50"),
            matched,
            NOW,
        )
        probs = no_vig_probabilities(
            {HOME: Decimal("2.20"), DRAW: Decimal("3.40"), AWAY: Decimal("3.50")}
        )
        self.assertEqual(result.status, "ok")
        self.assertEqual(result.ev_basis, "unconditional")
        self.assertEqual(result.reference_side, HOME)
        self.assertEqual(result.pinnacle_home_odds, Decimal("2.200"))
        self.assertEqual(result.pinnacle_draw_odds, Decimal("3.400"))
        self.assertEqual(result.pinnacle_away_odds, Decimal("3.500"))
        self.assertAlmostEqual(
            float(result.ev_percent),
            float((probs[HOME] * Decimal("2.50") - 1) * 100),
            places=9,
        )

    def test_european_handicap_half_line_ev(self):
        matched = event(
            [
                q("goldbet", HOME, "2.05", line="0.5", market=EUROPEAN_HANDICAP),
                q("pinnacle", HOME, "1.85", line="0.5", market=EUROPEAN_HANDICAP, source="2"),
                q("pinnacle", DRAW, "3.60", line="0.5", market=EUROPEAN_HANDICAP, source="2"),
                q("pinnacle", AWAY, "4.20", line="0.5", market=EUROPEAN_HANDICAP, source="2"),
            ]
        )
        result = calculate(
            item_for(
                matched,
                side=HOME,
                line="0.5",
                market=EUROPEAN_HANDICAP,
                goldbet_odds="2.05",
            ),
            matched,
            NOW,
        )
        self.assertEqual(result.status, "ok")
        self.assertEqual(result.line_kind, "half")
        self.assertEqual(result.ev_basis, "unconditional")
        self.assertGreater(result.ev_percent, 0)

    def test_european_handicap_missing_draw_is_unavailable(self):
        matched = event(
            [
                q("goldbet", HOME, "2.05", line="0.5", market=EUROPEAN_HANDICAP),
                q("pinnacle", HOME, "1.85", line="0.5", market=EUROPEAN_HANDICAP, source="2"),
                q("pinnacle", AWAY, "4.20", line="0.5", market=EUROPEAN_HANDICAP, source="2"),
            ]
        )
        result = calculate(
            item_for(
                matched,
                side=HOME,
                line="0.5",
                market=EUROPEAN_HANDICAP,
                goldbet_odds="2.05",
            ),
            matched,
            NOW,
        )
        self.assertEqual(result.status, UNAVAILABLE)
        self.assertEqual(result.reason, "missing_pinnacle_draw")


if __name__ == "__main__":
    unittest.main()
