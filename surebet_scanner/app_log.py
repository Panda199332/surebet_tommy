"""Production JSONL channels backed by AsyncJsonlSink.

Console stays quiet: only the cycle summary and warnings/errors. Everything else
goes through these files. Callers use ``emit``; a full queue increments
``dropped`` and is mirrored once into health.
"""

from __future__ import annotations

import threading
from datetime import datetime, timezone
from pathlib import Path

from .async_log import AsyncJsonlSink

LOG_DIR = Path("logs")

CHANNELS = (
    "match",
    "feed_timing",
    "tip",
    "tip_drop",
    "health",
    "funnel",
    "clv",
)

_lock = threading.Lock()
_sinks: dict[str, AsyncJsonlSink] = {}
_attached = False
_health_drop_reported = 0


def attach_all(directory: Path | str | None = None) -> None:
    """Starts one writer per channel under ``logs/`` (or ``directory``)."""
    global _attached, _health_drop_reported
    root = Path(directory) if directory is not None else LOG_DIR
    with _lock:
        if _attached:
            return
        for name in CHANNELS:
            sink = AsyncJsonlSink(root / f"{name}.jsonl", name=f"surebet-{name}")
            sink.attach()
            _sinks[name] = sink
        _attached = True
        _health_drop_reported = 0


def detach_all() -> None:
    global _attached
    with _lock:
        sinks = list(_sinks.values())
        _sinks.clear()
        _attached = False
    for sink in sinks:
        sink.detach()


def flush_all(timeout: float = 5.0) -> bool:
    ok = True
    with _lock:
        sinks = list(_sinks.values())
    for sink in sinks:
        if not sink.flush(timeout=timeout):
            ok = False
    return ok


def attached() -> bool:
    return _attached


def dropped_total() -> int:
    with _lock:
        sinks = list(_sinks.values())
    return sum(sink.dropped for sink in sinks)


def emit(channel: str, record: dict) -> bool:
    """Enqueue one record. Unknown or detached channels return False."""
    with _lock:
        sink = _sinks.get(channel)
    if sink is None:
        return False
    payload = dict(record)
    payload.setdefault("ts", datetime.now(timezone.utc).isoformat())
    ok = sink.log(payload)
    if not ok:
        _note_overflow()
    return ok


def _note_overflow() -> None:
    global _health_drop_reported
    total = dropped_total()
    with _lock:
        if total <= _health_drop_reported:
            return
        _health_drop_reported = total
        sink = _sinks.get("health")
    if sink is None:
        return
    sink.log(
        {
            "ts": datetime.now(timezone.utc).isoformat(),
            "kind": "log_dropped",
            "dropped_total": total,
        }
    )


def emit_match(record: dict) -> bool:
    return emit("match", record)


def emit_feed_timing(record: dict) -> bool:
    return emit("feed_timing", record)


def emit_tip(record: dict) -> bool:
    return emit("tip", record)


def emit_tip_drop(record: dict) -> bool:
    return emit("tip_drop", record)


def emit_health(record: dict) -> bool:
    return emit("health", record)


def emit_funnel(record: dict) -> bool:
    return emit("funnel", record)


def emit_clv(record: dict) -> bool:
    return emit("clv", record)
