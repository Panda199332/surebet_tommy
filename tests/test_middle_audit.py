"""Persistent Middle audit records: one JSON object per calculation attempt."""

import json
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path
from unittest.mock import patch

from surebet_scanner.config import Settings
from surebet_scanner.engine import SurebetEngine
from surebet_scanner.match import MatchedEvent
from surebet_scanner.middle_audit import (
    attach_middle_audit,
    detach_middle_audit,
    flush_middle_audit,
    reset_middle_audit,
)
from surebet_scanner.models import (
    AWAY,
    HOME,
    OVER,
    SET_TOTAL,
    SPREAD,
    TOTAL,
    UNDER,
    Quote,
)

NOW = datetime(2026, 10, 20, 3, 0, tzinfo=timezone.utc)
D = Decimal
REQUIRED = {
    "timestamp",
    "audit_id",
    "signal_id",
    "event_id",
    "price_state_id",
    "source",
    "sport",
    "league",
    "home",
    "away",
    "bookmaker",
    "original_event_id",
    "original_event_name",
    "period_original",
    "period_normalized",
    "market_original",
    "market_normalized",
    "selection_original",
    "selection_normalized",
    "line_original",
    "line_normalized",
    "quote_id",
    "quote_received_at",
    "quote_age_ms",
    "signal_kind",
    "market",
    "period",
    "line",
    "profit",
    "middle",
    "middle_size",
    "middle_gap",
    "lower_line",
    "upper_line",
    "structure",
    "reference_team_direction",
    "middle_formula",
    "middle_formula_version",
    "legs",
    "matching",
    "settlement",
    "previous_price_state_id",
    "price_state_changed",
    "price_state_repeat",
    "previous_middle",
    "middle_change",
}


def q(**kwargs) -> Quote:
    base = dict(
        book="goldbet",
        sport="Soccer",
        source_event_id="1",
        league="Serie A",
        home="Juventus",
        away="Milan",
        period="FT",
        market=TOTAL,
        line=D("3.5"),
        side=UNDER,
        odds=D("2.1"),
        score="0-0",
        received_at=NOW,
    )
    base.update(kwargs)
    return Quote(**base)


def event(quotes, sport="Soccer", event_id=None):
    return MatchedEvent(
        id=event_id or f"{sport}|goldbet:1|pinnacle:2",
        sport=sport,
        league="Serie A",
        home="Juventus",
        away="Milan",
        quotes=quotes,
        scores={"goldbet": "0-0", "pinnacle": "0-0"},
    )


class AuditBase(unittest.TestCase):
    def setUp(self):
        reset_middle_audit()
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.addCleanup(reset_middle_audit)
        self.path = Path(self.temp.name) / "logs" / "middle_audit.log"
        attach_middle_audit(self.path)

    def lines(self):
        flush_middle_audit()
        if not self.path.exists():
            return []
        return self.path.read_text(encoding="utf-8").splitlines()

    def records(self):
        return [json.loads(line) for line in self.lines() if line.strip()]

    def one(self):
        records = self.records()
        self.assertEqual(len(records), 1)
        return records[0]

    def assert_complete(self, record):
        self.assertEqual(set(record), REQUIRED)
        self.assertIsInstance(record["legs"], list)
        self.assertIsInstance(record["matching"], dict)
        self.assertIsInstance(record["settlement"], dict)


class NormalMiddleTests(AuditBase):
    def test_small_middle_is_logged(self):
        quotes = [
            q(book="pinnacle", side=OVER, line=D("2.5"), source_event_id="2", odds=D("2.1")),
            q(line=D("3.5"), side=UNDER, odds=D("2.1")),
        ]
        SurebetEngine(Settings()).update([event(quotes)], NOW)

        record = self.one()
        self.assert_complete(record)
        self.assertEqual(record["signal_kind"], "middle")
        self.assertEqual(record["source"], "scanner")
        self.assertEqual(record["bookmaker"], "pinnacle")
        self.assertEqual(D(record["middle"]), D("1.1"))
        self.assertEqual(D(record["middle_size"]), D("1"))
        self.assertEqual(D(record["middle_gap"]), D("1"))
        self.assertEqual(record["lower_line"], "2.5")
        self.assertEqual(record["upper_line"], "3.5")
        self.assertEqual(record["settlement"]["middle_verdict"], "middle")
        self.assertTrue(record["settlement"]["simultaneous_hit_exists"])
        self.assertEqual(record["settlement"]["simultaneous_hit_low"], 3)
        self.assertEqual(record["settlement"]["simultaneous_hit_high"], 3)
        self.assertEqual(len(record["legs"]), 2)
        self.assertEqual(record["legs"][0]["bookmaker"], "pinnacle")
        self.assertEqual(record["legs"][1]["bookmaker"], "goldbet")
        self.assertEqual(record["matching"]["matching_success"], True)

    def test_middle_gaps_3_5_7(self):
        cases = [
            (D("2.5"), D("5.5"), "3.0", 3, 5),
            (D("2.5"), D("7.5"), "5.0", 3, 7),
            (D("2.5"), D("9.5"), "7.0", 3, 9),
        ]
        for over_line, under_line, gap, low, high in cases:
            reset_middle_audit()
            self.path.write_text("", encoding="utf-8")
            attach_middle_audit(self.path)
            quotes = [
                q(book="pinnacle", side=OVER, line=over_line, source_event_id="2", odds=D("2.1")),
                q(line=under_line, side=UNDER, odds=D("2.1")),
            ]
            SurebetEngine(Settings(max_middle_gap=None)).update([event(quotes)], NOW)
            record = self.one()
            self.assertEqual(record["middle_gap"], gap, msg=f"{over_line}-{under_line}")
            self.assertEqual(record["settlement"]["simultaneous_hit_low"], low)
            self.assertEqual(record["settlement"]["simultaneous_hit_high"], high)

    def test_handicap_sign_flip(self):
        quotes = [
            q(book="pinnacle", sport="Basketball", market=SPREAD, line=D("-12.5"), side=HOME, source_event_id="2"),
            q(sport="Basketball", market=SPREAD, line=D("-14.5"), side=AWAY),
        ]
        SurebetEngine(Settings(max_middle_gap=None)).update(
            [event(quotes, sport="Basketball")], NOW
        )

        record = self.one()
        self.assert_complete(record)
        self.assertEqual(record["middle_formula"], "handicap_middle = min(outer settlement scenarios)")
        self.assertEqual(record["reference_team_direction"], "home")
        self.assertEqual(record["matching"]["handicap_sign_normalization"], "away_line = -key_line")
        self.assertEqual(record["legs"][0]["line_original"], "-12.5")
        self.assertEqual(record["legs"][0]["line_normalized"], "-12.5")
        self.assertEqual(record["legs"][0]["handicap_sign"], "same")
        self.assertEqual(record["legs"][1]["line_original"], "-14.5")
        self.assertEqual(record["legs"][1]["line_normalized"], "14.5")
        self.assertEqual(record["legs"][1]["handicap_sign"], "opposite")
        self.assertEqual(record["lower_line"], "12.5")
        self.assertEqual(record["upper_line"], "14.5")
        self.assertEqual(record["settlement"]["simultaneous_hit_low"], 13)
        self.assertEqual(record["settlement"]["simultaneous_hit_high"], 14)
        self.assertEqual(record["settlement"]["middle_verdict"], "middle")

    def test_integer_line_push(self):
        quotes = [
            q(book="pinnacle", side=OVER, line=D("2"), source_event_id="2", odds=D("2.1")),
            q(line=D("4"), side=UNDER, odds=D("2.1")),
        ]
        SurebetEngine(Settings(max_middle_gap=None)).update([event(quotes)], NOW)

        record = self.one()
        self.assertEqual(record["settlement"]["conditions"]["over"]["push"], "result == 2")
        self.assertEqual(record["settlement"]["conditions"]["under"]["push"], "result == 4")
        self.assertIn("result == 2", record["settlement"]["push_conditions"])
        self.assertIn("result == 4", record["settlement"]["push_conditions"])
        self.assertTrue(record["settlement"]["simultaneous_hit_exists"])
        self.assertEqual(record["settlement"]["simultaneous_hit_low"], 3)
        self.assertEqual(record["settlement"]["simultaneous_hit_high"], 3)

    def test_gap_above_the_limit_is_rejected_and_logged(self):
        quotes = [
            q(book="pinnacle", side=OVER, line=D("2.5"), source_event_id="2", odds=D("2.1")),
            q(line=D("4.5"), side=UNDER, odds=D("2.1")),
        ]
        result = SurebetEngine(Settings()).update([event(quotes)], NOW)
        self.assertEqual(result.opened, ())
        self.assertEqual(result.compares, ())
        record = self.one()
        self.assertEqual(record["settlement"]["rejection_reason"], "middle_gap_too_large")
        self.assertEqual(record["middle_gap"], "2.0")

    def test_quarter_line_split_settlement(self):
        quotes = [
            q(book="pinnacle", side=OVER, line=D("2.25"), source_event_id="2", odds=D("2.1")),
            q(line=D("3.75"), side=UNDER, odds=D("2.1")),
        ]
        SurebetEngine(Settings()).update([event(quotes)], NOW)

        records = self.records()
        self.assertEqual(len(records), 2)
        for record in records:
            self.assert_complete(record)
            self.assertEqual(record["settlement"]["middle_verdict"], "rejected")
            self.assertEqual(record["settlement"]["rejection_reason"], "quarter_line_unsupported")
            self.assertTrue(record["settlement"]["quarter_line_split"])
            self.assertIsNotNone(record["settlement"]["quarter_line_split_conditions"])

    def test_no_simultaneous_hit(self):
        quotes = [
            q(book="pinnacle", side=OVER, line=D("2"), source_event_id="2", odds=D("2.1")),
            q(line=D("3"), side=UNDER, odds=D("2.1")),
        ]
        SurebetEngine(Settings()).update([event(quotes)], NOW)

        record = self.one()
        self.assertFalse(record["settlement"]["simultaneous_hit_exists"])
        self.assertEqual(record["settlement"]["middle_verdict"], "no_simultaneous_hit")


class RejectedMiddleTests(AuditBase):
    def test_team_direction_mismatch(self):
        quotes = [
            q(book="pinnacle", side=OVER, line=D("2.5"), source_event_id="2", odds=D("2.1"), home="Other"),
            q(line=D("3.5"), side=UNDER, odds=D("2.1")),
        ]
        SurebetEngine(Settings()).update([event(quotes)], NOW)

        record = self.one()
        self.assertEqual(record["matching"]["matching_success"], False)
        self.assertEqual(record["matching"]["matching_rejection_reason"], "team_direction_mismatch")

    def test_wrong_event_matching(self):
        quotes = [
            q(book="pinnacle", side=OVER, line=D("2.5"), source_event_id="99", odds=D("2.1")),
            q(line=D("3.5"), side=UNDER, odds=D("2.1")),
        ]
        matched = event(quotes, event_id="Soccer|goldbet:1|pinnacle:2")
        SurebetEngine(Settings()).update([matched], NOW)

        record = self.one()
        self.assertFalse(record["matching"]["matching_success"])
        self.assertEqual(record["matching"]["matching_rejection_reason"], "wrong_event_matching")

    def test_period_mismatch(self):
        quotes = [
            q(book="pinnacle", side=OVER, line=D("2.5"), source_event_id="2", period="Q1", odds=D("2.1")),
        ]
        SurebetEngine(Settings()).update([event(quotes)], NOW)

        records = self.records()
        self.assertTrue(records)
        self.assertEqual(records[0]["settlement"]["rejection_reason"], "period_mismatch")

    def test_market_mismatch(self):
        quotes = [
            q(book="pinnacle", side=OVER, line=D("0.5"), market="HomeTotal", source_event_id="2", odds=D("2.1")),
        ]
        SurebetEngine(Settings()).update([event(quotes)], NOW)

        records = self.records()
        self.assertTrue(records)
        self.assertEqual(records[0]["settlement"]["rejection_reason"], "market_mismatch")

    def test_ft_half_confusion(self):
        quotes = [
            q(book="pinnacle", side=OVER, line=D("2.5"), source_event_id="2", period="FT", odds=D("2.1")),
            q(line=D("3.5"), side=UNDER, period="1H", odds=D("2.1")),
        ]
        SurebetEngine(Settings()).update([event(quotes)], NOW)

        records = self.records()
        self.assertEqual(len(records), 2)
        for record in records:
            self.assertEqual(record["settlement"]["rejection_reason"], "middle_one_side_only")
        periods = {record["period"] for record in records}
        self.assertEqual(periods, {"FT", "1H"})

    def test_total_side_mismatch(self):
        quotes = [
            q(book="pinnacle", side=HOME, line=D("2.5"), source_event_id="2", odds=D("2.1")),
        ]
        SurebetEngine(Settings()).update([event(quotes)], NOW)

        record = self.one()
        self.assertEqual(record["settlement"]["rejection_reason"], "total_side_mismatch")

    def test_handicap_side_mismatch(self):
        quotes = [
            q(book="pinnacle", side=OVER, line=D("2.5"), market=SPREAD, source_event_id="2", odds=D("2.1")),
        ]
        SurebetEngine(Settings()).update([event(quotes)], NOW)

        record = self.one()
        self.assertEqual(record["settlement"]["rejection_reason"], "handicap_side_mismatch")

    def test_stale_quote(self):
        old = NOW - timedelta(seconds=3600)
        quotes = [
            q(book="pinnacle", side=OVER, line=D("2.5"), source_event_id="2", odds=D("2.1"), received_at=old),
        ]
        SurebetEngine(Settings()).update([event(quotes)], NOW)

        record = self.one()
        self.assertEqual(record["settlement"]["rejection_reason"], "leg_too_old")
        self.assertGreater(record["quote_age_ms"], 3000)


class FormatAndStateTests(AuditBase):
    def test_jsonl_and_decimal_precision(self):
        quotes = [
            q(book="pinnacle", side=OVER, line=D("2.5"), source_event_id="2", odds=D("2.1")),
            q(line=D("3.5"), side=UNDER, odds=D("2.1")),
        ]
        SurebetEngine(Settings()).update([event(quotes)], NOW)
        lines = self.lines()
        self.assertEqual(len(lines), 1)
        record = json.loads(lines[0])
        self.assert_complete(record)
        self.assertIsInstance(record["profit"], str)
        self.assertIsInstance(record["middle"], str)
        self.assertIsInstance(record["middle_gap"], str)
        self.assertIsInstance(record["legs"][0]["odds"], str)
        self.assertIsInstance(record["legs"][0]["line"], str)

    def test_append_and_repeat_state(self):
        quotes = [
            q(book="pinnacle", side=OVER, line=D("2.5"), source_event_id="2", odds=D("2.1")),
            q(line=D("3.5"), side=UNDER, odds=D("2.1")),
        ]
        matched = event(quotes)
        engine = SurebetEngine(Settings())
        engine.update([matched], NOW)
        engine.update([matched], NOW)

        records = self.records()
        self.assertEqual(len(records), 2)
        self.assertIsNone(records[0]["previous_price_state_id"])
        self.assertEqual(records[1]["previous_price_state_id"], records[0]["price_state_id"])
        self.assertFalse(records[1]["price_state_changed"])
        self.assertTrue(records[1]["price_state_repeat"])
        self.assertEqual(records[1]["previous_middle"], records[0]["middle"])
        self.assertEqual(D(records[1]["middle_change"]), D("0"))

    def test_logging_failure_does_not_stop_the_engine(self):
        quotes = [
            q(book="pinnacle", side=OVER, line=D("2.5"), source_event_id="2", odds=D("2.1")),
            q(line=D("3.5"), side=UNDER, odds=D("2.1")),
        ]
        with patch(
            "surebet_scanner.middle_audit.audit_logger.info",
            side_effect=RuntimeError("disk full"),
        ):
            result = SurebetEngine(Settings()).update([event(quotes)], NOW)

        self.assertEqual(len(result.opened), 1)
        self.assertEqual(result.opened[0].kind, "middle")

    def test_existing_signal_is_unchanged(self):
        quotes = [
            q(book="pinnacle", side=OVER, line=D("2.5"), source_event_id="2", odds=D("2.1")),
            q(line=D("3.5"), side=UNDER, odds=D("2.1")),
        ]
        result = SurebetEngine(Settings()).update([event(quotes)], NOW)
        self.assertEqual(len(result.opened), 1)
        self.assertEqual(result.opened[0].kind, "middle")
        self.assertEqual(result.opened[0].line, "2.5-3.5")
        self.assertEqual(result.opened[0].middle, Decimal("1.1"))
        self.assertEqual(result.opened[0].profit, Decimal("0.05"))


if __name__ == "__main__":
    unittest.main()
