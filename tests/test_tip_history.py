import csv
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path

from surebet_scanner.match import MatchedEvent
from surebet_scanner.models import (
    GoldbetPick,
    Leg,
    OVER,
    Quote,
    Surebet,
    TOTAL,
    UNDER,
)
from surebet_scanner.tip_history import (
    CSV_BASE_FIELDS,
    TipHistoryTracker,
    attach_tip_history,
    reset_tip_history,
)

NOW = datetime(2026, 12, 17, 12, 0, tzinfo=timezone.utc)


def quote(book, side, odds, line="2.5", source="1", at=NOW):
    return Quote(
        book=book,
        sport="Soccer",
        source_event_id=source,
        league="Serie A",
        home="Inter",
        away="Milan",
        period="FT",
        market=TOTAL,
        line=Decimal(line),
        side=side,
        odds=Decimal(odds),
        score="0-0",
        received_at=at,
        price_changed_at=at,
    )


def event(quotes):
    return MatchedEvent(
        id="Soccer|goldbet:1|pinnacle:2",
        sport="Soccer",
        league="Serie A",
        home="Inter",
        away="Milan",
        quotes=list(quotes),
        scores={},
        source_ids={"goldbet": "1", "pinnacle": "2"},
    )


def tip(line="2.5", kind="surebet", side=OVER):
    pick = GoldbetPick(sel_id="s", event_id="1", discipline_id="d")
    return Surebet(
        id="Soccer|goldbet:1|pinnacle:2|FT|Total|" + line,
        sport="Soccer",
        league="Serie A",
        home="Inter",
        away="Milan",
        period="FT",
        market=TOTAL,
        line=line,
        legs=(
            Leg(
                book="goldbet",
                side=side,
                odds=Decimal("2.10"),
                stake=Decimal("0.5"),
                received_at=NOW,
                source_event_id="1",
                home="Inter",
                away="Milan",
                goldbet=pick,
                line=line,
                market=TOTAL,
                period="FT",
            ),
            Leg(
                book="pinnacle",
                side=UNDER,
                odds=Decimal("2.05"),
                stake=Decimal("0.5"),
                received_at=NOW,
                source_event_id="2",
                home="Inter",
                away="Milan",
                line="3.5",
                market=TOTAL,
                period="FT",
            ),
        ),
        profit=Decimal("0.02"),
        detected_at=NOW,
        flags=(),
        kind=kind,
    )


class TipHistoryTests(unittest.TestCase):
    def setUp(self):
        reset_tip_history()
        self.temp = tempfile.TemporaryDirectory()
        self.path = Path(self.temp.name) / "tip-goldbet-odds.csv"
        attach_tip_history(self.path)

    def tearDown(self):
        reset_tip_history()
        self.temp.cleanup()

    def table(self):
        if not self.path.exists():
            return [], []
        with self.path.open("r", encoding="utf-8", newline="") as handle:
            reader = csv.DictReader(handle)
            return list(reader), list(reader.fieldnames or [])

    def test_csv_one_row_per_tip_and_timeline(self):
        tracker = TipHistoryTracker()
        tracker.observe([tip()], [], [event([quote("goldbet", OVER, "2.10")])], NOW)
        tracker.observe(
            [tip()],
            [],
            [event([quote("goldbet", OVER, "2.10", at=NOW + timedelta(seconds=1))])],
            NOW + timedelta(seconds=1),
        )
        tracker.observe(
            [tip()],
            [],
            [event([quote("goldbet", OVER, "2.20", at=NOW + timedelta(seconds=2))])],
            NOW + timedelta(seconds=2),
        )

        rows, fields = self.table()
        self.assertEqual(len(rows), 1)
        self.assertEqual(fields[:8], list(CSV_BASE_FIELDS))
        self.assertEqual(fields[8:], ["sample_1", "sample_2"])
        row = rows[0]
        self.assertEqual(row["surebet_profit_pct"], "2.0000")
        self.assertEqual(row["initial_odds"], "2.10")
        self.assertEqual(row["sport"], "Soccer")
        self.assertEqual(row["period"], "FT")
        self.assertEqual(row["market"], "Total")
        self.assertEqual(row["line"], "2.5")
        self.assertEqual(row["side"], "Over")
        self.assertEqual(row["event"], "Inter vs Milan")
        self.assertEqual(row["sample_1"], "(12:00:00:2.10)")
        self.assertEqual(row["sample_2"], "(12:00:02:2.20)")
        self.assertNotIn("tip_id", fields)
        self.assertNotIn("detected_at", fields)
        self.assertNotIn("state", fields)
        self.assertFalse(list(Path(self.temp.name).glob("*.txt")))

    def test_two_tips_are_two_rows(self):
        tracker = TipHistoryTracker()
        tracker.observe(
            [tip(), tip(line="3.5")],
            [],
            [
                event(
                    [
                        quote("goldbet", OVER, "2.10", line="2.5"),
                        quote("goldbet", OVER, "3.10", line="3.5"),
                    ]
                )
            ],
            NOW,
        )

        rows, _fields = self.table()
        self.assertEqual(len(rows), 2)
        self.assertEqual([row["line"] for row in rows], ["2.5", "3.5"])
        self.assertEqual([row["sample_1"] for row in rows], ["(12:00:00:2.10)", "(12:00:00:3.10)"])

    def test_other_lines_and_sides_are_ignored(self):
        tracker = TipHistoryTracker()
        tracker.observe([tip()], [], [event([quote("goldbet", OVER, "2.10")])], NOW)
        tracker.observe(
            [tip()],
            [],
            [
                event(
                    [
                        quote("goldbet", OVER, "3.50", line="3.5", at=NOW + timedelta(seconds=1)),
                        quote("goldbet", UNDER, "1.80", at=NOW + timedelta(seconds=1)),
                        quote("goldbet", OVER, "2.10", source="9", at=NOW + timedelta(seconds=1)),
                    ]
                )
            ],
            NOW + timedelta(seconds=1),
        )

        rows, fields = self.table()
        self.assertEqual(len(rows), 1)
        self.assertEqual(fields[8:], ["sample_1"])
        self.assertEqual(rows[0]["sample_1"], "(12:00:00:2.10)")

    def test_closed_tip_keeps_recording_until_the_event_ends(self):
        tracker = TipHistoryTracker(event_end_grace=timedelta(seconds=5))
        tracker.observe([tip()], [], [event([quote("goldbet", OVER, "2.10")])], NOW)
        tracker.observe([], [tip()], [event([quote("goldbet", OVER, "2.10")])], NOW + timedelta(seconds=1))
        tracker.observe(
            [],
            [],
            [event([quote("goldbet", OVER, "2.30", at=NOW + timedelta(seconds=2))])],
            NOW + timedelta(seconds=2),
        )
        tracker.observe([], [], [], NOW + timedelta(seconds=3))
        tracker.observe([], [], [], NOW + timedelta(seconds=8))

        rows, _fields = self.table()
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["sample_1"], "(12:00:00:2.10)")
        self.assertEqual(rows[0]["sample_2"], "(12:00:02:2.30)")

    def test_event_reappearing_before_grace_keeps_tracking(self):
        tracker = TipHistoryTracker(event_end_grace=timedelta(seconds=5))
        tracker.observe([tip()], [], [event([quote("goldbet", OVER, "2.10")])], NOW)
        tracker.observe([], [], [], NOW + timedelta(seconds=1))
        tracker.observe(
            [],
            [],
            [event([quote("goldbet", OVER, "2.20", at=NOW + timedelta(seconds=2))])],
            NOW + timedelta(seconds=2),
        )

        rows, _fields = self.table()
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["sample_2"], "(12:00:02:2.20)")

    def test_restart_keeps_historical_rows_and_adds_new_rows(self):
        first = TipHistoryTracker()
        first.observe([tip()], [], [event([quote("goldbet", OVER, "2.10")])], NOW)

        second = TipHistoryTracker()
        second.observe(
            [tip()],
            [],
            [event([quote("goldbet", OVER, "2.20", at=NOW + timedelta(seconds=1))])],
            NOW + timedelta(seconds=1),
        )

        rows, fields = self.table()
        self.assertEqual(len(rows), 2)
        self.assertEqual(fields[8:], ["sample_1"])
        self.assertEqual(rows[0]["sample_1"], "(12:00:00:2.10)")
        self.assertEqual(rows[1]["sample_1"], "(12:00:01:2.20)")

    def test_integer_middle_goldbet_leg_is_tracked(self):
        tracker = TipHistoryTracker()
        tracker.observe(
            [tip(line="2", kind="middle")],
            [],
            [event([quote("goldbet", OVER, "2.10", line="2")])],
            NOW,
        )

        rows, _fields = self.table()
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["line"], "2")
        self.assertEqual(rows[0]["side"], "Over")
        self.assertEqual(rows[0]["sample_1"], "(12:00:00:2.10)")


if __name__ == "__main__":
    unittest.main()
