import logging
import shutil
import tempfile
import unittest
from datetime import datetime, timezone
from decimal import Decimal
from pathlib import Path

from surebet_scanner.config import Settings
from surebet_scanner.engine import SurebetEngine
from surebet_scanner.match import EventMatcher
from surebet_scanner.models import HOME, CycleResult, Quote
from surebet_scanner.scanner import Scanner
from surebet_scanner.sink import SurebetSink, attach_match_log, reset_match_log

NOW = datetime(2026, 12, 17, 0, 0, tzinfo=timezone.utc)


def q(**kwargs) -> Quote:
    base = dict(
        book="goldbet", sport="Soccer", source_event_id="1", league="Serie A",
        home="Juventus", away="Milan", period="FT", market="Moneyline", line=None,
        side=HOME, odds=Decimal("2.00"), score="1-0", received_at=NOW,
    )
    base.update(kwargs)
    return Quote(**base)


class LiveMatchLogTests(unittest.TestCase):
    def test_live_match_logs_once_across_quote_gaps(self):
        folder = Path(tempfile.mkdtemp())
        path = folder / "match.log"
        reset_match_log()
        attach_match_log(path)
        logger = logging.getLogger("surebet")
        previous = logger.level
        logger.setLevel(logging.INFO)
        try:
            sink = SurebetSink()
            sink.match_diff_logging = False
            settings = Settings(alias_path=str(Path("data") / "test-aliases-do-not-write.json"))
            scan = Scanner(settings, [], EventMatcher(), SurebetEngine(settings), sink)
            quotes = [q(), q(book="pinnacle", source_event_id="9")]
            scan._sync_live_events(quotes, NOW, True)
            scan._match_live_events(NOW)
            self.assertEqual(len(scan._registered_matches), 1)

            sink.publish(CycleResult((), (), 0), scan.board, [], [])
            sink.publish(CycleResult((), (), 0), scan.board, list(scan._registered_matches.values()), [])
            text = path.read_text(encoding="utf-8")
        finally:
            logger.setLevel(previous)
            reset_match_log()
            shutil.rmtree(folder, ignore_errors=True)

        self.assertEqual(text.count("| Soccer | Juventus vs Milan | Juventus vs Milan"), 1)


if __name__ == "__main__":
    unittest.main()
