import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import patch

from surebet_scanner import pinnacle
from surebet_scanner.pinnacle import PinnacleSource

NOW = datetime(2026, 10, 20, 3, 0, tzinfo=timezone.utc)


def event(event_id, home, away):
    return {
        "event_id": event_id,
        "event_type": "live",
        "is_have_odds": True,
        "home": home,
        "away": away,
        "periods": {},
    }


class PinnacleOverviewLogTests(unittest.TestCase):
    def test_only_new_pinnacle_events_are_logged(self):
        source = PinnacleSource(api=object())
        first = event(1, "Lakers", "Celtics")
        second = event(2, "Bulls", "Heat")
        with tempfile.TemporaryDirectory() as folder:
            raw = Path(folder) / "pinnacle.log"
            with patch.object(pinnacle, "RAW_LOG_PATH", raw):
                source._store_sport("Basketball", [first], NOW)
                source._store_sport("Basketball", [first], NOW)
                source._store_sport("Basketball", [first, second], NOW)
                lines = (Path(folder) / "pinnacle-overview.txt").read_text(encoding="utf-8").splitlines()

        self.assertEqual(
            lines,
            [
                "03:00:00 | Basketball | Lakers vs Celtics",
                "03:00:00 | Basketball | Bulls vs Heat",
            ],
        )


if __name__ == "__main__":
    unittest.main()
