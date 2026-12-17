import json
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import patch

from surebet_scanner import goldbet_live
from surebet_scanner.goldbet_live import GoldbetLiveSource, log_overview_events, parse_leo

ROOT = Path(__file__).resolve().parents[1]
NOW = datetime(2026, 10, 20, 3, 0, tzinfo=timezone.utc)


class OverviewLogTests(unittest.TestCase):
    def test_overview_event_is_written_as_three_columns(self):
        payload = json.loads((ROOT / "samples" / "goldbet_leo.json").read_text(encoding="utf-8"))
        events = parse_leo(payload).events
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "goldbet.log"
            with patch.object(goldbet_live, "RAW_LOG_PATH", path):
                log_overview_events(events, NOW)
                text = (Path(folder) / "goldbet-overview.txt").read_text(encoding="utf-8")

        lines = text.splitlines()
        self.assertEqual(lines, ["03:00:00 | Soccer | Juventus vs Milan"])

    def test_commit_logs_only_newly_added_events(self):
        payload = json.loads((ROOT / "samples" / "goldbet_leo.json").read_text(encoding="utf-8"))
        first = payload["leo"][0]
        second = json.loads(json.dumps(first))
        second["eid"] = "11"
        second["enm"] = "Inter - Roma"
        third = json.loads(json.dumps(first))
        third["eid"] = "12"
        third["enm"] = "Lazio - Napoli"
        source = GoldbetLiveSource(runner=lambda _source: None, now=lambda: NOW)
        with tempfile.TemporaryDirectory() as folder:
            raw = Path(folder) / "goldbet.log"
            with patch.object(goldbet_live, "RAW_LOG_PATH", raw):
                source._commit_overview("Soccer", 1, [first, second])
                source._commit_overview("Soccer", 2, [first, second])
                source._commit_overview("Soccer", 3, [first, second, third])
                lines = (Path(folder) / "goldbet-overview.txt").read_text(encoding="utf-8").splitlines()

        self.assertEqual(len(lines), 3)
        self.assertIn("03:00:00 | Soccer | Juventus vs Milan", lines)
        self.assertIn("03:00:00 | Soccer | Inter vs Roma", lines)
        self.assertIn("03:00:00 | Soccer | Lazio vs Napoli", lines)

    def test_event_missing_three_overviews_is_logged_again_when_it_returns(self):
        payload = json.loads((ROOT / "samples" / "goldbet_leo.json").read_text(encoding="utf-8"))
        first = payload["leo"][0]
        second = json.loads(json.dumps(first))
        second["eid"] = "11"
        second["enm"] = "Inter - Roma"
        source = GoldbetLiveSource(runner=lambda _source: None, now=lambda: NOW)
        with tempfile.TemporaryDirectory() as folder:
            raw = Path(folder) / "goldbet.log"
            with patch.object(goldbet_live, "RAW_LOG_PATH", raw):
                source._commit_overview("Soccer", 1, [first, second])
                source._commit_overview("Soccer", 2, [second])
                source._commit_overview("Soccer", 3, [second])
                source._commit_overview("Soccer", 4, [second])
                source._commit_overview("Soccer", 5, [first, second])
                lines = (Path(folder) / "goldbet-overview.txt").read_text(encoding="utf-8").splitlines()

        self.assertEqual(lines.count("03:00:00 | Soccer | Juventus vs Milan"), 2)
        self.assertEqual(lines.count("03:00:00 | Soccer | Inter vs Roma"), 1)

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
