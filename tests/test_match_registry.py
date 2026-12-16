import unittest
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path

from surebet_scanner.config import Settings
from surebet_scanner.engine import SurebetEngine
from surebet_scanner.match import EventMatcher
from surebet_scanner.models import HOME, OVER, TOTAL, Quote
from surebet_scanner.scanner import MATCH_GRACE, Scanner
from surebet_scanner.sink import SurebetSink

NOW = datetime(2026, 12, 16, 12, 0, tzinfo=timezone.utc)


def q(**kwargs) -> Quote:
    base = dict(
        book="goldbet",
        sport="Soccer",
        source_event_id="1",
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


class SpyMatcher(EventMatcher):
    def __init__(self):
        super().__init__()
        self.seen = []

    def match(self, quotes):
        self.seen.append({(quote.book, str(quote.source_event_id)) for quote in quotes})
        return super().match(quotes)


def make_scanner():
    settings = Settings(alias_path=str(Path("data") / "test-aliases-do-not-write.json"))
    matcher = SpyMatcher()
    return Scanner(settings, [], matcher, SurebetEngine(settings), SurebetSink())


class MatchRegistryTests(unittest.TestCase):
    def test_next_pass_matches_only_new_unregistered_events(self):
        scan = make_scanner()
        first = [
            q(home=HOME, market="Moneyline", line=None, odds=Decimal("2.10")),
            q(book="pinnacle", source_event_id="9", home=HOME, market="Moneyline", line=None),
        ]
        second = [
            q(source_event_id="2", home="Inter", away="Roma"),
            q(book="pinnacle", source_event_id="10", home="Inter", away="Roma"),
        ]
        matches = scan._match_for_cycle(first, NOW, full=False)
        self.assertEqual(len(matches), 1)
        self.assertEqual(len(scan._registered_matches), 1)

        matches = scan._match_for_cycle(first + second, NOW + timedelta(seconds=1), full=False)
        self.assertEqual(len(matches), 2)
        self.assertEqual(len(scan._registered_matches), 2)
        self.assertEqual(len(scan.matcher.seen), 2)
        self.assertEqual(
            scan.matcher.seen[1],
            {("goldbet", "2"), ("pinnacle", "10")},
        )

    def test_registered_match_survives_one_missing_cycle_then_expires(self):
        scan = make_scanner()
        quotes = [q(), q(book="pinnacle", source_event_id="9")]
        scan._match_for_cycle(quotes, NOW, full=False)
        self.assertEqual(len(scan._registered_matches), 1)

        only_gold = scan._match_for_cycle([quotes[0]], NOW + timedelta(seconds=5), full=False)
        self.assertEqual(only_gold, [])
        self.assertEqual(len(scan._registered_matches), 1)

        scan._match_for_cycle([quotes[0]], NOW + timedelta(seconds=5) + MATCH_GRACE + timedelta(seconds=1), full=False)
        self.assertEqual(scan._registered_matches, {})


if __name__ == "__main__":
    unittest.main()
