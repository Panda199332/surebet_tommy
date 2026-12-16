import json
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import patch

from surebet_scanner import goldbet_live
from surebet_scanner.goldbet_live import log_overview_markets, parse_leo

ROOT = Path(__file__).resolve().parents[1]
NOW = datetime(2026, 10, 20, 3, 0, tzinfo=timezone.utc)


class OverviewLogTests(unittest.TestCase):
    def test_overview_markets_are_written_as_five_columns(self):
        payload = json.loads((ROOT / "samples" / "goldbet_leo.json").read_text(encoding="utf-8"))
        events = parse_leo(payload).events
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "goldbet.log"
            with patch.object(goldbet_live, "RAW_LOG_PATH", path):
                log_overview_markets(events, NOW)
                text = (Path(folder) / "goldbet-overview.txt").read_text(encoding="utf-8")

        lines = text.splitlines()
        self.assertIn(
            "03:00:00 | Juventus vs Milan | Esito Finale 1X2 Home | - | 2.100",
            lines,
        )
        self.assertIn(
            "03:00:00 | Juventus vs Milan | Under/Over Over | 2.5 | 1.950",
            lines,
        )
        self.assertTrue(all(len(line.split(" | ")) == 5 for line in lines))
        self.assertFalse(any("Mercato Sconosciuto" in line for line in lines))

    def test_disabled_old_logs_write_no_files(self):
        with tempfile.TemporaryDirectory() as folder:
            raw = Path(folder) / "goldbet.log"
            timing = Path(folder) / "goldbet-timing.log"
            with (
                patch.object(goldbet_live, "RAW_LOG_PATH", raw),
                patch.object(goldbet_live, "TIMING_LOG_PATH", timing),
                patch.object(goldbet_live, "OLD_LOGS_ENABLED", False),
            ):
                goldbet_live.log_raw("leo", {"leo": []})
                goldbet_live.log_timing({"loop": "overview"})
            self.assertFalse(raw.exists())
            self.assertFalse(timing.exists())


if __name__ == "__main__":
    unittest.main()
