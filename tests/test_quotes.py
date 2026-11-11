import json
import unittest
from datetime import datetime, timezone
from decimal import Decimal
from pathlib import Path

from surebet_scanner.goldbet import parse_goldbet
from surebet_scanner.models import (
    GAME_SPREAD,
    HOME,
    AWAY,
    SET_SPREAD,
    SET_TOTAL,
    SPREAD,
    TOTAL,
)
from surebet_scanner.pinnacle import _matchup_period_name, parse_pinnacle

ROOT = Path(__file__).resolve().parents[1]
NOW = datetime(2026, 10, 20, 3, 0, tzinfo=timezone.utc)


class QuoteTests(unittest.TestCase):
    def test_goldbet_sample_maps_main_lines(self):
        payload = json.loads((ROOT / "samples" / "goldbet_live.json").read_text(encoding="utf-8"))
        parsed = parse_goldbet(payload, NOW)
        self.assertEqual(parsed.unknown_labels, ["Goal Yes"])
        self.assertEqual(len(parsed.quotes), 7)
        spreads = [quote for quote in parsed.quotes if quote.market == SPREAD]
        self.assertEqual(len(spreads), 2)
        self.assertEqual(spreads[0].key, spreads[1].key)
        self.assertEqual({quote.side for quote in spreads}, {HOME, AWAY})
        self.assertEqual(spreads[0].key.line, "-1.5")
        odds = {quote.odds for quote in parsed.quotes}
        self.assertNotIn(Decimal("1.000"), odds)
        self.assertNotIn(Decimal("1"), odds)
        self.assertTrue(all(quote.received_at == NOW for quote in parsed.quotes))
        self.assertTrue(all(quote.score == "1-0" for quote in parsed.quotes))
        self.assertNotIn("12", {quote.source_event_id for quote in parsed.quotes})
        self.assertNotIn("99", {quote.source_event_id for quote in parsed.quotes})

    def test_comma_decimal_total(self):
        parsed = parse_goldbet(
            [
                {
                    "opbookmaker": "goldbet-live",
                    "sport": "Soccer",
                    "homeTeam": "A",
                    "awayTeam": "B",
                    "period": "FT",
                    "outcome": "Over 2,5",
                    "odds": "1,91",
                    "raw_id": "1",
                    "extra": "{\"score\": \"2-1\"}",
                }
            ],
            NOW,
        )
        self.assertEqual(len(parsed.quotes), 1)
        self.assertEqual(parsed.quotes[0].key.line, "2.5")
        self.assertEqual(parsed.quotes[0].odds, Decimal("1.910"))
        self.assertEqual(parsed.quotes[0].score, "2-1")

    def test_pinnacle_samples_keep_prices_and_split_tennis(self):
        soccer = parse_pinnacle(
            json.loads((ROOT / "samples" / "pinnacle_soccer.json").read_text(encoding="utf-8")),
            "Soccer",
            NOW,
        )
        self.assertFalse(soccer.stale)
        self.assertIn("Corners", soccer.unknown_periods)
        odds = {quote.odds for quote in soccer.quotes}
        self.assertIn(Decimal("2.450"), odds)
        self.assertIn(Decimal("3.300"), odds)
        self.assertIn(Decimal("2.900"), odds)
        self.assertIn(Decimal("2.060"), odds)
        self.assertIn(Decimal("1.820"), odds)
        self.assertIn(Decimal("1.900"), odds)
        self.assertIn(Decimal("1.980"), odds)
        self.assertNotIn(Decimal("1.000"), odds)
        self.assertNotIn(Decimal("1.860"), odds)
        self.assertTrue(all(quote.home == "Juventus" for quote in soccer.quotes))
        self.assertTrue(all(quote.score == "1-0" for quote in soccer.quotes))
        self.assertTrue(all(quote.received_at == NOW for quote in soccer.quotes))
        spread = next(quote for quote in soccer.quotes if quote.market == SPREAD and quote.side == HOME and quote.key.line == "-0.5")
        self.assertEqual(spread.odds, Decimal("2.060"))

        tennis = parse_pinnacle(
            json.loads((ROOT / "samples" / "pinnacle_tennis.json").read_text(encoding="utf-8")),
            "Tennis",
            NOW,
        )
        parent = [quote for quote in tennis.quotes if quote.market == SET_SPREAD]
        child = [quote for quote in tennis.quotes if quote.market == GAME_SPREAD]
        self.assertTrue(parent and child)
        self.assertEqual(parent[0].key.line, child[0].key.line)
        self.assertNotEqual(parent[0].key, child[0].key)
        self.assertTrue(all(quote.source_event_id == "100" for quote in tennis.quotes))
        self.assertTrue(all("(Games)" not in quote.home for quote in tennis.quotes))
        self.assertNotIn(Decimal("1.500"), {quote.odds for quote in tennis.quotes})
        self.assertTrue(any(quote.market == "SetTotal" and quote.key.line == "3.5" for quote in tennis.quotes))
        self.assertTrue(any(quote.market == "Total" and quote.key.line == "22.5" for quote in tennis.quotes))
        self.assertTrue(any(quote.period == "Set1" and quote.market == "Moneyline" for quote in tennis.quotes))

        basketball = parse_pinnacle(
            json.loads((ROOT / "samples" / "pinnacle_basketball.json").read_text(encoding="utf-8")),
            "Basketball",
            NOW,
        )
        self.assertIn("OT", basketball.unknown_periods)
        periods = {quote.period for quote in basketball.quotes}
        self.assertIn("FT", periods)
        self.assertIn("Q1", periods)
        self.assertNotIn("Ghost", {quote.home for quote in basketball.quotes})
        self.assertTrue(all(quote.score == "30-28" for quote in basketball.quotes))

    def test_period_follows_description_not_number(self):
        game = parse_pinnacle(
            {
                "events": [
                    {
                        "event_id": 1,
                        "home": "A",
                        "away": "B",
                        "is_have_odds": True,
                        "periods": {
                            "num_3": {
                                "number": 3,
                                "description": "Game",
                                "money_line": {"home": 1.5, "away": 2.5},
                            }
                        },
                    }
                ]
            },
            "Basketball",
            NOW,
        )
        self.assertEqual(game.quotes[0].period, "FT")
        quarter = parse_pinnacle(
            {
                "events": [
                    {
                        "event_id": 1,
                        "home": "A",
                        "away": "B",
                        "is_have_odds": True,
                        "periods": {
                            "num_0": {
                                "number": 0,
                                "description": "1st Quarter",
                                "money_line": {"home": 1.5, "away": 2.5},
                            }
                        },
                    }
                ]
            },
            "Basketball",
            NOW,
        )
        self.assertEqual(quarter.quotes[0].period, "Q1")

    def test_matchup_period_zero_moneyline_becomes_full_time(self):
        parsed = parse_pinnacle(
            {
                "events": [
                    {
                        "id": 1639330993,
                        "type": "matchup",
                        "league": {"name": "CONCACAF - Central American Cup"},
                        "participants": [
                            {"name": "Alianza", "alignment": "home", "state": {"score": 1}},
                            {"name": "Marathon", "alignment": "away", "state": {"score": 0}},
                        ],
                        "periods": [{"period": 0, "status": "open"}],
                        "markets": [
                            {
                                "type": "moneyline",
                                "period": 0,
                                "status": "open",
                                "prices": [
                                    {"designation": "home", "price": 150},
                                    {"designation": "draw", "price": 200},
                                    {"designation": "away", "price": -120},
                                ],
                            },
                            {
                                "type": "moneyline",
                                "period": 1,
                                "status": "open",
                                "prices": [
                                    {"designation": "home", "price": 110},
                                    {"designation": "away", "price": -130},
                                ],
                            },
                            {
                                "type": "total",
                                "period": 0,
                                "status": "open",
                                "key": "s;0;ou;2.5",
                                "prices": [
                                    {"designation": "over", "price": -110, "points": 2.5},
                                    {"designation": "under", "price": -110, "points": 2.5},
                                ],
                            },
                            {
                                "period": 0,
                                "status": "open",
                                "isAlternate": True,
                                "key": "s;0;ou;3.5",
                                "prices": [
                                    {"designation": "over", "price": 100, "points": 3.5},
                                    {"designation": "under", "price": -120, "points": 3.5},
                                ],
                            },
                            {
                                "type": "team_total",
                                "period": 0,
                                "status": "open",
                                "key": "s;0;tt;1.5;home",
                                "prices": [
                                    {"designation": "over", "price": -110, "points": 1.5},
                                    {"designation": "under", "price": -110, "points": 1.5},
                                ],
                            },
                            {
                                "type": "total",
                                "period": 1,
                                "status": "open",
                                "prices": [
                                    {"designation": "over", "price": -110, "points": 1.5},
                                    {"designation": "under", "price": -110, "points": 1.5},
                                ],
                            },
                        ],
                    },
                    {
                        "id": 99,
                        "type": "matchup",
                        "participants": [
                            {"name": "Alianza (Corners)", "alignment": "home", "state": {"score": 3}},
                            {"name": "Marathon (Corners)", "alignment": "away", "state": {"score": 2}},
                        ],
                        "markets": [
                            {
                                "type": "moneyline",
                                "period": 0,
                                "status": "open",
                                "prices": [
                                    {"designation": "home", "price": 120},
                                    {"designation": "away", "price": -140},
                                ],
                            }
                        ],
                    },
                ]
            },
            "Soccer",
            NOW,
        )
        money = [quote for quote in parsed.quotes if quote.market == "Moneyline" and quote.period == "FT"]
        totals = {
            (quote.key.line, quote.side): quote.odds
            for quote in parsed.quotes
            if quote.market == "Total" and quote.period == "FT"
        }
        self.assertEqual(len(parsed.quotes), 13)
        self.assertEqual(len(money), 3)
        by_side = {quote.side: quote for quote in money}
        self.assertEqual(by_side["Home"].odds, Decimal("2.500"))
        self.assertEqual(by_side["Draw"].odds, Decimal("3.000"))
        self.assertEqual(by_side["Away"].odds, Decimal("1.833"))
        self.assertEqual(totals[("2.5", "Over")], Decimal("1.909"))
        self.assertEqual(totals[("2.5", "Under")], Decimal("1.909"))
        self.assertEqual(totals[("3.5", "Over")], Decimal("2.000"))
        self.assertEqual(totals[("3.5", "Under")], Decimal("1.833"))
        half = [quote for quote in parsed.quotes if quote.period == "1H" and quote.market == "Moneyline"]
        self.assertEqual({quote.side for quote in half}, {"Home", "Away"})
        home_totals = {
            quote.side: quote.odds
            for quote in parsed.quotes
            if quote.market == "HomeTotal" and quote.period == "FT"
        }
        self.assertEqual(home_totals["Over"], Decimal("1.909"))
        self.assertEqual(home_totals["Under"], Decimal("1.909"))
        half_totals = [quote for quote in parsed.quotes if quote.period == "1H" and quote.market == "Total"]
        self.assertEqual({(quote.key.line, quote.side) for quote in half_totals}, {("1.5", "Over"), ("1.5", "Under")})
        self.assertTrue(all(quote.period == "FT" for quote in money))
        self.assertTrue(all(quote.home == "Alianza" and quote.away == "Marathon" for quote in parsed.quotes))
        self.assertTrue(all(quote.score == "1-0" and quote.source_event_id == "1639330993" for quote in parsed.quotes))
        self.assertEqual(parsed.quotes[0].league, "CONCACAF - Central American Cup")

        tennis = parse_pinnacle(
            {
                "events": [
                    {
                        "id": 10,
                        "type": "matchup",
                        "parentId": 1,
                        "participants": [
                            {"name": "Emilio Camacho", "alignment": "home", "state": {"setsWon": 1}},
                            {"name": "Angel Veliz", "alignment": "away", "state": {"setsWon": 0}},
                        ],
                        "markets": [
                            {
                                "type": "moneyline",
                                "period": 0,
                                "status": "open",
                                "prices": [
                                    {"designation": "home", "price": -146},
                                    {"designation": "away", "price": 119},
                                ],
                            },
                            {
                                "type": "moneyline",
                                "period": 2,
                                "status": "open",
                                "prices": [
                                    {"designation": "home", "price": -221},
                                    {"designation": "away", "price": 180},
                                ],
                            },
                            {
                                "type": "moneyline",
                                "period": 0,
                                "status": "settled",
                                "prices": [{"designation": "home", "price": 100}],
                            },
                            {
                                "type": "total",
                                "period": 0,
                                "status": "open",
                                "prices": [
                                    {"designation": "over", "price": -110, "points": 3.5},
                                    {"designation": "under", "price": -110, "points": 3.5},
                                ],
                            },
                        ],
                    },
                    {
                        "id": 11,
                        "type": "matchup",
                        "parentId": 10,
                        "participants": [
                            {"name": "Emilio Camacho (Games)", "alignment": "home", "state": {"setsWon": 1}},
                            {"name": "Angel Veliz (Games)", "alignment": "away", "state": {"setsWon": 0}},
                        ],
                        "markets": [
                            {
                                "type": "moneyline",
                                "period": 0,
                                "status": "open",
                                "prices": [
                                    {"designation": "home", "price": 171},
                                    {"designation": "away", "price": -216},
                                ],
                            },
                            {
                                "type": "total",
                                "period": 0,
                                "status": "open",
                                "isAlternate": True,
                                "key": "s;0;ou;22.5",
                                "prices": [
                                    {"designation": "over", "price": -105, "points": 22.5},
                                    {"designation": "under", "price": -115, "points": 22.5},
                                ],
                            },
                        ],
                    },
                ]
            },
            "Tennis",
            NOW,
        )
        self.assertEqual(len(tennis.quotes), 6)
        by_period = {
            (quote.period, quote.side): quote.odds
            for quote in tennis.quotes
            if quote.market == "Moneyline"
        }
        game_totals = {
            (quote.key.line, quote.side): quote.odds
            for quote in tennis.quotes
            if quote.market == "Total"
        }
        self.assertEqual(by_period[("FT", "Home")], Decimal("1.685"))
        self.assertEqual(by_period[("FT", "Away")], Decimal("2.190"))
        self.assertEqual(by_period[("Set2", "Home")], Decimal("1.452"))
        self.assertEqual(by_period[("Set2", "Away")], Decimal("2.800"))
        self.assertEqual(game_totals[("22.5", "Over")], Decimal("1.952"))
        self.assertEqual(game_totals[("22.5", "Under")], Decimal("1.870"))
        self.assertTrue(all(quote.market != "SetTotal" for quote in tennis.quotes))
        self.assertTrue(
            all(quote.score == "1-0" and quote.home == "Emilio Camacho" and quote.source_event_id == "10" for quote in tennis.quotes)
        )

    def test_soccer_second_half_matchup_markets_keep_the_2h_period(self):
        self.assertEqual(_matchup_period_name("Soccer", "total", 2), "2H")
        self.assertEqual(_matchup_period_name("Soccer", "moneyline", 2), "2H")
        self.assertEqual(_matchup_period_name("Soccer", "total", 1), "1H")
        self.assertIsNone(_matchup_period_name("Soccer", "total", 3))

        parsed = parse_pinnacle(
            {
                "events": [
                    {
                        "id": 40,
                        "type": "matchup",
                        "participants": [
                            {"name": "Home", "alignment": "home", "state": {"score": 1}},
                            {"name": "Away", "alignment": "away", "state": {"score": 0}},
                        ],
                        "markets": [
                            {
                                "type": "total",
                                "period": 2,
                                "status": "open",
                                "key": "s;2;ou;1.5",
                                "prices": [
                                    {"designation": "over", "price": -110, "points": 1.5},
                                    {"designation": "under", "price": -110, "points": 1.5},
                                ],
                            },
                            {
                                "type": "moneyline",
                                "period": 2,
                                "status": "open",
                                "key": "s;2;m",
                                "prices": [
                                    {"designation": "home", "price": 100},
                                    {"designation": "away", "price": -120},
                                ],
                            },
                        ],
                    }
                ]
            },
            "Soccer",
            NOW,
        )
        found = {(quote.period, quote.market, quote.side) for quote in parsed.quotes}
        self.assertIn(("2H", "Total", "Over"), found)
        self.assertIn(("2H", "Total", "Under"), found)
        self.assertIn(("2H", "Moneyline", "Home"), found)
        self.assertIn(("2H", "Moneyline", "Away"), found)

    def test_basketball_live_periods_map_halves_quarters_and_full_time_team_totals(self):
        def prices(points):
            return [
                {"designation": "over", "price": -110, "points": points},
                {"designation": "under", "price": -110, "points": points},
            ]

        parsed = parse_pinnacle(
            {
                "events": [
                    {
                        "id": 30,
                        "type": "matchup",
                        "participants": [
                            {"name": "Home", "alignment": "home", "state": {"score": 10}},
                            {"name": "Away", "alignment": "away", "state": {"score": 8}},
                        ],
                        "markets": [
                            {"type": "total", "period": 1, "status": "open", "key": "s;1;ou;116.5", "prices": prices(116.5)},
                            {"type": "total", "period": 2, "status": "open", "key": "s;2;ou;110.5", "prices": prices(110.5)},
                            {"type": "total", "period": 3, "status": "open", "key": "s;3;ou;58.5", "prices": prices(58.5)},
                            {"type": "total", "period": 4, "status": "open", "key": "s;4;ou;57.5", "prices": prices(57.5)},
                            {"type": "total", "period": 5, "status": "open", "key": "s;5;ou;41.5", "prices": prices(41.5)},
                            {"type": "total", "period": 7, "status": "open", "key": "s;7;ou;20.5", "prices": prices(20.5)},
                            {
                                "type": "spread",
                                "period": 6,
                                "status": "open",
                                "key": "s;6;s;-3.5",
                                "prices": [
                                    {"designation": "home", "price": -110, "points": -3.5},
                                    {"designation": "away", "price": -110, "points": 3.5},
                                ],
                            },
                            {
                                "type": "moneyline",
                                "period": 1,
                                "status": "open",
                                "key": "s;1;m",
                                "prices": [
                                    {"designation": "home", "price": -110},
                                    {"designation": "away", "price": -110},
                                ],
                            },
                            {
                                "type": "moneyline",
                                "period": 2,
                                "status": "open",
                                "key": "s;2;m",
                                "prices": [
                                    {"designation": "home", "price": 100},
                                    {"designation": "away", "price": -120},
                                ],
                            },
                            {
                                "type": "moneyline",
                                "period": 3,
                                "status": "open",
                                "key": "s;3;m",
                                "prices": [
                                    {"designation": "home", "price": -110},
                                    {"designation": "away", "price": -110},
                                ],
                            },
                            {
                                "type": "moneyline",
                                "period": 4,
                                "status": "open",
                                "key": "s;4;m",
                                "prices": [
                                    {"designation": "home", "price": 120},
                                    {"designation": "away", "price": -140},
                                ],
                            },
                            {
                                "type": "moneyline",
                                "period": 5,
                                "status": "open",
                                "key": "s;5;m",
                                "prices": [
                                    {"designation": "home", "price": -105},
                                    {"designation": "draw", "price": 220},
                                    {"designation": "away", "price": -105},
                                ],
                            },
                            {
                                "type": "team_total",
                                "period": 0,
                                "status": "open",
                                "key": "s;0;tt;117.5;home",
                                "prices": prices(117.5),
                            },
                            {
                                "type": "team_total",
                                "period": 0,
                                "status": "open",
                                "key": "s;0;tt;121.5;away",
                                "prices": prices(121.5),
                            },
                            {
                                "type": "team_total",
                                "period": 1,
                                "status": "open",
                                "key": "s;1;tt;56.5;home",
                                "prices": prices(56.5),
                            },
                        ],
                    }
                ]
            },
            "Basketball",
            NOW,
        )
        found = {(quote.period, quote.market, quote.side, quote.key.line) for quote in parsed.quotes}
        self.assertIn(("1H", "Total", "Over", "116.5"), found)
        self.assertIn(("2H", "Total", "Under", "110.5"), found)
        self.assertIn(("Q1", "Total", "Over", "58.5"), found)
        self.assertIn(("Q2", "Total", "Over", "57.5"), found)
        self.assertIn(("Q3", "Total", "Over", "41.5"), found)
        self.assertIn(("Q4", "Spread", "Home", "-3.5"), found)
        self.assertIn(("Q4", "Spread", "Away", "-3.5"), found)
        self.assertIn(("1H", "Moneyline", "Home", ""), found)
        self.assertIn(("2H", "Moneyline", "Away", ""), found)
        self.assertIn(("Q1", "Moneyline", "Home", ""), found)
        self.assertIn(("Q1", "Moneyline", "Away", ""), found)
        self.assertIn(("Q2", "Moneyline", "Home", ""), found)
        self.assertIn(("FT", "HomeTotal", "Over", "117.5"), found)
        self.assertIn(("FT", "AwayTotal", "Under", "121.5"), found)
        q1_home = next(quote for quote in parsed.quotes if quote.period == "Q1" and quote.market == "Moneyline" and quote.side == "Home")
        q2_home = next(quote for quote in parsed.quotes if quote.period == "Q2" and quote.market == "Moneyline" and quote.side == "Home")
        self.assertEqual(q1_home.odds, Decimal("1.909"))
        self.assertEqual(q2_home.odds, Decimal("2.200"))
        self.assertFalse(any(quote.period == "Q3" and quote.market == "Moneyline" for quote in parsed.quotes))
        self.assertFalse(any(quote.side == "Draw" for quote in parsed.quotes))
        self.assertFalse(any(quote.market in {"HomeTotal", "AwayTotal"} and quote.period != "FT" for quote in parsed.quotes))
        self.assertFalse(any(quote.key.line == "20.5" for quote in parsed.quotes))

    def test_games_total_joins_the_parent_matchup_when_parent_id_differs(self):
        parsed = parse_pinnacle(
            {
                "events": [
                    {
                        "id": 1639352445,
                        "type": "matchup",
                        "participants": [
                            {"name": "Charles Broom", "alignment": "home", "state": {"setsWon": 0}},
                            {"name": "Yaroslav Demin", "alignment": "away", "state": {"setsWon": 0}},
                        ],
                        "markets": [
                            {
                                "type": "moneyline",
                                "period": 0,
                                "status": "open",
                                "key": "s;0;m",
                                "prices": [
                                    {"designation": "home", "price": -146},
                                    {"designation": "away", "price": 119},
                                ],
                            },
                            {
                                "type": "moneyline",
                                "period": 1,
                                "status": "open",
                                "key": "s;1;m",
                                "prices": [
                                    {"designation": "home", "price": -110},
                                    {"designation": "away", "price": -110},
                                ],
                            },
                        ],
                    },
                    {
                        "id": 1639352446,
                        "type": "matchup",
                        "parentId": 1639326176,
                        "participants": [
                            {"name": "Charles Broom (Games)", "alignment": "home", "state": {"setsWon": 0}},
                            {"name": "Yaroslav Demin (Games)", "alignment": "away", "state": {"setsWon": 0}},
                        ],
                        "markets": [
                            {
                                "type": "total",
                                "period": 0,
                                "status": "open",
                                "key": "s;0;ou;22.5",
                                "prices": [
                                    {"designation": "over", "price": -105, "points": 22.5},
                                    {"designation": "under", "price": -115, "points": 22.5},
                                ],
                            }
                        ],
                    },
                ]
            },
            "Tennis",
            NOW,
        )
        self.assertEqual({quote.source_event_id for quote in parsed.quotes}, {"1639352445"})
        periods = {quote.period for quote in parsed.quotes if quote.market == "Moneyline"}
        self.assertEqual(periods, {"FT", "Set1"})
        self.assertTrue(any(quote.market == "Total" and quote.key.line == "22.5" for quote in parsed.quotes))

    def test_soccer_full_time_spread_and_tennis_games_spread_keep_separate_keys(self):
        def spread(period, points, away_points, *, draw_points=None):
            prices = [
                {"designation": "home", "price": -110, "points": points},
                {"designation": "away", "price": -110, "points": away_points},
            ]
            if draw_points is not None:
                prices.append({"designation": "draw", "price": 300, "points": draw_points})
            return {
                "type": "spread",
                "period": period,
                "status": "open",
                "key": f"s;{period};s;{points}",
                "prices": prices,
            }

        soccer = parse_pinnacle(
            {
                "events": [
                    {
                        "id": 70,
                        "type": "matchup",
                        "participants": [
                            {"name": "Juventus", "alignment": "home", "state": {"score": 1}},
                            {"name": "Milan", "alignment": "away", "state": {"score": 0}},
                        ],
                        "markets": [
                            spread(0, -0.5, 0.5),
                            spread(1, -0.5, 0.5),
                            spread(0, -1.5, 1.5, draw_points=0),
                            spread(0, -1, 1, draw_points=-1),
                        ],
                    }
                ]
            },
            "Soccer",
            NOW,
        )
        found = {(quote.period, quote.market, quote.side, quote.key.line) for quote in soccer.quotes}
        self.assertIn(("FT", "Spread", "Home", "-0.5"), found)
        self.assertIn(("FT", "Spread", "Away", "-0.5"), found)
        self.assertNotIn(("1H", "Spread", "Home", "-0.5"), found)
        self.assertFalse(any(quote.market == "EuropeanHandicap" and quote.key.line == "-1.5" for quote in soccer.quotes))
        self.assertIn(("FT", "EuropeanHandicap", "Home", "-1"), found)
        self.assertIn(("FT", "EuropeanHandicap", "Draw", "-1"), found)
        self.assertIn(("FT", "EuropeanHandicap", "Away", "-1"), found)

        tennis = parse_pinnacle(
            {
                "events": [
                    {
                        "id": 80,
                        "type": "matchup",
                        "participants": [
                            {"name": "Sinner", "alignment": "home", "state": {"setsWon": 1}},
                            {"name": "Alcaraz", "alignment": "away", "state": {"setsWon": 0}},
                        ],
                        "markets": [spread(0, -1.5, 1.5)],
                    },
                    {
                        "id": 81,
                        "type": "matchup",
                        "parentId": 80,
                        "participants": [
                            {"name": "Sinner (Games)", "alignment": "home", "state": {"setsWon": 1}},
                            {"name": "Alcaraz (Games)", "alignment": "away", "state": {"setsWon": 0}},
                        ],
                        "markets": [
                            spread(0, -1.5, 1.5),
                            spread(1, -2.5, 2.5),
                            {
                                "type": "total",
                                "period": 1,
                                "status": "open",
                                "prices": [
                                    {"designation": "over", "price": -110, "points": 9.5},
                                    {"designation": "under", "price": -110, "points": 9.5},
                                ],
                            },
                        ],
                    },
                ]
            },
            "Tennis",
            NOW,
        )
        games = [quote for quote in tennis.quotes if quote.market == GAME_SPREAD]
        self.assertEqual({quote.key.line for quote in games}, {"-1.5"})
        self.assertTrue(all(quote.period == "FT" and quote.source_event_id == "80" for quote in games))
        self.assertFalse(any(quote.market == SPREAD for quote in tennis.quotes))
        self.assertFalse(any(quote.market == SET_SPREAD for quote in tennis.quotes))
        set_totals = [quote for quote in tennis.quotes if quote.market == "SetTotal"]
        self.assertEqual({(quote.period, quote.key.line) for quote in set_totals}, {("Set1", "9.5")})

    def test_tennis_match_snapshot_keeps_its_set_lines_out_of_the_game_markets(self):
        parsed = parse_pinnacle(
            {
                "events": [
                    {
                        "event_id": 500,
                        "parent_id": 499,
                        "home": "Dalibor Svrcina",
                        "away": "Vitaliy Sachko",
                        "league_name": "ATP Challenger",
                        "event_type": "live",
                        "is_have_odds": True,
                        "periods": {
                            "num_0": {
                                "number": 0,
                                "description": "Match",
                                "spreads": {"-1.5": {"hdp": -1.5, "home": 2.26, "away": 1.4}},
                                "totals": {"2.5": {"points": 2.5, "over": 2.25, "under": 1.55}},
                            }
                        },
                    },
                    {
                        "event_id": 501,
                        "parent_id": 499,
                        "home": "Dalibor Svrcina (Games)",
                        "away": "Vitaliy Sachko (Games)",
                        "league_name": "ATP Challenger",
                        "event_type": "live",
                        "is_have_odds": True,
                        "periods": {
                            "num_0": {
                                "number": 0,
                                "description": "Match",
                                "totals": {"20.5": {"points": 20.5, "over": 1.95, "under": 1.75}},
                            }
                        },
                    },
                ]
            },
            "Tennis",
            NOW,
        )
        totals = [quote for quote in parsed.quotes if quote.market == TOTAL]
        self.assertEqual({(quote.period, quote.key.line) for quote in totals}, {("FT", "20.5")})
        self.assertTrue(all(quote.source_event_id == "500" for quote in totals))
        self.assertTrue(all(quote.home == "Dalibor Svrcina" for quote in parsed.quotes))
        self.assertEqual(
            {(quote.market, quote.period, quote.key.line) for quote in parsed.quotes if quote.market != TOTAL},
            {(SET_SPREAD, "FT", "-1.5"), (SET_TOTAL, "FT", "2.5")},
        )
        self.assertFalse(any(quote.market == GAME_SPREAD for quote in parsed.quotes))

    def test_matchup_double_chance_becomes_full_time_quote(self):
        parsed = parse_pinnacle(
            {
                "events": [
                    {
                        "id": 10,
                        "type": "matchup",
                        "participants": [
                            {"name": "Alianza", "alignment": "home", "state": {"score": 0}},
                            {"name": "Marathon", "alignment": "away", "state": {"score": 0}},
                        ],
                        "markets": [
                            {
                                "type": "moneyline",
                                "period": 0,
                                "status": "open",
                                "key": "s;0;m",
                                "prices": [
                                    {"designation": "home", "price": 150},
                                    {"designation": "away", "price": 180},
                                ],
                            },
                            {
                                "type": "double_chance",
                                "period": 0,
                                "status": "open",
                                "key": "s;0;dc",
                                "prices": [
                                    {"designation": "1x", "price": 120},
                                    {"designation": "x2", "price": -110},
                                    {"designation": "12", "price": 105},
                                ],
                            },
                        ],
                    }
                ]
            },
            "Soccer",
            NOW,
        )
        sides = {(quote.market, quote.side): quote.odds for quote in parsed.quotes}
        self.assertEqual(sides[("DoubleChance", "1X")], Decimal("2.200"))
        self.assertEqual(sides[("DoubleChance", "X2")], Decimal("1.909"))
        self.assertEqual(sides[("DoubleChance", "12")], Decimal("2.050"))
        self.assertEqual(sides[("Moneyline", "Home")], Decimal("2.500"))

    def test_basketball_spread_uses_the_home_line(self):
        parsed = parse_pinnacle(
            {
                "events": [
                    {
                        "id": 20,
                        "type": "matchup",
                        "participants": [
                            {"name": "Satria Muda", "alignment": "home", "state": {"score": 47}},
                            {"name": "Rajawali Medan", "alignment": "away", "state": {"score": 44}},
                        ],
                        "markets": [
                            {
                                "type": "spread",
                                "period": 0,
                                "status": "open",
                                "isAlternate": True,
                                "key": "s;0;s;-22.5",
                                "prices": [
                                    {"designation": "home", "price": -110, "points": -22.5},
                                    {"designation": "away", "price": -110, "points": 22.5},
                                ],
                            },
                            {
                                "type": "spread",
                                "period": 1,
                                "status": "open",
                                "prices": [
                                    {"designation": "home", "price": -105, "points": -1.5},
                                    {"designation": "away", "price": -115, "points": 1.5},
                                ],
                            },
                            {
                                "type": "spread",
                                "period": 0,
                                "status": "open",
                                "prices": [
                                    {"designation": "home", "price": -120, "points": -3.5},
                                    {"designation": "away", "price": 100, "points": 3.0},
                                ],
                            },
                        ],
                    }
                ]
            },
            "Basketball",
            NOW,
        )
        full_time = [quote for quote in parsed.quotes if quote.market == SPREAD and quote.period == "FT"]
        half = [quote for quote in parsed.quotes if quote.market == SPREAD and quote.period == "1H"]
        self.assertEqual(len(full_time), 2)
        self.assertTrue(all(quote.key.line == "-22.5" and quote.odds == Decimal("1.909") for quote in full_time))
        self.assertEqual({quote.side for quote in full_time}, {HOME, AWAY})
        self.assertEqual({(quote.side, quote.key.line) for quote in half}, {(HOME, "-1.5"), (AWAY, "-1.5")})

        soccer = parse_pinnacle(
            {
                "events": [
                    {
                        "id": 21,
                        "type": "matchup",
                        "participants": [
                            {"name": "Alianza", "alignment": "home", "state": {"score": 0}},
                            {"name": "Marathon", "alignment": "away", "state": {"score": 0}},
                        ],
                        "markets": [
                            {
                                "type": "spread",
                                "period": 0,
                                "status": "open",
                                "prices": [
                                    {"designation": "home", "price": -110, "points": -0.5},
                                    {"designation": "away", "price": -110, "points": 0.5},
                                ],
                            }
                        ],
                    }
                ]
            },
            "Soccer",
            NOW,
        )
        soccer_spread = {(quote.period, quote.market, quote.side, quote.key.line) for quote in soccer.quotes}
        self.assertEqual(
            soccer_spread,
            {("FT", "Spread", "Home", "-0.5"), ("FT", "Spread", "Away", "-0.5")},
        )


class ParseCountTests(unittest.TestCase):
    """A payload that brings nothing says where its events went."""

    def test_the_counts_name_every_filter(self):
        payload = {
            "events": [
                {
                    "event_id": 1,
                    "home": "Lakers",
                    "away": "Celtics",
                    "event_type": "live",
                    "is_have_odds": True,
                    "periods": {
                        "num_0": {
                            "number": 0,
                            "description": "Match",
                            "money_line": {"home": 1.5, "away": 2.5},
                        }
                    },
                },
                {"event_id": 2, "home": "A", "away": "B", "event_type": "live", "is_have_odds": False},
                {"event_id": 3, "home": "C", "away": "D", "event_type": "live", "is_have_odds": True},
                {"event_id": 4, "home": "E", "away": "F", "event_type": "prematch", "is_have_odds": True},
            ]
        }
        parsed = parse_pinnacle(payload, "Basketball", NOW)
        self.assertEqual(parsed.counts["events"], 4)
        self.assertEqual(parsed.counts["no_odds"], 1)
        self.assertEqual(parsed.counts["no_periods"], 1)
        self.assertEqual(parsed.counts["not_live"], 1)
        self.assertEqual(parsed.counts["parents"], 1)
        self.assertEqual(parsed.counts["quotes"], 2)

    def test_a_missing_payload_is_counted_too(self):
        self.assertEqual(parse_pinnacle(None, "Basketball", NOW).counts, {"payload": 0})
        self.assertEqual(
            parse_pinnacle({"stale": True}, "Basketball", NOW).counts, {"stale": 1}
        )


if __name__ == "__main__":
    unittest.main()
