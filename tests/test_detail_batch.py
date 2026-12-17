import json
import re
import tempfile
import threading
import time
import unittest
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import patch

from surebet_scanner import goldbet_live
from surebet_scanner.goldbet_live import GoldbetLiveSource

ROOT = Path(__file__).resolve().parents[1]
NOW = datetime(2026, 12, 16, 12, 0, tzinfo=timezone.utc)
DETAIL = {
    "hs": 1,
    "as": 0,
    "mktWbD": {
        "h": {
            "mn": "Handicap",
            "ms": {
                "line": {
                    "sl": "-1.5",
                    "asl": [
                        {"sn": "1", "ov": 1.8, "ms": 1, "sNL": ""},
                        {"sn": "2", "ov": 2.0, "ms": 1, "sNL": ""},
                    ],
                }
            },
        }
    },
}


class FakeSession:
    def __init__(self):
        self.calls = []
        self.lock = threading.Lock()

    def fetch_details(self, jobs):
        with self.lock:
            self.calls.append(list(jobs))
        time.sleep(0.01)
        eid = str(jobs[0]["eid"])
        return [{"eid": eid, "ok": True, "body": json.dumps(DETAIL)}]


class DetailBatchTests(unittest.TestCase):
    def setUp(self):
        goldbet_live._reset_raw_logger()

    def tearDown(self):
        goldbet_live._reset_raw_logger()

    def source_with_events(self, count=12):
        template = json.loads((ROOT / "samples" / "goldbet_leo.json").read_text(encoding="utf-8"))
        row = template["leo"][0]
        rows = []
        for index in range(count):
            item = json.loads(json.dumps(row))
            item["eid"] = str(100 + index)
            item["enm"] = f"Home {index} - Away {index}"
            rows.append(item)
        source = GoldbetLiveSource(runner=lambda _source: None, now=lambda: NOW)
        source.ingest_leo({"leo": rows})
        source.set_detail_ids({str(100 + index) for index in range(count)})
        return source

    def test_detail_batch_is_ten_tasks_rotated_and_logged(self):
        source = self.source_with_events(12)
        session = FakeSession()
        with tempfile.TemporaryDirectory() as folder:
            raw = Path(folder) / "goldbet.log"
            with patch.object(goldbet_live, "RAW_LOG_PATH", raw):
                self.assertEqual(source.refresh_details(session, {"Soccer"}), 10)
                self.assertEqual(source.refresh_details(session, {"Soccer"}), 10)
                self.assertEqual(source.refresh_details(session, {"Soccer"}), 10)
                goldbet_live._reset_raw_logger()
                text = (Path(folder) / "goldbet-detail.txt").read_text(encoding="utf-8")

        self.assertEqual(len(session.calls), 30)
        self.assertTrue(all(len(call) == 1 for call in session.calls))
        first = [call[0]["eid"] for call in session.calls[:10]]
        second = [call[0]["eid"] for call in session.calls[10:20]]
        self.assertEqual(len(set(first)), 10)
        self.assertEqual(len(set(second)), 10)
        self.assertIn("110", second)
        self.assertIn("111", second)
        self.assertEqual(text.count("=== ["), 3)
        self.assertIn("=== [1]", text)
        self.assertIn("=== 마감 +", text)
        lines = [line for line in text.splitlines() if re.match(r"^\d+\. \+", line)]
        self.assertEqual(len(lines), 30)
        self.assertTrue(
            all(re.match(r"^\d+\. \+\d+\.\d{3}s \| Soccer \| Home \d+ vs Away \d+ \| parsed=\d+ raw=\d+$", line) for line in lines)
        )
        self.assertIn("RAW | Handicap(-) | -1.5 1(1.800) | -1.5 2(2.000)", text)
        self.assertIn("PARSED | Handicap(FT) | -1.5 Home(1.800) | -1.5 Away(2.000)", text)

    def test_missing_detail_logs_error_row_and_closes_batch(self):
        source = self.source_with_events(1)
        source.set_detail_ids({"100"})

        class FailingSession:
            def fetch_details(self, jobs):
                return [{"eid": str(jobs[0]["eid"]), "ok": False, "error": "timeout", "via": "tls"}]

        with tempfile.TemporaryDirectory() as folder:
            raw = Path(folder) / "goldbet.log"
            with patch.object(goldbet_live, "RAW_LOG_PATH", raw):
                self.assertEqual(source.refresh_details(FailingSession(), {"Soccer"}), 1)
                goldbet_live._reset_raw_logger()
                text = (Path(folder) / "goldbet-detail.txt").read_text(encoding="utf-8")

        self.assertIn("1. +", text)
        self.assertIn("| Soccer | Home 0 vs Away 0 | ERROR", text)
        self.assertIn("=== 마감 +", text)


if __name__ == "__main__":
    unittest.main()
