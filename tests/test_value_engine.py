"""ValueEngine opens Goldbet selections by EV, not by surebet arithmetic."""

from __future__ import annotations

import unittest
from datetime import datetime, timezone
from decimal import Decimal

from surebet_scanner.config import Settings
from surebet_scanner.match import MatchedEvent
from surebet_scanner.models import (
    AWAY,
    DRAW,
    HOME,
    MONEYLINE,
    ODDS_QUANT,
    OVER,
    TOTAL,
    UNDER,
    GoldbetPick,
    Quote,
)
from surebet_scanner.page_filter import LiveFilter, reject_reason
from surebet_scanner.value_engine import ValueEngine

NOW = datetime(2026, 11, 12, 12, 0, tzinfo=timezone.utc)
EVENT_ID = "Soccer|goldbet:1|pinnacle:2"


def q(book, side, odds, *, market=TOTAL, line="2.5", period="FT", source="1", pick=None):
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
        received_at=NOW,
        goldbet=pick,
    )


def matched(quotes):
    return MatchedEvent(
        id=EVENT_ID,
        sport="Soccer",
        league="Serie A",
        home="Inter",
        away="Milan",
        quotes=list(quotes),
        scores={"goldbet": "0-0", "pinnacle": "0-0"},
    )


class ValueEngineTests(unittest.TestCase):
    def test_positive_ev_total_opens_as_value(self):
        pick = GoldbetPick(sel_id="s1", event_id="e1", discipline_id="d1")
        event = matched(
            [
                q("goldbet", OVER, "2.20", pick=pick),
                q("pinnacle", OVER, "1.80", source="2"),
                q("pinnacle", UNDER, "2.10", source="2"),
            ]
        )
        result = ValueEngine(Settings(min_ev=Decimal("0"))).update([event], NOW)
        self.assertEqual(len(result.opened), 1)
        item = result.opened[0]
        self.assertEqual(item.kind, "value")
        self.assertEqual(item.market, TOTAL)
        self.assertEqual(item.legs[0].side, OVER)
        self.assertTrue(item.ev.available)
        self.assertGreater(item.ev.ev_percent, 0)

    def test_below_min_ev_does_not_open(self):
        pick = GoldbetPick(sel_id="s1", event_id="e1", discipline_id="d1")
        event = matched(
            [
                q("goldbet", OVER, "1.70", pick=pick),
                q("pinnacle", OVER, "1.80", source="2"),
                q("pinnacle", UNDER, "2.10", source="2"),
            ]
        )
        result = ValueEngine(Settings(min_ev=Decimal("0"))).update([event], NOW)
        self.assertEqual(result.opened, ())
        self.assertTrue(result.compares)

    def test_moneyline_value_opens(self):
        pick = GoldbetPick(sel_id="s1", event_id="e1", discipline_id="d1")
        event = matched(
            [
                q("goldbet", HOME, "2.50", market=MONEYLINE, line=None, pick=pick),
                q("pinnacle", HOME, "2.20", market=MONEYLINE, line=None, source="2"),
                q("pinnacle", DRAW, "3.40", market=MONEYLINE, line=None, source="2"),
                q("pinnacle", AWAY, "3.50", market=MONEYLINE, line=None, source="2"),
            ]
        )
        result = ValueEngine(Settings(min_ev=Decimal("0"))).update([event], NOW)
        self.assertEqual(len(result.opened), 1)
        self.assertEqual(result.opened[0].market, MONEYLINE)
        self.assertEqual(result.opened[0].kind, "value")

    def test_filter_min_ev_rejects_value_tip(self):
        pick = GoldbetPick(sel_id="s1", event_id="e1", discipline_id="d1")
        event = matched(
            [
                q("goldbet", OVER, "2.20", pick=pick),
                q("pinnacle", OVER, "1.80", source="2"),
                q("pinnacle", UNDER, "2.10", source="2"),
            ]
        )
        engine = ValueEngine(Settings(min_ev=Decimal("0")))
        result = engine.update([event], NOW)
        item = result.opened[0]
        reason = reject_reason(item, LiveFilter(min_ev=Decimal("50")), NOW)
        self.assertEqual(reason, "min_ev")
        self.assertIsNone(reject_reason(item, LiveFilter(min_ev=Decimal("0")), NOW))

    def test_tip_status_holds_value_below_min_ev(self):
        from surebet_scanner.page_filter import TipGate
        from surebet_scanner.web import tip_status, tips

        pick = GoldbetPick(sel_id="s1", event_id="e1", discipline_id="d1")
        event = matched(
            [
                q("goldbet", OVER, "2.20", pick=pick),
                q("pinnacle", OVER, "1.80", source="2"),
                q("pinnacle", UNDER, "2.10", source="2"),
            ]
        )
        item = ValueEngine(Settings(min_ev=Decimal("0"))).update([event], NOW).opened[0]
        gate = TipGate(
            max_age=None,
            goldbet_max_age=None,
            require_goldbet_longer=False,
            block_integer=False,
            min_ev=Decimal("50"),
        )
        status = tip_status((item,), item.id, "2.20", NOW, gate, (event,))
        self.assertFalse(status["valid"])
        self.assertEqual(status["reason"], "below_min_ev")
        self.assertIn("ev", status)

        low = TipGate(
            max_age=None,
            goldbet_max_age=None,
            require_goldbet_longer=False,
            block_integer=False,
            min_ev=Decimal("0"),
        )
        open_status = tip_status((item,), item.id, "2.20", NOW, low, (event,))
        self.assertTrue(open_status["valid"])

        payload = tips((item,), [], NOW, gate=gate, matches=(event,))
        self.assertEqual(payload["surebets"], [])
        payload = tips((item,), [], NOW, gate=low, matches=(event,))
        self.assertEqual(len(payload["surebets"]), 1)


if __name__ == "__main__":
    unittest.main()
