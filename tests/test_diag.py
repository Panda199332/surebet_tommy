import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path

from surebet_scanner import diag
from surebet_scanner.board import QuoteBoard
from surebet_scanner.config import Settings
from surebet_scanner.diag import DropStats
from surebet_scanner.engine import SurebetEngine
from surebet_scanner.match import EventMatcher, MatchedEvent
from surebet_scanner.models import OVER, UNDER, GoldbetPick, Leg, Quote, Surebet
from surebet_scanner.page_filter import LiveFilter, TipGate
from surebet_scanner.scanner import Scanner
from surebet_scanner.sink import SurebetSink
from surebet_scanner.web import tips


NOW = datetime(2026, 10, 20, 3, 0, tzinfo=timezone.utc)


def q(**kwargs) -> Quote:
    base = dict(
        book="goldbet",
        sport="Tennis",
        source_event_id="1",
        league="ATP",
        home="Sinner",
        away="Alcaraz",
        period="FT",
        market="Total",
        line=Decimal("22.5"),
        side=OVER,
        odds=Decimal("2.10"),
        score="1-0",
        received_at=NOW,
    )
    base.update(kwargs)
    return Quote(**base)


def event(quotes, scores=None):
    return MatchedEvent(
        id="Tennis|goldbet:1|pinnacle:2",
        sport="Tennis",
        league="L",
        home="Sinner",
        away="Alcaraz",
        quotes=quotes,
        scores=scores or {"goldbet": "1-0", "pinnacle": "1-0"},
    )


def pair(over_odds="2.10", under_odds="2.10", age=0, under_age=0):
    return [
        q(side=OVER, odds=Decimal(over_odds), received_at=NOW - timedelta(seconds=age)),
        q(
            book="pinnacle",
            side=UNDER,
            odds=Decimal(under_odds),
            source_event_id="2",
            received_at=NOW - timedelta(seconds=under_age),
        ),
    ]


class DropBase(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.path = Path(self.dir.name) / "drop.log"
        diag.reset_drop_log()
        diag.attach_drop_log(self.path)
        self.addCleanup(self.dir.cleanup)
        self.addCleanup(diag.reset_drop_log)

    def run_engine(self, rows, specs=None, cycles=1):
        engine = SurebetEngine(Settings())
        engine.stats = DropStats(window=0)
        result = None
        for _ in range(cycles):
            result = engine.update(rows, NOW, specs)
        return engine, result

    def text(self):
        for handler in diag.drop_logger.handlers:
            handler.flush()
        return self.path.read_text(encoding="utf-8")


class EngineDropTests(DropBase):
    def test_log_goes_to_its_own_logger(self):
        self.assertFalse(diag.drop_logger.propagate)
        self.run_engine([event(pair())])
        self.assertIn("drop summary", self.text())

    def test_below_min_profit_is_counted_and_described(self):
        self.run_engine([event(pair("2.00", "2.005"))])
        text = self.text()
        self.assertIn("stage=scan reason=below_min_profit", text)
        self.assertIn("goldbet Over", text)
        self.assertIn("ages=goldbet:0.0s,pinnacle:0.0s", text)

    def test_stale_leg_is_counted_with_its_reason(self):
        self.run_engine([event(pair(under_age=12))])
        text = self.text()
        self.assertIn("reason=leg_too_old", text)
        self.assertIn(f"reason=missing_side_{UNDER}_stale_quotes", text)

    def test_score_mismatch_and_missing_are_told_apart(self):
        # Both sides differ (not a one-side lag within score_tolerance).
        self.run_engine([event(pair(), {"goldbet": "2-1", "pinnacle": "0-0"})])
        self.assertIn("reason=score_mismatch", self.text())
        self.run_engine([event(pair(), {"goldbet": "1-0"})])
        self.assertIn("reason=score_missing", self.text())

    def test_a_period_without_a_double_chance_is_not_asked_for_one(self):
        self.run_engine([event(pair(), {"goldbet": "1-0", "pinnacle": "1-0"})])
        self.assertNotIn("dc_missing_leg", self.text())

    def test_filter_rejection_names_the_rule_and_the_filter(self):
        specs = [LiveFilter(min_profit=Decimal("50"))]
        _, result = self.run_engine([event(pair("2.20", "2.20"))], specs)
        self.assertEqual(result.opened, ())
        text = self.text()
        self.assertIn("scope=filter0 stage=filter reason=min_profit", text)
        self.assertIn("filter0 sports=", text)

    def test_restrict_counts_what_a_filter_removes(self):
        self.run_engine([event(pair("2.20", "2.20"))], [LiveFilter(max_odds=Decimal("2.0"))])
        text = self.text()
        self.assertIn("stage=restrict reason=max_odds", text)
        self.assertIn("stage=restrict reason=no_quote_left", text)

    def test_closed_surebet_says_why(self):
        engine, first = self.run_engine([event(pair("2.20", "2.20"))])
        self.assertEqual(len(first.opened), 1)
        engine.update([event(pair("2.20", "2.20", under_age=12))], NOW)
        text = self.text()
        self.assertIn("stage=closed reason=scan_missing_side", text)
        self.assertIn("gauge name=open_lifetime_s", text)

    def test_a_case_is_described_once_until_it_returns(self):
        self.run_engine([event(pair("2.00", "2.005"))], cycles=3)
        self.assertEqual(self.text().count("drop detail"), 1)

    def test_results_do_not_change_with_logging_on(self):
        rows = [event(pair("2.20", "2.20"))]
        plain = SurebetEngine(Settings()).update(rows, NOW)
        _, logged = self.run_engine(rows)
        self.assertEqual([item.id for item in plain.opened], [item.id for item in logged.opened])
        self.assertEqual([item.profit for item in plain.opened], [item.profit for item in logged.opened])


class UnmatchedDropTests(DropBase):
    """A missing match is read from the log instead of guessed."""

    def scanner_for(self, quotes):
        matcher = EventMatcher()
        matches = matcher.match(quotes)
        scanner = Scanner(Settings(), [], matcher, SurebetEngine(Settings()), None)
        scanner.engine.stats = DropStats(window=0)
        scanner._count_unmatched(matches)
        scanner.engine.stats.flush()
        return self.text()

    def test_the_closest_name_pair_and_the_reason_are_written(self):
        text = self.scanner_for(
            [
                q(home="Sinner", away="Alcaraz", score="1-0"),
                q(book="pinnacle", source_event_id="2", home="Sinner", away="Alcaraz", score="0-1"),
            ]
        )
        self.assertIn("stage=match reason=event_unmatched_score_disagree", text)
        self.assertIn('nearest=pinnacle:2 "Sinner - Alcaraz" name=1.000', text)

    def test_each_side_of_the_missing_match_is_counted(self):
        text = self.scanner_for([q(home="Sinner", away="Alcaraz")])
        self.assertIn("stage=match reason=event_unmatched_goldbet", text)
        self.assertIn("reason=event_unmatched_no_candidate", text)

    def test_a_matched_event_is_not_described(self):
        text = self.scanner_for(
            [
                q(home="Sinner", away="Alcaraz"),
                q(book="pinnacle", source_event_id="2", home="Sinner", away="Alcaraz"),
            ]
        )
        self.assertNotIn("event_unmatched", text)
        self.assertIn("gauge name=matched_events", text)


class GatedTipDropTests(DropBase):
    """A tip held back says why, and is not counted as a filter rejection."""

    def tip(self, age=9.0, pick=None):
        return Surebet(
            id="tennis|1",
            sport="Tennis",
            league="ATP",
            home="Sinner",
            away="Alcaraz",
            period="FT",
            market="Total",
            line="22.5",
            legs=(
                Leg(
                    book="goldbet",
                    side=OVER,
                    odds=Decimal("2.10"),
                    stake=Decimal("0.5"),
                    received_at=NOW,
                    source_event_id="1",
                    home="Sinner",
                    away="Alcaraz",
                    goldbet=GoldbetPick(sel_id="s", event_id="e", discipline_id="d") if pick is None else pick,
                ),
                Leg(
                    book="pinnacle",
                    side=UNDER,
                    odds=Decimal("2.10"),
                    stake=Decimal("0.5"),
                    received_at=NOW - timedelta(seconds=age),
                    source_event_id="2",
                    home="Sinner",
                    away="Alcaraz",
                ),
            ),
            profit=Decimal("0.05"),
            detected_at=NOW,
            flags=(),
        )

    def test_a_stale_tip_is_counted_and_held_back(self):
        stats = DropStats(window=0)
        payload = tips((self.tip(11.0),), [LiveFilter()], NOW, stats, TipGate())
        stats.flush()
        self.assertEqual(payload["surebets"], [])
        self.assertIn("scope=tips stage=tips reason=pinnacle_stale", self.text())

    def test_a_gated_tip_is_not_counted_as_a_kept_filter_result(self):
        stats = DropStats(window=0)
        tips((self.tip(11.0),), [LiveFilter()], NOW, stats, TipGate())
        stats.flush()
        self.assertNotIn("reason=kept", self.text())

    def test_an_incomplete_goldbet_selection_is_counted(self):
        stats = DropStats(window=0)
        empty = GoldbetPick(sel_id="", event_id="e", discipline_id="d")
        payload = tips((self.tip(0.0, empty),), [LiveFilter()], NOW, stats, TipGate())
        stats.flush()
        self.assertEqual(payload["surebets"], [])
        self.assertIn("reason=goldbet_pick_incomplete", self.text())


class StageGaugeTests(DropBase):
    """A cycle says where its time went, so the next speed change is measured."""

    class QuietSource:
        book = "goldbet"

        def poll(self, board, now):
            return None

    def run_cycle(self):
        scanner = Scanner(
            Settings(),
            [self.QuietSource()],
            EventMatcher(),
            SurebetEngine(Settings()),
            SurebetSink(),
        )
        scanner.engine.stats = DropStats(window=0)
        scanner.run_once()
        scanner.engine.stats.flush()
        return self.text()

    def test_every_stage_is_measured(self):
        text = self.run_cycle()
        for name in ("stage_collect_s", "stage_match_s", "stage_compute_s", "stage_publish_s", "stage_cycle_s"):
            self.assertIn(f"gauge name={name} n=1", text)

    def test_the_whole_cycle_is_not_shorter_than_its_parts(self):
        stats = DropStats(window=0)
        scanner = Scanner(
            Settings(),
            [self.QuietSource()],
            EventMatcher(),
            SurebetEngine(Settings()),
            SurebetSink(),
        )
        scanner.engine.stats = stats
        scanner.run_once()
        stats.flush()
        text = self.text()
        total = float(text.split("gauge name=stage_cycle_s n=1 avg=")[1].split(" ")[0])
        for name in ("stage_collect_s", "stage_match_s", "stage_compute_s", "stage_publish_s"):
            part = float(text.split(f"gauge name={name} n=1 avg=")[1].split(" ")[0])
            self.assertLessEqual(part, total + 0.001)


class BoardAndTipsDropTests(DropBase):
    def test_board_buckets_stale_quotes_by_age(self):
        board = QuoteBoard()
        stale = q(book="pinnacle", received_at=NOW - timedelta(seconds=20))
        board.replace_sport("pinnacle", "Tennis", [stale], NOW)
        stats = DropStats(window=0)
        board.diagnose(NOW, timedelta(seconds=8), stats)
        stats.flush()
        self.assertIn("reason=quote_stale_pinnacle_to30s", self.text())
        self.assertIn("gauge name=snapshot_age_pinnacle.Tennis", self.text())

    def test_board_measures_the_kept_quote_age(self):
        board = QuoteBoard()
        board.replace_sport("pinnacle", "Tennis", [q(book="pinnacle", received_at=NOW - timedelta(seconds=3))], NOW)
        stats = DropStats(window=0)
        board.diagnose(NOW, timedelta(seconds=8), stats)
        stats.flush()
        self.assertIn("gauge name=quote_age_pinnacle n=1 avg=3.00 max=3.00", self.text())

    def test_tips_counts_why_an_opened_surebet_is_not_a_tip(self):
        _, result = self.run_engine([event(pair("2.20", "2.20"))])
        stats = DropStats(window=0)
        payload = tips(result.opened, [LiveFilter(min_profit=Decimal("50"))], NOW, stats)
        stats.flush()
        self.assertEqual(payload["surebets"], [])
        self.assertIn("scope=tips stage=tips reason=min_profit", self.text())
        none = DropStats(window=0)
        empty = tips(result.opened, [], NOW, none)
        none.flush()
        self.assertEqual(len(empty["surebets"]), len(result.opened))
        self.assertNotIn("reason=no_filter_sent", self.text())

    def test_detail_cap_counts_the_suppressed(self):
        stats = DropStats(window=0, max_details=1)
        for index in range(3):
            stats.detail(("k", index), lambda: "x")
        stats.end_cycle()
        self.assertIn("suppressed_details=2", self.text())


class ConsoleLogTests(unittest.TestCase):
    def test_terminal_lines_and_thread_tracebacks_reach_the_file(self):
        import logging
        import shutil
        import sys
        import threading

        folder = Path(tempfile.mkdtemp())
        target = folder / "surebet.log"
        saved_sys, saved_thread = sys.excepthook, threading.excepthook
        try:
            diag.attach_console_log(target)
            logging.getLogger("surebet").warning("pinnacle WebSocket reconnect #1 after 3.2s (closed)")

            def boom():
                raise RuntimeError("thread blew up")

            worker = threading.Thread(target=boom, name="pinnacle-ws")
            worker.start()
            worker.join()
            diag.detach_console_log()
            text = target.read_text(encoding="utf-8")
            self.assertIn("WARNING MainThread pinnacle WebSocket reconnect #1", text)
            self.assertIn("uncaught exception in thread pinnacle-ws", text)
            self.assertIn("RuntimeError: thread blew up", text)
        finally:
            diag.detach_console_log()
            sys.excepthook, threading.excepthook = saved_sys, saved_thread
            shutil.rmtree(folder, ignore_errors=True)


if __name__ == "__main__":
    unittest.main()

