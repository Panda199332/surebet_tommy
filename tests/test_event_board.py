import unittest
from datetime import datetime, timedelta, timezone
from decimal import Decimal

from surebet_scanner.board import QuoteBoard
from surebet_scanner.event_board import build_event_board
from surebet_scanner.match import EventMatcher
from surebet_scanner.models import HOME, OVER, TOTAL, CycleResult, Quote
from surebet_scanner.sink import SurebetSink
from surebet_scanner.web import event_snapshot

NOW = datetime(2026, 12, 16, 12, 0, tzinfo=timezone.utc)


def q(**kwargs) -> Quote:
    base = dict(
        book="goldbet",
        sport="Soccer",
        source_event_id="10",
        league="Serie A",
        home="Juventus",
        away="Milan",
        period="FT",
        market=TOTAL,
        line=Decimal("2.5"),
        side=OVER,
        odds=Decimal("2.00"),
        score="1-0",
        received_at=NOW,
    )
    base.update(kwargs)
    return Quote(**base)


class EventBoardTests(unittest.TestCase):
    def test_quotes_collapse_to_one_event_and_matched_pair(self):
        quotes = [
            q(received_at=NOW - timedelta(seconds=2)),
            q(market="Moneyline", line=None, home=HOME, received_at=NOW),
            q(book="pinnacle", source_event_id="9001", home="Juventus", away="Milan"),
        ]
        matches = EventMatcher().match(quotes)
        self.assertEqual(len(matches), 1)

        board = build_event_board(quotes, matches)

        self.assertEqual(len(board["goldbet"]), 1)
        gold = board["goldbet"][0]
        self.assertEqual(gold["key"], "goldbet:10")
        self.assertEqual((gold["home"], gold["away"], gold["score"]), ("Juventus", "Milan", "1-0"))
        self.assertTrue(gold["matched"])
        self.assertEqual(gold["received_at"], NOW.isoformat())

        self.assertEqual(len(board["pinnacle"]), 1)
        self.assertEqual(board["pinnacle"][0]["key"], "pinnacle:9001")
        self.assertTrue(board["pinnacle"][0]["matched"])

        self.assertEqual(len(board["matched"]), 1)
        row = board["matched"][0]
        self.assertEqual((row["home"], row["away"]), ("Juventus", "Milan"))
        self.assertEqual(row["goldbet_key"], "goldbet:10")
        self.assertEqual(row["pinnacle_key"], "pinnacle:9001")
        self.assertEqual(row["scores"], {"goldbet": "1-0", "pinnacle": "1-0"})

    def test_unmatched_event_stays_only_in_its_book_column(self):
        quotes = [
            q(),
            q(book="pinnacle", source_event_id="9001"),
            q(sport="Basketball", source_event_id="20", league="NBA", home="Lakers", away="Celtics", score="30-28"),
        ]
        matches = EventMatcher().match(quotes)
        board = build_event_board(quotes, matches)

        gold_by_key = {row["key"]: row for row in board["goldbet"]}
        self.assertEqual(set(gold_by_key), {"goldbet:10", "goldbet:20"})
        self.assertTrue(gold_by_key["goldbet:10"]["matched"])
        self.assertFalse(gold_by_key["goldbet:20"]["matched"])
        self.assertEqual([row["key"] for row in board["pinnacle"]], ["pinnacle:9001"])
        self.assertEqual(len(board["matched"]), 1)

    def test_reversed_side_event_keeps_the_names_its_book_sent(self):
        quotes = [
            q(),
            q(book="pinnacle", source_event_id="9001", home="Milan", away="Juventus", score="0-1"),
        ]
        matches = EventMatcher().match(quotes)
        self.assertEqual(len(matches), 1)

        board = build_event_board(quotes, matches)

        pin = board["pinnacle"][0]
        self.assertEqual((pin["home"], pin["away"], pin["score"]), ("Milan", "Juventus", "0-1"))
        self.assertEqual(board["matched"][0]["home"], matches[0].home)
        self.assertEqual(board["matched"][0]["pinnacle_key"], "pinnacle:9001")

    def test_sink_publish_stores_the_board_for_the_events_snapshot(self):
        quotes = [q(), q(book="pinnacle", source_event_id="9001")]
        matches = EventMatcher().match(quotes)
        board = build_event_board(quotes, matches)
        sink = SurebetSink()

        self.assertEqual(event_snapshot(sink, NOW)["goldbet"], [])
        sink.publish(CycleResult((), (), 0), QuoteBoard(), matches, [], board)

        payload = event_snapshot(sink, NOW)
        self.assertEqual(payload["now"], NOW.isoformat())
        self.assertEqual(payload["goldbet"], board["goldbet"])
        self.assertEqual(payload["pinnacle"], board["pinnacle"])
        self.assertEqual(payload["matched"], board["matched"])

    def test_publish_without_events_keeps_previous_board(self):
        previous = {"goldbet": [{"key": "goldbet:1"}], "pinnacle": [], "matched": []}
        sink = SurebetSink()
        sink.event_board = previous

        sink.publish(CycleResult((), (), 0), QuoteBoard(), [], [])

        self.assertIs(sink.event_board, previous)


if __name__ == "__main__":
    unittest.main()
