"""AsyncJsonlSink: enqueue, flush, and drop-on-full without blocking callers."""

from __future__ import annotations

import json
import threading
import tempfile
import unittest
from pathlib import Path

from surebet_scanner.async_log import AsyncJsonlSink


class AsyncJsonlSinkTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.path = Path(self._tmp.name) / "out.jsonl"

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_log_writes_jsonl_after_flush(self) -> None:
        sink = AsyncJsonlSink(self.path, name="test-write")
        sink.attach()
        self.assertTrue(sink.log({"n": 1, "label": "a"}))
        self.assertTrue(sink.log({"n": 2}))
        self.assertTrue(sink.flush())
        sink.detach()
        lines = self.path.read_text(encoding="utf-8").strip().splitlines()
        self.assertEqual(len(lines), 2)
        self.assertEqual(json.loads(lines[0]), {"n": 1, "label": "a"})
        self.assertEqual(json.loads(lines[1]), {"n": 2})

    def test_log_before_attach_is_false(self) -> None:
        sink = AsyncJsonlSink(self.path, name="test-detached")
        self.assertFalse(sink.log({"n": 1}))
        self.assertFalse(self.path.exists())

    def test_overflow_increments_dropped(self) -> None:
        sink = AsyncJsonlSink(self.path, max_queue=1, name="test-drop")
        stall = threading.Event()
        entered = threading.Event()
        sink._stall = stall
        sink._stall_entered = entered
        sink.attach()
        self.assertTrue(sink.log({"n": 1}))
        self.assertTrue(entered.wait(timeout=2), "writer did not stall")
        self.assertTrue(sink.log({"n": 2}))
        self.assertFalse(sink.log({"n": 3}))
        self.assertEqual(sink.dropped, 1)
        stall.set()
        self.assertTrue(sink.flush())
        sink.detach()
        rows = [json.loads(line) for line in self.path.read_text(encoding="utf-8").splitlines() if line]
        self.assertEqual(rows, [{"n": 1}, {"n": 2}])

    def test_reattach_is_idempotent(self) -> None:
        sink = AsyncJsonlSink(self.path, name="test-idem")
        sink.attach()
        first = sink._thread
        sink.attach()
        self.assertIs(sink._thread, first)
        sink.detach()
        self.assertFalse(sink.attached)


if __name__ == "__main__":
    unittest.main()
