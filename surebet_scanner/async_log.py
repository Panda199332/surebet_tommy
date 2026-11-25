"""Non-blocking append-only JSONL sinks.

Each sink owns one file and one daemon writer. Callers only enqueue; a full
queue drops the record and increments ``dropped`` so tip/fetch paths never wait
on disk.
"""

from __future__ import annotations

import json
import queue
import threading
from pathlib import Path

_STOP = object()


class AsyncJsonlSink:
    """One JSONL file written by a background thread."""

    def __init__(self, path: Path | str, *, max_queue: int = 10000, name: str = "async-jsonl"):
        self.path = Path(path)
        self.max_queue = max_queue
        self.name = name
        self._lock = threading.Lock()
        self._queue: queue.Queue | None = None
        self._thread: threading.Thread | None = None
        self._dropped = 0
        # Test hooks: clear Event blocks the writer after dequeue; optional
        # ``_stall_entered`` is set when the writer is waiting.
        self._stall: threading.Event | None = None
        self._stall_entered: threading.Event | None = None

    @property
    def attached(self) -> bool:
        return self._thread is not None

    @property
    def dropped(self) -> int:
        with self._lock:
            return self._dropped

    def attach(self) -> None:
        with self._lock:
            if self._thread is not None:
                return
            self.path.parent.mkdir(parents=True, exist_ok=True)
            self._queue = queue.Queue(maxsize=self.max_queue)
            self._dropped = 0
            self._thread = threading.Thread(
                target=self._writer,
                args=(self._queue,),
                name=f"{self.name}-writer",
                daemon=True,
            )
            self._thread.start()

    def detach(self) -> None:
        with self._lock:
            queue_ref = self._queue
            thread = self._thread
            self._queue = None
            self._thread = None
        if queue_ref is not None:
            try:
                queue_ref.put(_STOP)
            except queue.Full:
                pass
        if thread is not None:
            thread.join(timeout=5)

    def flush(self, timeout: float = 5.0) -> bool:
        with self._lock:
            queue_ref = self._queue
            thread = self._thread
        if queue_ref is None or thread is None:
            return True
        done = threading.Event()
        try:
            queue_ref.put(("flush", done), timeout=timeout)
        except queue.Full:
            return False
        return done.wait(timeout=timeout)

    def log(self, record: dict) -> bool:
        """Enqueue one JSON object. Returns False if detached or queue is full."""
        queue_ref = self._queue
        if queue_ref is None:
            return False
        try:
            line = json.dumps(record, ensure_ascii=False, separators=(",", ":"), default=str)
            queue_ref.put_nowait(line)
            return True
        except queue.Full:
            with self._lock:
                self._dropped += 1
            return False
        except Exception:
            return False

    def _writer(self, queue_ref: queue.Queue) -> None:
        try:
            with self.path.open("a", encoding="utf-8") as handle:
                while True:
                    try:
                        item = queue_ref.get()
                    except Exception:
                        return
                    if item is _STOP:
                        return
                    if isinstance(item, tuple) and len(item) == 2 and item[0] == "flush":
                        handle.flush()
                        item[1].set()
                        continue
                    stall = self._stall
                    if stall is not None:
                        entered = self._stall_entered
                        if entered is not None:
                            entered.set()
                        stall.wait(timeout=30)
                    try:
                        handle.write(item)
                        handle.write("\n")
                        handle.flush()
                    except Exception:
                        pass
        except Exception:
            pass
