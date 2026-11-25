"""app_log channel registry smoke tests."""

from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

from surebet_scanner import app_log


class AppLogTests(unittest.TestCase):
    def tearDown(self) -> None:
        app_log.detach_all()

    def test_attach_all_writes_named_channels(self) -> None:
        folder = Path(tempfile.mkdtemp())
        app_log.attach_all(folder)
        self.assertTrue(app_log.emit_match({"event_id": "e1"}))
        self.assertTrue(app_log.emit_tip_drop({"reason": "stale"}))
        self.assertTrue(app_log.flush_all())
        match_rows = [
            json.loads(line)
            for line in (folder / "match.jsonl").read_text(encoding="utf-8").splitlines()
            if line
        ]
        drop_rows = [
            json.loads(line)
            for line in (folder / "tip_drop.jsonl").read_text(encoding="utf-8").splitlines()
            if line
        ]
        self.assertEqual(match_rows[0]["event_id"], "e1")
        self.assertEqual(drop_rows[0]["reason"], "stale")
        for name in app_log.CHANNELS:
            self.assertTrue((folder / f"{name}.jsonl").exists() or name in {"match", "tip_drop"})


if __name__ == "__main__":
    unittest.main()
