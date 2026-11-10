"""The protection window: an older snapshot may not undo a fresher push.

`now` is when the snapshot request started, so a price the book pushed after that
is newer than the response. A price pushed just before it is treated the same way
when the two disagree, and an equal price is still restamped so restamping never
loses freshness.
"""

import unittest
from datetime import datetime, timedelta, timezone
from decimal import Decimal

from surebet_scanner.board import MERGE_KEEP, PROTECT_WINDOW, QuoteBoard
from surebet_scanner.models import OVER, Quote

NOW = datetime(2026, 11, 10, 12, 0, tzinfo=timezone.utc)
LONG = timedelta(seconds=120)


def q(odds="2.10", received_at=NOW, side=OVER) -> Quote:
    return Quote(
        book="pinnacle",
        sport="Tennis",
        source_event_id="1",
        league="ATP",
        home="Sinner",
        away="Alcaraz",
        period="FT",
        market="Total",
        line=Decimal("22.5"),
        side=side,
        odds=Decimal(odds),
        score="1-0",
        received_at=received_at,
    )


class ProtectionWindowTests(unittest.TestCase):
    def board_with(self, quote):
        board = QuoteBoard()
        board.replace_sport("pinnacle", "Tennis", [quote], NOW)
        return board

    def snapshot(self, board, quote, when, protect=PROTECT_WINDOW):
        return board.merge_quotes("pinnacle", "Tennis", [quote], when, protect)

    def rows(self, board, now):
        return {(quote.side, quote.odds, quote.received_at) for quote in board.active(now, LONG)}

    def test_a_disagreeing_snapshot_inside_the_window_keeps_the_pushed_price(self):
        board = self.board_with(q("2.10"))
        protected = self.snapshot(board, q("2.50", NOW + timedelta(seconds=2)), NOW + timedelta(seconds=2))
        self.assertEqual(protected, 1)
        self.assertEqual(
            self.rows(board, NOW + timedelta(seconds=2)),
            {(OVER, Decimal("2.100"), NOW)},
        )

    def test_the_snapshot_wins_once_the_window_has_passed(self):
        board = self.board_with(q("2.10"))
        later = NOW + PROTECT_WINDOW + timedelta(seconds=1)
        self.snapshot(board, q("2.50", later), later)
        self.assertEqual(self.rows(board, later), {(OVER, Decimal("2.500"), later)})

    def test_an_equal_price_is_still_restamped(self):
        board = self.board_with(q("2.10"))
        later = NOW + timedelta(seconds=2)
        protected = self.snapshot(board, q("2.10", later), later)
        self.assertEqual(protected, 0)
        self.assertEqual(self.rows(board, later), {(OVER, Decimal("2.100"), later)})

    def test_a_push_during_the_request_beats_the_response(self):
        pushed_at = NOW + timedelta(seconds=7)
        board = self.board_with(q("2.10", pushed_at))
        started = NOW + timedelta(seconds=6)
        protected = self.snapshot(board, q("2.50", started), started)
        self.assertEqual(protected, 0)
        self.assertEqual(self.rows(board, pushed_at), {(OVER, Decimal("2.100"), pushed_at)})

    def test_a_quote_the_snapshot_did_not_list_is_never_restamped(self):
        board = self.board_with(q("2.10"))
        later = NOW + timedelta(seconds=2)
        board.merge_quotes("pinnacle", "Tennis", [], later)
        self.assertEqual(self.rows(board, later), {(OVER, Decimal("2.100"), NOW)})

    def test_a_quote_the_snapshot_did_not_list_expires(self):
        board = self.board_with(q("2.10"))
        later = NOW + timedelta(seconds=2)
        board.merge_quotes("pinnacle", "Tennis", [], later)
        gone = NOW + MERGE_KEEP + timedelta(seconds=1)
        board.merge_quotes("pinnacle", "Tennis", [], gone)
        self.assertEqual(board.active(gone, LONG), [])

    def test_the_first_snapshot_of_a_sport_is_never_protected(self):
        board = QuoteBoard()
        protected = board.merge_quotes("pinnacle", "Tennis", [q("2.10")], NOW)
        self.assertEqual(protected, 0)
        self.assertEqual(self.rows(board, NOW), {(OVER, Decimal("2.100"), NOW)})

    def test_a_zero_window_lets_every_snapshot_through(self):
        board = self.board_with(q("2.10"))
        later = NOW + timedelta(seconds=2)
        protected = self.snapshot(board, q("2.50", later), later, timedelta(0))
        self.assertEqual(protected, 0)
        self.assertEqual(self.rows(board, later), {(OVER, Decimal("2.500"), later)})

    def test_an_excluded_sport_is_not_touched(self):
        board = self.board_with(q("2.10"))
        board.exclude_sport("pinnacle", "Tennis")
        later = NOW + timedelta(seconds=2)
        self.assertEqual(self.snapshot(board, q("2.50", later), later), 0)
        self.assertEqual(board.active(later, LONG), [])

    def test_each_side_is_protected_on_its_own(self):
        from surebet_scanner.models import AWAY

        board = self.board_with(q("2.10"))
        board.merge_quotes("pinnacle", "Tennis", [q("1.90", NOW, AWAY)], NOW)
        later = NOW + timedelta(seconds=2)
        protected = board.merge_quotes(
            "pinnacle",
            "Tennis",
            [q("2.50", later), q("1.90", later, AWAY)],
            later,
        )
        self.assertEqual(protected, 1)
        kept = {(quote.side, quote.odds) for quote in board.active(later, LONG)}
        self.assertEqual(kept, {(OVER, Decimal("2.100")), (AWAY, Decimal("1.900"))})


if __name__ == "__main__":
    unittest.main()
