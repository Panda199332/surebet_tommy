"""Append-only event addition log shared by Goldbet and Pinnacle."""

from __future__ import annotations

import threading
from pathlib import Path

_lock = threading.Lock()


def _clean(value: object) -> str:
    return str(value or "").replace("|", "/").replace("\r", " ").replace("\n", " ").strip()


def append_event_log(path: Path, rows) -> None:
    entries = [
        f"{when.strftime('%H:%M:%S')} | {_clean(sport)} | {_clean(home)} vs {_clean(away)}"
        for when, sport, home, away in rows
    ]
    if not entries:
        return
    with _lock:
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("a", encoding="utf-8") as handle:
            handle.write("\n".join(entries) + "\n")
