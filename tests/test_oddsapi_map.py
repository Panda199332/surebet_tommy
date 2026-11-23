"""Odds-API.io payload → Quote mapping."""

from __future__ import annotations

import unittest
from datetime import datetime, timezone
from decimal import Decimal

from surebet_scanner import markets
from surebet_scanner.models import (
    AWAY,
    DOUBLE_CHANCE,
    DRAW,
    DRAW_NO_BET,
    EUROPEAN_HANDICAP,
    HOME,
    MONEYLINE,
    OVER,
    Quote,
    SET_TOTAL,
    TOTAL,
    UNDER,
)
from surebet_scanner.oddsapi_map import (
    EventMeta,
    event_meta_from_row,
    market_names,
    parse_market_name,
    quotes_from_odds_message,
    restamp_scores,
    score_text,
    sport_from_payload,
)


NOW = datetime(2026, 3, 19, 12, 0, tzinfo=timezone.utc)


class OddsApiMapTests(unittest.TestCase):
    def test_sport_tokens(self):
        self.assertEqual(sport_from_payload("football"), "Soccer")
        self.assertEqual(sport_from_payload({"slug": "tennis", "name": "Tennis"}), "Tennis")
        self.assertIsNone(sport_from_payload("ice-hockey"))

    def test_score_text(self):
        self.assertEqual(score_text({"home": 2, "away": 1}), "2-1")
        self.assertEqual(score_text({}), "")

    def test_restamp_scores_keeps_odds_age(self):
        quote = Quote(
            book="goldbet",
            sport="Tennis",
            source_event_id="1",
            league="",
            home="A",
            away="B",
            period="FT",
            market=TOTAL,
            line=Decimal("22.5"),
            side=OVER,
            odds=Decimal("1.90"),
            score="0-0",
            received_at=NOW,
        )
        stamped = restamp_scores([quote], "1-0")
        self.assertEqual(len(stamped), 1)
        self.assertEqual(stamped[0].score, "1-0")
        self.assertEqual(stamped[0].odds, quote.odds)
        self.assertEqual(stamped[0].received_at, NOW)

    def test_event_meta_from_rest_row(self):
        meta = event_meta_from_row(
            {
                "id": 63017989,
                "home": "Manchester United",
                "away": "Liverpool",
                "sport": {"name": "Football", "slug": "football"},
                "league": {"name": "Premier League", "slug": "england-premier-league"},
                "scores": {"home": 1, "away": 0},
                "status": "live",
            }
        )
        self.assertIsNotNone(meta)
        assert meta is not None
        self.assertEqual(meta.sport, "Soccer")
        self.assertEqual(meta.score, "1-0")
        self.assertEqual(meta.league, "Premier League")

    def test_parse_market_names(self):
        cases = [
            ("ML", "Soccer", (MONEYLINE, "FT")),
            ("ML HT", "Soccer", (MONEYLINE, "1H")),
            ("Totals", "Soccer", (TOTAL, "FT")),
            ("Totals HT", "Soccer", (TOTAL, "1H")),
            ("Draw No Bet HT", "Soccer", (DRAW_NO_BET, "1H")),
            ("European Handicap", "Soccer", (EUROPEAN_HANDICAP, "FT")),
            ("European Handicap HT", "Soccer", (EUROPEAN_HANDICAP, "1H")),
            ("Totals HT", "Basketball", (TOTAL, "1H")),
            ("Totals 2Q", "Basketball", (TOTAL, "Q2")),
            ("Totals 3Q", "Basketball", (TOTAL, "Q3")),
            ("Totals (Games)", "Tennis", (TOTAL, "FT")),
            ("Totals 1st Set", "Tennis", (SET_TOTAL, "Set1")),
        ]
        refused = [
            ("Totals 2H", "Soccer"),
            ("Double Chance", "Soccer"),
            ("European Handicap 2H", "Soccer"),
            ("ML", "Basketball"),
            ("Totals", "Basketball"),
            ("Totals 4Q", "Basketball"),
            ("ML", "Tennis"),
            ("ML 2nd Set", "Tennis"),
        ]
        for name, sport, wanted in cases:
            with self.subTest(name=name, sport=sport):
                self.assertEqual(parse_market_name(name, sport), wanted)
        for name, sport in refused:
            with self.subTest(name=name, sport=sport):
                self.assertIsNone(parse_market_name(name, sport))

    def test_a_derivative_or_ambiguous_name_never_maps(self):
        refused = [
            ("Corners Totals", "Soccer"),
            ("Corners Totals HT", "Soccer"),
            ("Corners Spread", "Soccer"),
            ("Corners ML", "Soccer"),
            ("1st Half Corners", "Soccer"),
            ("Bookings Totals", "Soccer"),
            ("Bookings Spread", "Soccer"),
            ("Team Total Home", "Soccer"),
            ("Both Teams To Score", "Soccer"),
            ("Spread", "Soccer"),
            ("Totals Regulation", "Basketball"),
            ("3-Way Result", "Basketball"),
            ("ML 1Q", "Basketball"),
            ("ML HT", "Basketball"),
            ("Spread", "Basketball"),
            ("Team Total Home", "Basketball"),
            # Tennis "Totals" counts sets, never games.
            ("Totals", "Tennis"),
            ("Spread", "Tennis"),
            ("Spread (Games)", "Tennis"),
            ("Totals (Aces)", "Tennis"),
            ("Totals (Breaks)", "Tennis"),
            ("Totals (Double Faults)", "Tennis"),
            ("Team Total (Games) Home", "Tennis"),
            ("ML Set 1 Game 3", "Tennis"),
            ("Totals 3Q", "Soccer"),
            ("Totals 1st Set", "Basketball"),
        ]
        for name, sport in refused:
            with self.subTest(name=name, sport=sport):
                self.assertIsNone(parse_market_name(name, sport))

    def test_a_corner_total_never_meets_the_goal_total_on_the_same_line(self):
        meta = EventMeta("9", "Soccer", "A", "B", score="0-0")
        message = {
            "id": "9",
            "bookie": "Goldbet IT",
            "markets": [
                {"name": "Corners Totals", "odds": [{"hdp": 5.5, "over": "1.90", "under": "1.90"}]},
                {"name": "Totals", "odds": [{"hdp": 5.5, "over": "9.00", "under": "1.02"}]},
            ],
        }
        parsed = quotes_from_odds_message(message, meta, NOW)
        self.assertEqual(
            {(q.market, q.period, q.side, q.line, q.odds, q.label) for q in parsed.quotes},
            {
                (TOTAL, "FT", OVER, Decimal("5.50"), Decimal("9.000"), "Totals"),
                (TOTAL, "FT", UNDER, Decimal("5.50"), Decimal("1.020"), "Totals"),
            },
        )
        self.assertEqual(parsed.unknown_markets, ("Corners Totals",))

    def test_soccer_moneyline_keeps_three_ways_and_other_sports_have_none(self):
        ball = EventMeta("1", "Basketball", "A", "B")
        two_way = {"id": "1", "markets": [{"name": "ML", "odds": [{"home": "1.75", "away": "1.90"}]}]}
        three_way = {
            "id": "1",
            "markets": [{"name": "ML", "odds": [{"home": "2.10", "draw": "12.0", "away": "2.20"}]}],
        }
        self.assertEqual(quotes_from_odds_message(two_way, ball, NOW).quotes, ())
        self.assertEqual(quotes_from_odds_message(three_way, ball, NOW).quotes, ())
        soccer = EventMeta("1", "Soccer", "A", "B")
        self.assertEqual(quotes_from_odds_message(two_way, soccer, NOW).quotes, ())
        self.assertEqual(
            {q.side for q in quotes_from_odds_message(three_way, soccer, NOW).quotes}, {HOME, DRAW, AWAY}
        )

    def test_the_subscription_is_exactly_the_mapped_names(self):
        names = market_names()
        self.assertLessEqual(len(names), 40)
        self.assertEqual(len(names), len(set(names)))
        for name in names:
            with self.subTest(name=name):
                mapped = [sport for sport in ("Soccer", "Basketball", "Tennis") if parse_market_name(name, sport)]
                self.assertTrue(mapped)
        self.assertIn("Totals (Games)", names)
        self.assertIn("Totals 1st Set", names)
        self.assertIn("Totals 1Q", names)
        self.assertIn("European Handicap", names)
        self.assertIn("European Handicap HT", names)
        self.assertNotIn("ML 1st Set", names)
        self.assertNotIn("Double Chance HT", names)
        self.assertNotIn("Spread", names)

    def test_every_mapped_pair_is_inside_the_contract(self):
        for sport in ("Soccer", "Basketball", "Tennis"):
            for name in market_names():
                parsed = parse_market_name(name, sport)
                if parsed is None:
                    continue
                with self.subTest(sport=sport, name=name):
                    self.assertTrue(markets.allowed(sport, *parsed))

    def test_quotes_from_updated_message(self):
        meta = EventMeta(
            event_id="63017989",
            sport="Soccer",
            home="Manchester United",
            away="Liverpool",
            league="Premier League",
            score="1-0",
        )
        message = {
            "type": "updated",
            "seq": 482917,
            "id": "63017989",
            "bookie": "Goldbet",
            "url": "https://example/match/63017989",
            "markets": [
                {
                    "name": "ML",
                    "odds": [{"home": "1.85", "draw": "3.25", "away": "2.10"}],
                },
                {
                    "name": "Totals",
                    "odds": [{"hdp": 2.5, "over": "1.85", "under": "2.10"}],
                },
            ],
        }
        parsed = quotes_from_odds_message(message, meta, NOW, bookie_allow=frozenset({"goldbet"}))
        self.assertEqual(parsed.bookie, "Goldbet")
        sides = {(q.market, q.side, q.line) for q in parsed.quotes}
        self.assertIn((MONEYLINE, HOME, None), sides)
        self.assertIn((MONEYLINE, DRAW, None), sides)
        self.assertIn((MONEYLINE, AWAY, None), sides)
        self.assertIn((TOTAL, OVER, Decimal("2.50")), sides)
        self.assertIn((TOTAL, UNDER, Decimal("2.50")), sides)
        sample = next(q for q in parsed.quotes if q.side == HOME and q.market == MONEYLINE)
        self.assertEqual(sample.book, "goldbet")
        self.assertEqual(sample.odds, Decimal("1.850"))
        self.assertIsNotNone(sample.goldbet)
        assert sample.goldbet is not None
        self.assertEqual(sample.goldbet.event_id, "63017989")
        self.assertTrue(sample.goldbet.sel_id)

    def test_european_handicap_needs_a_draw_and_keeps_the_home_key(self):
        meta = EventMeta("1", "Soccer", "A", "B", score="0-0")
        three_way = {
            "id": "1",
            "markets": [
                {
                    "name": "European Handicap",
                    "odds": [{"hdp": 1, "home": "2.10", "draw": "3.40", "away": "3.20"}],
                }
            ],
        }
        parsed = quotes_from_odds_message(three_way, meta, NOW)
        self.assertEqual(
            {(q.market, q.side, q.line, q.odds) for q in parsed.quotes},
            {
                (EUROPEAN_HANDICAP, HOME, Decimal("1"), Decimal("2.100")),
                (EUROPEAN_HANDICAP, DRAW, Decimal("1"), Decimal("3.400")),
                (EUROPEAN_HANDICAP, AWAY, Decimal("1"), Decimal("3.200")),
            },
        )
        asian = {
            "id": "1",
            "markets": [{"name": "European Handicap", "odds": [{"hdp": -0.5, "home": "1.95", "away": "1.85"}]}],
        }
        self.assertEqual(quotes_from_odds_message(asian, meta, NOW).quotes, ())

    def test_bookie_filter_skips_other_books(self):
        meta = EventMeta("1", "Soccer", "A", "B")
        message = {
            "id": "1",
            "bookie": "Bet365",
            "markets": [{"name": "ML", "odds": [{"home": "2.0", "away": "1.8"}]}],
        }
        parsed = quotes_from_odds_message(message, meta, NOW, bookie_allow=frozenset({"goldbet"}))
        self.assertEqual(parsed.quotes, ())


if __name__ == "__main__":
    unittest.main()
