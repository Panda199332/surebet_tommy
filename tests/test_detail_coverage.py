"""Tests for the detail coverage rule, the pacing and the resolver gate.

The rules here are the ones that decide how much of the board is compared, so each
test names the failure it prevents: a spread that hid every other soccer market, a
detail asked every second for a market the book never sends, a women's fixture taken
for the senior one, or a Total whose two sides sit on different lines.
"""

import json
import os
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace

from surebet_scanner import config as config_module
from surebet_scanner import markets
from surebet_scanner.diag import DropStats
from surebet_scanner.goldbet_live import (
    DETAIL_BATCH,
    DETAIL_DONE,
    DETAIL_DONE_BY_SPORT,
    DETAIL_OPEN,
    DETAIL_PAUSE_FLOOR,
    DETAIL_TARGET,
    GoldbetLiveSource,
    _detail_age,
    _edge_specs,
    _needs_detail,
    parse_leo,
)
from surebet_scanner.models import SPORTS
from surebet_scanner.match import EventMatcher, MatchedEvent
from surebet_scanner.models import OVER, UNDER, Quote
from surebet_scanner.scanner import Scanner, wanted_goldbet_ids

ROOT = Path(__file__).resolve().parents[1]
NOW = datetime(2026, 10, 20, 3, 0, tzinfo=timezone.utc)


def _load(name):
    return json.loads((ROOT / "samples" / name).read_text(encoding="utf-8"))


def _soccer_event():
    return parse_leo(_load("goldbet_leo.json")).events[0]


def _total(side, line):
    return Quote(
        book="goldbet",
        sport="Soccer",
        source_event_id="1",
        league="Serie A",
        home="A",
        away="B",
        period="FT",
        market="Total",
        line=Decimal(line),
        side=side,
        odds=Decimal("2.00"),
        score="1-0",
        received_at=NOW,
    )


class DetailCoverageTests(unittest.TestCase):
    def test_a_soccer_event_with_a_spread_still_wants_details(self):
        event = _soccer_event()
        spread = any(
            str(item.get("outcome") or "").split(" ", 1)[0].casefold() in {"home", "away"}
            for item in event.list_items
        )
        self.assertTrue(spread)
        self.assertTrue(_needs_detail(event, NOW))
        self.assertTrue(event.missing)
        self.assertTrue(
            any(market in {"DoubleChance", "Total", "DrawNoBet", "EuropeanHandicap"} for market, _ in event.missing)
        )

    def test_a_fresh_detail_is_not_asked_again_too_soon(self):
        event = _soccer_event()
        self.assertTrue(_needs_detail(event, NOW))
        event.detail_at = NOW
        self.assertFalse(_needs_detail(event, NOW + timedelta(seconds=DETAIL_OPEN * 0.5)))
        self.assertTrue(_needs_detail(event, NOW + timedelta(seconds=DETAIL_OPEN + 0.1)))

    def test_an_event_with_every_market_waits_the_done_interval(self):
        soccer = SimpleNamespace(
            sport="Soccer", detail_at=NOW, missing=frozenset(), detail_misses=0
        )
        self.assertEqual(_detail_age(soccer), DETAIL_DONE_BY_SPORT["Soccer"])
        self.assertEqual(DETAIL_DONE_BY_SPORT["Soccer"], 1.0)
        self.assertEqual(DETAIL_TARGET, 1.0)
        unknown = SimpleNamespace(detail_at=NOW, missing=frozenset(), detail_misses=0)
        self.assertEqual(_detail_age(unknown), DETAIL_DONE)

    def test_detail_refresh_orders_gaps_then_oldest_complete(self):
        # Mirrors the sort key in refresh_missing_spreads: Soccer ahead of other
        # sports, then missing markets first, then the oldest complete odds.
        from surebet_scanner.goldbet_live import _SPORT_DETAIL_PRIORITY

        older = SimpleNamespace(
            event_id="old",
            sport="Soccer",
            missing=frozenset(),
            detail_at=NOW - timedelta(seconds=10),
        )
        newer = SimpleNamespace(
            event_id="new",
            sport="Soccer",
            missing=frozenset(),
            detail_at=NOW - timedelta(seconds=2),
        )
        incomplete = SimpleNamespace(
            event_id="gap",
            sport="Soccer",
            missing=frozenset({("Total", "FT")}),
            detail_at=NOW - timedelta(seconds=1),
        )
        basket_done = SimpleNamespace(
            event_id="bb",
            sport="Basketball",
            missing=frozenset(),
            detail_at=NOW - timedelta(seconds=0.5),
        )
        ordered = sorted(
            [newer, older, incomplete, basket_done],
            key=lambda event: (
                _SPORT_DETAIL_PRIORITY.get(event.sport, 9),
                0 if event.missing else 1,
                -len(event.missing),
                event.detail_at.timestamp() if event.detail_at is not None else 0.0,
                event.event_id,
            ),
        )
        self.assertEqual(
            [event.event_id for event in ordered], ["gap", "old", "new", "bb"]
        )
        self.assertEqual(_SPORT_DETAIL_PRIORITY["Soccer"], -1)
        self.assertLess(
            _SPORT_DETAIL_PRIORITY["Soccer"], _SPORT_DETAIL_PRIORITY["Basketball"]
        )

    def test_live_feeds_skip_tennis_and_open_soccer_then_basketball(self):
        self.assertEqual(SPORTS, ("Soccer", "Basketball"))
        self.assertNotIn("Tennis", SPORTS)
        source = GoldbetLiveSource(runner=lambda _source: None, now=lambda: NOW)
        specs = _edge_specs(source)
        self.assertEqual([sport_ids for sport_ids, _floor in specs], [(1,), (2,)])
        self.assertNotIn((5,), [sport_ids for sport_ids, _floor in specs])

    def test_basketball_and_tennis_refresh_complete_details_fast(self):
        list_items: list = []
        detail_items = [{"outcome": "Over 200.5", "period": "Q1", "raw_id": "1"}]
        basket = SimpleNamespace(
            sport="Basketball",
            detail_at=NOW,
            missing=frozenset(),
            detail_misses=0,
            list_items=list_items,
            detail_items=detail_items,
            keys_stamp=(id(list_items), len(detail_items)),
            keys_present=markets.ALLOWED["Basketball"],
        )
        self.assertEqual(_detail_age(basket), DETAIL_DONE_BY_SPORT["Basketball"])
        self.assertFalse(_needs_detail(basket, NOW + timedelta(seconds=0.5)))
        self.assertTrue(_needs_detail(basket, NOW + timedelta(seconds=1.1)))

        tennis_list: list = []
        tennis_detail: list = []
        tennis = SimpleNamespace(
            sport="Tennis",
            detail_at=NOW,
            missing=frozenset(),
            detail_misses=0,
            list_items=tennis_list,
            detail_items=tennis_detail,
            keys_stamp=(id(tennis_list), len(tennis_detail)),
            keys_present=markets.ALLOWED["Tennis"],
        )
        self.assertEqual(_detail_age(tennis), DETAIL_DONE_BY_SPORT["Tennis"])
        self.assertEqual(DETAIL_DONE_BY_SPORT["Tennis"], 0.75)
        self.assertFalse(_needs_detail(tennis, NOW + timedelta(seconds=0.5)))
        self.assertTrue(_needs_detail(tennis, NOW + timedelta(seconds=0.8)))

    def test_a_market_the_book_never_sends_is_asked_less_often(self):
        event = SimpleNamespace(detail_at=NOW, missing={("Total", "FT")}, detail_misses=3)
        self.assertGreaterEqual(_detail_age(event), 8.0)

    def test_a_slow_round_shrinks_the_batch_and_a_fast_one_grows_it(self):
        source = GoldbetLiveSource(runner=lambda _source: None, now=lambda: NOW)
        self.assertEqual(source.detail_state()["batch"], DETAIL_BATCH)
        pause = source.note_detail_round(3.0, 40)
        self.assertLess(source.detail_state()["batch"], DETAIL_BATCH)
        self.assertGreaterEqual(pause, DETAIL_PAUSE_FLOOR)
        for _ in range(20):
            source.note_detail_round(0.2, DETAIL_BATCH)
        self.assertEqual(source.detail_state()["batch"], DETAIL_BATCH)
        self.assertAlmostEqual(
            source.note_detail_round(0.2, DETAIL_BATCH), DETAIL_TARGET - 0.2, places=3
        )

    def test_a_block_stops_detail_requests(self):
        source = GoldbetLiveSource(runner=lambda _source: None, now=lambda: NOW)
        source.ingest_leo(_load("goldbet_leo.json"))
        event_id = _soccer_event().event_id

        class Session:
            def __init__(self):
                self.calls = []

            def fetch_details(self, jobs):
                self.calls.append(jobs)
                return []

        session = Session()
        self.assertEqual(source.refresh_missing_spreads(session), 0)
        source.set_wanted_ids({event_id})
        source.block_detail(600)
        self.assertEqual(source.refresh_missing_spreads(session), 0)
        self.assertEqual(session.calls, [])
        source._detail_blocked_until_by["*"] = None
        self.assertGreaterEqual(source.refresh_missing_spreads(session), 1)
        self.assertTrue(session.calls)

    def test_a_nearly_matched_event_is_wanted_for_a_detail(self):
        left = SimpleNamespace(book="goldbet", source_event_id="77")
        right = SimpleNamespace(book="pinnacle", source_event_id="9")
        rows = [
            SimpleNamespace(reason="pending_alias", event=left, nearest=right),
            SimpleNamespace(reason="score_disagree", event=left, nearest=right),
            SimpleNamespace(reason="no_candidate", event=left, nearest=None),
        ]
        self.assertEqual(wanted_goldbet_ids([], rows), {"77"})


class MarkerGateTests(unittest.TestCase):
    def test_a_womens_fixture_never_links_a_mens_one(self):
        matcher = EventMatcher()
        quotes = []
        for book_name, event_id, home in (
            ("goldbet", "1", "Roma Women"),
            ("pinnacle", "9", "Roma"),
        ):
            quotes.append(
                Quote(
                    book=book_name,
                    sport="Soccer",
                    source_event_id=event_id,
                    league="Serie A",
                    home=home,
                    away=home.replace("Roma", "Lazio"),
                    period="FT",
                    market="Moneyline",
                    line=None,
                    side="Home",
                    odds=Decimal("2.00"),
                    score="",
                    received_at=NOW,
                )
            )
        self.assertEqual(matcher.match(quotes), [])
        self.assertTrue(any(row.reason == "marker_mismatch" for row in matcher.unmatched))


class LineLadderTests(unittest.TestCase):
    def scanner(self, stats):
        return Scanner(None, [], EventMatcher(), SimpleNamespace(stats=stats), None)

    def test_a_total_on_two_lines_is_counted_as_a_split(self):
        stats = DropStats()
        event = MatchedEvent(
            id="e1",
            sport="Soccer",
            league="Serie A",
            home="A",
            away="B",
            quotes=[_total(OVER, "2.5"), _total(UNDER, "3.0")],
            scores={},
        )
        self.scanner(stats)._log_line_ladder([event])
        self.assertIn(("all", "line", "line_split", "Soccer", "FT", "Total"), stats._counts)

    def test_a_total_on_one_line_is_counted_as_a_pair(self):
        stats = DropStats()
        event = MatchedEvent(
            id="e1",
            sport="Soccer",
            league="Serie A",
            home="A",
            away="B",
            quotes=[_total(OVER, "2.5"), _total(UNDER, "2.5")],
            scores={},
        )
        self.scanner(stats)._log_line_ladder([event])
        self.assertIn(("all", "line", "line_pair", "Soccer", "FT", "Total"), stats._counts)


class EnvFileTests(unittest.TestCase):
    def test_the_env_file_is_read_without_overriding_a_real_value(self):
        folder = tempfile.mkdtemp()
        path = Path(folder) / ".env"
        path.write_text("OPENAI_API_KEY=abc\n# comment\nPINNAPI_KEY='x'\n", encoding="utf-8")
        os.environ.pop("OPENAI_API_KEY", None)
        config_module.load_env_file(path)
        self.assertEqual(os.environ.get("OPENAI_API_KEY"), "abc")
        self.assertEqual(os.environ.get("PINNAPI_KEY"), "x")


if __name__ == "__main__":
    unittest.main()

