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
    CSV_FIELDS,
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

    def rows(self):
        if not self.path.exists():
            return []
        with self.path.open("r", encoding="utf-8", newline="") as handle:
            return list(csv.DictReader(handle))

    def test_csv_rows_and_timeline(self):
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

        rows = self.rows()
        self.assertEqual([row["sample_index"] for row in rows], ["1", "2"])
        self.assertEqual([row["odds"] for row in rows], ["2.10", "2.20"])
        first = rows[0]
        self.assertEqual(first["event"], "Inter vs Milan")
        self.assertEqual(first["period"], "FT")
        self.assertEqual(first["market"], "Total")
        self.assertEqual(first["line"], "2.5")
        self.assertEqual(first["side"], "Over")
        self.assertEqual(first["surebet_profit_pct"], "2.0000")
        self.assertEqual(first["initial_odds"], "2.10")
        self.assertEqual(first["sport"], "Soccer")
        self.assertEqual(first["league"], "Serie A")
        self.assertEqual(
            list(CSV_FIELDS[:5]),
            ["tip_id", "detected_at", "surebet_profit_pct", "initial_odds", "sport"],
        )
        self.assertFalse(list(Path(self.temp.name).glob("*.txt")))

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

        rows = self.rows()
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["odds"], "2.10")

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

        rows = self.rows()
        self.assertEqual([row["odds"] for row in rows], ["2.10", "2.30"])
        self.assertTrue(all(row["state"] == "event_end" for row in rows))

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

        rows = self.rows()
        self.assertEqual([row["odds"] for row in rows], ["2.10", "2.20"])
        self.assertTrue(all(row["state"] == "open" for row in rows))

    def test_csv_history_is_reloaded_and_continues_same_tip(self):
        first = TipHistoryTracker()
        first.observe([tip()], [], [event([quote("goldbet", OVER, "2.10")])], NOW)

        second = TipHistoryTracker()
        second.observe(
            [tip()],
            [],
            [event([quote("goldbet", OVER, "2.20", at=NOW + timedelta(seconds=1))])],
            NOW + timedelta(seconds=1),
        )

        rows = self.rows()
        self.assertEqual(len(rows), 2)
        self.assertEqual(len({row["history_id"] for row in rows}), 1)
        self.assertEqual([row["odds"] for row in rows], ["2.10", "2.20"])

    def test_integer_middle_goldbet_leg_is_tracked(self):
        tracker = TipHistoryTracker()
        tracker.observe(
            [tip(line="2", kind="middle")],
            [],
            [event([quote("goldbet", OVER, "2.10", line="2")])],
            NOW,
        )

        rows = self.rows()
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["line"], "2")
        self.assertEqual(rows[0]["side"], "Over")
        self.assertEqual(rows[0]["odds"], "2.10")


if __name__ == "__main__":
    unittest.main()
