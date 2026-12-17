import base64
import hashlib
import json
import logging
import os
import shutil
import socket
import struct
import tempfile
import threading
import time
import unittest
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path
from unittest.mock import patch

from surebet_scanner.board import QuoteBoard
from surebet_scanner.config import Settings
from surebet_scanner.goldbet import parse_goldbet
import surebet_scanner.goldbet_live as goldbet_live
from surebet_scanner.goldbet_live import (
    HOME_URL,
    LIVE_URL,
    BASKETBALL_OVERVIEW_IDS,
    BASKETBALL_OVERVIEW_PAUSE,
    OTHER_OVERVIEW_IDS,
    OVERVIEW_IDS,
    DETAIL_REFRESH,
    OVERVIEW_PAUSE,
    REOPEN_PAUSE,
    CdpConnection,
    GoldbetLiveSource,
    GoldbetSessionDead,
    LiveEvent,
    ProxyAuthError,
    _already_fetched,
    _period_of,
    apply_detail,
    edge_launch_args,
    leo_payload,
    markets_to_items,
    parse_leo,
    proxy_config,
    proxy_extension_config,
    run_session,
    write_proxy_extension,
)
from surebet_scanner import markets as market_table
from surebet_scanner.models import AWAY, DRAW, HOME, OVER, UNDER
from surebet_scanner.scanner import build

ROOT = Path(__file__).resolve().parents[1]
NOW = datetime(2026, 10, 20, 3, 0, tzinfo=timezone.utc)


def _load(name: str):
    return json.loads((ROOT / "samples" / name).read_text(encoding="utf-8"))


def _priced_soccer(home_odds: str):
    payload = _load("goldbet_leo.json")
    for row in payload["leo"][0]["mktWbG"]["1x2"]["ms"]["main"]["asl"]:
        if row["sn"] == "1":
            row["ov"] = float(home_odds)
    return payload


def _moneyline_leo():
    payload = _load("goldbet_leo.json")
    payload["leo"][0]["mktWbG"].pop("hcp")
    return payload


def _handicap_detail():
    return {
        "hs": 1,
        "as": 0,
        "mktWbD": {
            "h": {
                "mn": "Handicap",
                "ms": {
                    "line": {
                        "sl": "-1.5",
                        "asl": [
                            {"sn": "1", "ov": 1.8, "ms": 1, "sNL": ""},
                            {"sn": "2", "ov": 2.0, "ms": 1, "sNL": ""},
                        ],
                    }
                },
            }
        },
    }


def _tennis_totals(markets: dict) -> dict:
    return {"hs": 1, "as": 1, "mktWbD": markets}


def _tennis_event():
    return parse_leo(
        {
            "leo": [
                {
                    "enm": "Sinner - Alcaraz",
                    "snm": "tennis",
                    "sid": "5",
                    "eid": "20",
                    "tdsc": "ATP",
                    "mktWbG": {},
                }
            ]
        }
    ).events[0]


def _total_market(name: str, lines: dict) -> dict:
    return {
        "mn": name,
        "ms": {
            str(line): {
                "sl": line,
                "asl": [
                    {"sn": "Over", "ov": over, "ms": 1, "sNL": ""},
                    {"sn": "Under", "ov": under, "ms": 1, "sNL": ""},
                ],
            }
            for line, (over, under) in lines.items()
        },
    }


class ParserTests(unittest.TestCase):
    def test_leo_keeps_main_lines_and_drops_locked_short_and_unknown(self):
        parsed = parse_leo(_load("goldbet_leo.json"))
        self.assertEqual(parsed.bad_names, ["Solo Nome"])
        self.assertEqual(parsed.unknown_labels, ["Mercato Sconosciuto"])
        self.assertEqual(len(parsed.events), 1)
        event = parsed.events[0]
        self.assertEqual((event.home, event.away, event.score, event.sport), ("Juventus", "Milan", "1-0", "Soccer"))
        quotes = parse_goldbet({"ok": True, "items": event.list_items}, NOW)
        money = {quote.side: quote.odds for quote in quotes.quotes if quote.market == "Moneyline"}
        self.assertEqual(money["Home"], Decimal("2.100"))
        self.assertEqual(money["Draw"], Decimal("3.400"))
        self.assertNotIn("Away", money)
        over = next(quote for quote in quotes.quotes if quote.side == OVER)
        self.assertEqual(over.odds, Decimal("1.950"))
        self.assertEqual(over.key.line, "2.5")
        self.assertFalse(any(quote.side == "Under" for quote in quotes.quotes))
        spreads = [quote for quote in quotes.quotes if quote.market == "Spread"]
        self.assertEqual({quote.side for quote in spreads}, {HOME, AWAY})
        self.assertTrue(all(quote.key.line == "-1.5" for quote in spreads))
        self.assertTrue(all(quote.score == "1-0" for quote in quotes.quotes))
        self.assertTrue(all(quote.odds > 1 for quote in quotes.quotes))

    def test_insert_ids_follow_the_quote_and_detail_fills_aams(self):
        parsed = parse_leo(
            {
                "leo": [
                    {
                        "enm": "Home - Away",
                        "snm": "basket",
                        "sid": "2",
                        "eid": "31",
                        "tdsc": "NBA",
                        "tid": 99,
                        "hs": 10,
                        "as": 8,
                        "scrbrd": {"t1": "Home Club", "t2": "Away Club", "mS1": 10, "mS2": 8},
                        "mktWbG": {
                            "ml": {
                                "mn": "Testa A Testa",
                                "ms": {
                                    "0": {
                                        "sl": 0,
                                        "asl": [
                                            {"sn": "1", "ov": 1.9, "ms": 1, "si": 11, "oi": 22, "mi": 33, "mti": 44, "sNL": "0"},
                                            {"sn": "2", "ov": 1.9, "ms": 1, "si": 12, "oi": 23, "mi": 34, "mti": 45, "sNL": "0"},
                                        ],
                                    }
                                },
                            }
                        },
                    }
                ]
            }
        )
        event = parsed.events[0]
        quotes = parse_goldbet({"ok": True, "items": event.list_items}, NOW).quotes
        home = next(quote for quote in quotes if quote.side == HOME)
        self.assertEqual(home.goldbet.sel_id, "11")
        self.assertEqual(home.goldbet.odds_id, "22")
        self.assertEqual(home.goldbet.mark_id, "33")
        self.assertEqual(home.goldbet.mark_type_id, "44")
        self.assertEqual(home.goldbet.sel_name, "1")
        self.assertEqual(home.goldbet.spread_id, "0")
        self.assertEqual(home.goldbet.mark_name, "Testa A Testa")
        self.assertEqual(home.goldbet.event_id, "31")
        self.assertEqual(home.goldbet.discipline_id, "2")
        self.assertEqual(home.goldbet.tournament_id, "99")
        self.assertEqual(home.goldbet.aams_id, "")
        self.assertEqual(home.goldbet.event_name, "Home - Away")
        self.assertEqual(home.goldbet.sport_name, "basket")
        self.assertEqual(home.goldbet.first_team, "Home Club")
        self.assertEqual(home.goldbet.second_team, "Away Club")
        self.assertEqual(home.goldbet.league_name, "NBA")
        detail = apply_detail(
            event,
            {
                "eid": "31",
                "sid": "2",
                "aid": "AAMS1",
                "tid": 99,
                "enm": "Home - Away",
                "snm": "basket",
                "tdsc": "NBA",
                "scrbrd": {"t1": "Home Club", "t2": "Away Club", "mS1": 12, "mS2": 9},
                "mktWbD": {
                    "ml": {
                        "mn": "Testa A Testa",
                        "ms": {
                            "0": {
                                "asl": [
                                    {"sn": "1", "ov": 1.85, "ms": 1, "si": 11, "oi": 220, "mi": 33, "mti": 44, "sNL": "0"},
                                    {"sn": "2", "ov": 1.95, "ms": 1, "si": 12, "oi": 230, "mi": 34, "mti": 45, "sNL": "0"},
                                ]
                            }
                        },
                    }
                },
            },
        )
        refreshed = parse_goldbet({"ok": True, "items": detail[1]}, NOW).quotes
        home = next(quote for quote in refreshed if quote.side == HOME)
        self.assertEqual(home.goldbet.aams_id, "AAMS1")
        self.assertEqual(home.goldbet.odds_id, "220")
        self.assertEqual(home.odds, Decimal("1.850"))

    def test_full_time_double_chance_keeps_three_sides(self):
        parsed = parse_leo(
            {
                "leo": [
                    {
                        "enm": "Alianza - Marathon",
                        "snm": "calcio",
                        "sid": "1",
                        "eid": "10",
                        "tdsc": "Cup",
                        "hs": 0,
                        "as": 0,
                        "mktWbG": {
                            "dc": {
                                "mn": "Doppia Chance",
                                "ms": {
                                    "main": {
                                        "asl": [
                                            {"sn": "1X", "ov": 1.4, "ms": 1},
                                            {"sn": "X2", "ov": 1.5, "ms": 1},
                                            {"sn": "12", "ov": 1.6, "ms": 1},
                                        ]
                                    }
                                },
                            },
                            "half": {
                                "mn": "Doppia Chance 1° Tempo",
                                "ms": {"main": {"asl": [{"sn": "1X", "ov": 1.3, "ms": 1}]}},
                            },
                            "btts": {
                                "mn": "Gol/No Gol",
                                "ms": {"main": {"asl": [{"sn": "Gol", "ov": 1.8, "ms": 1}]}},
                            },
                        },
                    }
                ]
            }
        )
        # Both teams to score is not on any board, and the allowlist says so out loud
        # instead of reading the name as a Double Chance.
        self.assertEqual(parsed.unknown_labels, ["Gol/No Gol"])
        quotes = parse_goldbet({"ok": True, "items": parsed.events[0].list_items}, NOW)
        self.assertEqual(
            {(quote.market, quote.side, quote.period) for quote in quotes.quotes},
            {
                ("DoubleChance", "1X", "FT"),
                ("DoubleChance", "X2", "FT"),
                ("DoubleChance", "12", "FT"),
                ("DoubleChance", "1X", "1H"),
            },
        )

    def test_soccer_half_and_team_totals_keep_their_own_keys(self):
        parsed = parse_leo(
            {
                "leo": [
                    {
                        "enm": "Long An - Thai Nguyen",
                        "snm": "calcio",
                        "sid": "1",
                        "eid": "20",
                        "tdsc": "Cup",
                        "hs": 0,
                        "as": 0,
                        "mktWbG": {
                            "ml": {
                                "mn": "1X2 Primo Tempo",
                                "ms": {
                                    "main": {
                                        "sl": 0,
                                        "asl": [
                                            {"sn": "1", "ov": 2.2, "ms": 1},
                                            {"sn": "X", "ov": 3.1, "ms": 1},
                                            {"sn": "2", "ov": 3.4, "ms": 1},
                                        ],
                                    }
                                },
                            },
                            "hand": {
                                "mn": "1X2 Hand",
                                "ms": {
                                    "main": {
                                        "sl": 1,
                                        "asl": [
                                            {"sn": "1", "ov": 2.4, "ms": 1},
                                            {"sn": "X", "ov": 3.2, "ms": 1},
                                            {"sn": "2", "ov": 2.6, "ms": 1},
                                        ],
                                    }
                                },
                            },
                            "half_total": {
                                "mn": "Under/Over 1° Tempo",
                                "ms": {"main": {"sl": 1.5, "asl": [{"sn": "Over", "ov": 1.9, "ms": 1}, {"sn": "Under", "ov": 1.9, "ms": 1}]}},
                            },
                            "home": {
                                "mn": "Under/Over Casa",
                                "ms": {"main": {"sl": 0.5, "asl": [{"sn": "Over", "ov": 1.8, "ms": 1}, {"sn": "Under", "ov": 1.9, "ms": 1}]}},
                            },
                            "away_half": {
                                "mn": "U/O Ospite 1°T",
                                "ms": {"main": {"sl": 0.5, "asl": [{"sn": "Over", "ov": 2.1, "ms": 1}, {"sn": "Under", "ov": 1.7, "ms": 1}]}},
                            },
                        },
                    }
                ]
            }
        )
        quotes = parse_goldbet({"ok": True, "items": parsed.events[0].list_items}, NOW)
        found = {(quote.period, quote.market, quote.side, quote.key.line) for quote in quotes.quotes}
        self.assertIn(("1H", "Moneyline", "Home", ""), found)
        self.assertIn(("1H", "Moneyline", "Draw", ""), found)
        self.assertIn(("1H", "Moneyline", "Away", ""), found)
        self.assertIn(("1H", "Total", "Over", "1.5"), found)
        self.assertIn(("FT", "HomeTotal", "Over", "0.5"), found)
        self.assertIn(("1H", "AwayTotal", "Under", "0.5"), found)
        # The book sends the full time three way handicap as "1X2 Hand"; the positive
        # line arrives with a plus sign and is kept as a plain number.
        self.assertIn(("FT", "EuropeanHandicap", "Home", "1"), found)
        self.assertFalse(any(quote.market == "Moneyline" and quote.period == "FT" for quote in quotes.quotes))

    def test_bare_soccer_under_over_reads_half_from_selection_labels(self):
        rules = market_table.goldbet_label("Soccer", "Under/Over")
        self.assertEqual(rules[0], "total")
        self.assertEqual(rules[1], market_table.ANY_PERIOD)
        self.assertEqual(
            _period_of(market_table.ANY_PERIOD, [{"sNL": "1° Tempo"}, {"sNL": "1° Tempo"}]),
            "1H",
        )
        event = LiveEvent(
            sport="Soccer",
            sid="1",
            event_id="10",
            league="Serie A",
            home="Inter",
            away="Milan",
            score="0-0",
        )
        items, refused = markets_to_items(
            {
                "uo": {
                    "mn": "Under/Over",
                    "ms": {
                        "line": {
                            "sl": "1.5",
                            "asl": [
                                {"sn": "Over", "ov": 1.95, "ms": 1, "sNL": "Primo Tempo"},
                                {"sn": "Under", "ov": 1.90, "ms": 1, "sNL": "Primo Tempo"},
                            ],
                        }
                    },
                }
            },
            event,
        )
        self.assertEqual(refused, [])
        quotes = parse_goldbet({"ok": True, "items": items}, NOW)
        self.assertEqual(
            {(quote.period, quote.market, quote.side, quote.key.line) for quote in quotes.quotes},
            {("1H", "Total", OVER, "1.5"), ("1H", "Total", UNDER, "1.5")},
        )

    def test_unchanged_goldbet_odds_refresh_confirmation_but_keep_change_time(self):
        source = GoldbetLiveSource(runner=lambda _source: None, now=lambda: NOW)
        event = LiveEvent(
            sport="Soccer",
            sid="1",
            event_id="10",
            league="Serie A",
            home="Inter",
            away="Milan",
            score="0-0",
        )
        items, _refused = markets_to_items(
            {
                "uo": {
                    "mn": "Under/Over",
                    "ms": {
                        "line": {
                            "sl": "2.5",
                            "asl": [
                                {"sn": "Over", "ov": 1.95, "ms": 1, "sNL": ""},
                                {"sn": "Under", "ov": 1.90, "ms": 1, "sNL": ""},
                            ],
                        }
                    },
                }
            },
            event,
        )
        board = QuoteBoard()
        source._board = board
        source._sport_gen["Soccer"] = 1
        source._remember_quotes("Soccer", items, NOW, 1)
        first = [
            quote
            for quote in board.active(NOW, timedelta(seconds=30))
            if quote.market == "Total" and quote.side == OVER
        ][0]
        self.assertEqual(first.received_at, NOW)
        self.assertEqual(first.price_changed_at, NOW)
        later = NOW + timedelta(seconds=4)
        source._sport_gen["Soccer"] = 2
        source._remember_quotes("Soccer", items, later, 2)
        again = [
            quote
            for quote in board.active(later, timedelta(seconds=30))
            if quote.market == "Total" and quote.side == OVER
        ][0]
        self.assertEqual(again.odds, Decimal("1.95"))
        self.assertEqual(again.received_at, later)
        self.assertEqual(again.price_changed_at, NOW)

    def test_detail_confirmation_refreshes_only_its_own_event(self):
        source = GoldbetLiveSource(runner=lambda _source: None, now=lambda: NOW)
        first = LiveEvent(
            sport="Soccer", sid="1", event_id="10", league="Serie A",
            home="Inter", away="Milan", score="0-0",
        )
        second = LiveEvent(
            sport="Soccer", sid="1", event_id="11", league="Serie A",
            home="Roma", away="Lazio", score="1-0",
        )
        market = {
            "mn": "Under/Over",
            "ms": {
                "line": {
                    "sl": "2.5",
                    "asl": [
                        {"sn": "Over", "ov": 1.95, "ms": 1, "sNL": ""},
                        {"sn": "Under", "ov": 1.90, "ms": 1, "sNL": ""},
                    ],
                }
            },
        }
        items_a, _ = markets_to_items({"uo": market}, first)
        items_b, _ = markets_to_items({"uo": market}, second)
        board = QuoteBoard()
        source._board = board
        source._sport_gen["Soccer"] = 1
        source._remember_quotes("Soccer", items_a + items_b, NOW, 1, {"10", "11"})
        later = NOW + timedelta(seconds=4)
        source._sport_gen["Soccer"] = 2
        source._remember_quotes("Soccer", items_a + items_b, later, 2, {"10"})
        quotes = {
            quote.source_event_id: quote
            for quote in board.active(later, timedelta(seconds=30))
            if quote.side == OVER
        }
        self.assertEqual(quotes["10"].received_at, later)
        self.assertEqual(quotes["10"].price_changed_at, NOW)
        self.assertEqual(quotes["11"].received_at, NOW)
        self.assertEqual(quotes["11"].price_changed_at, NOW)

    def test_tennis_match_winner_is_full_time_moneyline(self):
        parsed = parse_leo(
            {
                "leo": [
                    {
                        "enm": "Bucsa - Joint",
                        "snm": "tennis",
                        "sid": "5",
                        "eid": "20",
                        "tdsc": "WTA",
                        "mktWbG": {
                            "match": {
                                "mn": "Vincente Incontro (escl. ritiro)",
                                "ms": {
                                    "main": {
                                        "asl": [
                                            {"sn": "1", "ov": 1.35, "ms": 1},
                                            {"sn": "2", "ov": 3.05, "ms": 1},
                                        ]
                                    }
                                },
                            },
                            "set": {
                                "mn": "Vincente (escl. ritiro) Set",
                                "ms": {"2": {"asl": [{"sn": "1", "ov": 1.8, "ms": 1}, {"sn": "2", "ov": 1.9, "ms": 1}]}},
                            },
                            "game": {
                                "mn": "T/T Set 3 Gioco 4",
                                "ms": {"main": {"asl": [{"sn": "1", "ov": 1.47, "ms": 1}, {"sn": "2", "ov": 2.5, "ms": 1}]}},
                            },
                        },
                    }
                ]
            }
        )
        quotes = parse_goldbet({"ok": True, "items": parsed.events[0].list_items}, NOW)
        self.assertEqual(
            {(quote.market, quote.side, quote.period, quote.odds) for quote in quotes.quotes},
            {
                ("Moneyline", "Home", "FT", Decimal("1.350")),
                ("Moneyline", "Away", "FT", Decimal("3.050")),
                ("Moneyline", "Home", "Set2", Decimal("1.800")),
                ("Moneyline", "Away", "Set2", Decimal("1.900")),
            },
        )

    def test_scoreboard_uses_match_points_and_tennis_sets(self):
        soccer = parse_leo(
            {
                "leo": [
                    {
                        "enm": "Boyaca Chico - Junior",
                        "snm": "calcio",
                        "sid": "1",
                        "eid": "16434123",
                        "tdsc": "Colombia",
                        "scrbrd": {
                            "eventPhaseDesc": "SECOND_HALF",
                            "mS1": "1",
                            "mS2": "0",
                            "tS1": ["1"],
                            "tS2": ["0"],
                        },
                        "mktWbG": {},
                    }
                ]
            }
        )
        self.assertEqual(soccer.events[0].score, "1-0")
        tennis = parse_leo(
            {
                "leo": [
                    {
                        "enm": "Camacho, Emilio - Veliz, Angel",
                        "snm": "tennis",
                        "sid": "5",
                        "eid": "16428279",
                        "tdsc": "ATP",
                        "scrbrd": {
                            "eventPhaseDesc": "SECOND_SET",
                            "mS1": "15",
                            "mS2": "30",
                            "tS1": ["7", "2", "15"],
                            "tS2": ["6", "3", "30"],
                        },
                        "mktWbG": {},
                    }
                ]
            }
        )
        self.assertEqual(tennis.events[0].score, "1-0")

    def test_detail_updates_price_period_and_drops_colliding_tennis_lines(self):
        event = parse_leo(
            {
                "leo": [
                    {
                        "enm": "Sinner - Alcaraz",
                        "snm": "tennis",
                        "sid": "5",
                        "eid": "20",
                        "tdsc": "ATP",
                        "mktWbG": {},
                    }
                ]
            }
        ).events[0]
        applied = apply_detail(event, _load("goldbet_detail.json"))
        self.assertIsNotNone(applied)
        score, items, labels = applied
        self.assertEqual(score, "1-1")
        self.assertEqual(labels, [])
        quotes = parse_goldbet({"ok": True, "items": items}, NOW)
        games = [quote for quote in quotes.quotes if quote.market == "GameSpread"]
        sets = [quote for quote in quotes.quotes if quote.market == "SetSpread"]
        self.assertTrue(games and sets)
        self.assertTrue(all(quote.key.line == "-1.5" for quote in games + sets))
        self.assertNotEqual(games[0].key, sets[0].key)
        self.assertFalse(any(quote.market == "Spread" for quote in quotes.quotes))
        totals = [quote for quote in quotes.quotes if quote.side == OVER]
        self.assertEqual(len(totals), 1)
        self.assertEqual(totals[0].key.line, "22.5")
        sets = [quote for quote in quotes.quotes if quote.period == "Set1"]
        self.assertEqual({quote.side for quote in sets}, {HOME, AWAY})
        self.assertTrue(all(quote.score == "1-1" for quote in quotes.quotes))

    def test_tennis_total_sets_and_player_games_stay_out_of_the_full_time_total(self):
        applied = apply_detail(
            _tennis_event(),
            _tennis_totals(
                {
                    "match": _total_market("Numero Totale Giochi", {"20.5": (2.35, 1.55), "22.5": (1.90, 1.92)}),
                    "sets": _total_market("U/O Set Totali", {"2.5": (2.15, 1.60)}),
                    "one": _total_market("Giocat. 1 U/O Giochi", {"12.5": (2.10, 1.60)}),
                    "two": _total_market("Giocat. 2 U/O Giochi", {"9.5": (1.80, 1.85)}),
                }
            ),
        )
        self.assertIsNotNone(applied)
        quotes = parse_goldbet({"ok": True, "items": applied[1]}, NOW)
        totals = [quote for quote in quotes.quotes if quote.period == "FT" and quote.market == "Total"]
        self.assertEqual({quote.key.line for quote in totals}, {"20.5", "22.5"})
        self.assertEqual({quote.side for quote in totals}, {OVER, UNDER})

    def test_tennis_set_total_uses_the_set_total_market(self):
        applied = apply_detail(
            _tennis_event(),
            _tennis_totals({"games": _total_market("U/O Giochi Set 1", {"9.5": (1.82, 1.86)})}),
        )
        self.assertIsNotNone(applied)
        quotes = parse_goldbet({"ok": True, "items": applied[1]}, NOW)
        self.assertEqual(
            {(quote.period, quote.market, quote.side, quote.key.line) for quote in quotes.quotes},
            {("Set1", "SetTotal", OVER, "9.5"), ("Set1", "SetTotal", UNDER, "9.5")},
        )

    def test_duplicate_tennis_set_totals_keep_one_price(self):
        same = {
            "a": _total_market("U/O Game Set 1", {"9.5": (1.82, 1.86)}),
            "b": _total_market("U/O Giochi Set 1", {"9.5": (1.82, 1.86)}),
        }
        applied = apply_detail(_tennis_event(), _tennis_totals(same))
        self.assertIsNotNone(applied)
        quotes = parse_goldbet({"ok": True, "items": applied[1]}, NOW)
        self.assertEqual(len(quotes.quotes), 2)

        clash = {
            "a": _total_market("U/O Game Set 1", {"9.5": (1.82, 1.86)}),
            "b": _total_market("U/O Giochi Set 1", {"9.5": (1.50, 2.30)}),
        }
        applied = apply_detail(_tennis_event(), _tennis_totals(clash))
        self.assertIsNotNone(applied)
        self.assertEqual(parse_goldbet({"ok": True, "items": applied[1]}, NOW).quotes, [])

    def test_three_way_handicap_is_dropped_and_game_handicap_stays_separate(self):
        parsed = parse_leo(
            {
                "leo": [
                    {
                        "enm": "Juventus - Milan",
                        "snm": "calcio",
                        "sid": "1",
                        "eid": "11",
                        "tdsc": "Serie A",
                        "hs": 0,
                        "as": 0,
                        "mktWbG": {
                            "hcp": {
                                "mn": "Handicap",
                                "ms": {
                                    "line": {
                                        "sl": "-0.5",
                                        "asl": [
                                            {"sn": "1", "ov": 1.85, "ms": 1, "sNL": ""},
                                            {"sn": "2", "ov": 1.95, "ms": 1, "sNL": ""},
                                        ],
                                    }
                                },
                            },
                            "plain": {
                                "mn": "Handicap",
                                "ms": {
                                    "line": {
                                        "sl": "-2",
                                        "asl": [
                                            {"sn": "1", "ov": 2.40, "ms": 1, "sNL": ""},
                                            {"sn": "X", "ov": 3.10, "ms": 1, "sNL": ""},
                                            {"sn": "2", "ov": 2.70, "ms": 1, "sNL": ""},
                                        ],
                                    }
                                },
                            },
                            "three": {
                                "mn": "Handicap 1X2",
                                "ms": {
                                    "line": {
                                        "sl": "-1",
                                        "asl": [
                                            {"sn": "1", "ov": 2.10, "ms": 1, "sNL": ""},
                                            {"sn": "X", "ov": 3.40, "ms": 1, "sNL": ""},
                                            {"sn": "2", "ov": 3.20, "ms": 1, "sNL": ""},
                                        ],
                                    }
                                },
                            },
                        },
                    }
                ]
            }
        )
        quotes = parse_goldbet({"ok": True, "items": parsed.events[0].list_items}, NOW)
        spreads = [quote for quote in quotes.quotes if quote.market == "Spread"]
        self.assertEqual({(quote.side, quote.key.line) for quote in spreads}, {(HOME, "-0.5"), (AWAY, "-0.5")})
        self.assertFalse(any(quote.market in {"GameSpread", "SetSpread"} for quote in quotes.quotes))
        european = [quote for quote in quotes.quotes if quote.market == "EuropeanHandicap"]
        self.assertEqual(
            {(quote.side, quote.key.line) for quote in european},
            {(HOME, "-1"), (DRAW, "-1"), (AWAY, "-1"), (HOME, "-2"), (DRAW, "-2"), (AWAY, "-2")},
        )

    def test_half_and_quarter_follow_description(self):
        event = parse_leo(
            {
                "leo": [
                    {
                        "enm": "Lakers - Celtics",
                        "snm": "basket",
                        "sid": "2",
                        "eid": "30",
                        "tdsc": "NBA",
                        "hs": 20,
                        "as": 18,
                        "mktWbG": {
                            "q": {
                                "mn": "Money Line",
                                "ms": {
                                    "a": {
                                        "asl": [
                                            {"sn": "1", "ov": 1.8, "ms": 1, "sNL": "1st Quarter"},
                                            {"sn": "2", "ov": 2.0, "ms": 1, "sNL": "1st Quarter"},
                                        ]
                                    }
                                },
                            },
                            "h": {
                                "mn": "DNB 1° Tempo",
                                "ms": {
                                    "a": {
                                        "asl": [
                                            {"sn": "1", "ov": 1.8, "ms": 1, "sNL": ""},
                                            {"sn": "2", "ov": 1.9, "ms": 1, "sNL": ""},
                                        ]
                                    }
                                },
                            },
                            "three": {
                                "mn": "1X2 1° Tempo",
                                "ms": {
                                    "a": {
                                        "asl": [
                                            {"sn": "1", "ov": 2.2, "ms": 1, "sNL": ""},
                                            {"sn": "X", "ov": 3.1, "ms": 1, "sNL": ""},
                                            {"sn": "2", "ov": 2.4, "ms": 1, "sNL": ""},
                                        ]
                                    }
                                },
                            },
                        },
                    }
                ]
            }
        ).events[0]
        quotes = parse_goldbet({"ok": True, "items": event.list_items}, NOW).quotes
        self.assertEqual({quote.period for quote in quotes if quote.sport == "Basketball"}, {"Q1", "1H"})
        quarter = [quote for quote in quotes if quote.period == "Q1"]
        self.assertEqual({quote.market for quote in quarter}, {"Moneyline"})
        self.assertEqual({quote.side for quote in quarter}, {"Home", "Away"})
        half = [quote for quote in quotes if quote.period == "1H"]
        self.assertEqual({quote.side for quote in half}, {"Home", "Away"})
        self.assertFalse(any(quote.side == "Draw" for quote in quotes))
        self.assertTrue(all(quote.score == "20-18" for quote in quotes))

    def test_basketball_dnb_and_team_totals_skip_three_way_lines(self):
        parsed = parse_leo(
            {
                "leo": [
                    {
                        "enm": "Pelicans - Nuggets",
                        "snm": "basket",
                        "sid": "2",
                        "eid": "31",
                        "tdsc": "NBA",
                        "hs": 20,
                        "as": 18,
                        "mktWbG": {
                            "ml": {
                                "mn": "Testa A Testa",
                                "ms": {"0": {"sl": 0, "asl": [{"sn": "1", "ov": 1.9, "ms": 1}, {"sn": "2", "ov": 1.9, "ms": 1}]}},
                            },
                            "band": {
                                "mn": "1X2 Basket (5,5 Punti) - No Supp.",
                                "ms": {
                                    "0": {
                                        "sl": 0,
                                        "asl": [
                                            {"sn": "1 ", "ov": 2.4, "ms": 1},
                                            {"sn": "X ", "ov": 8.0, "ms": 1},
                                            {"sn": "2 ", "ov": 2.5, "ms": 1},
                                        ],
                                    }
                                },
                            },
                            "dnb": {
                                "mn": "DNB 2° Tempo",
                                "ms": {"0": {"sl": 0, "asl": [{"sn": "1", "ov": 1.85, "ms": 1}, {"sn": "2", "ov": 1.85, "ms": 1}]}},
                            },
                            "q": {
                                "mn": "1X2 - 1° Quarto (2,5 pt)",
                                "ms": {
                                    "0": {
                                        "sl": 0,
                                        "asl": [
                                            {"sn": "1", "ov": 2.1, "ms": 1},
                                            {"sn": "X", "ov": 6.0, "ms": 1},
                                            {"sn": "2", "ov": 2.2, "ms": 1},
                                        ],
                                    }
                                },
                            },
                            "half": {
                                "mn": "Over/Under 1° Tempo",
                                "ms": {"115.5": {"sl": 115.5, "asl": [{"sn": "Over", "ov": 1.9, "ms": 1}, {"sn": "Under", "ov": 1.9, "ms": 1}]}},
                            },
                            "hspread": {
                                "mn": "T/T Handicap 2° Tempo",
                                "ms": {"-3.5": {"sl": -3.5, "asl": [{"sn": "1", "ov": 1.87, "ms": 1}, {"sn": "2", "ov": 1.87, "ms": 1}]}},
                            },
                            "qtotal": {
                                "mn": "Under/Over 4° Quarto",
                                "ms": {"36.5": {"sl": 36.5, "asl": [{"sn": "Under", "ov": 1.9, "ms": 1}, {"sn": "Over", "ov": 1.9, "ms": 1}]}},
                            },
                            "qspread": {
                                "mn": "T/T Handicap 3° Quarto",
                                "ms": {"-2.5": {"sl": -2.5, "asl": [{"sn": "1", "ov": 1.9, "ms": 1}, {"sn": "2", "ov": 1.9, "ms": 1}]}},
                            },
                            "home": {
                                "mn": "U/O Casa",
                                "ms": {"117.5": {"sl": 117.5, "asl": [{"sn": "Over", "ov": 1.9, "ms": 1}, {"sn": "Under", "ov": 1.9, "ms": 1}]}},
                            },
                            "away": {
                                "mn": "U/O Ospite",
                                "ms": {"121.5": {"sl": 121.5, "asl": [{"sn": "Over", "ov": 1.9, "ms": 1}, {"sn": "Under", "ov": 1.9, "ms": 1}]}},
                            },
                            "half_home": {
                                "mn": "U/O Casa 1° Tempo",
                                "ms": {"56.5": {"sl": 56.5, "asl": [{"sn": "Over", "ov": 1.9, "ms": 1}, {"sn": "Under", "ov": 1.9, "ms": 1}]}},
                            },
                        },
                    }
                ]
            }
        )
        quotes = parse_goldbet({"ok": True, "items": parsed.events[0].list_items}, NOW)
        found = {(quote.period, quote.market, quote.side, quote.key.line) for quote in quotes.quotes}
        self.assertIn(("FT", "Moneyline", "Home", ""), found)
        self.assertIn(("2H", "Moneyline", "Away", ""), found)
        self.assertIn(("1H", "Total", "Over", "115.5"), found)
        self.assertIn(("2H", "Spread", "Home", "-3.5"), found)
        self.assertIn(("Q4", "Total", "Under", "36.5"), found)
        self.assertIn(("Q3", "Spread", "Away", "-2.5"), found)
        self.assertIn(("FT", "HomeTotal", "Over", "117.5"), found)
        self.assertIn(("FT", "AwayTotal", "Under", "121.5"), found)
        self.assertFalse(any(quote.side == "Draw" for quote in quotes.quotes))
        self.assertFalse(any(quote.market == "HomeTotal" and quote.period == "1H" for quote in quotes.quotes))
        self.assertFalse(any(quote.period == "Q1" for quote in quotes.quotes))


class SourceTests(unittest.TestCase):
    def test_failure_keeps_previous_quotes_until_age(self):
        source = GoldbetLiveSource(runner=lambda _source: None, now=lambda: NOW)
        board = QuoteBoard()
        source.ingest_leo(_load("goldbet_leo.json"))
        source.publish(NOW)
        source.poll(board, NOW)
        self.assertEqual(len(board.active(NOW, timedelta(seconds=8))), 6)
        self.assertTrue(any(quote.market == "DoubleChance" and quote.side == "1X" for quote in board.active(NOW, timedelta(seconds=8))))
        self.assertEqual(board._snaps[("goldbet", "Soccer")].last_success, NOW)

        source.mark_failed()
        source.poll(board, NOW + timedelta(seconds=1))
        snap = board._snaps[("goldbet", "Soccer")]
        self.assertEqual(snap.status, "failed")
        self.assertEqual(snap.last_success, NOW)
        self.assertEqual(len(board.active(NOW + timedelta(seconds=1), timedelta(seconds=8))), 6)
        self.assertEqual(board.active(NOW + timedelta(seconds=9), timedelta(seconds=8)), [])

    def test_a_fresh_overview_miss_keeps_the_book(self):
        clock = {"now": NOW}
        source = GoldbetLiveSource(runner=lambda _source: None, now=lambda: clock["now"])
        source.ingest_leo(_load("goldbet_leo.json"))
        source.publish(NOW)
        board = QuoteBoard()
        source.poll(board, NOW)

        class Session:
            def fetch_overviews(self, sport_ids):
                raise RuntimeError("evaluate")

        clock["now"] = NOW + timedelta(seconds=2)
        self.assertFalse(source.refresh_overview(Session()))
        self.assertEqual(source._fail_gen, 0)
        source.poll(board, clock["now"])
        self.assertEqual(board._snaps[("goldbet", "Soccer")].status, "ok")
        self.assertEqual(len(board.active(clock["now"], timedelta(seconds=8))), 6)

    def test_a_stale_overview_miss_marks_the_book(self):
        clock = {"now": NOW}
        source = GoldbetLiveSource(runner=lambda _source: None, now=lambda: clock["now"])
        source.publish(NOW)

        class Session:
            def fetch_overviews(self, sport_ids):
                return []

        clock["now"] = NOW + timedelta(seconds=9)
        self.assertFalse(source.refresh_overview(Session()))
        self.assertEqual(source._fail_gen, 1)

    def test_empty_leo_clears_the_book(self):
        source = GoldbetLiveSource(runner=lambda _source: None, now=lambda: NOW)
        board = QuoteBoard()
        source.ingest_leo(_load("goldbet_leo.json"))
        source.publish(NOW)
        source.poll(board, NOW)
        source.ingest_leo({"leo": []})
        source.poll(board, NOW + timedelta(seconds=1))
        self.assertEqual(board._snaps[("goldbet", "Soccer")].status, "ok")
        self.assertEqual(board._snaps[("goldbet", "Soccer")].quotes, [])

    def test_overview_refreshes_received_at_and_keeps_other_sports(self):
        clock = {"now": NOW}
        source = GoldbetLiveSource(runner=lambda _source: None, now=lambda: clock["now"])
        soccer = _load("goldbet_leo.json")
        basket = {
            "leo": [
                {
                    "enm": "Lakers - Celtics",
                    "snm": "basket",
                    "sid": "2",
                    "eid": "30",
                    "tdsc": "NBA",
                    "hs": 20,
                    "as": 18,
                    "mktWbG": {
                        "m": {
                            "mn": "Testa A Testa",
                            "ms": {
                                "a": {
                                    "asl": [
                                        {"sn": "1", "ov": 1.8, "ms": 1},
                                        {"sn": "2", "ov": 2.0, "ms": 1},
                                    ]
                                }
                            },
                        },
                        "h": {
                            "mn": "Testa A Testa Handicap",
                            "ms": {
                                "line": {
                                    "sl": "-5.5",
                                    "asl": [
                                        {"sn": "1", "ov": 1.9, "ms": 1},
                                        {"sn": "2", "ov": 1.9, "ms": 1},
                                    ],
                                }
                            },
                        }
                    },
                }
            ]
        }

        class Session:
            def __init__(self):
                self.calls = 0
                self.detail_jobs = []

            def fetch_overviews(self, sport_ids):
                self.calls += 1
                self.ids = list(sport_ids)
                payload = soccer if self.calls == 1 else _priced_soccer("2.400")
                return [
                    {"id": "1", "ok": True, "body": json.dumps(payload)},
                    {"id": "2", "ok": True, "body": json.dumps(basket)},
                    {"id": "5", "ok": False, "body": ""},
                ]

            def fetch_details(self, jobs):
                self.detail_jobs = jobs
                return []

        session = Session()
        source.refresh_overview(session)
        board = QuoteBoard()
        source.poll(board, NOW)
        home = next(
            quote
            for quote in board.active(NOW, timedelta(seconds=8))
            if quote.sport == "Soccer" and quote.side == "Home" and quote.market == "Moneyline"
        )
        self.assertEqual(home.odds, Decimal("2.100"))
        self.assertEqual(home.received_at, NOW)
        self.assertTrue(any(quote.sport == "Basketball" for quote in board.active(NOW, timedelta(seconds=8))))
        clock["now"] = NOW + timedelta(seconds=5)
        source.refresh_overview(session)
        source.poll(board, clock["now"])
        home = next(
            quote
            for quote in board.active(clock["now"], timedelta(seconds=8))
            if quote.sport == "Soccer" and quote.side == "Home" and quote.market == "Moneyline"
        )
        self.assertEqual(home.odds, Decimal("2.400"))
        self.assertEqual(home.received_at, clock["now"])
        self.assertTrue(any(quote.sport == "Basketball" for quote in board.active(clock["now"], timedelta(seconds=8))))
        source.refresh_missing_spreads(session)
        self.assertEqual(session.detail_jobs, [])

    def test_detail_adds_only_the_missing_spread(self):
        clock = {"now": NOW + timedelta(seconds=2)}
        source = GoldbetLiveSource(runner=lambda _source: None, now=lambda: clock["now"])
        source.ingest_leo(_moneyline_leo())

        class Session:
            def __init__(self):
                self.calls = []

            def fetch_details(self, jobs):
                self.calls.append(jobs)
                return [{"eid": job["eid"], "ok": True, "body": json.dumps(_handicap_detail())} for job in jobs]

        session = Session()
        source.set_matched_ids({"10"})
        source.refresh_missing_spreads(session)
        self.assertEqual(session.calls, [[{"sid": "1", "eid": "10"}]])
        board = QuoteBoard()
        source.poll(board, clock["now"])
        quotes = board.active(clock["now"], timedelta(seconds=8))
        self.assertTrue(any(quote.market == "Moneyline" and quote.odds == Decimal("2.100") for quote in quotes))
        spreads = [quote for quote in quotes if quote.market == "Spread"]
        self.assertEqual({quote.side for quote in spreads}, {HOME, AWAY})
        self.assertTrue(all(quote.key.line == "-1.5" for quote in spreads))
        self.assertTrue(all(quote.received_at == clock["now"] for quote in quotes))
        source.refresh_missing_spreads(session)
        self.assertEqual(session.calls, [[{"sid": "1", "eid": "10"}]])
        source.ingest_leo(_moneyline_leo())
        source.refresh_missing_spreads(session)
        self.assertEqual(session.calls, [[{"sid": "1", "eid": "10"}]])
        clock["now"] = clock["now"] + DETAIL_REFRESH
        source.refresh_missing_spreads(session)
        self.assertEqual(session.calls, [[{"sid": "1", "eid": "10"}], [{"sid": "1", "eid": "10"}]])

    def test_tennis_detail_is_requested_when_the_winner_prices_are_missing(self):
        source = GoldbetLiveSource(runner=lambda _source: None, now=lambda: NOW)
        source.ingest_leo(
            {
                "leo": [
                    {
                        "enm": "Broom - Demin",
                        "snm": "tennis",
                        "sid": "5",
                        "eid": "20",
                        "tdsc": "Challenger",
                        "mktWbG": {
                            "spread": {
                                "mn": "Handicap Giochi",
                                "ms": {
                                    "line": {
                                        "sl": "-1.5",
                                        "asl": [
                                            {"sn": "1", "ov": 1.9, "ms": 1},
                                            {"sn": "2", "ov": 1.9, "ms": 1},
                                        ],
                                    }
                                },
                            }
                        },
                    }
                ]
            }
        )

        class Session:
            def fetch_details(self, jobs):
                self.jobs = jobs
                return []

        session = Session()
        source.refresh_missing_spreads(session)
        self.assertFalse(hasattr(session, "jobs"))
        source.set_matched_ids({"20"})
        source.refresh_missing_spreads(session)
        self.assertEqual(session.jobs, [{"sid": "5", "eid": "20"}])

    def test_basketball_detail_is_requested_when_the_moneyline_is_missing(self):
        source = GoldbetLiveSource(runner=lambda _source: None, now=lambda: NOW)
        source.ingest_leo(
            {
                "leo": [
                    {
                        "enm": "Satria Muda - Rajawali Medan",
                        "snm": "basket",
                        "sid": "2",
                        "eid": "30",
                        "tdsc": "Indonesia",
                        "hs": 47,
                        "as": 44,
                        "mktWbG": {
                            "spread": {
                                "mn": "Testa A Testa Handicap",
                                "ms": {
                                    "line": {
                                        "sl": "-12.5",
                                        "asl": [
                                            {"sn": "1", "ov": 1.8, "ms": 1},
                                            {"sn": "2", "ov": 1.8, "ms": 1},
                                        ],
                                    }
                                },
                            }
                        },
                    }
                ]
            }
        )

        class Session:
            def fetch_details(self, jobs):
                self.jobs = jobs
                return []

        session = Session()
        source.set_matched_ids({"30"})
        source.refresh_missing_spreads(session)
        self.assertEqual(session.jobs, [{"sid": "2", "eid": "30"}])

    def test_page_fetches_are_not_read_again(self):
        self.assertTrue(_already_fetched("https://www.goldbet.it/api/sport/live/getOverviewLive?idDiscipline=1"))
        self.assertTrue(_already_fetched("https://www.goldbet.it/api/sport/live/getDetailsEventLive/1/10"))
        self.assertFalse(_already_fetched("https://www.goldbet.it/api/sport/live/getLiveSportList"))

    def test_browser_loop_stays_on_the_live_page(self):
        source = GoldbetLiveSource(runner=lambda _source: None, now=lambda: NOW)

        class Session:
            def __init__(self):
                self.urls = []
                self.ids = []

            def goto(self, url):
                self.urls.append(url)

            def fetch_overviews(self, sport_ids):
                self.ids.append(tuple(sport_ids))
                return [
                    {"id": str(sport_id), "ok": True, "body": json.dumps(_load("goldbet_leo.json") if sport_id == 1 else {"leo": []})}
                    for sport_id in sport_ids
                ]

            def fetch_details(self, jobs):
                return []

        session = Session()
        sleeps = []
        rows = []

        def sleep(session, seconds):
            sleeps.append(seconds)
            if {BASKETBALL_OVERVIEW_IDS, OTHER_OVERVIEW_IDS} <= set(session.ids):
                source._stop.set()

        with patch.object(goldbet_live, "log_timing", rows.append):
            run_session(source, session, sleep)
        self.assertEqual(session.urls, [HOME_URL, LIVE_URL])
        self.assertIn(BASKETBALL_OVERVIEW_IDS, session.ids)
        self.assertIn(OTHER_OVERVIEW_IDS, session.ids)
        overview = [row for row in rows if row.get("loop") == "overview"]
        other = next(row for row in overview if row["sports"] == list(OTHER_OVERVIEW_IDS))
        ball = next(row for row in overview if row["sports"] == list(BASKETBALL_OVERVIEW_IDS))
        self.assertTrue(other["overview_ok"] and ball["overview_ok"])
        self.assertEqual(other["interval_s"], OVERVIEW_PAUSE)
        self.assertEqual(ball["interval_s"], BASKETBALL_OVERVIEW_PAUSE)
        self.assertAlmostEqual(other["sleep_s"], OVERVIEW_PAUSE, delta=1)
        self.assertAlmostEqual(ball["sleep_s"], BASKETBALL_OVERVIEW_PAUSE, delta=0.2)
        self.assertTrue(sleeps)

    def test_collection_break_reconnects_without_closing_edge(self):
        source = GoldbetLiveSource(runner=lambda _source: None)
        lock = threading.Lock()
        sessions = []

        class Fake:
            def __init__(self, proxy, on_leo, **kwargs):
                self.alive = True
                self.runs = 0
                self.events = []
                with lock:
                    sessions.append(self)

            def open(self):
                self.events.append("open")

            def process_alive(self):
                return self.alive

            def reconnect(self):
                self.events.append("reconnect")

            def drop_sockets(self):
                self.events.append("drop")

            def close(self):
                self.events.append("close")
                self.alive = False

        def session_runner(current, session, sleep, sport_ids=None, loop_floor=None):
            with lock:
                session.runs += 1
                ready = len(sessions) == 2 and all(item.runs >= 2 for item in sessions)
            if session.runs == 1:
                raise RuntimeError("cdp")
            if ready:
                current._stop.set()

        with (
            patch.object(goldbet_live, "CdpSession", Fake),
            patch.object(goldbet_live, "run_session", session_runner),
            patch.object(goldbet_live, "REOPEN_PAUSE", 0),
        ):
            goldbet_live.run_browser(source)
        self.assertEqual(len(sessions), 2)
        for session in sessions:
            self.assertEqual(session.events[0], "open")
            self.assertIn("reconnect", session.events)
            self.assertEqual(session.events[-1], "close")
            self.assertLess(session.events.index("reconnect"), session.events.index("close"))

    def test_cdp_timeout_ends_run_session_as_session_dead(self):
        source = GoldbetLiveSource(runner=lambda _source: None)

        class Session:
            def goto(self, url):
                return None

            def fetch_overviews(self, sport_ids, on_row=None, issue=None):
                raise TimeoutError("Runtime.evaluate")

            def fetch_details(self, jobs):
                return []

        with self.assertRaises(GoldbetSessionDead):
            run_session(source, Session(), lambda _session, _seconds: None)
        self.assertTrue(source.session_needs_recover())

    def test_force_recover_wakes_run_session_to_reattach(self):
        source = GoldbetLiveSource(runner=lambda _source: None)
        dropped = {"n": 0}

        class Session:
            def goto(self, url):
                return None

            def fetch_overviews(self, sport_ids, on_row=None, issue=None):
                rows = []
                for sport_id in sport_ids:
                    row = {"id": str(sport_id), "ok": True, "body": "{\"leo\":[]}"}
                    if issue is not None:
                        row["seq"] = issue(sport_id)
                    if on_row is not None:
                        on_row(row)
                    rows.append(row)
                return rows

            def fetch_details(self, jobs):
                return []

            def drop_sockets(self):
                dropped["n"] += 1

        session = Session()
        source.bind_session(session)

        def sleep(_session, _seconds):
            source.force_recover()

        with self.assertRaises(GoldbetSessionDead):
            run_session(source, session, sleep)
        self.assertGreaterEqual(dropped["n"], 1)
        self.assertTrue(source.session_needs_recover())

    def test_dead_edge_is_opened_again_until_stop(self):
        source = GoldbetLiveSource(runner=lambda _source: None)
        lock = threading.Lock()
        sessions = []
        state = {"failures": 0, "runs": 0}

        class Fake:
            def __init__(self, proxy, on_leo, **kwargs):
                self.alive = True
                self.events = []
                with lock:
                    sessions.append(self)

            def open(self):
                self.events.append("open")
                with lock:
                    fail = state["failures"] == 0
                    if fail:
                        state["failures"] = 1
                if fail:
                    self.alive = False
                    raise RuntimeError("edge exited")

            def process_alive(self):
                return self.alive

            def reconnect(self):
                self.events.append("reconnect")

            def drop_sockets(self):
                self.events.append("drop")

            def close(self):
                self.events.append("close")
                self.alive = False

        def session_runner(current, session, sleep, sport_ids=None, loop_floor=None):
            with lock:
                state["runs"] += 1
                # Two live sports: one failed open plus reopen is enough to prove recovery.
                ready = state["failures"] == 1 and len(sessions) >= 3 and state["runs"] >= 2
            if ready:
                current._stop.set()

        with (
            patch.object(goldbet_live, "CdpSession", Fake),
            patch.object(goldbet_live, "run_session", session_runner),
            patch.object(goldbet_live, "REOPEN_PAUSE", 0),
        ):
            goldbet_live.run_browser(source)
        self.assertEqual(state["failures"], 1)
        self.assertGreaterEqual(len(sessions), 3)
        self.assertGreaterEqual(state["runs"], 2)
        self.assertTrue(any(session.events[:2] == ["open", "drop"] for session in sessions))
        self.assertTrue(all(session.events[-1] == "close" for session in sessions))
        self.assertEqual(REOPEN_PAUSE, 2)


class WireTests(unittest.TestCase):
    def test_missing_path_starts_live_source_and_close_stops_it(self):
        started = {}

        def runner(source):
            started["proxy"] = source.proxy
            source._stop.wait(1)

        settings = Settings(
            books=("goldbet",),
            goldbet_path="",
            goldbet_proxy="http://127.0.0.1:8080",
            pinnacle_key="",
            alias_path=str(Path("data") / "test-aliases-do-not-write.json"),
        )
        with patch("surebet_scanner.goldbet_live.run_browser", runner):
            scanner = build(settings)
        try:
            for _ in range(50):
                if "proxy" in started:
                    break
                time.sleep(0.01)
            self.assertIsInstance(scanner.sources[0], GoldbetLiveSource)
            self.assertEqual(started["proxy"], "http://127.0.0.1:8080")
            self.assertEqual(scanner.sources[0].interval, 10.0)
        finally:
            scanner.close()
        self.assertFalse(scanner.sources[0]._thread.is_alive())

    def test_goldbet_path_keeps_the_file_source(self):
        settings = Settings(
            books=("goldbet",),
            goldbet_path="samples/goldbet_live.json",
            pinnacle_key="",
            alias_path=str(Path("data") / "test-aliases-do-not-write.json"),
        )
        scanner = build(settings)
        self.assertEqual(scanner.sources[0].__class__.__name__, "GoldbetFileSource")
        scanner.close()

    def test_proxy_comes_from_the_environment(self):
        previous = os.environ.get("SUREBET_GOLDBET_PROXY")
        path = os.environ.get("GOLDBET_SNAPSHOT")
        os.environ["SUREBET_GOLDBET_PROXY"] = "http://user:secret@127.0.0.1:8080"
        os.environ.pop("GOLDBET_SNAPSHOT", None)
        try:
            settings = Settings.from_env()
            self.assertEqual(settings.goldbet_proxy, "http://user:secret@127.0.0.1:8080")
            self.assertEqual(settings.goldbet_path, "")
            self.assertEqual(
                proxy_config(settings.goldbet_proxy),
                {"server": "http://127.0.0.1:8080", "username": "user", "password": "secret"},
            )
        finally:
            if previous is None:
                os.environ.pop("SUREBET_GOLDBET_PROXY", None)
            else:
                os.environ["SUREBET_GOLDBET_PROXY"] = previous
            if path is None:
                os.environ.pop("GOLDBET_SNAPSHOT", None)
            else:
                os.environ["GOLDBET_SNAPSHOT"] = path


class ProxyExtensionTests(unittest.TestCase):
    def test_extension_sets_http_proxy_and_auth(self):
        folder = Path(tempfile.mkdtemp())
        try:
            write_proxy_extension("https://user:secret@proxy.example:8080", folder)
            manifest = json.loads((folder / "manifest.json").read_text(encoding="utf-8"))
            self.assertEqual(
                manifest["permissions"],
                ["proxy", "webRequest", "webRequestAuthProvider"],
            )
            self.assertEqual(manifest["host_permissions"], ["<all_urls>"])
            config = _proxy_config_from_script(folder / "config.js")
            self.assertEqual(config["scheme"], "http")
            self.assertEqual(config["host"], "proxy.example")
            self.assertEqual(config["port"], 8080)
            self.assertEqual(config["username"], "user")
            self.assertEqual(config["password"], "secret")
            background = (folder / "background.js").read_text(encoding="utf-8")
            self.assertIn("singleProxy", background)
            self.assertIn("onAuthRequired", background)
        finally:
            shutil.rmtree(folder, ignore_errors=True)

    def test_socks_proxy_without_auth_skips_credentials(self):
        config = proxy_extension_config("socks5://socks.example:1080")
        self.assertEqual(config["scheme"], "socks5")
        self.assertEqual(config["port"], 1080)
        self.assertEqual(config["username"], "")
        folder = Path(tempfile.mkdtemp())
        try:
            write_proxy_extension("socks5://socks.example:1080", folder)
            background = (folder / "background.js").read_text(encoding="utf-8")
            self.assertNotIn("onAuthRequired", background)
        finally:
            shutil.rmtree(folder, ignore_errors=True)

    def test_socks5h_uses_socks5(self):
        config = proxy_extension_config("socks5h://127.0.0.1:1080")
        self.assertEqual(config["scheme"], "socks5")
        self.assertEqual(config["host"], "127.0.0.1")
        self.assertEqual(config["port"], 1080)

    def test_missing_port_does_not_open_edge(self):
        with self.assertRaises(ProxyAuthError):
            proxy_extension_config("http://proxy.example")

    def test_edge_launch_uses_one_profile(self):
        cache = Path("Chrome_data") / "BetDev"
        profile = Path(r"C:\Temp\chrome-profile-abc")
        launch = edge_launch_args(9333, cache, profile)
        self.assertEqual(
            launch,
            [
                "--remote-debugging-port=9333",
                "--remote-allow-origins=*",
                "--explicitly-allowed-ports=9335",
                "--bwsi",
                "--no-first-run",
                f"--media-cache-dir={cache / 'Data' / 'media'}",
                f"--disk-cache-dir={cache / 'Data' / 'cache'}",
                "--disable-default-apps",
                "--no-default-browser-check",
                "--disable-breakpad",
                "--disable-features=DisableLoadExtensionCommandLineSwitch",
                "--window-size=1500,900",
                f"--user-data-dir={profile}",
            ],
        )
        self.assertEqual(sum(1 for arg in launch if arg.startswith("--user-data-dir=")), 1)
        self.assertNotIn("load-extension", json.dumps(launch))
        self.assertNotIn("proxy", launch)
        folder = Path(tempfile.mkdtemp())
        try:
            with_extension = edge_launch_args(9333, cache, profile, folder)
        finally:
            shutil.rmtree(folder, ignore_errors=True)
        self.assertNotIn("--bwsi", with_extension)
        self.assertIn(f"--disable-extensions-except={folder}", with_extension)
        self.assertIn(f"--load-extension={folder}", with_extension)


class CdpTests(unittest.TestCase):
    def test_one_command_roundtrip(self):
        seen = []
        ready = threading.Event()
        holder = {}

        def serve():
            server = socket.socket()
            server.bind(("127.0.0.1", 0))
            holder["port"] = server.getsockname()[1]
            server.listen(1)
            ready.set()
            conn, _ = server.accept()
            try:
                data = b""
                while b"\r\n\r\n" not in data:
                    data += conn.recv(4096)
                key = data.split(b"Sec-WebSocket-Key: ", 1)[1].split(b"\r\n", 1)[0].decode()
                accept = base64.b64encode(
                    hashlib.sha1(
                        (key + "258EAFA5-E914-47DA-95CA-C5AB0DC85B11").encode()
                    ).digest()
                ).decode()
                conn.sendall(
                    (
                        "HTTP/1.1 101 Switching Protocols\r\n"
                        "Upgrade: websocket\r\n"
                        "Connection: Upgrade\r\n"
                        f"Sec-WebSocket-Accept: {accept}\r\n"
                        "\r\n"
                    ).encode()
                )
                message = json.loads(_read_client_frame(conn))
                seen.append(message)
                reply = json.dumps({"id": message["id"], "result": {"value": 7}})
                _send_server_frame(conn, reply)
                time.sleep(0.3)
            finally:
                conn.close()
                server.close()

        thread = threading.Thread(target=serve)
        thread.start()
        self.assertTrue(ready.wait(2))
        link = CdpConnection(f"ws://127.0.0.1:{holder['port']}/devtools/page/test")
        try:
            result = link.call("Runtime.evaluate", {"expression": "1"})
        finally:
            link.close()
        thread.join(2)
        self.assertEqual(seen[0]["method"], "Runtime.evaluate")
        self.assertEqual(seen[0]["params"], {"expression": "1"})
        self.assertEqual(result, {"value": 7})

    def test_leo_body_requires_a_list(self):
        self.assertEqual(leo_payload('{"leo":[{"id":1}]}'), {"leo": [{"id": 1}]})
        self.assertIsNone(leo_payload('{"ok":true}'))
        self.assertIsNone(leo_payload('{"leo":{}}'))
        self.assertIsNone(leo_payload("not-json"))

    def test_raw_log_compacts_success_bodies(self):
        folder = Path(tempfile.mkdtemp())
        previous = goldbet_live.RAW_LOG_PATH
        goldbet_live._reset_raw_logger()
        goldbet_live.RAW_LOG_PATH = folder / "goldbet.log"
        try:
            goldbet_live.log_raw(
                "leo",
                {"leo": [{"enm": "A - B"}]},
                url="https://www.goldbet.it/scommesse/live/calcio",
                status=200,
            )
            self.assertTrue(goldbet_live.flush_raw_log())
            text = goldbet_live.RAW_LOG_PATH.read_text(encoding="utf-8")
            self.assertIn('"leo_events": 1', text)
            self.assertIn("calcio", text)
            self.assertIn('"kind": "leo"', text)
            self.assertNotIn("A - B", text)
            self.assertNotIn("password", text)
        finally:
            goldbet_live._reset_raw_logger()
            goldbet_live.RAW_LOG_PATH = previous
            shutil.rmtree(folder, ignore_errors=True)

    def test_overview_and_detail_misses_log_status_codes(self):
        folder = Path(tempfile.mkdtemp())
        previous = goldbet_live.RAW_LOG_PATH
        goldbet_live._reset_raw_logger()
        goldbet_live.RAW_LOG_PATH = folder / "goldbet.log"
        try:

            def overview_get(url, cookies, agent, proxy):
                if "idDiscipline=2" in url:
                    raise TimeoutError("timed out")
                return 503, "busy"

            def detail_get(url, cookies, agent, proxy):
                return 502, "bad gateway"

            overview_rows = goldbet_live.http_overviews(
                [1, 2],
                [("sid", "1")],
                "agent",
                "",
                get=overview_get,
            )
            detail_rows = goldbet_live.http_details(
                [{"sid": "1", "eid": "10"}],
                [("sid", "1")],
                "agent",
                "",
                get=detail_get,
            )
            self.assertEqual(overview_rows[0]["status"], 503)
            self.assertEqual(overview_rows[0]["error"], "http_503")
            self.assertIn("TimeoutError", overview_rows[1]["error"])
            self.assertEqual(detail_rows[0]["status"], 502)
            self.assertEqual(detail_rows[0]["error"], "http_502")

            source = GoldbetLiveSource(runner=lambda _source: None, now=lambda: NOW)

            class Session:
                def fetch_overviews(self, sport_ids, on_row=None, issue=None):
                    for row in overview_rows:
                        item = dict(row)
                        if issue is not None and item.get("seq") is None:
                            item["seq"] = issue(item.get("id"))
                        if on_row is not None:
                            on_row(item)
                    return overview_rows

                def fetch_details(self, jobs):
                    return detail_rows

            self.assertFalse(source.refresh_overview(Session(), (1, 2)))
            # Force the detail miss path without waiting for a live wanted batch.
            goldbet_live.log_fetch_miss(
                "detail-miss",
                url="https://www.goldbet.it/api/sport/live/getDetailsEventLive/1/10",
                status=detail_rows[0]["status"],
                error=detail_rows[0]["error"],
                eid="10",
                via="tls",
            )
            self.assertTrue(goldbet_live.flush_raw_log())
            text = goldbet_live.RAW_LOG_PATH.read_text(encoding="utf-8")
            self.assertIn('"kind": "leo-miss"', text)
            self.assertIn('"status": 503', text)
            self.assertIn("TimeoutError", text)
            self.assertIn('"kind": "detail-miss"', text)
            self.assertIn('"status": 502', text)
            diag = source.take_overview_diag()
            self.assertEqual(diag.get("statuses"), [503, None])
        finally:
            goldbet_live._reset_raw_logger()
            goldbet_live.RAW_LOG_PATH = previous
            shutil.rmtree(folder, ignore_errors=True)


class IntervalTests(unittest.TestCase):
    def test_pause_uses_only_the_remaining_interval(self):
        self.assertEqual(goldbet_live.pause_after(1.0, 1.5), 0.5)
        self.assertEqual(goldbet_live.pause_after(3.0, 1.5), 0.0)
        self.assertEqual(goldbet_live.pause_after(0.2, 0.0), 0.0)

    def test_failure_backs_off_and_success_returns_toward_the_setting(self):
        self.assertEqual(goldbet_live.next_interval(1.5, 1.5, False), 3)
        self.assertEqual(goldbet_live.next_interval(3, 1.5, False), 6)
        self.assertEqual(goldbet_live.next_interval(6, 1.5, False), 12)
        self.assertEqual(goldbet_live.next_interval(12, 1.5, True), 6.75)
        self.assertEqual(goldbet_live.next_interval(1.5, 1.5, True), 1.5)

    def test_http_overview_returns_the_browser_shape(self):
        seen = {}

        def get(url, cookies, agent, proxy):
            seen["url"] = url
            seen["cookies"] = cookies
            return 200, "{\"leo\":[]}"

        rows = goldbet_live.http_overviews([2], [("sid", "1")], "agent", "", get=get)
        self.assertEqual(
            rows,
            [{"id": "2", "ok": True, "body": "{\"leo\":[]}", "status": 200, "via": "tls"}],
        )
        self.assertIn("idDiscipline=2", seen["url"])
        self.assertEqual(seen["cookies"], [("sid", "1")])

    def test_blocked_http_falls_back_to_the_page(self):
        session = goldbet_live.CdpSession("", lambda payload: None, fetch_mode="tls")
        session._cookies = [("sid", "1")]
        session._user_agent = "agent"
        page_rows = [{"id": "1", "ok": True, "body": "{\"leo\":[]}"}]

        def evaluate(expression, await_promise=False):
            return page_rows

        session._evaluate = evaluate
        with patch.object(goldbet_live, "http_overviews", side_effect=goldbet_live.GoldbetBlocked):
            rows = session.fetch_overviews([1])
        self.assertEqual(rows, page_rows)
        self.assertTrue(session._http_down)
        self.assertEqual(session._cookies, [("sid", "1")])
        self.assertIsNone(session._fetch_http(lambda cookies, agent: []))

    def test_page_fetches_run_one_at_a_time(self):
        session = goldbet_live.CdpSession("", lambda payload: None)
        session._http_down = True
        state = {"inside": 0, "max": 0}
        started = threading.Event()

        def evaluate(expression, await_promise=False):
            state["inside"] += 1
            state["max"] = max(state["max"], state["inside"])
            started.set()
            time.sleep(0.2)
            state["inside"] -= 1
            return []

        session._evaluate = evaluate
        threads = [
            threading.Thread(target=session.fetch_overviews, args=([1],)),
            threading.Thread(target=session.fetch_details, args=([{"sid": "1", "eid": "10"}],)),
        ]
        for thread in threads:
            thread.start()
        self.assertTrue(started.wait(1))
        for thread in threads:
            thread.join(2)
        self.assertEqual(state["max"], 1)

    def test_http_overview_treats_access_denied_as_a_new_session(self):
        def get(url, cookies, agent, proxy):
            return 200, "<html>Access Denied edgesuite</html>"

        with self.assertRaises(goldbet_live.GoldbetBlocked):
            goldbet_live.http_overviews([1], [("sid", "1")], "agent", "", get=get)

    def test_blocked_overview_reopens_the_live_page(self):
        source = GoldbetLiveSource(runner=lambda _source: None, now=lambda: NOW, interval=0)

        class Session:
            def __init__(self):
                self.urls = []
                self.calls = 0
                self.lock = threading.Lock()

            def goto(self, url):
                self.urls.append(url)

            def clear_cookies(self):
                self.urls.append("clear")

            def fetch_overviews(self, sport_ids):
                with self.lock:
                    self.calls += 1
                    call = self.calls
                if call == 1:
                    raise goldbet_live.GoldbetBlocked()
                return [
                    {"id": str(sport_id), "ok": True, "body": json.dumps({"leo": []})}
                    for sport_id in sport_ids
                ]

            def fetch_details(self, jobs):
                return []

        session = Session()

        def sleep(session, seconds):
            if session.calls >= 2:
                source._stop.set()

        with patch.object(goldbet_live, "log_timing", lambda row: None):
            run_session(source, session, sleep)
        self.assertGreaterEqual(session.calls, 2)
        self.assertEqual(session.urls, [HOME_URL, LIVE_URL, "clear", LIVE_URL])
        self.assertEqual(source._fail_gen, 0)

    def test_detail_http_does_not_delay_overview_http(self):
        session = goldbet_live.CdpSession("", lambda payload: None, fetch_mode="tls")
        session._cookies = [("sid", "1")]
        session._user_agent = "agent"
        started = threading.Event()
        release = threading.Event()

        def get(url, cookies, agent, proxy, **kwargs):
            if "getDetailsEventLive" in url:
                started.set()
                release.wait(2)
            return 200, "{\"leo\":[]}"

        overview_done = threading.Event()

        def run_overview():
            session.fetch_overviews([1])
            overview_done.set()

        with patch.object(goldbet_live, "_goldbet_get_tls", get):
            detail = threading.Thread(
                target=session.fetch_details,
                args=([{"sid": "1", "eid": "10"}],),
            )
            detail.start()
            self.assertTrue(started.wait(1))
            overview = threading.Thread(target=run_overview)
            overview.start()
            self.assertTrue(overview_done.wait(0.5))
            release.set()
            detail.join(2)
            overview.join(2)

    def test_overview_sports_publish_as_they_arrive(self):
        order = []

        def get(url, cookies, agent, proxy):
            if "idDiscipline=2" in url:
                time.sleep(0.2)
            if "idDiscipline=5" in url:
                raise RuntimeError("tennis")
            return 200, "{\"leo\":[]}"

        def on_row(row):
            order.append(row["id"])

        rows = goldbet_live.http_overviews(
            [1, 2, 5],
            [("sid", "1")],
            "agent",
            "",
            get=get,
            on_row=on_row,
        )
        self.assertLess(order.index("1"), order.index("2"))
        self.assertEqual(rows[0]["ok"], True)
        self.assertEqual(rows[1]["ok"], True)
        self.assertEqual(rows[2]["ok"], False)

    def test_older_overview_does_not_replace_a_newer_one(self):
        source = GoldbetLiveSource(runner=lambda _source: None, now=lambda: NOW)
        board = QuoteBoard()
        source._commit_overview("Soccer", 2, _priced_soccer("2.400")["leo"])
        source._commit_overview("Soccer", 1, _priced_soccer("1.500")["leo"])
        source.poll(board, NOW)
        home = next(
            quote
            for quote in board.active(NOW, timedelta(seconds=8))
            if quote.sport == "Soccer" and quote.side == "Home" and quote.market == "Moneyline"
        )
        self.assertEqual(home.odds, Decimal("2.400"))

    def test_socks5_connects_without_auth(self):
        ready = threading.Event()
        holder = {}
        errors = []

        def exact(conn, size):
            data = b""
            while len(data) < size:
                chunk = conn.recv(size - len(data))
                if not chunk:
                    raise ConnectionError("closed")
                data += chunk
            return data

        def serve():
            server = socket.socket()
            server.bind(("127.0.0.1", 0))
            holder["port"] = server.getsockname()[1]
            server.listen(1)
            ready.set()
            conn, _ = server.accept()
            try:
                if exact(conn, 3) != b"\x05\x01\x00":
                    errors.append("greeting")
                conn.sendall(b"\x05\x00")
                head = exact(conn, 4)
                if head[3] != 3:
                    errors.append("address")
                length = exact(conn, 1)[0]
                exact(conn, length + 2)
                conn.sendall(b"\x05\x00\x00\x01\x00\x00\x00\x00\x00\x00")
                time.sleep(0.2)
            except Exception as exc:
                errors.append(str(exc))
            finally:
                conn.close()
                server.close()

        thread = threading.Thread(target=serve)
        thread.start()
        self.assertTrue(ready.wait(2))
        sock = goldbet_live._socks5_connect("127.0.0.1", holder["port"], "www.goldbet.it", 443, "", "", 2)
        sock.close()
        thread.join(2)
        self.assertEqual(errors, [])


def _read_client_frame(conn) -> str:
    def exact(size: int) -> bytes:
        data = b""
        while len(data) < size:
            chunk = conn.recv(size - len(data))
            if not chunk:
                raise ConnectionError("closed")
            data += chunk
        return data

    header = exact(2)
    length = header[1] & 0x7F
    if length == 126:
        length = struct.unpack("!H", exact(2))[0]
    elif length == 127:
        length = struct.unpack("!Q", exact(8))[0]
    mask = exact(4) if header[1] & 0x80 else b""
    payload = exact(length) if length else b""
    if mask:
        payload = bytes(byte ^ mask[index % 4] for index, byte in enumerate(payload))
    return payload.decode()


def _send_server_frame(conn, text: str) -> None:
    data = text.encode()
    conn.sendall(bytes([0x81, len(data)]) + data)


def _proxy_config_from_script(path: Path) -> dict:
    text = path.read_text(encoding="utf-8")
    start = text.index("{")
    return json.loads(text[start:].rstrip().rstrip(";"))
