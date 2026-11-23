"""Only the markets on the screenshots may ever reach a board.

Three rules are pinned here: the sport/market/period table, the text gate that
refuses a derivative market with an ordinary key, and the scanner gate that keeps
everything else away from the engine.
"""

import unittest
from datetime import datetime, timezone
from decimal import Decimal

from surebet_scanner import markets
from surebet_scanner.goldbet import parse_goldbet
from surebet_scanner.match import MatchedEvent
from surebet_scanner.models import MONEYLINE, SET_TOTAL, SPREAD, TOTAL, Quote
from surebet_scanner.page_filter import SPORT_MARKETS, SPORT_PERIODS
from surebet_scanner.pinnacle import parse_pinnacle
from surebet_scanner.scanner import Scanner

NOW = datetime(2026, 11, 10, 12, 0, tzinfo=timezone.utc)


def _goldbet(mark_name, outcome, sel_name="", sport="Soccer", period="FT"):
    return {
        "opbookmaker": "goldbet-live",
        "bookmaker": "goldbet",
        "sport": sport,
        "homeTeam": "Juventus",
        "awayTeam": "Milan",
        "period": period,
        "outcome": outcome,
        "odds": "1.90",
        "raw_id": "10",
        "extra": {
            "score": "1-0",
            "goldbet": {"markName": mark_name, "selName": sel_name, "spreadId": ""},
        },
    }


def _pinnacle(description, home="Juventus", away="Milan"):
    return {
        "events": [
            {
                "event_id": 1,
                "parent_id": None,
                "home": home,
                "away": away,
                "event_type": "live",
                "is_have_odds": True,
                "periods": {
                    "num_0": {
                        "number": 0,
                        "description": description,
                        "money_line": {"home": 2.0, "away": 2.1},
                    }
                },
            }
        ]
    }


def _quote(market, period, odds="2.10", book="goldbet", sport="Soccer", label=""):
    return Quote(
        book=book,
        sport=sport,
        source_event_id="1",
        league="Serie A",
        home="Juventus",
        away="Milan",
        period=period,
        market=market,
        line=None,
        side="Home",
        odds=Decimal(odds),
        score="1-0",
        received_at=NOW,
        label=label,
    )


class _Stats:
    enabled = False

    def count(self, *args, **kwargs) -> None:
        return None


class _Engine:
    stats = _Stats()


def _scanner() -> Scanner:
    return Scanner(None, [], None, _Engine(), None)


class AllowedMarketsTests(unittest.TestCase):
    def test_only_the_screenshotted_markets_are_allowed(self):
        self.assertTrue(markets.allowed("Soccer", MONEYLINE, "FT"))
        self.assertTrue(markets.allowed("Soccer", MONEYLINE, "1H"))
        self.assertTrue(markets.allowed("Soccer", markets.DOUBLE_CHANCE, "1H"))
        self.assertTrue(markets.allowed("Soccer", markets.DRAW_NO_BET, "FT"))
        self.assertTrue(markets.allowed("Soccer", TOTAL, "1H"))
        self.assertTrue(markets.allowed("Basketball", TOTAL, "Q3"))
        self.assertTrue(markets.allowed("Basketball", TOTAL, "1H"))
        self.assertTrue(markets.allowed("Tennis", SET_TOTAL, "Set2"))
        self.assertTrue(markets.allowed("Tennis", TOTAL, "FT"))
        # Asian spread is a cross-only leg for Pinnacle, never a board market.
        self.assertFalse(markets.allowed("Soccer", SPREAD, "FT"))
        self.assertTrue(markets.cross_only("pinnacle", "Soccer", SPREAD, "FT"))
        self.assertFalse(markets.cross_only("goldbet", "Soccer", SPREAD, "FT"))
        self.assertFalse(markets.allowed("Soccer", TOTAL, "2H"))
        self.assertFalse(markets.allowed("Soccer", TOTAL, "Q1"))
        self.assertFalse(markets.allowed("Basketball", MONEYLINE, "FT"))
        self.assertFalse(markets.allowed("Basketball", MONEYLINE, "Q2"))
        self.assertFalse(markets.allowed("Basketball", TOTAL, "FT"))
        self.assertFalse(markets.allowed("Basketball", TOTAL, "2H"))
        self.assertFalse(markets.allowed("Basketball", TOTAL, "Q4"))
        self.assertFalse(markets.allowed("Tennis", MONEYLINE, "FT"))
        self.assertFalse(markets.allowed("Tennis", MONEYLINE, "Set1"))
        # A set total is the games of one set, a match total the games of the match.
        self.assertFalse(markets.allowed("Tennis", TOTAL, "Set1"))
        self.assertFalse(markets.allowed("Tennis", SET_TOTAL, "FT"))
        self.assertFalse(markets.allowed("Hockey", TOTAL, "FT"))

    def test_the_soft_book_never_quotes_the_pinnacle_only_markets(self):
        self.assertTrue(markets.soft_allowed("Soccer", MONEYLINE, "FT"))
        self.assertTrue(markets.soft_allowed("Soccer", markets.EUROPEAN_HANDICAP, "1H"))
        self.assertTrue(markets.soft_allowed("Soccer", TOTAL, "1H"))
        self.assertFalse(markets.soft_allowed("Soccer", markets.DOUBLE_CHANCE, "FT"))
        self.assertFalse(markets.soft_allowed("Soccer", SPREAD, "FT"))
        self.assertFalse(markets.soft_allowed("Basketball", MONEYLINE, "FT"))
        self.assertFalse(markets.soft_allowed("Basketball", TOTAL, "Q4"))
        self.assertFalse(markets.soft_allowed("Tennis", MONEYLINE, "FT"))

    def test_the_page_offers_what_the_table_says(self):
        self.assertEqual(
            SPORT_MARKETS["Soccer"],
            frozenset({"1x2", "double_chance", "european_handicap", "draw_no_bet", "total"}),
        )
        self.assertEqual(SPORT_MARKETS["Basketball"], frozenset({"total"}))
        self.assertEqual(SPORT_MARKETS["Tennis"], frozenset({"total"}))
        self.assertEqual(SPORT_PERIODS["Soccer"], frozenset({"FT", "1H"}))
        self.assertEqual(
            SPORT_PERIODS["Basketball"], frozenset({"1H", "Q1", "Q2", "Q3"})
        )
        self.assertEqual(
            SPORT_PERIODS["Tennis"], frozenset({"FT", "Set1", "Set2", "Set3", "Set4", "Set5"})
        )

    def test_a_derivative_name_is_recognised(self):
        self.assertTrue(markets.derivative("Totale calci d'angolo"))
        self.assertTrue(markets.derivative("Juventus (Corners)"))
        self.assertTrue(markets.derivative("Both teams to score"))
        self.assertTrue(markets.derivative("Totale squadra"))
        self.assertTrue(markets.derivative("1st Half Overtime"))
        self.assertFalse(markets.derivative("Over/Under"))
        self.assertFalse(markets.derivative("Esito Finale 1"))
        self.assertFalse(markets.derivative("Totale"))
        self.assertFalse(markets.derivative(""))


class GoldbetTextTests(unittest.TestCase):
    def test_a_corner_market_under_a_normal_name_never_becomes_a_quote(self):
        parsed = parse_goldbet(
            [
                _goldbet("Over/Under", "Over 9.5", sel_name="Calci d'angolo"),
                _goldbet("Over/Under", "Over 2.5"),
            ],
            NOW,
        )
        self.assertEqual(len(parsed.quotes), 1)
        self.assertEqual(parsed.quotes[0].line, Decimal("2.5"))
        self.assertTrue(any("angolo" in name.casefold() for name in parsed.unknown_labels))

    def test_the_market_text_is_kept_for_the_next_gate(self):
        parsed = parse_goldbet([_goldbet("Over/Under", "Over 2.5")], NOW)
        self.assertIn("Over/Under", parsed.quotes[0].label)

    def test_a_normal_market_still_parses(self):
        parsed = parse_goldbet([_goldbet("Esito Finale", "1")], NOW)
        self.assertEqual(len(parsed.quotes), 1)
        self.assertEqual(parsed.quotes[0].market, MONEYLINE)
        self.assertEqual(parsed.unknown_labels, [])



class PinnacleTextTests(unittest.TestCase):
    def test_a_corner_period_is_only_reported(self):
        parsed = parse_pinnacle(_pinnacle("Corners"), "Soccer", NOW)
        self.assertEqual(parsed.quotes, [])
        self.assertIn("Corners", parsed.unknown_periods)

    def test_a_derivative_event_without_parentheses_never_becomes_a_quote(self):
        parsed = parse_pinnacle(
            _pinnacle("Match", home="Juventus Corners", away="Milan Corners"), "Soccer", NOW
        )
        self.assertEqual(parsed.quotes, [])

    def test_a_derivative_event_with_parentheses_never_becomes_a_quote(self):
        parsed = parse_pinnacle(
            _pinnacle("Match", home="Juventus (Corners)", away="Milan (Corners)"), "Soccer", NOW
        )
        self.assertEqual(parsed.quotes, [])

    def test_a_normal_match_still_parses(self):
        parsed = parse_pinnacle(_pinnacle("Match"), "Soccer", NOW)
        self.assertEqual(len(parsed.quotes), 2)
        self.assertIn("Match", parsed.quotes[0].label)


class ScannerGateTests(unittest.TestCase):
    def _event(self, *quotes) -> MatchedEvent:
        return MatchedEvent(
            id="1",
            sport="Soccer",
            league="Serie A",
            home="Juventus",
            away="Milan",
            quotes=list(quotes),
            scores={},
        )

    def test_only_allowed_markets_reach_the_engine(self):
        scanner = _scanner()
        listed = scanner._allowed_matches(
            [
                self._event(
                    _quote(TOTAL, "FT", "2.10"),
                    _quote(SPREAD, "FT", "1.95"),
                    _quote(TOTAL, "1H", "2.05", book="pinnacle"),
                )
            ]
        )
        self.assertEqual(len(listed), 1)
        self.assertEqual(
            {(quote.market, quote.period) for quote in listed[0].quotes},
            {(TOTAL, "FT"), (TOTAL, "1H")},
        )
        self.assertEqual(scanner._refused, {("Soccer", SPREAD, "FT")})

    def test_an_event_with_only_refused_markets_disappears(self):
        scanner = _scanner()
        listed = scanner._allowed_matches(
            [
                self._event(
                    _quote(SPREAD, "FT"),
                    _quote(MONEYLINE, "Q1", sport="Basketball"),
                )
            ]
        )
        self.assertEqual(listed, [])

    def test_a_pinnacle_spread_stays_as_a_cross_leg(self):
        scanner = _scanner()
        listed = scanner._allowed_matches(
            [
                self._event(
                    _quote(SPREAD, "FT", "1.95", book="pinnacle"),
                    _quote(markets.EUROPEAN_HANDICAP, "FT", "2.10"),
                )
            ]
        )
        self.assertEqual(len(listed), 1)
        self.assertEqual(
            {(quote.book, quote.market) for quote in listed[0].quotes},
            {("pinnacle", SPREAD), ("goldbet", markets.EUROPEAN_HANDICAP)},
        )
        self.assertEqual(scanner._refused, set())

    def test_a_refused_market_is_named_once(self):
        scanner = _scanner()
        with self.assertLogs("surebet", level="INFO") as logs:
            scanner._allowed_matches([self._event(_quote(SPREAD, "FT"))])
            scanner._allowed_matches([self._event(_quote(SPREAD, "FT"))])
        named = [line for line in logs.output if "market out of scope" in line]
        self.assertEqual(len(named), 1)
        self.assertIn("Spread", named[0])


if __name__ == "__main__":
    unittest.main()
