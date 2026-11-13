import json
import unittest
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path

from surebet_scanner.config import Settings
from surebet_scanner.engine import SurebetEngine
from surebet_scanner.match import MatchedEvent
from surebet_scanner.models import AWAY, HOME, OVER, UNDER, Quote
from surebet_scanner.pinnacle import parse_pinnacle

ROOT = Path(__file__).resolve().parent.parent
NOW = datetime(2026, 10, 20, 3, 0, tzinfo=timezone.utc)
D = Decimal


def q(**kwargs) -> Quote:
    base = dict(
        book="goldbet",
        sport="Soccer",
        source_event_id="1",
        league="Serie A",
        home="Juventus",
        away="Milan",
        period="FT",
        market="Total",
        line=D("3.5"),
        side=UNDER,
        odds=D("2.1"),
        score="0-0",
        received_at=NOW,
    )
    base.update(kwargs)
    return Quote(**base)


def run(quotes, sport="Soccer", settings=None):
    books = []
    for quote in quotes:
        if quote.book not in books:
            books.append(quote.book)
    matched = MatchedEvent(
        id=f"{sport}|" + "|".join(f"{book}:1" for book in books),
        sport=sport,
        league="Serie A",
        home="Juventus",
        away="Milan",
        quotes=quotes,
        scores={book: "0-0" for book in books},
    )
    return SurebetEngine(settings or Settings()).update([matched], NOW)


def over(**kwargs):
    base = dict(book="pinnacle", side=OVER, line=D("2.5"), source_event_id="2")
    base.update(kwargs)
    return q(**base)


class TotalMiddleTests(unittest.TestCase):
    def test_half_lines_open_a_middle_with_fixed_values(self):
        # Over 2.5 and Under 3.5 both at 2.1. Stakes 0.5 / 0.5.
        # Outer cases pay 0.5 * 2.1 = 1.05, profit 0.05. Both win on exactly 3 goals,
        # paying 1.05 + 1.05 - 1 = 1.1. The band is one goal wide.
        result = run([over(odds=D("2.1")), q(odds=D("2.1"))])
        self.assertEqual(len(result.opened), 1)
        item = result.opened[0]
        self.assertEqual(item.kind, "middle")
        self.assertEqual(item.line, "2.5-3.5")
        self.assertEqual(item.profit, D("0.05"))
        self.assertEqual(item.middle, D("1.1"))
        self.assertEqual(item.middle_size, D("1"))
        self.assertEqual([(leg.book, leg.side, leg.line) for leg in item.legs], [("pinnacle", OVER, "2.5"), ("goldbet", UNDER, "3.5")])

    def test_whole_lines_report_the_band_and_keep_the_outer_profit(self):
        # Over 2 and Under 4 at 2.1: a push pays the stake back and the other leg pays 1.05,
        # so a push case nets 0.5 + 1.05 - 1 = 0.55, above the 0.05 outer profit.
        result = run(
            [over(odds=D("2.1"), line=D("2")), q(odds=D("2.1"), line=D("4"))],
            settings=Settings(max_middle_gap=None),
        )
        self.assertEqual(len(result.opened), 1)
        item = result.opened[0]
        self.assertEqual(item.line, "2-4")
        self.assertEqual(item.profit, D("0.05"))
        self.assertEqual(item.middle, D("1.1"))
        self.assertEqual(item.middle_size, D("2"))

    def test_reversed_orientation_is_not_a_middle(self):
        result = run([over(odds=D("2.1"), line=D("3.5")), q(odds=D("2.1"), line=D("2.5"))])
        self.assertEqual(result.opened, ())
        self.assertEqual(result.compares, ())

    def test_quarter_lines_are_rejected(self):
        result = run([over(odds=D("2.1"), line=D("2.25")), q(odds=D("2.1"), line=D("3.75"))])
        self.assertEqual(result.opened, ())

    def test_same_book_is_excluded(self):
        result = run([q(book="goldbet", side=OVER, line=D("2.5")), q(book="goldbet")])
        self.assertEqual(result.opened, ())

    def test_stale_leg_is_excluded(self):
        old = NOW - timedelta(seconds=3600)
        result = run([over(odds=D("2.1"), received_at=old), q(odds=D("2.1"))])
        self.assertEqual(result.opened, ())

    def test_team_totals_never_form_a_middle(self):
        for market in ("HomeTotal", "AwayTotal"):
            result = run(
                [
                    over(odds=D("2.1"), market=market, line=D("0.5")),
                    q(odds=D("2.1"), market=market, line=D("1.5")),
                ]
            )
            self.assertEqual([i for i in result.opened if i.kind == "middle"], [], msg=market)

    def test_fixture_parses_and_the_middle_opens(self):
        # Fixture: Pinnacle Over 2.5 at 2.1. Goldbet Under 3.5 at 2.1 is added.
        parsed = parse_pinnacle(
            json.loads((ROOT / "samples" / "total_middle.json").read_text(encoding="utf-8")),
            "Soccer",
            NOW,
        )
        self.assertFalse(parsed.stale)
        quotes = [x for x in parsed.quotes if x.side == OVER] + [q(odds=D("2.1"))]
        result = run(quotes)
        self.assertEqual(len(result.opened), 1)
        item = result.opened[0]
        self.assertEqual(item.kind, "middle")
        self.assertEqual(item.line, "2.5-3.5")
        self.assertEqual(item.profit, D("0.05"))
        self.assertEqual(item.middle, D("1.1"))


if __name__ == "__main__":
    unittest.main()
