import re
import tempfile
import unittest
from datetime import datetime, timezone
from decimal import Decimal
from pathlib import Path

from surebet_scanner.match import EventMatcher
from surebet_scanner.match_compare import log_match_comparisons
from surebet_scanner.models import HOME, Quote

NOW = datetime(2026, 12, 16, 12, 34, 56, tzinfo=timezone.utc)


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


class MatchCompareLogTests(unittest.TestCase):
    def test_matcher_records_every_goldbet_pinnacle_pair(self):
        matcher = EventMatcher()
        quotes = [
            q(),
            q(source_event_id="2", home="Inter", away="Roma", score="0-0"),
            q(book="pinnacle", source_event_id="9", home="Juventus", away="Milan", score="1-0"),
            q(book="pinnacle", source_event_id="10", home="Inter", away="Roma", score="0-0"),
        ]
        matcher.match(quotes)

        self.assertEqual(len(matcher.compared_goldbet), 2)
        self.assertEqual(len(matcher.comparisons), 4)
        self.assertTrue(all({"goldbet", "pinnacle"} == {item.left.book, item.right.book} for item in matcher.comparisons))

    def test_log_groups_candidates_under_each_goldbet_event(self):
        matcher = EventMatcher()
        matcher.match(
            [
                q(),
                q(source_event_id="2", home="Inter", away="Roma", score="0-0"),
                q(book="pinnacle", source_event_id="9", home="Juventus", away="Milan", score="1-0"),
            ]
        )
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "match-compare.txt"
            log_match_comparisons(
                matcher.comparisons,
                matcher.compared_goldbet.values(),
                NOW,
                "first overview",
                path,
            )
            text = path.read_text(encoding="utf-8")

        self.assertRegex(text, r"=== \[\d+\] 12:34:56 \| first overview ===")
        self.assertIn("1. Inter vs Roma", text)
        self.assertIn("2. Juventus vs Milan", text)
        self.assertIn(" - Juventus vs Milan | score=", text)
        self.assertIn("| score 1-0 / 1-0 | agree=yes | MATCH", text)
        self.assertRegex(text, r" - Juventus vs Milan \| score=0\.\d{3} \| flip=(yes|no) \| score 0-0 / 1-0 \| agree=no \| score_disagree")

    def test_no_pinnacle_candidate_is_marked(self):
        matcher = EventMatcher()
        matcher.match([q()])
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "match-compare.txt"
            log_match_comparisons(
                matcher.comparisons,
                matcher.compared_goldbet.values(),
                NOW,
                "first overview",
                path,
            )
            text = path.read_text(encoding="utf-8")
        self.assertIn("1. Juventus vs Milan", text)
        self.assertIn(" - (no Pinnacle events)", text)


if __name__ == "__main__":
    unittest.main()
