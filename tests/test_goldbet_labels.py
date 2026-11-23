"""The market name table is the only way a Goldbet market becomes a quote.

Every test here names the failure it prevents. A corner market read as a full time
Total made a false surebet, a combined market read as a Moneyline priced a bet nobody
offered, and a name nobody wrote down used to be guessed at instead of refused.
"""

import json
import unittest
from datetime import datetime, timezone
from pathlib import Path

from surebet_scanner import markets
from surebet_scanner.goldbet import parse_goldbet
from surebet_scanner.goldbet_live import LiveEvent, markets_to_items, parse_leo
from surebet_scanner.models import (
    DOUBLE_CHANCE,
    DRAW_NO_BET,
    EUROPEAN_HANDICAP,
    MONEYLINE,
    SET_TOTAL,
    TOTAL,
)
from surebet_scanner.pinnacle import parse_pinnacle

ROOT = Path(__file__).resolve().parents[1]
NOW = datetime(2026, 11, 10, 12, 0, tzinfo=timezone.utc)


def _event(sport: str = "Soccer") -> LiveEvent:
    sid = {"Soccer": "1", "Basketball": "2", "Tennis": "5"}[sport]
    return LiveEvent(
        sport=sport,
        sid=sid,
        event_id="10",
        league="Serie A",
        home="Juventus",
        away="Milan",
        score="1-0",
    )


def _market(name: str, selections: list[dict], line=None) -> dict:
    body: dict = {"asl": selections}
    if line is not None:
        body["sl"] = line
    return {"mn": name, "ms": {"main": body}}


def _total(name: str, line="2.5") -> dict:
    return _market(
        name,
        [
            {"sn": "Over", "ov": 1.9, "ms": 1, "sNL": ""},
            {"sn": "Under", "ov": 1.9, "ms": 1, "sNL": ""},
        ],
        line=line,
    )


def _three_way(name: str) -> dict:
    return _market(
        name,
        [
            {"sn": "1", "ov": 2.0, "ms": 1, "sNL": ""},
            {"sn": "X", "ov": 3.4, "ms": 1, "sNL": ""},
            {"sn": "2", "ov": 2.1, "ms": 1, "sNL": ""},
        ],
    )


class RefusedNamesTests(unittest.TestCase):
    """A name that is not in the table never becomes an item."""

    def _refused(self, sport: str, name: str) -> tuple[list, list]:
        return markets_to_items({"m": _total(name)}, _event(sport))

    def test_a_corner_market_is_never_read_as_a_total(self):
        for name in ("Under/Over Angoli", "Under/Over Angoli 1° Tempo", "Over/Under Angoli"):
            with self.subTest(name=name):
                items, refused = self._refused("Soccer", name)
                self.assertEqual(items, [])
                self.assertEqual(refused, [name])

    def test_a_combined_market_is_never_read_as_a_total_or_a_moneyline(self):
        names = (
            "1X2 + Under/Over",
            "DC + Under/Over",
            "1X2 + GG/NG",
            "1X2 1T + U/O 1T",
            "1X2 2T + U/O 2T",
            "1X2 2T + GG/NG 2T",
            "Tempo Con Maggior Gol 1X2",
        )
        for name in names:
            with self.subTest(name=name):
                items, refused = self._refused("Soccer", name)
                self.assertEqual(items, [])
                self.assertEqual(refused, [name])

    def test_other_markets_of_the_book_stay_out(self):
        names = (
            "Gol/No Gol",
            "Somma Gol",
            "Pari/Dispari",
            "Risultato Esatto",
            "Vincente A 0 Squadra Casa",
        )
        for name in names:
            with self.subTest(name=name):
                items, refused = self._refused("Soccer", name)
                self.assertEqual(items, [])
                self.assertEqual(refused, [name])

    def test_a_tennis_set_count_is_not_a_game_total(self):
        for name in ("U/O Set Totali", "Giocat. 1 U/O Giochi", "T/T Set 3 Gioco 4"):
            with self.subTest(name=name):
                items, refused = self._refused("Tennis", name)
                self.assertEqual(items, [])
                self.assertEqual(refused, [name])

    def test_a_basketball_three_way_price_is_not_a_moneyline(self):
        for name in ("1X2 Basket (5,5 Punti) - No Supp.", "1X2 - 1° Quarto (2,5 pt)"):
            with self.subTest(name=name):
                items, refused = markets_to_items({"m": _three_way(name)}, _event("Basketball"))
                self.assertEqual(items, [])
                self.assertEqual(refused, [name])

    def test_the_second_gate_refuses_a_refused_name_whatever_the_outcome(self):
        item = {
            "opbookmaker": "goldbet-live",
            "sport": "Soccer",
            "period": "FT",
            "outcome": "Over 8.5",
            "odds": "1.90",
            "homeTeam": "Juventus",
            "awayTeam": "Milan",
            "raw_id": "10",
            "extra": {"goldbet": {"markName": "Under/Over Angoli", "selName": "Over"}},
        }
        parsed = parse_goldbet([item], NOW)
        self.assertEqual(parsed.quotes, [])
        self.assertEqual(parsed.unknown_labels, ["Under/Over Angoli"])

    def test_a_refused_name_is_reported_once_per_payload(self):
        container = {
            "a": _total("Under/Over Angoli"),
            "b": _total("Under/Over Angoli", line="9.5"),
        }
        items, refused = markets_to_items(container, _event("Soccer"))
        self.assertEqual(items, [])
        self.assertEqual(refused, ["Under/Over Angoli"])


class AcceptedNamesTests(unittest.TestCase):
    """The names on the screenshots keep the market and period they always had."""

    def test_soccer_names_keep_their_market_and_period(self):
        cases = {
            "Under/Over": ("total", markets.ANY_PERIOD, "match"),
            "Under/Over 1° Tempo": ("total", "1H", "match"),
            "1X2": ("money", "FT", "match"),
            "1X2 Primo Tempo": ("money", "1H", "match"),
            "Draw No Bet": ("dnb", "FT", "match"),
            "1X2 Handicap": ("european", "FT", "match"),
            "1X2 Hand": ("european", "FT", "match"),
            "1X2 Handicap 1° Tempo": ("european", "1H", "match"),
        }
        refused = [
            "Under/Over 2° Tempo",
            "1X2 Secondo Tempo",
            "Doppia Chance",
            "1X2 Handicap 2° Tempo",
        ]
        for name, expected in cases.items():
            with self.subTest(name=name):
                self.assertEqual(markets.goldbet_label("Soccer", name), expected)
        for name in refused:
            with self.subTest(name=name):
                self.assertIsNone(markets.goldbet_label("Soccer", name))

    def test_basketball_names_keep_their_quarter_and_half(self):
        cases = {
            "Under/Over 1° Quarto": ("total", "Q1", "match"),
            "Under/Over 3° Quarto": ("total", "Q3", "match"),
            "Over/Under 1° Tempo": ("total", "1H", "match"),
        }
        refused = [
            "Under/Over 4° Quarto",
            "Over/Under 2° Tempo",
        ]
        for name, expected in cases.items():
            with self.subTest(name=name):
                self.assertEqual(markets.goldbet_label("Basketball", name), expected)
        for name in refused:
            with self.subTest(name=name):
                self.assertIsNone(markets.goldbet_label("Basketball", name))

    def test_tennis_names_keep_their_games_and_sets(self):
        cases = {
            "Numero Totale Giochi": ("total", "FT", "game"),
            "U/O Giochi Set 1": ("total", "Set1", "game"),
            "U/O Game Set 2": ("total", "Set2", "game"),
            "U/O Giochi Set 5": ("total", "Set5", "game"),
        }
        for name, expected in cases.items():
            with self.subTest(name=name):
                self.assertEqual(markets.goldbet_label("Tennis", name), expected)

    def test_a_spelling_variant_finds_the_same_row(self):
        self.assertEqual(
            markets.normalize_label("Under/Over 1° Tempo"),
            markets.normalize_label("  UNDER/OVER 1º TEMPO "),
        )
        self.assertEqual(
            markets.goldbet_label("Soccer", "under / over"),
            ("total", markets.ANY_PERIOD, "match"),
        )
        self.assertIsNone(markets.goldbet_label("Soccer", "Under/Over Angoli 1° Tempo"))

    def test_a_half_total_reaches_a_quote_as_a_half_total(self):
        items, refused = markets_to_items(
            {"m": _total("Under/Over 1° Tempo", line="1.5")}, _event("Soccer")
        )
        self.assertEqual(refused, [])
        quotes = parse_goldbet({"ok": True, "items": items}, NOW).quotes
        self.assertEqual(
            {(quote.market, quote.period, quote.side, quote.key.line) for quote in quotes},
            {(TOTAL, "1H", "Over", "1.5"), (TOTAL, "1H", "Under", "1.5")},
        )

    def test_the_short_handicap_name_reaches_a_three_way_quote(self):
        # The book cut "1X2 Handicap" down to "1X2 Hand" on every full time handicap of
        # the day. Without that spelling the whole market was refused and a handicap leg
        # could never be priced, so this test keeps the exact name the payloads carried.
        market = _market(
            "1X2 Hand",
            [
                {"sn": "1", "ov": 2.0, "ms": 1, "sNL": ""},
                {"sn": "X", "ov": 3.4, "ms": 1, "sNL": ""},
                {"sn": "2", "ov": 2.1, "ms": 1, "sNL": ""},
            ],
            line="-1",
        )
        items, refused = markets_to_items({"m": market}, _event("Soccer"))
        self.assertEqual(refused, [])
        quotes = parse_goldbet({"ok": True, "items": items}, NOW).quotes
        self.assertEqual(
            {(quote.market, quote.period, quote.side, quote.key.line) for quote in quotes},
            {
                (EUROPEAN_HANDICAP, "FT", "Home", "-1"),
                (EUROPEAN_HANDICAP, "FT", "Draw", "-1"),
                (EUROPEAN_HANDICAP, "FT", "Away", "-1"),
            },
        )

    def test_a_tennis_set_total_reaches_a_quote_as_a_set_total(self):
        items, refused = markets_to_items(
            {"m": _total("U/O Giochi Set 2", line="9.5")}, _event("Tennis")
        )
        self.assertEqual(refused, [])
        quotes = parse_goldbet({"ok": True, "items": items}, NOW).quotes
        self.assertEqual(
            {(quote.market, quote.period, quote.side) for quote in quotes},
            {(SET_TOTAL, "Set2", "Over"), (SET_TOTAL, "Set2", "Under")},
        )

    def test_a_quarter_total_reaches_a_quote_as_a_quarter_total(self):
        items, refused = markets_to_items(
            {"m": _total("Under/Over 3° Quarto", line="36.5")}, _event("Basketball")
        )
        self.assertEqual(refused, [])
        quotes = parse_goldbet({"ok": True, "items": items}, NOW).quotes
        self.assertEqual(
            {(quote.market, quote.period, quote.side, quote.key.line) for quote in quotes},
            {(TOTAL, "Q3", "Over", "36.5"), (TOTAL, "Q3", "Under", "36.5")},
        )

    def test_the_full_market_list_survives_a_soccer_payload(self):
        container = {
            "total": _total("Under/Over"),
            "money": _three_way("1X2"),
            "dc": _market(
                "Doppia Chance",
                [
                    {"sn": "1X", "ov": 1.4, "ms": 1, "sNL": ""},
                    {"sn": "X2", "ov": 1.5, "ms": 1, "sNL": ""},
                ],
            ),
            "dnb": _market(
                "Draw No Bet",
                [
                    {"sn": "1", "ov": 1.8, "ms": 1, "sNL": ""},
                    {"sn": "2", "ov": 2.0, "ms": 1, "sNL": ""},
                ],
            ),
            "eh": _market(
                "1X2 Handicap",
                [
                    {"sn": "1", "ov": 2.0, "ms": 1, "sNL": ""},
                    {"sn": "X", "ov": 3.4, "ms": 1, "sNL": ""},
                    {"sn": "2", "ov": 2.1, "ms": 1, "sNL": ""},
                ],
                line="-1",
            ),
        }
        items, refused = markets_to_items(container, _event("Soccer"))
        self.assertEqual(refused, ["Doppia Chance"])
        found = {
            quote.market for quote in parse_goldbet({"ok": True, "items": items}, NOW).quotes
        }
        self.assertEqual(
            found, {TOTAL, MONEYLINE, DRAW_NO_BET, EUROPEAN_HANDICAP}
        )


class PinnacleLeagueTests(unittest.TestCase):
    def _payload(self, league: str) -> dict:
        return {
            "events": [
                {
                    "type": "matchup",
                    "event_id": 1,
                    "league_name": league,
                    "participants": [
                        {"name": "Juventus", "alignment": "home", "state": {"score": 0}},
                        {"name": "Milan", "alignment": "away", "state": {"score": 0}},
                    ],
                    "markets": [
                        {
                            "type": "total",
                            "period": 0,
                            "status": "open",
                            "key": "s;0;ou",
                            "prices": [
                                {"designation": "over", "points": 2.5, "price": 190},
                                {"designation": "under", "points": 2.5, "price": 190},
                            ],
                        }
                    ],
                }
            ]
        }

    def test_a_league_that_names_a_derivative_never_holds_a_quote(self):
        parsed = parse_pinnacle(self._payload("Serie A Corners"), "Soccer", NOW)
        self.assertEqual(parsed.quotes, [])

    def test_the_same_match_in_a_normal_league_still_parses(self):
        parsed = parse_pinnacle(self._payload("Serie A"), "Soccer", NOW)
        self.assertEqual(len(parsed.quotes), 2)
        self.assertEqual({quote.market for quote in parsed.quotes}, {TOTAL})


class ParserPayloadTests(unittest.TestCase):
    def test_the_leo_sample_reports_only_the_name_it_cannot_read(self):
        payload = json.loads((ROOT / "samples" / "goldbet_leo.json").read_text(encoding="utf-8"))
        parsed = parse_leo(payload)
        self.assertEqual(
            parsed.unknown_labels,
            ["Handicap", "Doppia Chance", "Mercato Sconosciuto"],
        )


if __name__ == "__main__":
    unittest.main()

