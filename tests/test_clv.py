"""CLV placement, sampling, and tip integer blocking."""

import unittest
from datetime import datetime, timedelta, timezone
from decimal import Decimal

from surebet_scanner.clv import ClvBook, _clv_percent, attach_clv_audit, flush_clv_audit, reset_clv_audit
from surebet_scanner.match import MatchedEvent
from surebet_scanner.models import (
    AWAY,
    DRAW,
    EUROPEAN_HANDICAP,
    HOME,
    OVER,
    TOTAL,
    UNDER,
    GoldbetPick,
    Leg,
    Quote,
    Surebet,
)
from surebet_scanner.page_filter import TipGate, integer_line_tip
from surebet_scanner.web import tip_status, tips
from surebet_scanner.page_filter import LiveFilter

NOW = datetime(2026, 11, 14, 12, 0, tzinfo=timezone.utc)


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
        line=Decimal(line),
        side=side,
        odds=Decimal(odds),
        score="0-0",
        received_at=at,
    )


def matched(quotes):
    return MatchedEvent(
        id="Soccer|goldbet:1|pinnacle:2",
        sport="Soccer",
        league="Serie A",
        home="Inter",
        away="Milan",
        quotes=list(quotes),
        scores={"goldbet": "0-0", "pinnacle": "0-0"},
    )


def tip(line="2.5", structure="", kind="surebet"):
    pick = GoldbetPick(sel_id="s", event_id="1", discipline_id="d")
    return Surebet(
        id="Soccer|goldbet:1|pinnacle:2|FT|Total|" + line,
        sport="Soccer",
        league="Serie A",
        home="Inter",
        away="Milan",
        period="FT",
        market=TOTAL,
        line=line,
        legs=(
            Leg(
                book="goldbet",
                side=OVER,
                odds=Decimal("2.10"),
                stake=Decimal("0.5"),
                received_at=NOW,
                source_event_id="1",
                home="Inter",
                away="Milan",
                goldbet=pick,
            ),
            Leg(
                book="pinnacle",
                side=UNDER,
                odds=Decimal("2.05"),
                stake=Decimal("0.5"),
                received_at=NOW,
                source_event_id="2",
                home="Inter",
                away="Milan",
            ),
        ),
        profit=Decimal("0.02"),
        detected_at=NOW,
        flags=(),
        kind=kind,
        structure=structure,
    )


class IntegerTipGateTests(unittest.TestCase):
    def test_whole_line_is_an_integer_tip(self):
        self.assertTrue(integer_line_tip(tip(line="3", structure="win+lose|push+push")))
        self.assertTrue(integer_line_tip(tip(line="3")))
        self.assertFalse(integer_line_tip(tip(line="2.5")))

    def test_middle_with_whole_end_is_blocked(self):
        self.assertTrue(integer_line_tip(tip(line="2-3", kind="middle")))
        self.assertFalse(integer_line_tip(tip(line="2.5-3.5", kind="middle")))

    def test_tip_gate_blocks_integer_lines(self):
        gate = TipGate(block_integer=True)
        self.assertEqual(gate.reason(tip(line="3"), NOW), "integer_line_blocked")
        self.assertIsNone(gate.reason(tip(line="2.5"), NOW))

    def test_tip_gate_allows_integer_middles(self):
        gate = TipGate(block_integer=True)
        self.assertIsNone(gate.reason(tip(line="2-3", kind="middle"), NOW))
        self.assertIsNone(gate.reason(tip(line="2.5-3.5", kind="middle"), NOW))

    def test_european_handicap_integer_line_is_not_a_push_tip(self):
        pick = GoldbetPick(sel_id="s", event_id="1", discipline_id="d")
        row = Surebet(
            id="Soccer|eh|-1",
            sport="Soccer",
            league="Serie A",
            home="Inter",
            away="Milan",
            period="FT",
            market=EUROPEAN_HANDICAP,
            line="-1",
            legs=(
                Leg(
                    book="goldbet",
                    side=HOME,
                    odds=Decimal("3.10"),
                    stake=Decimal("0.34"),
                    received_at=NOW,
                    source_event_id="1",
                    home="Inter",
                    away="Milan",
                    line="-1",
                    goldbet=pick,
                ),
                Leg(
                    book="pinnacle",
                    side=DRAW,
                    odds=Decimal("3.10"),
                    stake=Decimal("0.33"),
                    received_at=NOW,
                    source_event_id="2",
                    home="Inter",
                    away="Milan",
                    line="-1",
                ),
                Leg(
                    book="betfair",
                    side=AWAY,
                    odds=Decimal("3.10"),
                    stake=Decimal("0.33"),
                    received_at=NOW,
                    source_event_id="3",
                    home="Inter",
                    away="Milan",
                    line="-1",
                ),
            ),
            profit=Decimal("0.03"),
            detected_at=NOW,
            flags=(),
        )
        self.assertFalse(integer_line_tip(row))
        self.assertIsNone(TipGate(block_integer=True).reason(row, NOW))

    def test_tips_endpoint_holds_integer_lines(self):
        payload = tips((tip(line="3"),), [LiveFilter()], NOW, None, TipGate(block_integer=True))
        self.assertEqual(payload["surebets"], [])
        open_half = tips((tip(line="2.5"),), [LiveFilter()], NOW, None, TipGate(block_integer=True))
        self.assertEqual(len(open_half["surebets"]), 1)

    def test_tip_status_rejects_integer_lines(self):
        row = tip(line="3")
        status = tip_status((row,), row.id, "2.10", NOW, TipGate(block_integer=True))
        self.assertFalse(status["valid"])
        self.assertEqual(status["reason"], "integer_line_blocked")

    def test_tip_gate_holds_stale_goldbet_odds(self):
        gate = TipGate(max_age=None, goldbet_max_age=timedelta(seconds=3), block_integer=False)
        fresh = tip(line="2.5")
        self.assertIsNone(gate.reason(fresh, NOW))
        stale = tip(line="2.5")
        stale = Surebet(
            id=stale.id,
            sport=stale.sport,
            league=stale.league,
            home=stale.home,
            away=stale.away,
            period=stale.period,
            market=stale.market,
            line=stale.line,
            legs=(
                Leg(
                    book="goldbet",
                    side=OVER,
                    odds=Decimal("2.10"),
                    stake=Decimal("0.5"),
                    received_at=NOW - timedelta(seconds=5),
                    source_event_id="1",
                    home="Inter",
                    away="Milan",
                    goldbet=stale.legs[0].goldbet,
                ),
                stale.legs[1],
            ),
            profit=stale.profit,
            detected_at=stale.detected_at,
            flags=(),
        )
        self.assertEqual(gate.reason(stale, NOW), "goldbet_stale")


class ClvBookTests(unittest.TestCase):
    def setUp(self):
        reset_clv_audit()
        attach_clv_audit()
        self.book = ClvBook()
        self.matches = (
            matched(
                [
                    q("goldbet", OVER, "2.10", source="1"),
                    q("pinnacle", OVER, "1.95", source="2"),
                    q("pinnacle", UNDER, "1.90", source="2"),
                ]
            ),
        )

    def tearDown(self):
        flush_clv_audit()
        reset_clv_audit()

    def test_clv_percent_is_positive_when_taken_price_is_longer(self):
        value = _clv_percent(Decimal("2.10"), Decimal("1.95"))
        self.assertIsNotNone(value)
        self.assertEqual(value.quantize(Decimal("0.01")), Decimal("7.69"))

    def test_place_and_sample_record_clv(self):
        placed = self.book.place(
            {
                "tip_id": "Soccer|goldbet:1|pinnacle:2|FT|Total|2.5",
                "odds": "2.10",
                "side": OVER,
                "period": "FT",
                "market": TOTAL,
                "line": "2.5",
                "sport": "Soccer",
            },
            self.matches,
            NOW,
        )
        self.assertTrue(placed["ok"])
        later = matched(
            [
                q("pinnacle", OVER, "1.90", source="2", at=NOW + timedelta(seconds=70)),
                q("pinnacle", UNDER, "1.95", source="2", at=NOW + timedelta(seconds=70)),
            ]
        )
        updated = self.book.sample(
            (later,), NOW + timedelta(seconds=70), after=timedelta(seconds=60)
        )
        self.assertEqual(updated, 1)
        summary = self.book.summary()
        self.assertEqual(summary["sampled"], 1)
        self.assertIsNotNone(summary["avg_clv_percent"])
        self.assertEqual(
            self.book.result({"bet_id": placed["bet_id"], "outcome": "won"})["ok"],
            True,
        )


if __name__ == "__main__":
    unittest.main()
