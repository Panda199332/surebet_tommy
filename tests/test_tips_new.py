"""Announced tips appear once in ``new`` until they close and reopen."""

from __future__ import annotations

import unittest
from datetime import datetime, timezone
from decimal import Decimal

from surebet_scanner.models import Leg, Surebet
from surebet_scanner.web import tips

NOW = datetime(2026, 11, 25, 16, 0, tzinfo=timezone.utc)


def tip(tip_id: str = "Soccer|a|b|FT|Total|2.5|Over") -> Surebet:
    return Surebet(
        id=tip_id,
        sport="Soccer",
        league="Serie A",
        home="Inter",
        away="Milan",
        period="FT",
        market="Total",
        line="2.5",
        legs=(
            Leg(
                book="goldbet",
                side="Over",
                odds=Decimal("2.10"),
                stake=Decimal("1"),
                received_at=NOW,
                source_event_id="1",
                home="Inter",
                away="Milan",
            ),
        ),
        profit=Decimal("0.02"),
        detected_at=NOW,
        flags=(),
        kind="value",
    )


class TipsNewTests(unittest.TestCase):
    def test_announced_set_emits_each_id_once(self):
        announced: set[str] = set()
        item = tip()
        first = tips((item,), [], NOW, announced=announced)
        self.assertEqual(len(first["surebets"]), 1)
        self.assertEqual(len(first["new"]), 1)
        self.assertEqual(first["new"][0]["id"], item.id)
        self.assertEqual(announced, {item.id})

        second = tips((item,), [], NOW, announced=announced)
        self.assertEqual(len(second["surebets"]), 1)
        self.assertEqual(second["new"], [])
        self.assertEqual(announced, {item.id})

    def test_closed_tip_leaves_announced_so_reopen_is_new(self):
        announced: set[str] = set()
        item = tip()
        tips((item,), [], NOW, announced=announced)
        tips((), [], NOW, announced=announced)
        self.assertEqual(announced, set())
        again = tips((item,), [], NOW, announced=announced)
        self.assertEqual(len(again["new"]), 1)


if __name__ == "__main__":
    unittest.main()
