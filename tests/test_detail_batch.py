import json
import threading
import time
import unittest
from datetime import datetime, timezone
from pathlib import Path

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

    def test_detail_batch_is_ten_tasks_rotated(self):
        source = self.source_with_events(12)
        session = FakeSession()

        self.assertEqual(source.refresh_details(session, {"Soccer"}), 10)
        self.assertEqual(source.refresh_details(session, {"Soccer"}), 10)
        self.assertEqual(source.refresh_details(session, {"Soccer"}), 10)

        self.assertEqual(len(session.calls), 30)
        self.assertTrue(all(len(call) == 1 for call in session.calls))
        first = [call[0]["eid"] for call in session.calls[:10]]
        second = [call[0]["eid"] for call in session.calls[10:20]]
        self.assertEqual(len(set(first)), 10)
        self.assertEqual(len(set(second)), 10)
        self.assertIn("110", second)
        self.assertIn("111", second)

    def test_missing_detail_returns_without_writing_a_detail_log(self):
        source = self.source_with_events(1)
        source.set_detail_ids({"100"})

        class FailingSession:
            def fetch_details(self, jobs):
                return [{"eid": str(jobs[0]["eid"]), "ok": False, "error": "timeout", "via": "tls"}]

        self.assertEqual(source.refresh_details(FailingSession(), {"Soccer"}), 1)
        self.assertFalse(Path("logs/goldbet-detail.txt").exists())


if __name__ == "__main__":
    unittest.main()
