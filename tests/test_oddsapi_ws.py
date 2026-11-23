"""Odds-API.io source handle/bootstrap behaviour."""

from __future__ import annotations

import os
import unittest
from dataclasses import replace
from datetime import datetime, timedelta, timezone

from surebet_scanner.board import QuoteBoard
from surebet_scanner.config import Settings
from surebet_scanner.oddsapi_map import EventMeta
from surebet_scanner.oddsapi_ws import OddsApiWsSource
from surebet_scanner.scanner import build


NOW = datetime(2026, 3, 19, 12, 0, tzinfo=timezone.utc)
KEEP = timedelta(seconds=30)


class OddsApiWsTests(unittest.TestCase):
    def test_handle_odds_publishes_goldbet_quotes(self):
        source = OddsApiWsSource("key", bookie="Goldbet")
        source._put_event(
            EventMeta("63017989", "Soccer", "Home FC", "Away FC", score="0-0")
        )
        board = QuoteBoard()
        source.handle(
            {
                "type": "updated",
                "seq": 10,
                "id": "63017989",
                "bookie": "Goldbet",
                "markets": [
                    {"name": "ML", "odds": [{"home": "1.90", "draw": "3.40", "away": "2.20"}]}
                ],
            },
            board,
            NOW,
        )
        quotes = board.active(NOW, KEEP)
        self.assertTrue(quotes)
        self.assertTrue(all(q.book == "goldbet" for q in quotes))
        self.assertEqual(source._last_seq, 10)

    def test_handle_ignores_other_bookie(self):
        source = OddsApiWsSource("key", bookie="Goldbet")
        source._put_event(EventMeta("1", "Soccer", "A", "B"))
        board = QuoteBoard()
        source.handle(
            {
                "type": "updated",
                "id": "1",
                "bookie": "Bet365",
                "markets": [{"name": "ML", "odds": [{"home": "2.0", "away": "1.8"}]}],
            },
            board,
            NOW,
        )
        self.assertEqual(board.active(NOW, KEEP), [])

    def test_deleted_clears_event(self):
        source = OddsApiWsSource("key", bookie="Goldbet")
        source._put_event(EventMeta("1", "Soccer", "A", "B"))
        board = QuoteBoard()
        source.handle(
            {
                "type": "updated",
                "id": "1",
                "bookie": "Goldbet",
                "markets": [{"name": "ML", "odds": [{"home": "2.0", "draw": "3.1", "away": "1.8"}]}],
            },
            board,
            NOW,
        )
        self.assertEqual(len(board.active(NOW, KEEP)), 3)
        source.handle({"type": "deleted", "id": "1", "bookie": "Goldbet", "markets": []}, board, NOW)
        self.assertEqual(board.active(NOW, KEEP), [])

    def _held(self):
        source = OddsApiWsSource("key", bookie="Goldbet IT")
        source._put_event(EventMeta("1", "Basketball", "A", "B", score="40-38"))
        board = QuoteBoard()
        source.handle(
            {
                "type": "updated",
                "id": "1",
                "bookie": "Goldbet IT",
                "markets": [{"name": "Totals HT", "odds": [{"hdp": 80.5, "over": "1.85", "under": "1.90"}]}],
            },
            board,
            NOW,
        )
        return source, board

    def test_a_live_stream_keeps_an_unchanged_price_fresh(self):
        source, board = self._held()
        later = NOW + timedelta(seconds=25)
        source.handle({"type": "welcome", "bookmakers": ["Goldbet IT"]}, board, NOW)
        source.poll(board, later)
        fresh = board.active(later, timedelta(seconds=10))
        self.assertEqual(len(fresh), 2)
        self.assertTrue(all(quote.received_at == later for quote in fresh))

    def test_a_closed_stream_lets_prices_age_out(self):
        source, board = self._held()
        later = NOW + timedelta(seconds=25)
        source.poll(board, later)
        self.assertEqual(board.active(later, timedelta(seconds=10)), [])

    def test_a_score_frame_does_not_refresh_odds_age(self):
        source, board = self._held()
        later = NOW + timedelta(seconds=25)
        source.handle(
            {"type": "score", "id": "1", "scores": {"home": 42, "away": 38}},
            board,
            later,
        )
        held = board.active(later, KEEP)
        self.assertEqual(len(held), 2)
        self.assertTrue(all(quote.score == "42-38" for quote in held))
        self.assertTrue(all(quote.received_at == NOW for quote in held))
        self.assertEqual(board.active(later, timedelta(seconds=10)), [])

    def test_restamp_touches_only_the_push_book(self):
        _, board = self._held()
        other = board.active(NOW, KEEP)[0]
        board.replace_sport("pinnacle", "Basketball", [replace(other, book="pinnacle")], NOW)
        later = NOW + timedelta(seconds=25)
        self.assertEqual(board.restamp_book("goldbet", later), 2)
        books = {quote.book for quote in board.active(later, timedelta(seconds=10))}
        self.assertEqual(books, {"goldbet"})

    def test_build_uses_oddsapi_soft_source(self):
        settings = Settings(
            soft_source="oddsapi",
            oddsapi_key="",
            pinnacle_key="",
            books=("goldbet",),
            alias_path="data/aliases.json",
            llm_enabled=False,
        )
        scanner = build(settings)
        try:
            self.assertEqual(len(scanner.sources), 1)
            self.assertIsInstance(scanner.sources[0], OddsApiWsSource)
        finally:
            scanner.sources[0].stop()

    def test_from_env_defaults_soft_source_oddsapi(self):
        previous = {
            key: os.environ.get(key)
            for key in ("SUREBET_SOFT_SOURCE", "ODDSAPI_KEY", "SUREBET_PAGE_PORT")
        }
        os.environ.pop("SUREBET_SOFT_SOURCE", None)
        os.environ.pop("ODDSAPI_KEY", None)
        os.environ.pop("SUREBET_PAGE_PORT", None)
        try:
            settings = Settings.from_env()
            self.assertEqual(settings.soft_source, "oddsapi")
            self.assertEqual(settings.page_port, 8765)
        finally:
            for key, value in previous.items():
                if value is None:
                    os.environ.pop(key, None)
                else:
                    os.environ[key] = value


class FakeRest:
    """Answers REST paths from a table and records what was asked."""

    def __init__(self, routes):
        self.routes = routes
        self.calls = []

    def __call__(self, url):
        path = url.split("?", 1)[0].split("/v3", 1)[1]
        self.calls.append(url)
        return self.routes.get(path, (None, {}))


EVENT = {
    "id": 77,
    "home": "Inter",
    "away": "Milan",
    "sport": {"name": "Football", "slug": "football"},
    "league": {"name": "Serie A", "slug": "italy-serie-a"},
    "scores": {"home": 1, "away": 0},
    "status": "live",
}


class OddsApiGuideTests(unittest.TestCase):
    def test_last_seq_keeps_the_highest(self):
        source = OddsApiWsSource("key", bookie="Goldbet IT")
        board = QuoteBoard()
        source.handle({"type": "updated", "seq": 500, "id": "x", "bookie": "Other"}, board, NOW)
        source.handle({"type": "updated", "seq": 480, "id": "x", "bookie": "Other"}, board, NOW)
        source.handle({"type": "created", "id": "x", "bookie": "Other"}, board, NOW)
        self.assertEqual(source._last_seq, 500)

    def test_resync_required_drops_the_resume_point(self):
        source = OddsApiWsSource("key", bookie="Goldbet IT")
        source._last_seq = 900
        source.handle({"type": "resync_required", "reason": "replay_window_expired"}, QuoteBoard(), NOW)
        self.assertIsNone(source._last_seq)
        self.assertTrue(source._reconnect.is_set())

    def test_replay_live_after_resume_rebuilds(self):
        source = OddsApiWsSource("key", bookie="Goldbet IT")
        source._last_seq = 900
        source._resumed_with_seq = True
        source.handle({"type": "replay_complete", "outcome": "live"}, QuoteBoard(), NOW)
        self.assertIsNone(source._last_seq)

    def test_replay_live_on_fresh_connect_keeps_going(self):
        source = OddsApiWsSource("key", bookie="Goldbet IT")
        source._last_seq = 900
        source._resumed_with_seq = False
        source.handle({"type": "replay_complete", "outcome": "live"}, QuoteBoard(), NOW)
        self.assertEqual(source._last_seq, 900)

    def test_unknown_event_is_looked_up_once(self):
        rest = FakeRest({"/events/77": (EVENT, {})})
        source = OddsApiWsSource("key", bookie="Goldbet IT", fetch=rest)
        board = QuoteBoard()
        source.handle(
            {
                "type": "updated",
                "seq": 1,
                "id": "77",
                "bookie": "Goldbet IT",
                "markets": [{"name": "ML", "odds": [{"home": "2.0", "draw": "3.1", "away": "3.9"}]}],
            },
            board,
            NOW,
        )
        quotes = board.active(NOW, KEEP)
        self.assertEqual(len(quotes), 3)
        self.assertEqual(quotes[0].home, "Inter")
        self.assertEqual(quotes[0].score, "1-0")

    def test_unresolvable_event_is_not_asked_again_soon(self):
        rest = FakeRest({})
        source = OddsApiWsSource("key", bookie="Goldbet IT", fetch=rest)
        frame = {
            "type": "updated",
            "id": "404",
            "bookie": "Goldbet IT",
            "markets": [{"name": "ML", "odds": [{"home": "2.0", "away": "1.8"}]}],
        }
        source.handle(frame, QuoteBoard(), NOW)
        source.handle(frame, QuoteBoard(), NOW)
        self.assertEqual(len(rest.calls), 1)

    def test_snapshot_seeds_board_and_resume_seq(self):
        snapshot_row = dict(EVENT)
        snapshot_row["bookmakers"] = {
            "Goldbet IT": [{"name": "Totals", "odds": [{"hdp": 2.5, "over": "1.9", "under": "1.9"}]}],
            "Bet365": [{"name": "ML", "odds": [{"home": "2.0", "away": "1.8"}]}],
        }
        rest = FakeRest(
            {
                "/events/live": ([EVENT], {}),
                "/odds/multi": ([snapshot_row], {"x-oddsapi-seq": "123456"}),
            }
        )
        source = OddsApiWsSource("key", bookie="Goldbet IT", fetch=rest, sports=("football",))
        board = QuoteBoard()
        source.bootstrap_events()
        priced = source.load_snapshot(board, NOW)
        self.assertEqual(priced, 1)
        self.assertEqual(source._last_seq, 123456)
        quotes = board.active(NOW, KEEP)
        self.assertEqual({q.side for q in quotes}, {"Over", "Under"})
        multi = next(call for call in rest.calls if "/odds/multi" in call)
        self.assertIn("bookmakers=Goldbet+IT", multi)
        self.assertIn("includeSeq=true", multi)

    def test_snapshot_without_scores_keeps_catalog_score(self):
        snapshot_row = {key: value for key, value in EVENT.items() if key != "scores"}
        snapshot_row["bookmakers"] = {
            "Goldbet IT": [{"name": "ML", "odds": [{"home": "2.0", "draw": "3.1", "away": "3.9"}]}],
        }
        rest = FakeRest(
            {
                "/events/live": ([EVENT], {}),
                "/odds/multi": ([snapshot_row], {"x-oddsapi-seq": "5"}),
            }
        )
        source = OddsApiWsSource("key", bookie="Goldbet IT", fetch=rest, sports=("football",))
        board = QuoteBoard()
        source.bootstrap_events()
        source.load_snapshot(board, NOW)
        self.assertTrue(all(q.score == "1-0" for q in board.active(NOW, KEEP)))

    def test_welcome_warns_when_bookie_not_selected(self):
        source = OddsApiWsSource("key", bookie="Goldbet IT")
        with self.assertLogs("surebet", level="WARNING") as logs:
            source.handle({"type": "welcome", "bookmakers": ["Bet365"]}, QuoteBoard(), NOW)
        self.assertTrue(any("not selected" in line for line in logs.output))

    def test_default_bookie_is_goldbet_it(self):
        self.assertEqual(Settings().oddsapi_bookie, "Goldbet IT")


if __name__ == "__main__":
    unittest.main()
