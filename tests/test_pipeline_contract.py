"""From the wire to a bet: one soccer total and one basketball quarter total.

Each case runs the whole path the auto-bet depends on: goldbet list -> goldbet
quotes, pinnacle REST -> pinnacle quotes, matcher, engine, page filter, tips.
The tip is then checked the way the client reads it: the goldbet selection has to
be complete and its odds have to keep the screen price at 2 decimals.
"""

import unittest
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from decimal import Decimal

from surebet_scanner.config import Settings
from surebet_scanner.engine import SurebetEngine
from surebet_scanner.goldbet_live import parse_goldbet, parse_leo
from surebet_scanner.match import EventMatcher
from surebet_scanner.models import OVER, UNDER
from surebet_scanner.page_filter import LiveFilter, TipGate
from surebet_scanner.pinnacle import parse_pinnacle
from surebet_scanner.web import tip_status, tips


NOW = datetime(2026, 11, 10, 12, 0, tzinfo=timezone.utc)


def goldbet_row(sport_name, sid, event_id, home, away, score, markets):
    return {
        "enm": f"{home} - {away}",
        "snm": sport_name,
        "sid": sid,
        "eid": event_id,
        "aid": "aams-" + event_id,
        "tdsc": "League",
        "hs": score[0],
        "as": score[1],
        "mktWbG": markets,
    }


def total_market(name, line, over, under, over_id="sel-over", under_id="sel-under"):
    return {
        "mn": name,
        "ms": {
            "line": {
                "sl": line,
                "asl": [
                    {"si": over_id, "sn": "Over", "ov": float(over), "oi": "odds-over", "mi": "mark-1", "ms": 1, "sNL": ""},
                    {"si": under_id, "sn": "Under", "ov": float(under), "oi": "odds-under", "mi": "mark-1", "ms": 1, "sNL": ""},
                ],
            }
        },
    }


def goldbet_quotes(payload):
    event = parse_leo({"leo": [payload]}).events[0]
    return parse_goldbet({"ok": True, "items": event.list_items}, NOW).quotes


def pinnacle_quotes(payload, sport):
    return parse_pinnacle(payload, sport, NOW).quotes


def run_pipeline(goldbet_payload, pinnacle_payload, sport):
    quotes = goldbet_quotes(goldbet_payload) + pinnacle_quotes(pinnacle_payload, sport)
    matches = EventMatcher().match(quotes)
    return SurebetEngine(Settings()).update(matches, NOW)


def tip_of(result, sport):
    """The tip a page filter would send, checked as the client reads it."""
    payload = tips(
        result.opened,
        [LiveFilter(sports=frozenset({sport}), required=frozenset({"pinnacle"}))],
        NOW,
    )
    return payload


class SoccerPipelineTests(unittest.TestCase):
    def setUp(self):
        self.goldbet = goldbet_row(
            "calcio",
            "1",
            "10",
            "Juventus",
            "Milan",
            (1, 0),
            {"uo": total_market("Under/Over", "2.5", "2.10", "1.70")},
        )
        self.pinnacle = {
            "sport_id": 1,
            "sport_name": "Soccer",
            "last": 1,
            "events": [
                {
                    "event_id": 9001,
                    "home": "Juventus",
                    "away": "Milan",
                    "league_name": "Serie A",
                    "event_type": "live",
                    "is_have_odds": True,
                    "periods": {
                        "num_0": {
                            "number": 0,
                            "description": "Game",
                            "totals": {"2.5": {"points": 2.5, "over": 1.80, "under": 2.10}},
                        }
                    },
                    "state": {"home": {"score": 1}, "away": {"score": 0}},
                }
            ],
        }

    def test_the_parsers_and_the_matcher_find_one_event(self):
        quotes = goldbet_quotes(self.goldbet) + pinnacle_quotes(self.pinnacle, "Soccer")
        matches = EventMatcher().match(quotes)
        self.assertEqual(len(matches), 1)
        self.assertEqual({quote.book for quote in matches[0].quotes}, {"goldbet", "pinnacle"})

    def test_the_full_time_total_opens_a_surebet_between_the_two_books(self):
        result = run_pipeline(self.goldbet, self.pinnacle, "Soccer")
        self.assertEqual(len(result.opened), 1)
        item = result.opened[0]
        self.assertEqual((item.sport, item.market, item.period), ("Soccer", "Total", "FT"))
        self.assertEqual({leg.book for leg in item.legs}, {"goldbet", "pinnacle"})

    def test_the_tip_carries_the_goldbet_selection_the_client_bets(self):
        payload = tip_of(run_pipeline(self.goldbet, self.pinnacle, "Soccer"), "Soccer")
        self.assertEqual(len(payload["surebets"]), 1)
        row = payload["surebets"][0]
        gold = next(leg for leg in row["legs"] if leg["book"] == "goldbet")
        self.assertEqual(gold["side"], OVER)
        self.assertEqual(gold["odds"], "2.100")
        pick = gold["goldbet"]
        self.assertEqual(pick["selId"], "sel-over")
        self.assertEqual(pick["evtId"], "10")
        self.assertEqual(pick["disId"], "1")
        self.assertEqual(pick["aamsId"], "aams-10")
        self.assertEqual(pick["markName"], "Under/Over")

    def test_the_goldbet_price_never_keeps_more_than_two_decimals(self):
        payload = tip_of(run_pipeline(self.goldbet, self.pinnacle, "Soccer"), "Soccer")
        gold = next(leg for leg in payload["surebets"][0]["legs"] if leg["book"] == "goldbet")
        price = Decimal(gold["odds"])
        self.assertEqual(price.quantize(Decimal("0.01")), price)

    def test_a_filter_that_needs_the_other_book_still_sends_the_tip(self):
        result = run_pipeline(self.goldbet, self.pinnacle, "Soccer")
        payload = tip_of(result, "Soccer")
        self.assertEqual(payload["surebets"][0]["id"], result.opened[0].id)
        empty = tips(result.opened, [LiveFilter(sports=frozenset({"Basketball"}))], NOW)
        self.assertEqual(empty["surebets"], [])

    def check(self, result, odds, rows=None):
        row = tip_of(result, "Soccer")["surebets"][0]
        return tip_status(rows if rows is not None else result.opened, row["id"], odds, NOW, TipGate())

    def test_the_tip_check_answers_the_client_with_the_same_id(self):
        result = run_pipeline(self.goldbet, self.pinnacle, "Soccer")
        gold = next(leg for leg in tip_of(result, "Soccer")["surebets"][0]["legs"] if leg["book"] == "goldbet")
        self.assertEqual(self.check(result, gold["odds"]), {"valid": True, "reason": "open"})

    def test_the_tip_check_refuses_a_moved_goldbet_price(self):
        result = run_pipeline(self.goldbet, self.pinnacle, "Soccer")
        self.assertEqual(self.check(result, "1.50")["reason"], "goldbet_moved")

    def test_the_tip_check_refuses_a_surebet_the_engine_closed(self):
        result = run_pipeline(self.goldbet, self.pinnacle, "Soccer")
        self.assertEqual(self.check(result, "2.10", rows=())["reason"], "not_open")

    def test_the_tip_check_refuses_a_stale_reference_leg(self):
        result = run_pipeline(self.goldbet, self.pinnacle, "Soccer")
        stale = replace(
            result.opened[0],
            legs=tuple(
                replace(leg, received_at=NOW - timedelta(seconds=30)) if leg.book != "goldbet" else leg
                for leg in result.opened[0].legs
            ),
        )
        self.assertEqual(self.check(result, "2.10", rows=(stale,))["reason"], "pinnacle_stale")


class BasketballPipelineTests(unittest.TestCase):
    """A quarter total is the only basketball market the screenshots offer."""

    def setUp(self):
        self.goldbet = goldbet_row(
            "basket",
            "2",
            "20",
            "Lakers",
            "Celtics",
            (30, 28),
            {"uo": total_market("Under/Over 3° Quarto", "165.5", "2.10", "1.70")},
        )
        self.pinnacle = {
            "sport_id": 3,
            "sport_name": "Basketball",
            "last": 1,
            "events": [
                {
                    "event_id": 9003,
                    "home": "Lakers",
                    "away": "Celtics",
                    "league_name": "NBA",
                    "event_type": "live",
                    "is_have_odds": True,
                    "periods": {
                        "num_0": {
                            "number": 0,
                            "description": "Game",
                            "totals": {"220.5": {"points": 220.5, "over": 1.87, "under": 1.95}},
                        },
                        "num_5": {
                            "number": 5,
                            "description": "3rd Quarter",
                            "totals": {"165.5": {"points": 165.5, "over": 1.80, "under": 2.10}},
                        },
                    },
                    "state": {"home": {"score": 30}, "away": {"score": 28}},
                }
            ],
        }

    def test_the_quarter_total_opens_a_surebet(self):
        result = run_pipeline(self.goldbet, self.pinnacle, "Basketball")
        self.assertEqual(len(result.opened), 1)
        item = result.opened[0]
        self.assertEqual((item.sport, item.market, item.period), ("Basketball", "Total", "Q3"))

    def test_the_full_time_total_does_not_mix_with_the_quarter_total(self):
        result = run_pipeline(self.goldbet, self.pinnacle, "Basketball")
        periods = {item.period for item in result.opened + result.compares}
        self.assertNotIn("FT", periods)

    def test_the_tip_is_bet_on_the_goldbet_quarter_selection(self):
        payload = tip_of(run_pipeline(self.goldbet, self.pinnacle, "Basketball"), "Basketball")
        self.assertEqual(len(payload["surebets"]), 1)
        row = payload["surebets"][0]
        self.assertEqual(row["period"], "Q3")
        gold = next(leg for leg in row["legs"] if leg["book"] == "goldbet")
        self.assertEqual(gold["side"], OVER)
        self.assertEqual(gold["line"], "165.5")
        self.assertTrue(gold["goldbet"]["selId"])
        self.assertEqual(gold["goldbet"]["disId"], "2")


class UndersideTests(unittest.TestCase):
    """The tip may put the goldbet selection on the under side too."""

    def test_an_under_tip_keeps_the_under_selection(self):
        goldbet = goldbet_row(
            "basket",
            "2",
            "21",
            "Lakers",
            "Celtics",
            (30, 28),
            {"uo": total_market("Under/Over 3° Quarto", "165.5", "1.70", "2.10")},
        )
        pinnacle = {
            "sport_id": 3,
            "sport_name": "Basketball",
            "last": 1,
            "events": [
                {
                    "event_id": 9004,
                    "home": "Lakers",
                    "away": "Celtics",
                    "league_name": "NBA",
                    "event_type": "live",
                    "is_have_odds": True,
                    "periods": {
                        "num_5": {
                            "number": 5,
                            "description": "3rd Quarter",
                            "totals": {"165.5": {"points": 165.5, "over": 2.10, "under": 1.80}},
                        }
                    },
                    "state": {"home": {"score": 30}, "away": {"score": 28}},
                }
            ],
        }
        payload = tip_of(run_pipeline(goldbet, pinnacle, "Basketball"), "Basketball")
        self.assertEqual(len(payload["surebets"]), 1)
        gold = next(leg for leg in payload["surebets"][0]["legs"] if leg["book"] == "goldbet")
        self.assertEqual(gold["side"], UNDER)
        self.assertEqual(gold["goldbet"]["selId"], "sel-under")


if __name__ == "__main__":
    unittest.main()

