"""The Odds-API catalog: what the soft feed sent, kept for fixing the tables."""

from __future__ import annotations

import json
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

from surebet_scanner.board import QuoteBoard
from surebet_scanner.match import MatchedEvent, RawEvent, Unmatched
from surebet_scanner.models import OVER, Quote
from surebet_scanner.oddsapi_catalog import OddsApiCatalog
from surebet_scanner.oddsapi_map import EventMeta, parse_market_name
from surebet_scanner.oddsapi_ws import OddsApiWsSource

NOW = datetime(2026, 11, 19, 18, 0, tzinfo=timezone.utc)


class _Clock:
    def __init__(self):
        self.value = 0.0

    def __call__(self):
        return self.value


class CatalogTests(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.dir.cleanup)
        root = Path(self.dir.name)
        self.clock = _Clock()
        self.catalog = OddsApiCatalog(root / "c.jsonl", root / "c.json", clock=self.clock)

    def lines(self):
        path = self.catalog.events_path
        if not path.exists():
            return []
        return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]

    def summary(self):
        return json.loads(self.catalog.summary_path.read_text(encoding="utf-8"))

    def frame(self, meta, *markets):
        self.catalog.note_odds(meta, "Goldbet IT", list(markets), parse_market_name, NOW)

    def test_a_new_event_is_written_once_and_a_rename_is_written(self):
        meta = EventMeta("1", "Soccer", "Al Ain FC", "Al Dhafra SSC", league="UAE Pro League")
        self.catalog.note_event(meta, NOW)
        self.catalog.note_event(meta, NOW)
        self.catalog.note_event(EventMeta("1", "Soccer", "Al Ain", "Al Dhafra SSC", league="UAE Pro League"), NOW)
        kinds = [line["type"] for line in self.lines()]
        self.assertEqual(kinds, ["event_new", "event_changed"])
        self.assertEqual(self.lines()[1]["changed"], {"home": ["Al Ain FC", "Al Ain"]})

    def test_market_names_are_kept_with_their_mapping(self):
        meta = EventMeta("1", "Soccer", "A", "B")
        self.catalog.note_event(meta, NOW)
        totals = {"name": "Totals", "odds": [{"hdp": 2.5, "over": "1.9", "under": "1.9"}]}
        corners = {"name": "Corners Totals", "odds": [{"hdp": 9.5, "over": "1.8", "under": "2.0"}]}
        self.frame(meta, totals, corners)
        self.frame(meta, {"name": "Totals", "odds": [{"hdp": 3.5, "over": "2.9", "under": "1.4"}]})
        new = [line for line in self.lines() if line["type"] == "market_new"]
        self.assertEqual({line["name"]: line["mapped"] for line in new}, {"Totals": "Total FT", "Corners Totals": None})
        self.assertTrue(self.catalog.flush(NOW, force=True))
        soccer = self.summary()["sports"]["Soccer"]
        self.assertEqual(soccer["unmapped_markets"], ["Corners Totals"])
        self.assertEqual(soccer["markets"]["Totals"]["frames"], 2)
        self.assertEqual(soccer["markets"]["Totals"]["lines"], [2.5, 3.5])
        self.assertEqual(soccer["events"][0]["markets"], ["Totals", "Corners Totals"])

    def test_the_summary_waits_for_the_interval(self):
        self.catalog.note_event(EventMeta("1", "Tennis", "A", "B"), NOW)
        self.assertTrue(self.catalog.flush(NOW))
        self.catalog.note_event(EventMeta("2", "Tennis", "C", "D"), NOW)
        self.assertFalse(self.catalog.flush(NOW))
        self.clock.value = 31
        self.assertTrue(self.catalog.flush(NOW))
        self.assertEqual(self.summary()["sports"]["Tennis"]["events_total"], 2)
        self.assertFalse(self.catalog.flush(NOW, force=True))

    def test_an_event_not_seen_for_hours_leaves_the_summary(self):
        self.catalog.note_event(EventMeta("1", "Tennis", "A", "B"), NOW)
        self.catalog.note_event(EventMeta("2", "Tennis", "C", "D"), NOW + timedelta(hours=7))
        self.catalog.flush(NOW + timedelta(hours=7), force=True)
        self.assertEqual([item["id"] for item in self.summary()["sports"]["Tennis"]["events"]], ["2"])

    def test_pairing_is_written_only_when_it_changes(self):
        self.catalog.note_event(EventMeta("1", "Basketball", "Csm Corona Brasov", "CS Rapid Bucuresti"), NOW)
        miss = {"matched": False, "id": "9", "home": "Corona", "away": "Rapid", "league": "", "reason": "pending_alias"}
        hit = {"matched": True, "id": "9", "home": "Corona", "away": "Rapid", "league": "", "reason": ""}
        self.catalog.note_pairing("1", miss, NOW)
        self.catalog.note_pairing("1", miss, NOW)
        self.catalog.note_pairing("1", hit, NOW)
        pairings = [line for line in self.lines() if line["type"] == "pairing"]
        self.assertEqual([line["pinnacle"]["matched"] for line in pairings], [False, True])
        self.catalog.flush(NOW, force=True)
        self.assertEqual(self.summary()["sports"]["Basketball"]["events_paired"], 1)

    def test_a_drifting_nearest_candidate_is_not_a_new_line(self):
        self.catalog.note_event(EventMeta("1", "Soccer", "Downtown FC", "Shaita FC"), NOW)
        for nearest in ("9", "10", "11"):
            self.catalog.note_pairing(
                "1", {"matched": False, "id": nearest, "reason": "name_below_review", "name_score": 0.1}, NOW
            )
        self.assertEqual(len([line for line in self.lines() if line["type"] == "pairing"]), 1)
        self.catalog.flush(NOW, force=True)
        self.assertEqual(self.summary()["sports"]["Soccer"]["events"][0]["pinnacle"]["id"], "11")


class SourceCatalogTests(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.dir.cleanup)
        root = Path(self.dir.name)
        self.catalog = OddsApiCatalog(root / "c.jsonl", root / "c.json")
        self.source = OddsApiWsSource("key", bookie="Goldbet IT", catalog=self.catalog)

    def test_frames_and_matches_reach_the_catalog(self):
        self.source._put_event(EventMeta("1", "Tennis", "Bronzetti, Lucia", "Monnet, Carole", score="1-0"))
        board = QuoteBoard()
        self.source.handle(
            {
                "type": "updated",
                "id": "1",
                "bookie": "Goldbet IT",
                "markets": [
                    {"name": "Totals (Games)", "odds": [{"hdp": 22.5, "over": "1.85", "under": "1.75"}]},
                    {"name": "Totals (Aces)", "odds": [{"hdp": 8.5, "over": "1.85", "under": "1.75"}]},
                ],
            },
            board,
            NOW,
        )
        soft = Quote(
            book="goldbet", sport="Tennis", source_event_id="1", league="", home="Bronzetti, Lucia",
            away="Monnet, Carole", period="FT", market="Total", line=None, side=OVER,
            odds=board.active(NOW, timedelta(seconds=10))[0].odds, score="1-0", received_at=NOW,
        )
        sharp = Quote(
            book="pinnacle", sport="Tennis", source_event_id="77", league="WTA", home="Lucia Bronzetti",
            away="Carole Monnet", period="FT", market="Total", line=None, side=OVER,
            odds=soft.odds, score="1-0", received_at=NOW,
        )
        matched = MatchedEvent("x", "Tennis", "WTA", "Lucia Bronzetti", "Carole Monnet", [soft, sharp], {})
        self.source._put_event(EventMeta("2", "Tennis", "Demi Tran", "Lucciana Perez Alarcon"))
        lonely = Unmatched(
            RawEvent("goldbet", "Tennis", "2", "", "Demi Tran", "Lucciana Perez Alarcon", "0-0", []),
            "name_below_review",
            RawEvent("pinnacle", "Tennis", "88", "ITF", "D. Tran", "L. Perez", "0-0", []),
            0.41,
        )
        self.source.note_matches([matched], [lonely], NOW)
        self.source.poll(board, NOW)
        tennis = json.loads(self.catalog.summary_path.read_text(encoding="utf-8"))["sports"]["Tennis"]
        self.assertEqual(tennis["unmapped_markets"], ["Totals (Aces)"])
        self.assertEqual(tennis["markets"]["Totals (Games)"]["mapped"], "Total FT")
        events = {item["id"]: item for item in tennis["events"]}
        self.assertEqual(events["1"]["pinnacle"]["home"], "Lucia Bronzetti")
        self.assertTrue(events["1"]["pinnacle"]["matched"])
        self.assertEqual(events["2"]["pinnacle"]["reason"], "name_below_review")
        self.assertEqual(events["2"]["pinnacle"]["name_score"], 0.41)


if __name__ == "__main__":
    unittest.main()
