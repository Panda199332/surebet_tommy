"""Persistent EV audit records: one JSON object per calculation attempt."""

import json
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path
from unittest.mock import patch

from surebet_scanner.config import Settings
from surebet_scanner.engine import SurebetEngine
from surebet_scanner.ev import annotate, calculate, refresh_ev
from surebet_scanner.ev_audit import attach_ev_audit, detach_ev_audit
from surebet_scanner.match import MatchedEvent
from surebet_scanner.models import (
    ODDS_QUANT,
    OVER,
    TOTAL,
    UNDER,
    CycleResult,
    Leg,
    Quote,
    Surebet,
)

NOW = datetime(2026, 11, 12, 12, 0, tzinfo=timezone.utc)
EVENT_ID = "Soccer|goldbet:1|pinnacle:2"
REQUIRED = {
    "timestamp",
    "calculated_at",
    "signal_id",
    "event_id",
    "sport",
    "league",
    "home",
    "away",
    "period",
    "market",
    "line",
    "signal_kind",
    "goldbet_side",
    "goldbet_odds",
    "goldbet_received_at",
    "pinnacle_over_odds",
    "pinnacle_under_odds",
    "pinnacle_over_received_at",
    "pinnacle_under_received_at",
    "pinnacle_quote_time_difference_ms",
    "reference_side",
    "reference_probability",
    "ev_percent",
    "ev_basis",
    "push_probability",
    "status",
    "reason",
}
DECIMAL_FIELDS = (
    "goldbet_odds",
    "pinnacle_over_odds",
    "pinnacle_under_odds",
    "reference_probability",
    "ev_percent",
    "push_probability",
)


def q(book, side, odds, line="2.5", period="FT", market=TOTAL, source="1", at=NOW):
    return Quote(
        book=book,
        sport="Soccer",
        source_event_id=source,
        league="Serie A",
        home="Inter",
        away="Milan",
        period=period,
        market=market,
        line=Decimal(line) if line is not None else None,
        side=side,
        odds=Decimal(odds).quantize(ODDS_QUANT),
        score="1-0",
        received_at=at,
    )


def event(quotes, event_id=EVENT_ID):
    return MatchedEvent(
        id=event_id,
        sport="Soccer",
        league="Serie A",
        home="Inter",
        away="Milan",
        quotes=list(quotes),
        scores={"goldbet": "1-0", "pinnacle": "1-0"},
    )


def item_for(matched, *, side=OVER, line="2.5", market=TOTAL, goldbet_odds="2.10"):
    gold = Leg(
        book="goldbet",
        side=side,
        odds=Decimal(goldbet_odds).quantize(ODDS_QUANT),
        stake=Decimal("0.5"),
        received_at=NOW,
        source_event_id="1",
        home="Inter",
        away="Milan",
    )
    return Surebet(
        id=f"{matched.id}|FT|{market}|{line}",
        sport=matched.sport,
        league=matched.league,
        home=matched.home,
        away=matched.away,
        period="FT",
        market=market,
        line=line,
        legs=(gold,),
        profit=Decimal("0.01"),
        detected_at=NOW,
        flags=(),
    )


class AuditBase(unittest.TestCase):
    def setUp(self):
        detach_ev_audit()
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.addCleanup(detach_ev_audit)
        self.path = Path(self.temp.name) / "logs" / "ev_audit.log"
        attach_ev_audit(self.path)

    def lines(self):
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


class SuccessfulEvTests(AuditBase):
    def test_positive_ev_record(self):
        matched = event(
            [
                q("goldbet", OVER, "2.10"),
                q("pinnacle", OVER, "1.80", source="2"),
                q("pinnacle", UNDER, "2.10", source="2"),
            ]
        )
        item = item_for(matched)
        result = calculate(item, matched, NOW)
        self.assertEqual(result.status, "ok")

        record = self.one()
        self.assert_complete(record)
        self.assertEqual(record["signal_id"], item.id)
        self.assertEqual(record["event_id"], matched.id)
        self.assertEqual(record["sport"], "Soccer")
        self.assertEqual(record["league"], "Serie A")
        self.assertEqual(record["period"], "FT")
        self.assertEqual(record["market"], TOTAL)
        self.assertEqual(record["line"], "2.5")
        self.assertEqual(record["signal_kind"], "surebet")
        self.assertEqual(record["goldbet_side"], OVER)
        self.assertEqual(record["goldbet_odds"], "2.100")
        self.assertEqual(record["status"], "ok")
        self.assertGreater(Decimal(record["ev_percent"]), 0)

    def test_negative_ev_record(self):
        matched = event(
            [
                q("goldbet", OVER, "1.70"),
                q("pinnacle", OVER, "1.80", source="2"),
                q("pinnacle", UNDER, "2.10", source="2"),
            ]
        )
        item = item_for(matched, goldbet_odds="1.70")
        calculate(item, matched, NOW)

        record = self.one()
        self.assert_complete(record)
        self.assertEqual(record["status"], "ok")
        self.assertLess(Decimal(record["ev_percent"]), 0)

    def test_integer_line_conditional_ev_record(self):
        matched = event(
            [
                q("goldbet", OVER, "2.10", line="2"),
                q("pinnacle", OVER, "1.90", line="2", source="2"),
                q("pinnacle", UNDER, "1.90", line="2", source="2"),
            ]
        )
        calculate(item_for(matched, line="2"), matched, NOW)

        record = self.one()
        self.assert_complete(record)
        self.assertEqual(record["status"], "integer_line_conditional")
        self.assertEqual(record["reason"], "push_probability_unavailable")
        self.assertEqual(record["ev_basis"], "conditional_no_push")
        self.assertIsNone(record["push_probability"])
        self.assertEqual(Decimal(record["ev_percent"]), Decimal("5"))


class UnavailableEvTests(AuditBase):
    def test_unavailable_ev_record_and_reason(self):
        matched = event([q("goldbet", OVER, "2.10")])
        calculate(item_for(matched), matched, NOW)

        record = self.one()
        self.assert_complete(record)
        self.assertEqual(record["status"], "unavailable")
        self.assertEqual(record["reason"], "pinnacle_missing")
        self.assertIsNone(record["ev_percent"])
        self.assertEqual(record["goldbet_odds"], "2.100")
        self.assertEqual(record["goldbet_side"], OVER)
        self.assertIsNone(record["pinnacle_over_odds"])
        self.assertIsNone(record["pinnacle_under_odds"])

    def test_quarter_line_rejection_record(self):
        matched = event(
            [
                q("goldbet", OVER, "2.10", line="2.25"),
                q("pinnacle", OVER, "1.80", line="2.25", source="2"),
                q("pinnacle", UNDER, "2.10", line="2.25", source="2"),
            ]
        )
        calculate(item_for(matched, line="2.25"), matched, NOW)

        record = self.one()
        self.assert_complete(record)
        self.assertEqual(record["status"], "unavailable")
        self.assertEqual(record["reason"], "quarter_line_unsupported")
        self.assertIsNone(record["ev_percent"])
        self.assertEqual(record["line"], "2.25")
        self.assertEqual(record["goldbet_side"], OVER)

    def test_missing_matched_event_record(self):
        matched = event(
            [
                q("goldbet", OVER, "2.10"),
                q("pinnacle", OVER, "1.80", source="2"),
                q("pinnacle", UNDER, "2.10", source="2"),
            ]
        )
        item = item_for(matched)
        refresh_ev(item, (), NOW)

        record = self.one()
        self.assert_complete(record)
        self.assertEqual(record["signal_id"], item.id)
        self.assertIsNone(record["event_id"])
        self.assertEqual(record["status"], "unavailable")
        self.assertEqual(record["reason"], "matched_event_unavailable")
        self.assertIsNone(record["goldbet_odds"])
        self.assertIsNone(record["ev_percent"])


class TimestampTests(AuditBase):
    def test_pinnacle_over_under_timestamps_are_the_selected_quotes(self):
        over_at = NOW - timedelta(seconds=1)
        under_at = NOW - timedelta(seconds=2)
        matched = event(
            [
                q("goldbet", OVER, "2.10"),
                q("pinnacle", OVER, "1.80", source="2", at=over_at),
                q("pinnacle", UNDER, "2.10", source="2", at=under_at),
            ]
        )
        calculate(item_for(matched), matched, NOW)

        record = self.one()
        self.assert_complete(record)
        self.assertEqual(record["goldbet_received_at"], NOW.isoformat())
        self.assertEqual(record["pinnacle_over_received_at"], over_at.isoformat())
        self.assertEqual(record["pinnacle_under_received_at"], under_at.isoformat())
        self.assertEqual(record["pinnacle_quote_time_difference_ms"], 1000)

    def test_timestamp_mismatch_record(self):
        matched = event(
            [
                q("goldbet", OVER, "2.10"),
                q("pinnacle", OVER, "1.80", source="2"),
                q(
                    "pinnacle",
                    UNDER,
                    "2.10",
                    source="2",
                    at=NOW - timedelta(seconds=4),
                ),
            ]
        )
        calculate(item_for(matched), matched, NOW)

        record = self.one()
        self.assert_complete(record)
        self.assertEqual(record["status"], "unavailable")
        self.assertEqual(record["reason"], "pinnacle_quote_time_mismatch")
        self.assertEqual(record["pinnacle_quote_time_difference_ms"], 4000)
        self.assertIsNotNone(record["pinnacle_over_received_at"])
        self.assertIsNotNone(record["pinnacle_under_received_at"])
        self.assertIsNone(record["ev_percent"])


class FormatTests(AuditBase):
    def test_each_line_is_one_valid_json_object(self):
        positive = event(
            [
                q("goldbet", OVER, "2.10"),
                q("pinnacle", OVER, "1.80", source="2"),
                q("pinnacle", UNDER, "2.10", source="2"),
            ]
        )
        negative = event(
            [
                q("goldbet", OVER, "1.70"),
                q("pinnacle", OVER, "1.80", source="2"),
                q("pinnacle", UNDER, "2.10", source="2"),
            ]
        )
        calculate(item_for(positive), positive, NOW)
        calculate(item_for(negative, goldbet_odds="1.70"), negative, NOW)

        lines = self.lines()
        self.assertEqual(len(lines), 2)
        for line in lines:
            self.assertTrue(line.strip())
            payload = json.loads(line)
            self.assertIsInstance(payload, dict)
            self.assert_complete(payload)

    def test_records_are_appended_not_overwritten(self):
        detach_ev_audit()
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.path.write_text('{"old":true}\n', encoding="utf-8")
        attach_ev_audit(self.path)

        first = event(
            [
                q("goldbet", OVER, "2.10"),
                q("pinnacle", OVER, "1.80", source="2"),
                q("pinnacle", UNDER, "2.10", source="2"),
            ]
        )
        calculate(item_for(first), first, NOW)
        before = self.lines()[1]

        second = event(
            [
                q("goldbet", OVER, "1.70"),
                q("pinnacle", OVER, "1.80", source="2"),
                q("pinnacle", UNDER, "2.10", source="2"),
            ]
        )
        calculate(item_for(second, goldbet_odds="1.70"), second, NOW)

        after = self.lines()
        self.assertEqual(after[0], '{"old":true}')
        self.assertEqual(len(after), 3)
        self.assertEqual(after[1], before)

    def test_decimal_fields_are_strings(self):
        matched = event(
            [
                q("goldbet", OVER, "2.10"),
                q("pinnacle", OVER, "1.80", source="2"),
                q("pinnacle", UNDER, "2.10", source="2"),
            ]
        )
        calculate(item_for(matched), matched, NOW)

        record = self.one()
        for name in DECIMAL_FIELDS:
            self.assertIsInstance(record[name], str, name)
        self.assertEqual(record["push_probability"], "0")
        self.assertGreater(Decimal(record["reference_probability"]), 0)


class FailureAndShadowTests(AuditBase):
    def test_logging_failure_does_not_interrupt_ev_calculation(self):
        matched = event(
            [
                q("goldbet", OVER, "2.10"),
                q("pinnacle", OVER, "1.80", source="2"),
                q("pinnacle", UNDER, "2.10", source="2"),
            ]
        )
        with patch(
            "surebet_scanner.ev_audit.audit_logger.info",
            side_effect=RuntimeError("disk full"),
        ):
            result = calculate(item_for(matched), matched, NOW)

        self.assertEqual(result.status, "ok")
        self.assertGreater(result.ev_percent, 0)

    def test_existing_signal_is_unchanged(self):
        matched = event(
            [
                q("goldbet", OVER, "1.60"),
                q("pinnacle", OVER, "2.50", source="2"),
                q("pinnacle", UNDER, "3.00", source="2"),
            ]
        )
        before = SurebetEngine(Settings()).update([matched], NOW)
        self.assertEqual(len(before.opened), 1)

        after = annotate(before, [matched], NOW)
        self.assertEqual(len(after.opened), 1)
        self.assertEqual([row.id for row in after.opened], [row.id for row in before.opened])
        self.assertEqual(after.opened[0].profit, before.opened[0].profit)
        self.assertEqual(after.opened[0].legs, before.opened[0].legs)
        self.assertLess(after.opened[0].ev.ev_percent, 0)

    def test_the_same_signal_is_logged_once_per_annotation(self):
        matched = event(
            [
                q("goldbet", OVER, "2.10"),
                q("pinnacle", OVER, "1.80", source="2"),
                q("pinnacle", UNDER, "2.10", source="2"),
            ]
        )
        item = item_for(matched)
        cycle = CycleResult(opened=(item,), closed=(), compared=1, compares=(item,))
        annotated = annotate(cycle, [matched], NOW)

        self.assertEqual(len(annotated.opened), 1)
        self.assertEqual(len(annotated.compares), 1)
        self.assertEqual(annotated.opened[0].ev, annotated.compares[0].ev)
        self.assertEqual(len(self.records()), 1)


if __name__ == "__main__":
    unittest.main()