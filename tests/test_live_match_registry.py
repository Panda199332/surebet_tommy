import unittest
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path

from surebet_scanner.config import Settings
from surebet_scanner.engine import SurebetEngine
from surebet_scanner.match import EventMatcher
from surebet_scanner.models import HOME, Quote
from surebet_scanner.scanner import Scanner
from surebet_scanner.sink import SurebetSink

NOW = datetime(2026, 12, 17, 0, 0, tzinfo=timezone.utc)


def q(**kwargs) -> Quote:
    base = dict(
        book="goldbet",
        sport="Soccer",
        source_event_id="1",
        league="Serie A",
        home="Juventus",
        away="Milan",
        period="FT",
        market="Moneyline",
        line=None,
        side=HOME,
        odds=Decimal("2.00"),
        score="1-0",
        received_at=NOW,
    )
    base.update(kwargs)
    return Quote(**base)


def make_scanner():
    settings = Settings(alias_path=str(Path("data") / "test-aliases-do-not-write.json"))
    return Scanner(settings, [], EventMatcher(), SurebetEngine(settings), SurebetSink())


class LiveMatchRegistryTests(unittest.TestCase):
    def test_pinnacle_first_match_chooses_highest_score(self):
        scan = make_scanner()
        quotes = [
            q(source_event_id="1", home="Juventus", away="Milan"),
            q(source_event_id="2", home="Inter", away="Roma"),
            q(book="pinnacle", source_event_id="9", home="Juventus", away="Milan"),
        ]
        scan._sync_live_events(quotes, NOW, True)
        scan._match_live_events(NOW)

        self.assertEqual(scan._pinnacle_unmatched, {})
        self.assertEqual(list(scan._registered_matches.values())[0].source_ids["goldbet"], "1")
        self.assertEqual(list(scan._goldbet_unmatched), [("Soccer", "2")])

    def test_pinnacle_event_is_removed_after_sixty_seconds(self):
        scan = make_scanner()
        quotes = [q(), q(book="pinnacle", source_event_id="9")]
        scan._sync_live_events(quotes, NOW, True)
        scan._match_live_events(NOW)
        self.assertEqual(len(scan._registered_matches), 1)

        scan._sync_live_events([q()], NOW + timedelta(seconds=59), False)
        self.assertEqual(len(scan._registered_matches), 1)

        scan._sync_live_events([q()], NOW + timedelta(seconds=61), False)
        self.assertEqual(scan._registered_matches, {})
        self.assertIn(("Soccer", "1"), scan._goldbet_unmatched)

    def test_goldbet_event_is_removed_after_three_missing_overviews(self):
        scan = make_scanner()
        quotes = [q(), q(book="pinnacle", source_event_id="9")]
        scan._sync_live_events(quotes, NOW, True)
        scan._match_live_events(NOW)
        self.assertEqual(len(scan._registered_matches), 1)

        for seconds in (1, 2):
            scan._sync_live_events([quotes[1]], NOW + timedelta(seconds=seconds), True)
            self.assertEqual(len(scan._registered_matches), 1)

        scan._sync_live_events([quotes[1]], NOW + timedelta(seconds=3), True)
        self.assertEqual(scan._registered_matches, {})
        self.assertIn(("Soccer", "9"), scan._pinnacle_unmatched)

    def test_live_match_queues_below_auto_candidate_for_resolver(self):
        scan = make_scanner()
        quotes = [
            q(
                sport="Basketball",
                source_event_id="1",
                home="Perth Lynx",
                away="Dandenong Rangers",
                score="20-24",
            ),
            q(
                book="pinnacle",
                sport="Basketball",
                source_event_id="9",
                home="Perth Lynx",
                away="Southside Flyers",
                score="20-24",
            ),
        ]
        scan._sync_live_events(quotes, NOW, True)
        scan._match_live_events(NOW)

        self.assertEqual(scan._registered_matches, {})
        self.assertEqual(len(scan.matcher.candidates), 1)
        self.assertEqual(scan.matcher.candidates[0].sport, "Basketball")
        self.assertGreater(scan.matcher.candidates[0].score, 0)

    def test_alias_learning_marks_live_matching_dirty(self):
        scan = make_scanner()

        class Resolver:
            def drain(self):
                return 1

            def submit(self, candidates):
                return 0

        scan.resolver = Resolver()
        scan._live_match_dirty = False
        scan.matcher.candidates = [object()]
        scan._drain_aliases()

        self.assertTrue(scan._live_match_dirty)
        self.assertEqual(scan.matcher.candidates, [])


if __name__ == "__main__":
    unittest.main()
