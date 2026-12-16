import logging
import re
import shutil
import tempfile
import unittest
from datetime import datetime, timezone
from decimal import Decimal
from pathlib import Path

from surebet_scanner.board import QuoteBoard
from surebet_scanner.match import EventMatcher
from surebet_scanner.models import HOME, CycleResult, Quote
from surebet_scanner.sink import SurebetSink, attach_match_log, reset_match_log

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
        market="Moneyline",
        line=None,
        side=HOME,
        odds=Decimal("2.00"),
        score="1-0",
        received_at=NOW,
    )
    base.update(kwargs)
    return Quote(**base)


class MatchLogFormatTests(unittest.TestCase):
    def test_match_line_uses_each_books_own_names(self):
        folder = Path(tempfile.mkdtemp())
        path = folder / "match.log"
        reset_match_log()
        attach_match_log(path)
        logger = logging.getLogger("surebet")
        previous = logger.level
        logger.setLevel(logging.INFO)
        try:
            matches = EventMatcher().match(
                [
                    q(),
                    q(book="pinnacle", source_event_id="9", home="Milan", away="Juventus", score="0-1"),
                ]
            )
            self.assertEqual(len(matches), 1)
            SurebetSink().publish(CycleResult((), (), 0), QuoteBoard(), matches, [])
            text = path.read_text(encoding="utf-8")
        finally:
            logger.setLevel(previous)
            reset_match_log()
            shutil.rmtree(folder, ignore_errors=True)

        line = next(line for line in text.splitlines() if "| Soccer |" in line)
        self.assertRegex(line, r"^\d{2}:\d{2}:\d{2} \| Soccer \| Juventus vs Milan \| Milan vs Juventus$")


if __name__ == "__main__":
    unittest.main()
