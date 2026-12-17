import tempfile
import unittest
from datetime import datetime, timezone
from decimal import Decimal
from pathlib import Path
from unittest.mock import patch

from surebet_scanner import pinnacle
from surebet_scanner.models import HOME, Quote
from surebet_scanner.pinnacle import PinnacleSource, parse_pinnacle

NOW = datetime(2026, 12, 17, 0, 0, tzinfo=timezone.utc)


def event(event_id, home, away):
    return {
        "event_id": event_id,
        "event_type": "live",
        "is_have_odds": True,
        "home": home,
        "away": away,
        "periods": {
            "num_0": {
                "description": "Game",
                "money_line": {"home": 1.9, "away": 2.0},
            }
        },
    }


class PinnaclePlaceholderTests(unittest.TestCase):
    def test_placeholder_events_do_not_become_quotes(self):
        parsed = parse_pinnacle(
            {"events": [event(1, "Lakers", "Celtics"), event(2, "?", "?")]},
            "Basketball",
            NOW,
        )
        self.assertEqual({quote.source_event_id for quote in parsed.quotes}, {"1"})

    def test_placeholder_events_are_not_stored_or_logged(self):
        source = PinnacleSource(api=object())
        with tempfile.TemporaryDirectory() as folder:
            raw = Path(folder) / "pinnacle.log"
            with patch.object(pinnacle, "RAW_LOG_PATH", raw):
                source._store_sport(
                    "Basketball",
                    [event(1, "Lakers", "Celtics"), event(2, "?", "?")],
                    NOW,
                )
                lines = (Path(folder) / "pinnacle-overview.txt").read_text(encoding="utf-8").splitlines()
        self.assertEqual(set(source._events["Basketball"]), {"1"})
        self.assertEqual(lines, ["00:00:00 | Basketball | Lakers vs Celtics"])

    def test_live_placeholder_add_is_ignored(self):
        source = PinnacleSource(api=object())
        source.handle(
            {"type": "live", "sport_id": 3, "op": "add", "rec": event(2, "?", "?")},
            None,
            NOW,
        )
        self.assertEqual(source._events["Basketball"], {})


if __name__ == "__main__":
    unittest.main()
