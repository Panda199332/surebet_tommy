"""What the Odds-API soft feed really sends, kept so the tables can be corrected.

Two files under `logs/`:

* `oddsapi_catalog.jsonl` gets one line per new fact only: an event seen for the
  first time, an event whose names or league changed, a market name seen for the
  first time in a sport, and a change in how an event pairs with Pinnacle. Reading
  it shows what arrived and when, without one line per odds frame.
* `oddsapi_catalog.json` is the merged picture, rewritten at most every
  `FLUSH_EVERY` seconds: per sport, every market name with what it maps to (or
  null when `oddsapi_map` refuses it), how often it came, its lines and one sample
  row; every league; and every event with its teams, markets and the Pinnacle
  event it paired with (or the nearest one and why it did not pair).

Unmapped market names and unpaired events are what `oddsapi_map._MARKET_PERIOD`
and the alias book need next.
"""

from __future__ import annotations

import json
import logging
import threading
import time
from datetime import datetime, timedelta
from pathlib import Path
from typing import Callable

logger = logging.getLogger("surebet")

EVENTS_LOG_PATH = Path("logs") / "oddsapi_catalog.jsonl"
SUMMARY_PATH = Path("logs") / "oddsapi_catalog.json"
FLUSH_EVERY = 30.0
# An event not seen for this long leaves the summary; its lines stay in the JSONL.
EVENT_KEEP = timedelta(hours=6)
MAX_LINES = 40


class OddsApiCatalog:
    def __init__(
        self,
        events_path: Path = EVENTS_LOG_PATH,
        summary_path: Path = SUMMARY_PATH,
        *,
        flush_every: float = FLUSH_EVERY,
        clock: Callable[[], float] = time.monotonic,
    ):
        self.events_path = Path(events_path)
        self.summary_path = Path(summary_path)
        self.flush_every = flush_every
        self._clock = clock
        self._lock = threading.Lock()
        self._markets: dict[str, dict[str, dict]] = {}
        self._events: dict[str, dict] = {}
        self._leagues: dict[str, dict[str, int]] = {}
        self._flushed_at: float | None = None
        self._dirty = False

    def note_event(self, meta, now: datetime) -> None:
        """Remembers the teams, league and status of an event."""
        stamp = now.isoformat()
        with self._lock:
            known = self._events.get(meta.event_id)
            names = {"sport": meta.sport, "home": meta.home, "away": meta.away, "league": meta.league}
            if known is None:
                self._events[meta.event_id] = {
                    "id": meta.event_id,
                    **names,
                    "status": meta.status,
                    "score": meta.score,
                    "first_seen": stamp,
                    "last_seen": stamp,
                    "markets": [],
                    "pinnacle": None,
                }
                self._leagues.setdefault(meta.sport, {}).setdefault(meta.league or "", 0)
                self._leagues[meta.sport][meta.league or ""] += 1
                self._write({"type": "event_new", "ts": stamp, "id": meta.event_id, **names})
            else:
                changed = {key: [known[key], value] for key, value in names.items() if value and known[key] != value}
                if changed:
                    known.update({key: pair[1] for key, pair in changed.items()})
                    self._write({"type": "event_changed", "ts": stamp, "id": meta.event_id, "changed": changed})
                known["last_seen"] = stamp
                if meta.status:
                    known["status"] = meta.status
                if meta.score:
                    known["score"] = meta.score
            self._dirty = True

    def note_odds(self, meta, bookie: str, markets, mapped: Callable[[str, str], tuple | None], now: datetime) -> None:
        """Counts every market name of one odds frame and what it maps to."""
        if not isinstance(markets, list):
            return
        stamp = now.isoformat()
        with self._lock:
            table = self._markets.setdefault(meta.sport, {})
            event = self._events.get(meta.event_id)
            for row in markets:
                if not isinstance(row, dict):
                    continue
                name = " ".join(str(row.get("name") or "").split())
                if not name:
                    continue
                odds = row.get("odds") if isinstance(row.get("odds"), list) else []
                entry = table.get(name)
                if entry is None:
                    target = mapped(name, meta.sport)
                    entry = table[name] = {
                        "mapped": None if target is None else f"{target[0]} {target[1]}",
                        "frames": 0,
                        "rows": 0,
                        "events": [],
                        "lines": [],
                        "first_seen": stamp,
                        "last_seen": stamp,
                        "sample": odds[:2],
                        "sample_event": f"{meta.home} - {meta.away}",
                    }
                    self._write(
                        {
                            "type": "market_new",
                            "ts": stamp,
                            "sport": meta.sport,
                            "name": name,
                            "bookie": bookie,
                            "mapped": entry["mapped"],
                            "event": meta.event_id,
                            "teams": entry["sample_event"],
                            "sample": entry["sample"],
                        }
                    )
                entry["frames"] += 1
                entry["rows"] += len(odds)
                entry["last_seen"] = stamp
                if meta.event_id not in entry["events"]:
                    entry["events"].append(meta.event_id)
                for line_row in odds:
                    line = line_row.get("hdp") if isinstance(line_row, dict) else None
                    if line is not None and line not in entry["lines"] and len(entry["lines"]) < MAX_LINES:
                        entry["lines"].append(line)
                if event is not None and name not in event["markets"]:
                    event["markets"].append(name)
            if event is not None:
                event["last_seen"] = stamp
            self._dirty = True

    def note_pairing(self, event_id: str, pinnacle: dict | None, now: datetime) -> None:
        """Records which Pinnacle event this one paired with, or the nearest miss.

        `pinnacle` is {"id", "home", "away", "league", "matched": bool, "reason",
        "name_score"}; None means the matcher did not see the event this cycle.
        """
        if pinnacle is None:
            return
        with self._lock:
            event = self._events.get(event_id)
            if event is None:
                return
            previous = event.get("pinnacle")
            event["pinnacle"] = dict(pinnacle)
            self._dirty = True
            # An unpaired event's nearest candidate drifts every cycle when Pinnacle
            # does not list it at all, so only the paired id and the reason count.
            if previous is not None and _pairing_key(previous) == _pairing_key(pinnacle):
                return
            self._write(
                {
                    "type": "pairing",
                    "ts": now.isoformat(),
                    "id": event_id,
                    "sport": event["sport"],
                    "teams": f"{event['home']} - {event['away']}",
                    "league": event["league"],
                    "pinnacle": pinnacle,
                }
            )

    def flush(self, now: datetime, *, force: bool = False) -> bool:
        """Rewrites the summary when it changed and the interval has passed."""
        tick = self._clock()
        with self._lock:
            if not self._dirty:
                return False
            if not force and self._flushed_at is not None and tick - self._flushed_at < self.flush_every:
                return False
            cutoff = (now - EVENT_KEEP).isoformat()
            for event_id in [key for key, item in self._events.items() if item["last_seen"] < cutoff]:
                del self._events[event_id]
            summary = self._summary(now)
            self._flushed_at = tick
            self._dirty = False
        try:
            self.summary_path.parent.mkdir(parents=True, exist_ok=True)
            temp = self.summary_path.with_suffix(".tmp")
            temp.write_text(json.dumps(summary, ensure_ascii=False, indent=1), encoding="utf-8")
            temp.replace(self.summary_path)
        except OSError:
            logger.warning("oddsapi catalog summary write failed %s", self.summary_path)
            return False
        return True

    def _summary(self, now: datetime) -> dict:
        sports: dict[str, dict] = {}
        for sport in sorted(set(self._markets) | {item["sport"] for item in self._events.values()}):
            markets = {
                name: {**entry, "events": len(entry["events"]), "lines": sorted(entry["lines"])}
                for name, entry in sorted(self._markets.get(sport, {}).items())
            }
            events = sorted(
                (item for item in self._events.values() if item["sport"] == sport),
                key=lambda item: (item["league"], item["home"]),
            )
            paired = sum(1 for item in events if (item.get("pinnacle") or {}).get("matched"))
            sports[sport] = {
                "unmapped_markets": [name for name, entry in markets.items() if entry["mapped"] is None],
                "markets": markets,
                "leagues": dict(sorted(self._leagues.get(sport, {}).items())),
                "events_total": len(events),
                "events_paired": paired,
                "events": events,
            }
        return {"updated_at": now.isoformat(), "sports": sports}

    def _write(self, record: dict) -> None:
        try:
            self.events_path.parent.mkdir(parents=True, exist_ok=True)
            with self.events_path.open("a", encoding="utf-8") as handle:
                handle.write(json.dumps(record, ensure_ascii=False) + "\n")
        except OSError:
            logger.warning("oddsapi catalog write failed %s", self.events_path)


def _pairing_key(pinnacle: dict) -> tuple:
    if pinnacle.get("matched"):
        return (True, pinnacle.get("id"))
    return (False, pinnacle.get("reason"))
