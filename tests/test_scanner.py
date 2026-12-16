import json
import logging
import os
import shutil
import socket
import sys
import tempfile
import threading
import time
import unittest
from unittest.mock import patch
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path

from surebet_scanner.board import QuoteBoard
from surebet_scanner.config import Settings
from surebet_scanner.engine import SurebetEngine
from surebet_scanner.goldbet import GoldbetFileSource, parse_goldbet
from surebet_scanner.goldbet_live import parse_leo
from surebet_scanner.match import EventMatcher
from surebet_scanner.models import OVER, UNDER, CycleResult, Quote
from surebet_scanner.page_filter import LiveFilter
from surebet_scanner import pinnacle as pinnacle_mod
from surebet_scanner.pinnacle import PinnacleApi, PinnacleError, PinnacleSource, RateLimit
from surebet_scanner.scanner import Scanner, matched_goldbet_ids
from surebet_scanner.sink import SurebetSink, attach_match_log, reset_match_log

NOW = datetime(2026, 10, 20, 3, 0, tzinfo=timezone.utc)


def q(**kwargs) -> Quote:
    base = dict(
        book="goldbet",
        sport="Soccer",
        source_event_id="1",
        league="Serie A",
        home="Juventus",
        away="Milan",
        period="FT",
        market="Total",
        line=Decimal("2.5"),
        side=OVER,
        odds=Decimal("2.10"),
        score="1-0",
        received_at=NOW,
    )
    base.update(kwargs)
    return Quote(**base)


class MemorySource:
    def __init__(self, book, provider):
        self.book = book
        self.provider = provider

    def poll(self, board, now):
        status, quotes = self.provider(now)
        if status == "ok":
            stamped = []
            for quote in quotes:
                stamped.append(
                    Quote(**{**quote.__dict__, "received_at": now})
                )
            board.replace_book(self.book, stamped, now)
        elif status == "stale":
            board.exclude_sport(self.book, "Soccer")
        else:
            board.fail_book(self.book)


class ScriptedApi:
    def __init__(self, responses):
        self.responses = list(responses)
        self.calls = 0

    def markets(self, sport_id, *, log=True):
        self.calls += 1
        self.logs = getattr(self, "logs", []) + [log]
        item = self.responses.pop(0)
        if item == "429":
            raise RateLimit()
        if item == "err":
            raise PinnacleError(500)
        return item


def _snapshot(events, sport_id=1):
    return {"type": "snapshot", "stream": "live", "sport_id": sport_id, "events": events}


class _IdleSocket:
    """A socket that raises a timeout for each "timeout" marker and returns the rest."""

    def __init__(self, chunks):
        self.chunks = list(chunks)

    def recv(self, size):
        item = self.chunks.pop(0)
        if item == "timeout":
            raise socket.timeout()
        return item

    def close(self):
        return None


def scanner_with(gold, pinn, clock):
    settings = Settings(alias_path=str(Path("data") / "test-aliases-do-not-write.json"))
    matcher = EventMatcher()
    engine = SurebetEngine(settings)
    sink = SurebetSink()
    # The page has to send a filter before anything is built.
    sink.specs = (LiveFilter(),)
    scan = Scanner(
        settings,
        [MemorySource("goldbet", gold), MemorySource("pinnacle", pinn)],
        matcher,
        engine,
        sink,
        clock=clock,
    )
    return scan


class BoardAndSourceTests(unittest.TestCase):
    def test_stale_drops_immediately_and_failure_keeps_snapshot_until_age(self):
        event = {
            "event_id": 1,
            "home": "Juventus",
            "away": "Milan",
            "is_have_odds": True,
            "periods": {
                "num_0": {
                    "description": "Game",
                    "totals": {"2.5": {"points": 2.5, "over": 1.9, "under": 1.9}},
                }
            },
            "state": {"home": {"score": 1}, "away": {"score": 0}},
        }
        api = ScriptedApi([{"hidden": "stale", "events": [], "stale": True}])
        source = PinnacleSource(api, sports=("Soccer",), rps=20)
        board = QuoteBoard()
        source.handle(_snapshot([event]), board, NOW)
        self.assertTrue(board.active(NOW, timedelta(seconds=8)))
        source.backfill(board, NOW + timedelta(seconds=3))
        snap = board._snaps[("pinnacle", "Soccer")]
        self.assertTrue(snap.excluded)
        self.assertEqual(snap.status, "stale")
        self.assertEqual(snap.last_success, NOW)
        self.assertEqual(board.active(NOW + timedelta(seconds=4), timedelta(seconds=8)), [])

        api2 = ScriptedApi(
            [
                {
                    "events": [
                        {
                            "event_id": 1,
                            "home": "Juventus",
                            "away": "Milan",
                            "is_have_odds": True,
                            "periods": {
                                "num_0": {
                                    "description": "Game",
                                    "money_line": {"home": 1.9, "away": 1.9},
                                }
                            },
                            "state": {"home": {"score": 1}, "away": {"score": 0}},
                        }
                    ]
                },
                "err",
            ]
        )
        source2 = PinnacleSource(api2, sports=("Soccer",), rps=20)
        board2 = QuoteBoard()
        source2.backfill(board2, NOW)
        source2.backfill(board2, NOW + timedelta(seconds=3))
        self.assertEqual(board2._snaps[("pinnacle", "Soccer")].status, "failed")
        self.assertTrue(board2.active(NOW + timedelta(seconds=3), timedelta(seconds=8)))
        self.assertEqual(board2.active(NOW + timedelta(seconds=9), timedelta(seconds=8)), [])

    def test_backfill_uses_one_live_request_per_sport_and_poll_does_not(self):
        api = ScriptedApi(["429"])
        source = PinnacleSource(api, sports=("Soccer",), rps=20)
        board = QuoteBoard()
        source.backfill(board, NOW)
        self.assertEqual(api.calls, 1)
        self.assertEqual(api.logs, [True])
        self.assertEqual(board._snaps[("pinnacle", "Soccer")].status, "failed")
        source.poll(board, NOW + timedelta(seconds=1))
        self.assertEqual(api.calls, 1)

        seen = []

        def transport(url, headers):
            seen.append((url, headers["x-portal-apikey"]))
            return 200, {"events": [], "stale": False}

        live = PinnacleApi("https://pinnapi.com", "secret", transport)
        paced = PinnacleSource(live, sports=("Soccer", "Tennis", "Basketball"), rps=20)
        board = QuoteBoard()
        paced.poll(board, NOW)
        self.assertEqual(seen, [])
        paced.backfill(board, NOW)
        self.assertEqual([url.split("sport_id=")[1][:1] for url, _ in seen], ["1", "2", "3"])
        for url, key in seen:
            self.assertNotIn("since=", url)
            self.assertNotIn("secret", url)
            self.assertIn("event_type=live", url)
            self.assertIn("when_stale=hide", url)
            self.assertEqual(key, "secret")

    def test_refresh_restamps_quotes_the_websocket_did_not_change(self):
        event = {
            "event_id": 1,
            "home": "Juventus",
            "away": "Milan",
            "is_have_odds": True,
            "periods": {
                "num_0": {
                    "description": "Game",
                    "money_line": {"home": 1.9, "away": 2.0},
                }
            },
            "state": {"home": {"score": 1}, "away": {"score": 0}},
        }
        api = ScriptedApi([{"events": [event]}])
        source = PinnacleSource(api, sports=("Soccer",), rps=20, refresh_interval=2.0)
        board = QuoteBoard()
        source.handle(_snapshot([event]), board, NOW)
        self.assertEqual(len(board.active(NOW, timedelta(seconds=8))), 2)
        source.refresh(board, NOW + timedelta(seconds=6))
        self.assertEqual(api.calls, 1)
        self.assertEqual(api.logs, [False])
        quotes = board.active(NOW + timedelta(seconds=12), timedelta(seconds=8))
        self.assertEqual(len(quotes), 2)
        self.assertEqual({quote.received_at for quote in quotes}, {NOW + timedelta(seconds=6)})

    def test_refresh_keeps_events_the_rest_snapshot_no_longer_lists(self):
        first = {
            "event_id": 1,
            "home": "Juventus",
            "away": "Milan",
            "is_have_odds": True,
            "periods": {"num_0": {"description": "Game", "money_line": {"home": 1.9, "away": 2.0}}},
            "state": {"home": {"score": 1}, "away": {"score": 0}},
        }
        second = {
            "event_id": 2,
            "home": "Roma",
            "away": "Lazio",
            "is_have_odds": True,
            "periods": {"num_0": {"description": "Game", "money_line": {"home": 1.7, "away": 2.2}}},
            "state": {"home": {"score": 0}, "away": {"score": 0}},
        }
        api = ScriptedApi([{"events": [first]}])
        source = PinnacleSource(api, sports=("Soccer",), rps=20, refresh_interval=2.0)
        board = QuoteBoard()
        source.handle(_snapshot([first, second]), board, NOW)
        source.refresh(board, NOW + timedelta(seconds=3))
        quotes = board.active(NOW + timedelta(seconds=3), timedelta(seconds=8))
        self.assertEqual({quote.source_event_id for quote in quotes}, {"1", "2"})
        self.assertEqual(len(quotes), 4)

    def test_refresh_keeps_a_price_the_websocket_pushed_during_the_request(self):
        event = {
            "event_id": 1,
            "home": "Juventus",
            "away": "Milan",
            "is_have_odds": True,
            "periods": {"num_0": {"description": "Game", "money_line": {"home": 1.9, "away": 2.0}}},
            "state": {"home": {"score": 1}, "away": {"score": 0}},
        }
        pushed = {
            "type": "live",
            "sport_id": 1,
            "op": "upd",
            "rec": {
                "event_id": 1,
                "periods": {"num_0": {"description": "Game", "money_line": {"home": 2.5}}},
            },
        }
        api = ScriptedApi([{"events": [event]}])
        source = PinnacleSource(api, sports=("Soccer",), rps=20, refresh_interval=2.0)
        board = QuoteBoard()
        source.handle(_snapshot([event]), board, NOW)
        source.handle(pushed, board, NOW + timedelta(seconds=7))
        source.refresh(board, NOW + timedelta(seconds=6))
        quotes = board.active(NOW + timedelta(seconds=7), timedelta(seconds=8))
        home = next(quote for quote in quotes if quote.side == "Home")
        self.assertEqual(home.odds, Decimal("2.500"))
        self.assertEqual(home.received_at, NOW + timedelta(seconds=7))
        away = next(quote for quote in quotes if quote.side == "Away")
        self.assertEqual(away.odds, Decimal("2.000"))
        self.assertEqual(away.received_at, NOW + timedelta(seconds=7))

    def test_refresh_failure_keeps_the_sport_healthy(self):
        event = {
            "event_id": 1,
            "home": "Juventus",
            "away": "Milan",
            "is_have_odds": True,
            "periods": {"num_0": {"description": "Game", "money_line": {"home": 1.9, "away": 2.0}}},
            "state": {"home": {"score": 1}, "away": {"score": 0}},
        }
        api = ScriptedApi(["429"])
        source = PinnacleSource(api, sports=("Soccer",), rps=20, refresh_interval=2.0)
        board = QuoteBoard()
        source.handle(_snapshot([event]), board, NOW)
        source.refresh(board, NOW + timedelta(seconds=2))
        self.assertEqual(api.calls, 1)
        self.assertEqual(board._snaps[("pinnacle", "Soccer")].status, "ok")
        self.assertTrue(board.active(NOW + timedelta(seconds=2), timedelta(seconds=8)))

    def test_refresh_drops_a_quote_it_did_not_restamp_for_long(self):
        event = {
            "event_id": 1,
            "home": "Juventus",
            "away": "Milan",
            "is_have_odds": True,
            "periods": {"num_0": {"description": "Game", "money_line": {"home": 1.9, "away": 2.0}}},
            "state": {"home": {"score": 1}, "away": {"score": 0}},
        }
        api = ScriptedApi([{"events": []}])
        source = PinnacleSource(api, sports=("Soccer",), rps=20, refresh_interval=2.0)
        board = QuoteBoard()
        source.handle(_snapshot([event]), board, NOW)
        source.refresh(board, NOW + timedelta(seconds=31))
        self.assertEqual(board._snaps[("pinnacle", "Soccer")].quotes, [])

    def test_refresh_is_off_when_the_interval_is_zero(self):
        api = ScriptedApi([])
        source = PinnacleSource(api, sports=("Soccer",), rps=20, refresh_interval=0)
        source.refresh(QuoteBoard(), NOW)
        self.assertEqual(api.calls, 0)

    def test_refresh_skips_a_stale_feed(self):
        api = ScriptedApi([])
        source = PinnacleSource(api, sports=("Soccer",), rps=20, refresh_interval=2.0)
        board = QuoteBoard()
        source.handle({"type": "status", "feed": "live", "stale": True}, board, NOW)
        source.refresh(board, NOW)
        self.assertEqual(api.calls, 0)

    def test_refresh_loop_calls_refresh_until_stopped(self):
        source = PinnacleSource(ScriptedApi([]), sports=("Soccer",), rps=20, refresh_interval=2.0)
        calls = []

        def refresh(board, now):
            calls.append(now)
            source.feed._stop.set()

        source.refresh = refresh
        source.feed._refresh_loop(QuoteBoard(), 0.0)
        self.assertEqual(len(calls), 1)

    def test_refresh_reads_every_sport_without_the_raw_log(self):
        api = ScriptedApi([{"events": []}, {"events": []}, {"events": []}])
        source = PinnacleSource(
            api, sports=("Soccer", "Tennis", "Basketball"), rps=20, refresh_interval=1.0
        )
        source.refresh(QuoteBoard(), NOW)
        self.assertEqual(api.calls, 3)
        self.assertEqual(api.logs, [False, False, False])
        source.stop()

    def test_refresh_backs_off_after_a_rate_limit(self):
        event = {
            "event_id": 1,
            "home": "Juventus",
            "away": "Milan",
            "is_have_odds": True,
            "periods": {"num_0": {"description": "Game", "money_line": {"home": 1.9, "away": 2.0}}},
            "state": {"home": {"score": 1}, "away": {"score": 0}},
        }
        api = ScriptedApi(["429", {"events": [event]}])
        source = PinnacleSource(api, sports=("Soccer",), rps=20, refresh_interval=1.0)
        board = QuoteBoard()
        source.handle(_snapshot([event]), board, NOW)
        source.refresh(board, NOW)
        self.assertEqual(api.calls, 1)
        self.assertEqual(source._blocked_until, NOW + timedelta(seconds=10))
        source.refresh(board, NOW + timedelta(seconds=9))
        self.assertEqual(api.calls, 1)
        source.refresh(board, NOW + timedelta(seconds=11))
        self.assertEqual(api.calls, 2)
        self.assertTrue(board.active(NOW + timedelta(seconds=11), timedelta(seconds=12)))

    def test_a_quiet_feed_reconnects_after_the_idle_limit(self):
        conn = pinnacle_mod._FeedConn(_IdleSocket(["timeout"]))
        conn.last_frame_at = time.monotonic() - pinnacle_mod.FEED_IDLE_LIMIT - 1
        self.assertIsNone(pinnacle_mod._take(conn, 2))

    def test_a_short_quiet_spell_keeps_waiting(self):
        conn = pinnacle_mod._FeedConn(_IdleSocket(["timeout", b"\x81\x05"]))
        self.assertEqual(pinnacle_mod._take(conn, 2), b"\x81\x05")

    def test_poll_does_not_rotate_markets(self):
        api = ScriptedApi([{"events": [], "stale": False}] * 5)
        source = PinnacleSource(api, sports=("Soccer",), rps=100)
        self.assertEqual(source.target_rps, 30)
        board = QuoteBoard()
        source.poll(board, NOW)
        source.poll(board, NOW + timedelta(seconds=1))
        self.assertEqual(api.calls, 0)

    def test_subscribe_and_pong(self):
        source = PinnacleSource(ScriptedApi([]), sports=("Soccer", "Basketball", "Tennis"))
        message = source.subscribe_message()
        self.assertEqual(message["type"], "subscribe")
        self.assertEqual(message["streams"], ["live"])
        self.assertEqual(message["sport_ids"], [1, 2, 3])
        self.assertIs(message["status"], True)
        self.assertEqual(source.handle({"type": "ping", "ts": 1}, QuoteBoard(), NOW), "pong")

    def test_drop_patches_existing_price_only(self):
        api = ScriptedApi(
            [
                {
                    "events": [
                        {
                            "event_id": 7,
                            "home": "Juventus",
                            "away": "Milan",
                            "is_have_odds": True,
                            "periods": {
                                "num_0": {
                                    "number": 0,
                                    "description": "Game",
                                    "money_line": {"home": 1.9, "away": 2.0},
                                    "spreads": {
                                        "-0.5": {"hdp": -0.5, "home": 1.8, "away": 2.0},
                                        "0.5": {"hdp": 0.5, "home": 2.1, "away": 1.7},
                                    },
                                }
                            },
                            "state": {"home": {"score": 1}, "away": {"score": 0}},
                        }
                    ]
                }
            ]
        )
        source = PinnacleSource(api, sports=("Soccer",), rps=20)
        board = QuoteBoard()
        source.handle(_snapshot(api.responses[0]["events"]), board, NOW)
        later = NOW + timedelta(seconds=1)
        source.handle(
            {
                "type": "live",
                "sport_id": 1,
                "op": "upd",
                "rec": {"event_id": 7, "periods": {"num_0": {"money_line": {"home": 1.7}}}},
            },
            board,
            later,
        )
        quotes = board._snaps[("pinnacle", "Soccer")].quotes
        home = next(quote for quote in quotes if quote.market == "Moneyline" and quote.side == "Home")
        away = next(quote for quote in quotes if quote.market == "Moneyline" and quote.side == "Away")
        self.assertEqual(home.odds, Decimal("1.700"))
        self.assertEqual(home.received_at, later)
        self.assertEqual(away.odds, Decimal("2.000"))
        self.assertEqual(away.received_at, later)
        before = len(quotes)
        source.handle(
            {"type": "live", "sport_id": 1, "op": "del", "rec": {"id": 999}},
            board,
            later,
        )
        self.assertEqual(len(board._snaps[("pinnacle", "Soccer")].quotes), before)
        source.handle(
            {"type": "live", "sport_id": 1, "op": "upd", "rec": {"event_id": 7, "markets": {"unknown": {"status": "open"}}}},
            board,
            later,
        )
        spreads = [quote for quote in board._snaps[("pinnacle", "Soccer")].quotes if quote.market == "Spread" and quote.side == "Home"]
        self.assertEqual({quote.odds for quote in spreads}, {Decimal("1.800"), Decimal("2.100")})
        source.handle({"type": "live", "sport_id": 1, "op": "del", "rec": {"event_id": 7}}, board, later)
        self.assertEqual(board._snaps[("pinnacle", "Soccer")].quotes, [])

    def test_matchup_snapshot_and_update_keep_full_time_moneyline(self):
        event = {
            "id": 1639330993,
            "type": "matchup",
            "league": {"name": "CONCACAF - Central American Cup"},
            "participants": [
                {"name": "Alianza", "alignment": "home", "state": {"score": 0}},
                {"name": "Marathon", "alignment": "away", "state": {"score": 0}},
            ],
            "periods": [{"period": 0, "status": "open"}],
            "markets": [
                {
                    "type": "moneyline",
                    "period": 0,
                    "status": "open",
                    "key": "s;0;m",
                    "prices": [
                        {"designation": "home", "price": 150},
                        {"designation": "draw", "price": 220},
                        {"designation": "away", "price": 180},
                    ],
                }
            ],
        }
        source = PinnacleSource(ScriptedApi([]), sports=("Soccer",), rps=20)
        board = QuoteBoard()
        source.handle(_snapshot([event]), board, NOW)
        home = next(quote for quote in board._snaps[("pinnacle", "Soccer")].quotes if quote.side == "Home")
        self.assertEqual(home.odds, Decimal("2.500"))
        self.assertEqual(home.score, "0-0")
        updated = {
            **event,
            "participants": [
                {"name": "Alianza", "alignment": "home", "state": {"score": 1}},
                {"name": "Marathon", "alignment": "away", "state": {"score": 0}},
            ],
            "markets": [
                {
                    "type": "moneyline",
                    "period": 0,
                    "status": "open",
                    "prices": [
                        {"designation": "home", "price": 119},
                        {"designation": "draw", "price": 230},
                        {"designation": "away", "price": 210},
                    ],
                }
            ],
        }
        later = NOW + timedelta(seconds=1)
        source.handle(
            {"type": "live", "sport_id": 1, "op": "upd", "rec": updated},
            board,
            later,
        )
        quotes = board._snaps[("pinnacle", "Soccer")].quotes
        home = next(quote for quote in quotes if quote.side == "Home")
        self.assertEqual(home.odds, Decimal("2.190"))
        self.assertEqual(home.score, "1-0")
        self.assertEqual(home.received_at, later)
        self.assertEqual(len(quotes), 3)

    def test_matchup_update_keeps_moneyline_missing_from_the_message(self):
        event = {
            "id": 10,
            "type": "matchup",
            "participants": [
                {"name": "Charles Broom", "alignment": "home", "state": {"setsWon": 0}},
                {"name": "Yaroslav Demin", "alignment": "away", "state": {"setsWon": 0}},
            ],
            "markets": [
                {
                    "type": "moneyline",
                    "period": 0,
                    "status": "open",
                    "key": "s;0;m",
                    "prices": [
                        {"designation": "home", "price": -146},
                        {"designation": "away", "price": 119},
                    ],
                },
                {
                    "type": "moneyline",
                    "period": 1,
                    "status": "open",
                    "key": "s;1;m",
                    "prices": [
                        {"designation": "home", "price": -110},
                        {"designation": "away", "price": -110},
                    ],
                },
            ],
        }
        source = PinnacleSource(ScriptedApi([]), sports=("Tennis",), rps=20)
        board = QuoteBoard()
        source.handle({"type": "snapshot", "stream": "live", "sport_id": 2, "events": [event]}, board, NOW)
        later = NOW + timedelta(seconds=1)
        source.handle(
            {
                "type": "live",
                "sport_id": 2,
                "op": "upd",
                "rec": {
                    "id": 10,
                    "type": "matchup",
                    "participants": event["participants"],
                    "markets": [
                        {
                            "type": "total",
                            "period": 0,
                            "status": "open",
                            "key": "s;0;ou;22.5",
                            "prices": [
                                {"designation": "over", "price": -105, "points": 22.5},
                                {"designation": "under", "price": -115, "points": 22.5},
                            ],
                        }
                    ],
                },
            },
            board,
            later,
        )
        quotes = board._snaps[("pinnacle", "Tennis")].quotes
        periods = {quote.period for quote in quotes if quote.market == "Moneyline"}
        self.assertEqual(periods, {"FT", "Set1"})
        source.handle(
            {
                "type": "live",
                "sport_id": 2,
                "op": "upd",
                "rec": {
                    "id": 10,
                    "type": "matchup",
                    "participants": event["participants"],
                    "markets": [
                        {
                            "type": "moneyline",
                            "period": 0,
                            "status": "open",
                            "key": "s;0;m",
                            "prices": [
                                {"designation": "home", "price": 150},
                                {"designation": "away", "price": -170},
                            ],
                        }
                    ],
                },
            },
            board,
            later,
        )
        fresh = board._snaps[("pinnacle", "Tennis")].quotes
        ft_home = next(quote for quote in fresh if quote.market == "Moneyline" and quote.period == "FT" and quote.side == "Home")
        set_home = next(quote for quote in fresh if quote.market == "Moneyline" and quote.period == "Set1" and quote.side == "Home")
        self.assertEqual(ft_home.odds, Decimal("2.500"))
        self.assertEqual(set_home.odds, Decimal("1.909"))

    def test_sse_stale_excludes_young_quotes_until_recovery_snapshot(self):
        first_events = [
            {
                "event_id": 1,
                "home": "Juventus",
                "away": "Milan",
                "is_have_odds": True,
                "periods": {
                    "num_0": {
                        "number": 0,
                        "description": "Game",
                        "money_line": {"home": 1.9, "away": 1.9},
                    }
                },
                "state": {"home": {"score": 0}, "away": {"score": 0}},
            }
        ]
        recovered = {
            "events": [
                {
                    "event_id": 1,
                    "home": "Juventus",
                    "away": "Milan",
                    "is_have_odds": True,
                    "periods": {
                        "num_0": {
                            "number": 0,
                            "description": "Game",
                            "money_line": {"home": 1.8, "away": 2.0},
                        }
                    },
                    "state": {"home": {"score": 0}, "away": {"score": 0}},
                }
            ]
        }
        api = ScriptedApi([recovered])
        source = PinnacleSource(api, sports=("Soccer",), rps=20)
        board = QuoteBoard()
        source.handle(_snapshot(first_events), board, NOW)
        self.assertTrue(board.active(NOW + timedelta(seconds=1), timedelta(seconds=8)))
        source.handle({"type": "status", "feed": "live", "stale": True}, board, NOW + timedelta(seconds=1))
        self.assertEqual(board.active(NOW + timedelta(seconds=1), timedelta(seconds=8)), [])
        self.assertTrue(source.feed_stale)
        source.poll(board, NOW + timedelta(seconds=1))
        source.backfill(board, NOW + timedelta(seconds=1))
        self.assertEqual(api.calls, 0)
        source.handle({"type": "status", "feed": "live", "stale": False}, board, NOW + timedelta(seconds=1))
        self.assertFalse(source.feed_stale)
        self.assertFalse(board._snaps[("pinnacle", "Soccer")].excluded)
        self.assertEqual(api.calls, 1)
        home = next(quote for quote in board.active(NOW + timedelta(seconds=1), timedelta(seconds=8)) if quote.side == "Home")
        self.assertEqual(home.odds, Decimal("1.800"))

    def test_plan_without_websocket_does_not_reconnect(self):
        source = PinnacleSource(ScriptedApi([]), sports=("Soccer",), rps=20)
        board = QuoteBoard()
        calls = {"n": 0}

        def read(reconnect=False):
            calls["n"] += 1
            source.handle({"type": "error", "error": "plan_lacks_ws"}, board, NOW)

        source.feed._read = read
        source.feed._run()
        self.assertEqual(calls["n"], 1)
        self.assertFalse(source.feed.reconnect)
        self.assertEqual(board._snaps[("pinnacle", "Soccer")].status, "failed")
        source.feed._run()
        self.assertEqual(calls["n"], 1)

    def test_reconnect_backfills_each_sport_once(self):
        api = ScriptedApi([{"events": [], "stale": False}] * 3)
        source = PinnacleSource(api, sports=("Soccer", "Tennis", "Basketball"))
        seen = []

        def read(reconnect=False):
            seen.append(reconnect)
            if not reconnect:
                raise OSError("closed")
            source.backfill(QuoteBoard(), NOW)
            source.feed.reconnect = False

        source.feed._read = read
        source.feed._run()
        self.assertEqual(seen, [False, True])
        self.assertEqual(api.calls, 3)

    def test_goldbet_failure_does_not_blank_or_refresh(self):
        folder = Path(tempfile.mkdtemp())
        path = folder / "snap.json"
        path.write_text(
            json.dumps(
                {
                    "ok": True,
                    "items": [
                        {
                            "opbookmaker": "goldbet-live",
                            "sport": "Soccer",
                            "homeTeam": "Juventus",
                            "awayTeam": "Milan",
                            "period": "FT",
                            "outcome": "1",
                            "odds": 2.1,
                            "raw_id": "10",
                            "extra": {"score": "1-0"},
                        }
                    ],
                }
            ),
            encoding="utf-8",
        )
        source = GoldbetFileSource(path)
        board = QuoteBoard()
        source.poll(board, NOW)
        self.assertEqual(len(board.active(NOW, timedelta(seconds=8))), 1)
        source.poll(board, NOW + timedelta(seconds=9))
        self.assertEqual(board.active(NOW + timedelta(seconds=9), timedelta(seconds=8)), [])

        path.write_text(json.dumps({"ok": False}), encoding="utf-8")
        source.poll(board, NOW + timedelta(seconds=1))
        self.assertEqual(board._snaps[("goldbet", "Soccer")].status, "failed")
        self.assertEqual(len(board.active(NOW + timedelta(seconds=1), timedelta(seconds=8))), 1)
        self.assertEqual(board._snaps[("goldbet", "Soccer")].last_success, NOW)
        shutil.rmtree(folder, ignore_errors=True)


class ConfigTests(unittest.TestCase):
    def test_scale_rps_is_capped_at_thirty(self):
        previous = os.environ.get("SUREBET_PINNACLE_RPS")
        os.environ["SUREBET_PINNACLE_RPS"] = "100"
        try:
            self.assertEqual(Settings.from_env().pinnacle_rps, 30)
            self.assertEqual(Settings.from_env().loop_interval, 0.05)
        finally:
            if previous is None:
                os.environ.pop("SUREBET_PINNACLE_RPS", None)
            else:
                os.environ["SUREBET_PINNACLE_RPS"] = previous

    def test_goldbet_interval_is_clamped(self):
        previous = os.environ.get("SUREBET_GOLDBET_INTERVAL")
        os.environ["SUREBET_GOLDBET_INTERVAL"] = "90"
        try:
            self.assertEqual(Settings.from_env().goldbet_interval, 30)
        finally:
            if previous is None:
                os.environ.pop("SUREBET_GOLDBET_INTERVAL", None)
            else:
                os.environ["SUREBET_GOLDBET_INTERVAL"] = previous

    def test_pinnacle_refresh_is_clamped_and_off_at_zero(self):
        previous = os.environ.get("SUREBET_PINNACLE_REFRESH")
        os.environ["SUREBET_PINNACLE_REFRESH"] = "90"
        try:
            self.assertEqual(Settings.from_env().pinnacle_refresh, 60)
            os.environ["SUREBET_PINNACLE_REFRESH"] = "0"
            self.assertEqual(Settings.from_env().pinnacle_refresh, 0)
        finally:
            if previous is None:
                os.environ.pop("SUREBET_PINNACLE_REFRESH", None)
            else:
                os.environ["SUREBET_PINNACLE_REFRESH"] = previous

    def test_pinnacle_refresh_defaults_to_one_second(self):
        previous = os.environ.pop("SUREBET_PINNACLE_REFRESH", None)
        try:
            self.assertEqual(Settings.from_env().pinnacle_refresh, 1.0)
        finally:
            if previous is not None:
                os.environ["SUREBET_PINNACLE_REFRESH"] = previous

    def test_matched_goldbet_ids_reach_the_live_source(self):
        class Source:
            book = "goldbet"

            def __init__(self):
                self.ids = None

            def poll(self, board, now):
                return None

            def set_matched_ids(self, ids):
                self.ids = set(ids)

        source = Source()
        scanner = Scanner(Settings(alias_path="data/aliases.json"), [source], EventMatcher(), SurebetEngine(Settings()), SurebetSink())
        scanner.run_once()
        self.assertEqual(source.ids, set())
        self.assertEqual(matched_goldbet_ids([]), set())

    def test_cycle_logs_quarter_moneyline_when_the_live_quotes_change(self):
        def gold(_now):
            return "ok", [
                q(
                    sport="Basketball",
                    home="Lakers",
                    away="Celtics",
                    score="20-18",
                    period="Q1",
                    market="Moneyline",
                    side="Home",
                    odds=Decimal("2.30"),
                ),
                q(
                    sport="Basketball",
                    home="Lakers",
                    away="Celtics",
                    score="20-18",
                    period="Q1",
                    market="Moneyline",
                    side="Away",
                    odds=Decimal("1.70"),
                ),
            ]

        def pinn(_now):
            return "ok", [
                q(
                    book="pinnacle",
                    source_event_id="40",
                    sport="Basketball",
                    home="Lakers",
                    away="Celtics",
                    score="20-18",
                    period="Q1",
                    market="Moneyline",
                    side="Home",
                    odds=Decimal("1.80"),
                ),
                q(
                    book="pinnacle",
                    source_event_id="40",
                    sport="Basketball",
                    home="Lakers",
                    away="Celtics",
                    score="20-18",
                    period="Q1",
                    market="Moneyline",
                    side="Away",
                    odds=Decimal("2.20"),
                ),
            ]

        scan = scanner_with(gold, pinn, lambda: NOW)
        with self.assertLogs("surebet", level="INFO") as first:
            scan.run_once()
        text = "\n".join(first.output)
        self.assertLess(text.index("step=goldbet-parse"), text.index("step=pinnacle-parse"))
        self.assertLess(text.index("step=pinnacle-parse"), text.index("step=match "))
        self.assertNotIn("step=compare", text)
        self.assertNotIn("step=open", text)
        with self.assertLogs("surebet", level="INFO") as second:
            scan.run_once()
        repeated = "\n".join(second.output)
        self.assertNotIn("step=goldbet-parse", repeated)
        self.assertNotIn("step=pinnacle-parse", repeated)
        self.assertNotIn("step=compare", repeated)
        self.assertNotIn("step=open", repeated)


class LoopTests(unittest.TestCase):
    def test_a_scanner_without_a_filter_still_opens_a_surebet(self):
        def gold(_now):
            return "ok", [q(side="Over", odds=Decimal("2.10"))]

        def pinn(_now):
            # Same-side Over must exist so goldbet can prove it beats Pinnacle.
            return "ok", [
                q(book="pinnacle", source_event_id="9", side="Over", odds=Decimal("1.90")),
                q(book="pinnacle", source_event_id="9", side="Under", odds=Decimal("2.10")),
            ]

        scan = scanner_with(gold, pinn, lambda: NOW)
        scan.sink.specs = ()
        result = scan.run_once()
        self.assertEqual(len(result.opened), 1)
        self.assertEqual(len(scan.sink.surebets), 1)

    def test_surebet_opens_and_closes(self):
        phase = {"n": 0}
        clock = {"now": NOW}

        def gold(_now):
            if phase["n"] >= 2:
                return "ok", []
            return "ok", [
                q(side="Over", odds=Decimal("2.10")),
            ]

        def pinn(_now):
            under = Decimal("1.80") if phase["n"] == 1 else Decimal("2.10")
            return "ok", [
                q(book="pinnacle", source_event_id="9", side="Over", odds=Decimal("1.90")),
                q(book="pinnacle", source_event_id="9", side="Under", odds=under),
            ]

        scan = scanner_with(gold, pinn, lambda: clock["now"])
        with self.assertLogs("surebet", level=logging.INFO) as logs:
            opened = scan.run_once()
        self.assertEqual(len(opened.opened), 1)
        text = "\n".join(logs.output)
        self.assertIn("linked Soccer=1", text)
        self.assertIn("last_success", text)

        phase["n"] = 1
        clock["now"] = NOW + timedelta(seconds=1)
        closed = scan.run_once()
        self.assertEqual(closed.opened, ())
        self.assertEqual(len(closed.closed), 1)

        phase["n"] = 0
        clock["now"] = NOW + timedelta(seconds=2)
        scan.run_once()
        phase["n"] = 2
        clock["now"] = NOW + timedelta(seconds=3)
        gone = scan.run_once()
        self.assertEqual(gone.opened, ())
        self.assertEqual(len(gone.closed), 1)

    def test_stale_book_closes_surebet_while_quotes_are_young(self):
        phase = {"stale": False}

        def gold(_now):
            return "ok", [
                q(side="Over", odds=Decimal("2.10")),
            ]

        def pinn(_now):
            if phase["stale"]:
                return "stale", []
            return "ok", [
                q(book="pinnacle", source_event_id="9", side="Over", odds=Decimal("1.90")),
                q(book="pinnacle", source_event_id="9", side="Under", odds=Decimal("2.10")),
            ]

        scan = scanner_with(gold, pinn, lambda: NOW)
        self.assertEqual(len(scan.run_once().opened), 1)
        phase["stale"] = True
        result = scan.run_once()
        self.assertEqual(result.opened, ())
        self.assertEqual(len(result.closed), 1)

    def test_match_results_are_logged_once(self):
        matcher = EventMatcher()
        linked = matcher.match(
            [
                q(market="Moneyline", line=None, side="Home"),
                q(book="pinnacle", market="Moneyline", line=None, source_event_id="9", side="Away"),
            ]
        )
        sink = SurebetSink()
        empty = CycleResult((), (), 0)
        with self.assertLogs("surebet", level=logging.INFO) as logs:
            sink.publish(empty, QuoteBoard(), linked, matcher.pending)
        text = "\n".join(logs.output)
        self.assertIn("| Soccer | Juventus vs Milan | Juventus vs Milan", text)
        with self.assertLogs("surebet", level=logging.INFO) as again:
            sink.publish(empty, QuoteBoard(), linked, matcher.pending)
        self.assertNotIn("| Soccer | Juventus vs Milan | Juventus vs Milan", "\n".join(again.output))
        with self.assertLogs("surebet", level=logging.INFO) as gone:
            sink.publish(empty, QuoteBoard(), [], [])
        self.assertIn("match removed Soccer|goldbet:1|pinnacle:9", "\n".join(gone.output))

        review = EventMatcher()
        waiting = review.match(
            [
                q(home="New York Yankees", away="New York Mets"),
                q(book="pinnacle", source_event_id="9", home="New York Islanders", away="New York Rangers"),
            ]
        )
        self.assertEqual(waiting, [])
        with self.assertLogs("surebet", level=logging.INFO) as held:
            SurebetSink().publish(empty, QuoteBoard(), waiting, review.pending)
        held_text = "\n".join(held.output)
        self.assertIn("match pending Soccer", held_text)
        self.assertIn("Islanders", held_text)

    def test_matched_prices_log_the_surebet_percent(self):
        matcher = EventMatcher()
        linked = matcher.match(
            [
                q(side="Over", odds=Decimal("1.50"), score="1-0"),
                q(book="pinnacle", source_event_id="9", side="Under", odds=Decimal("2.20"), score="1-0"),
            ]
        )
        self.assertEqual(len(linked), 1)
        sink = SurebetSink()
        board = QuoteBoard()
        first = SurebetEngine(Settings()).update(linked, NOW)
        self.assertEqual(first.opened, ())
        self.assertEqual(len(first.compares), 1)
        self.assertLess(first.compares[0].profit, 0)
        with self.assertLogs("surebet", level=logging.INFO) as logs:
            sink.publish(first, board, linked, [])
        text = "\n".join(logs.output)
        self.assertIn("compare Soccer Juventus vs Milan FT Total", text)
        self.assertIn("goldbet Over 1.50", text)
        self.assertIn("pinnacle Under 2.20", text)
        self.assertIn("%", text)
        with self.assertLogs("surebet", level=logging.INFO) as again:
            sink.publish(first, board, linked, [])
        self.assertNotIn("compare Soccer", "\n".join(again.output))
        moved = matcher.match(
            [
                q(side="Over", odds=Decimal("1.50"), score="1-0"),
                q(book="pinnacle", source_event_id="9", side="Under", odds=Decimal("4.50"), score="1-0"),
            ]
        )
        second = SurebetEngine(Settings()).update(moved, NOW)
        with self.assertLogs("surebet", level=logging.INFO) as changed:
            sink.publish(second, board, moved, [])
        changed_text = "\n".join(changed.output)
        self.assertIn("pinnacle Under 4.50", changed_text)
        self.assertIn("%", changed_text)
        self.assertGreater(second.compares[0].profit, 0)

    def test_match_lines_are_written_to_the_match_log(self):
        folder = Path(tempfile.mkdtemp())
        path = folder / "match.log"
        reset_match_log()
        attach_match_log(path)
        try:
            matcher = EventMatcher()
            linked = matcher.match(
                [
                    q(market="Moneyline", line=None, side="Home"),
                    q(book="pinnacle", market="Moneyline", line=None, source_event_id="9", side="Away"),
                ]
            )
            sink = SurebetSink()
            empty = CycleResult((), (), 0)
            match_logger = logging.getLogger("surebet")
            previous_level = match_logger.level
            match_logger.setLevel(logging.INFO)
            try:
                sink.publish(empty, QuoteBoard(), linked, matcher.pending)
                sink.publish(empty, QuoteBoard(), linked, matcher.pending)
                text = path.read_text(encoding="utf-8")
                self.assertEqual(text.count("| Soccer | Juventus vs Milan | Juventus vs Milan"), 1)
                self.assertNotIn("cycle linked", text)
                sink.publish(empty, QuoteBoard(), [], [])
                text = path.read_text(encoding="utf-8")
                self.assertNotIn("match removed", text)
                self.assertNotIn("compare", text)
            finally:
                match_logger.setLevel(previous_level)
        finally:
            reset_match_log()
            shutil.rmtree(folder, ignore_errors=True)


class RawLogTests(unittest.TestCase):
    def test_raw_log_keeps_body_and_omits_the_key(self):
        folder = Path(tempfile.mkdtemp())
        previous = pinnacle_mod.RAW_LOG_PATH
        pinnacle_mod._reset_raw_logger()
        pinnacle_mod.RAW_LOG_PATH = folder / "pinnacle.log"
        try:
            pinnacle_mod.log_raw(
                "markets",
                {"events": [{"home": "Juventus"}]},
                url="https://pinnapi.com/kit/v1/markets?sport_id=1",
                status=200,
            )
            self.assertTrue(pinnacle_mod.flush_raw_log())
            text = pinnacle_mod.RAW_LOG_PATH.read_text(encoding="utf-8")
            self.assertIn("Juventus", text)
            self.assertIn("sport_id=1", text)
            self.assertNotIn("x-portal-apikey", text)
        finally:
            pinnacle_mod._reset_raw_logger()
            pinnacle_mod.RAW_LOG_PATH = previous
            shutil.rmtree(folder, ignore_errors=True)

    def test_raw_log_returns_while_the_writer_is_blocked_and_drops_when_full(self):
        folder = Path(tempfile.mkdtemp())
        previous = pinnacle_mod.RAW_LOG_PATH
        pinnacle_mod._reset_raw_logger()
        pinnacle_mod.RAW_LOG_PATH = folder / "pinnacle.log"
        release = threading.Event()
        blocked = threading.Event()
        try:
            pinnacle_mod._ensure_raw_thread()
            logger = pinnacle_mod._raw_file_logger()

            def slow(message):
                blocked.set()
                release.wait(2)

            logger.info = slow
            pinnacle_mod.log_raw("ws", {"n": 0})
            self.assertTrue(blocked.wait(1))
            started = time.monotonic()
            pinnacle_mod.log_raw("ws", {"n": 1})
            self.assertLess(time.monotonic() - started, 0.2)
            for number in range(pinnacle_mod._RAW_QUEUE_MAX + 8):
                pinnacle_mod.log_raw("ws", {"n": number})
            self.assertGreater(pinnacle_mod._raw_dropped, 0)
        finally:
            release.set()
            pinnacle_mod._reset_raw_logger()
            pinnacle_mod.RAW_LOG_PATH = previous
            shutil.rmtree(folder, ignore_errors=True)


class IncrementalUpdateTests(unittest.TestCase):
    def test_live_update_parses_only_the_changed_event(self):
        first = {
            "event_id": 7,
            "home": "Juventus",
            "away": "Milan",
            "is_have_odds": True,
            "periods": {"num_0": {"number": 0, "description": "Game", "money_line": {"home": 1.9, "away": 2.0}}},
        }
        second = {
            "event_id": 8,
            "home": "Roma",
            "away": "Lazio",
            "is_have_odds": True,
            "periods": {"num_0": {"number": 0, "description": "Game", "money_line": {"home": 1.8, "away": 2.1}}},
        }
        sizes = []
        real = pinnacle_mod.parse_pinnacle

        def spy(payload, sport, received_at):
            sizes.append(len(payload.get("events") or []))
            return real(payload, sport, received_at)

        source = PinnacleSource(ScriptedApi([]), sports=("Soccer",), rps=20)
        board = QuoteBoard()
        with patch.object(pinnacle_mod, "parse_pinnacle", spy):
            source.handle(_snapshot([first, second]), board, NOW)
            self.assertEqual(sizes[-1], 2)
            source.handle(
                {
                    "type": "live",
                    "sport_id": 1,
                    "op": "upd",
                    "rec": {"event_id": 7, "periods": {"num_0": {"money_line": {"home": 1.7}}}},
                },
                board,
                NOW + timedelta(seconds=1),
            )
            self.assertEqual(sizes[-1], 1)
        quotes = board._snaps[("pinnacle", "Soccer")].quotes
        home = next(quote for quote in quotes if quote.source_event_id == "7" and quote.side == "Home")
        other = next(quote for quote in quotes if quote.source_event_id == "8" and quote.side == "Home")
        self.assertEqual(home.odds, Decimal("1.700"))
        self.assertEqual(other.odds, Decimal("1.800"))


class _StepHandler(logging.Handler):
    def __init__(self, steps: list[str]) -> None:
        super().__init__()
        self.steps = steps
        self.stream = logging.StreamHandler(sys.stderr)
        self.stream.setFormatter(logging.Formatter("%(message)s"))

    def emit(self, record: logging.LogRecord) -> None:
        self.steps.append(record.getMessage())
        self.stream.emit(record)

    def close(self) -> None:
        self.stream.close()
        super().close()


def _pipeline_quote(step: str, quote) -> str:
    return (
        f"step={step} quote {quote.book} {quote.home}/{quote.away} "
        f"{quote.period} {quote.market} {quote.side} {quote.odds} score={quote.score}"
    )


class QuarterMoneylinePipelineTests(unittest.TestCase):
    def test_raw_feeds_match_only_the_same_quarter(self):
        goldbet_raw = {
            "leo": [
                {
                    "enm": "Lakers - Celtics",
                    "snm": "basket",
                    "sid": "2",
                    "eid": "30",
                    "tdsc": "NBA",
                    "hs": 20,
                    "as": 18,
                    "mktWbG": {
                        "q1": {
                            "mn": "Testa A Testa 1° Quarto",
                            "ms": {
                                "0": {
                                    "sl": 0,
                                    "asl": [
                                        {"sn": "1", "ov": 2.30, "ms": 1},
                                        {"sn": "2", "ov": 1.70, "ms": 1},
                                    ],
                                }
                            },
                        },
                        "q2": {
                            "mn": "Testa A Testa 2° Quarto",
                            "ms": {
                                "0": {
                                    "sl": 0,
                                    "asl": [
                                        {"sn": "1", "ov": 1.90, "ms": 1},
                                        {"sn": "2", "ov": 1.70, "ms": 1},
                                    ],
                                }
                            },
                        },
                        "q3": {
                            "mn": "1X2 - 3° Quarto",
                            "ms": {
                                "0": {
                                    "sl": 0,
                                    "asl": [
                                        {"sn": "1", "ov": 2.10, "ms": 1},
                                        {"sn": "X", "ov": 6.00, "ms": 1},
                                        {"sn": "2", "ov": 2.20, "ms": 1},
                                    ],
                                }
                            },
                        },
                    },
                }
            ]
        }
        pinnacle_raw = {
            "events": [
                {
                    "id": 40,
                    "type": "matchup",
                    "league": {"name": "NBA"},
                    "participants": [
                        {"name": "Lakers", "alignment": "home", "state": {"score": 20}},
                        {"name": "Celtics", "alignment": "away", "state": {"score": 18}},
                    ],
                    "markets": [
                        {
                            "type": "moneyline",
                            "period": 3,
                            "status": "open",
                            "key": "s;3;m",
                            "prices": [
                                {"designation": "home", "price": -140},
                                {"designation": "away", "price": 130},
                            ],
                        },
                        {
                            "type": "moneyline",
                            "period": 4,
                            "status": "open",
                            "key": "s;4;m",
                            "prices": [
                                {"designation": "home", "price": -120},
                                {"designation": "away", "price": 110},
                            ],
                        },
                        {
                            "type": "moneyline",
                            "period": 5,
                            "status": "open",
                            "key": "s;5;m",
                            "prices": [
                                {"designation": "home", "price": -105},
                                {"designation": "draw", "price": 220},
                                {"designation": "away", "price": -105},
                            ],
                        },
                    ],
                },
                {
                    "id": 99,
                    "type": "matchup",
                    "league": {"name": "NBA"},
                    "participants": [
                        {"name": "Heat", "alignment": "home", "state": {"score": 10}},
                        {"name": "Bulls", "alignment": "away", "state": {"score": 12}},
                    ],
                    "markets": [
                        {
                            "type": "moneyline",
                            "period": 3,
                            "status": "open",
                            "key": "s;3;m",
                            "prices": [
                                {"designation": "home", "price": -110},
                                {"designation": "away", "price": -110},
                            ],
                        }
                    ],
                },
            ]
        }
        log = logging.getLogger("surebet.quarter")
        steps: list[str] = []
        handler = _StepHandler(steps)
        log.addHandler(handler)
        log.setLevel(logging.INFO)
        previous_propagate = log.propagate
        log.propagate = False
        try:
            goldbet_event = parse_leo(goldbet_raw).events[0]
            goldbet = parse_goldbet({"ok": True, "items": goldbet_event.list_items}, NOW)
            log.info("step=goldbet-parse event=%s quotes=%s", goldbet_event.event_id, len(goldbet.quotes))
            for quote in goldbet.quotes:
                log.info(_pipeline_quote("goldbet-parse", quote))
            log.info("step=goldbet-parse dropped three-way Q3")

            pinnacle = pinnacle_mod.parse_pinnacle(pinnacle_raw, "Basketball", NOW)
            log.info("step=pinnacle-parse quotes=%s", len(pinnacle.quotes))
            for quote in pinnacle.quotes:
                log.info(_pipeline_quote("pinnacle-parse", quote))
            log.info("step=pinnacle-parse dropped period 5 draw moneyline")

            matched = EventMatcher().match(goldbet.quotes + pinnacle.quotes)
            log.info("step=match events=%s", len(matched))
            for event in matched:
                log.info(
                    "step=match %s %s/%s scores=%s quotes=%s",
                    event.id,
                    event.home,
                    event.away,
                    event.scores,
                    len(event.quotes),
                )
                for quote in event.quotes:
                    log.info(_pipeline_quote("match", quote))

            result = SurebetEngine(Settings()).update(matched, NOW)
            log.info("step=compare compared=%s opened=%s", result.compared, len(result.opened))
            for row in result.compares:
                books = ",".join(f"{leg.book} {leg.side} {leg.odds}" for leg in row.legs)
                log.info("step=compare %s %s profit=%s legs=%s", row.period, row.market, row.profit, books)
            for row in result.opened:
                log.info("step=open %s %s profit=%s", row.period, row.market, row.profit)
        finally:
            log.removeHandler(handler)
            log.propagate = previous_propagate
            handler.close()

        text = "\n".join(steps)
        self.assertLess(text.index("step=goldbet-parse"), text.index("step=pinnacle-parse"))
        self.assertLess(text.index("step=pinnacle-parse"), text.index("step=match events="))
        self.assertLess(text.index("step=match events="), text.index("step=compare compared="))
        self.assertIn("step=goldbet-parse dropped three-way Q3", text)
        self.assertIn("step=pinnacle-parse dropped period 5 draw moneyline", text)
        self.assertNotIn("Q3 Moneyline", text)
        self.assertNotIn(" Draw ", text)

        self.assertEqual(len(goldbet.quotes), 4)
        self.assertEqual(
            {(quote.period, quote.side, quote.odds) for quote in goldbet.quotes if quote.period == "Q1"},
            {("Q1", "Home", Decimal("2.300")), ("Q1", "Away", Decimal("1.700"))},
        )
        self.assertEqual(len(pinnacle.quotes), 6)
        q1_pinnacle = [quote for quote in pinnacle.quotes if quote.period == "Q1" and quote.home == "Lakers"]
        self.assertEqual({quote.side: quote.odds for quote in q1_pinnacle}, {"Home": Decimal("1.714"), "Away": Decimal("2.300")})
        self.assertTrue(any(quote.period == "Q2" and quote.home == "Lakers" for quote in pinnacle.quotes))
        self.assertFalse(any(quote.period == "Q3" for quote in pinnacle.quotes))
        self.assertTrue(any(quote.home == "Heat" and quote.period == "Q1" for quote in pinnacle.quotes))

        self.assertEqual(len(matched), 1)
        linked = matched[0]
        self.assertEqual(linked.home, "Lakers")
        self.assertEqual(linked.away, "Celtics")
        self.assertEqual(linked.scores, {"goldbet": "20-18", "pinnacle": "20-18"})
        self.assertTrue(all(quote.home == "Lakers" for quote in linked.quotes))
        self.assertFalse(any(quote.home == "Heat" for quote in linked.quotes))
        self.assertEqual({(quote.period, quote.market) for quote in linked.quotes}, {("Q1", "Moneyline"), ("Q2", "Moneyline")})

        self.assertEqual(result.compared, 0)
        self.assertEqual(result.opened, ())
        self.assertEqual(result.compares, ())


class FunnelLogTests(unittest.TestCase):
    """A sport that brings nothing says which book was silent."""

    def _scanner(self):
        class Stats:
            enabled = False

        class Engine:
            stats = Stats()

        return Scanner(Settings(), [], None, Engine(), None)

    def test_the_funnel_names_both_books(self):
        scanner = self._scanner()
        quotes = [
            q(sport="Soccer", source_event_id="1", home="Juventus", away="Milan"),
            q(sport="Soccer", source_event_id="2", home="Inter", away="Roma"),
            q(sport="Soccer", book="pinnacle", source_event_id="9", home="Juventus", away="Milan"),
        ]
        with self.assertLogs("surebet", level="INFO") as logs:
            scanner._log_match_funnel(quotes, [])
        self.assertTrue(
            any(
                "match funnel sport=Soccer goldbet_events=2 pinnacle_events=1 matched=0" in line
                for line in logs.output
            ),
            logs.output,
        )

    def test_the_funnel_says_it_once(self):
        scanner = self._scanner()
        quotes = [q(sport="Soccer")]
        with self.assertLogs("surebet", level="INFO") as logs:
            scanner._log_match_funnel(quotes, [])
            scanner._log_match_funnel(quotes, [])
        self.assertEqual(sum("match funnel" in line for line in logs.output), 1)

    def test_soccer_cause_names_where_candidates_died(self):
        scanner = self._scanner()

        class Stats:
            enabled = True
            drops = {("Soccer|goldbet:1|pinnacle:2", "FT", "Total"): "missing_side_Under"}
            reasons = {"Soccer|goldbet:1|pinnacle:2|FT|DC-01|": "scan:below_min_profit"}

        scanner.engine.stats = Stats()

        class Row:
            def __init__(self):
                self.event = type("E", (), {"sport": "Soccer"})()
                self.reason = "score_disagree"

        scanner.matcher = type("M", (), {"unmatched": [Row()]})()
        quotes = [
            q(sport="Soccer", source_event_id="1"),
            q(sport="Soccer", book="pinnacle", source_event_id="2"),
        ]
        from surebet_scanner.match import MatchedEvent
        from surebet_scanner.models import CycleResult

        matched = [
            MatchedEvent(
                id="Soccer|goldbet:1|pinnacle:2",
                sport="Soccer",
                league="Serie A",
                home="Juventus",
                away="Milan",
                quotes=quotes,
                scores={"goldbet": "0-0", "pinnacle": "0-0"},
            )
        ]
        result = CycleResult((), (), 0, ())
        with self.assertLogs("surebet", level="INFO") as logs:
            scanner._log_soccer_cause(quotes, matched, matched, matched, result)
        line = next(row for row in logs.output if "soccer cause" in row)
        self.assertIn("matched=1", line)
        self.assertIn("unmatched={'score_disagree': 1}", line)
        self.assertIn("missing_side_Under", line)
        self.assertIn("below_min_profit", line)


class TipGateSettingTests(unittest.TestCase):
    """The reference checks are settings, so a bad value can be walked back."""

    def from_env(self, **env):
        previous = {name: os.environ.get(name) for name in env}
        try:
            for name, value in env.items():
                os.environ[name] = value
            return Settings.from_env()
        finally:
            for name, value in previous.items():
                if value is None:
                    os.environ.pop(name, None)
                else:
                    os.environ[name] = value

    def test_the_gate_settings_are_read_from_the_environment(self):
        settings = self.from_env(
            SUREBET_PINNACLE_LEG_MAX_AGE="5",
            SUREBET_PINNACLE_WS_SILENCE="30",
            SUREBET_PINNACLE_PROTECT="2",
            SUREBET_PINNACLE_CONFIRM="0",
        )
        self.assertEqual(settings.pinnacle_leg_max_age, timedelta(seconds=5))
        self.assertEqual(settings.pinnacle_ws_max_silence, timedelta(seconds=30))
        self.assertEqual(settings.pinnacle_protect, timedelta(seconds=2))
        self.assertFalse(settings.pinnacle_confirm)

    def test_a_gate_duration_is_kept_inside_its_range(self):
        high = self.from_env(SUREBET_PINNACLE_LEG_MAX_AGE="999")
        self.assertEqual(high.pinnacle_leg_max_age, timedelta(seconds=60))
        low = self.from_env(SUREBET_PINNACLE_PROTECT="-5")
        self.assertEqual(low.pinnacle_protect, timedelta(seconds=0))

    def test_a_bad_gate_value_keeps_the_default(self):
        settings = self.from_env(SUREBET_PINNACLE_WS_SILENCE="soon")
        self.assertEqual(settings.pinnacle_ws_max_silence, timedelta(seconds=20))

    def test_the_gate_settings_default_to_the_plan(self):
        settings = self.from_env()
        self.assertTrue(settings.pinnacle_confirm)
        self.assertEqual(settings.pinnacle_leg_max_age, timedelta(seconds=10))
        self.assertEqual(settings.pinnacle_ws_max_silence, timedelta(seconds=20))
        self.assertEqual(settings.pinnacle_protect, timedelta(seconds=3))
        self.assertTrue(settings.watchdog_enabled)
        self.assertEqual(settings.watchdog_dead, timedelta(seconds=120))
        self.assertEqual(settings.watchdog_cooldown, timedelta(seconds=180))

    def test_the_watchdog_is_read_from_the_environment(self):
        off = self.from_env(SUREBET_WATCHDOG="0")
        self.assertFalse(off.watchdog_enabled)
        tuned = self.from_env(SUREBET_WATCHDOG_DEAD="45", SUREBET_WATCHDOG_COOLDOWN="90")
        self.assertEqual(tuned.watchdog_dead, timedelta(seconds=45))
        self.assertEqual(tuned.watchdog_cooldown, timedelta(seconds=90))

    def test_the_middle_gap_is_read_from_the_environment(self):
        self.assertEqual(self.from_env().max_middle_gap, Decimal("1"))
        self.assertEqual(
            self.from_env(SUREBET_MAX_MIDDLE_GAP="1.5").max_middle_gap, Decimal("1")
        )
        self.assertEqual(
            self.from_env(SUREBET_MAX_MIDDLE_GAP="off").max_middle_gap, Decimal("1")
        )
        self.assertEqual(
            self.from_env(SUREBET_MAX_MIDDLE_GAP="-2").max_middle_gap, Decimal("0")
        )
        self.assertEqual(
            self.from_env(SUREBET_MAX_MIDDLE_GAP="soon").max_middle_gap, Decimal("1")
        )
        self.assertEqual(
            self.from_env(SUREBET_MAX_MIDDLE_GAP="0.5").max_middle_gap, Decimal("0.5")
        )

    def test_integer_tips_are_blocked_by_default(self):
        from surebet_scanner.scanner import tip_gate

        self.assertTrue(self.from_env().block_integer_tips)
        self.assertTrue(tip_gate(Settings(), None).block_integer)
        off = tip_gate(self.from_env(SUREBET_BLOCK_INTEGER_TIPS="0"), None)
        self.assertFalse(off.block_integer)

    def test_llm_min_confidence_comes_from_env(self):
        self.assertEqual(self.from_env().llm_min_confidence, 0.75)
        self.assertEqual(
            self.from_env(SUREBET_LLM_MIN_CONFIDENCE="0.9").llm_min_confidence, 0.9
        )
        self.assertEqual(
            self.from_env(SUREBET_LLM_MIN_CONFIDENCE="2").llm_min_confidence, 1.0
        )

    def test_llm_defaults_to_openrouter_and_keeps_openai(self):
        from surebet_scanner.config import OPENAI_CHAT_URL, OPENROUTER_CHAT_URL

        defaulted = self.from_env(
            SUREBET_LLM_PROVIDER="openrouter",
            OPENROUTER_API_KEY="sk-or-test",
            OPENAI_API_KEY="sk-openai-test",
            SUREBET_LLM_MODEL="",
        )
        self.assertEqual(defaulted.llm_provider, "openrouter")
        self.assertEqual(defaulted.llm_key, "sk-or-test")
        self.assertEqual(defaulted.llm_endpoint, OPENROUTER_CHAT_URL)
        self.assertEqual(defaulted.llm_model, "openai/gpt-4o-mini")
        self.assertIn("HTTP-Referer", defaulted.llm_headers or {})

        openai = self.from_env(
            SUREBET_LLM_PROVIDER="openai",
            OPENAI_API_KEY="sk-openai-test",
            OPENROUTER_API_KEY="sk-or-test",
            SUREBET_LLM_MODEL="",
        )
        self.assertEqual(openai.llm_provider, "openai")
        self.assertEqual(openai.llm_key, "sk-openai-test")
        self.assertEqual(openai.llm_endpoint, OPENAI_CHAT_URL)
        self.assertEqual(openai.llm_model, "gpt-4o-mini")
        self.assertIsNone(openai.llm_headers)

    def test_the_switch_leaves_only_the_goldbet_check_on(self):
        from surebet_scanner.scanner import tip_gate

        off = tip_gate(Settings(pinnacle_confirm=False), None)
        self.assertIsNone(off.max_age)
        self.assertIsNone(off.ws_max_silence)
        self.assertEqual(off.goldbet_max_age, timedelta(seconds=8))
        on = tip_gate(Settings(), None)
        self.assertEqual(on.max_age, timedelta(seconds=10))
        self.assertEqual(on.ws_max_silence, 20.0)
        self.assertEqual(on.goldbet_max_age, timedelta(seconds=8))

    def test_goldbet_leg_max_age_comes_from_env(self):
        self.assertEqual(self.from_env().goldbet_leg_max_age, timedelta(seconds=8))
        self.assertEqual(
            self.from_env(SUREBET_GOLDBET_LEG_MAX_AGE="2").goldbet_leg_max_age,
            timedelta(seconds=2),
        )

    def test_score_tolerance_is_per_sport(self):
        settings = self.from_env()
        self.assertEqual(settings.score_tolerance_for("Soccer"), 0)
        self.assertEqual(settings.score_tolerance_for("Basketball"), 2)
        self.assertEqual(settings.score_tolerance_for("Tennis"), 0)
        tuned = self.from_env(
            SUREBET_SCORE_TOLERANCE="3",
            SUREBET_SCORE_TOLERANCE_SOCCER="1",
            SUREBET_SCORE_TOLERANCE_TENNIS="0",
        )
        self.assertEqual(tuned.score_tolerance_for("Soccer"), 1)
        self.assertEqual(tuned.score_tolerance_for("Basketball"), 3)
        self.assertEqual(tuned.score_tolerance_for("Tennis"), 0)
        self.assertEqual(tuned.score_tolerances_map()["Soccer"], 1)


class ForceRecoverTests(unittest.TestCase):
    def test_force_recover_clears_stale_exclude_with_rest(self):
        api = ScriptedApi(
            [
                {
                    "events": [
                        {
                            "event_id": 1,
                            "home": "Juventus",
                            "away": "Milan",
                            "is_have_odds": True,
                            "periods": {
                                "num_0": {
                                    "number": 0,
                                    "description": "Game",
                                    "money_line": {"home": 1.91, "away": 2.01},
                                }
                            },
                            "state": {"home": {"score": 0}, "away": {"score": 0}},
                        }
                    ]
                }
            ]
        )
        source = PinnacleSource(api, sports=("Soccer",), rps=20, refresh_interval=0)
        board = QuoteBoard()
        board.replace_sport("pinnacle", "Soccer", [q(book="pinnacle")], NOW)
        board.exclude_sport("pinnacle", "Soccer")
        source.feed_stale = True
        source._blocked_until = NOW + timedelta(seconds=30)
        kicks = []
        source.feed.kick = lambda: kicks.append(1)
        source.force_recover(board, NOW + timedelta(seconds=1))
        self.assertFalse(source.feed_stale)
        self.assertIsNone(source._blocked_until)
        self.assertFalse(board._snaps[("pinnacle", "Soccer")].excluded)
        self.assertEqual(api.calls, 1)
        self.assertEqual(kicks, [1])
        self.assertTrue(board.active(NOW + timedelta(seconds=1), timedelta(seconds=8)))


class WatchdogTests(unittest.TestCase):
    def scanner(self, sources, **settings):
        base = dict(
            books=("goldbet", "pinnacle"),
            watchdog_enabled=True,
            watchdog_dead=timedelta(seconds=2),
            watchdog_cooldown=timedelta(seconds=1),
            max_leg_age=timedelta(seconds=30),
        )
        base.update(settings)
        return Scanner(
            Settings(**base),
            sources,
            EventMatcher(),
            SurebetEngine(Settings(**base)),
            SurebetSink(),
            clock=lambda: NOW,
        )

    def test_watchdog_recovers_a_book_with_no_quotes(self):
        calls = []

        class DeadGoldbet:
            book = "goldbet"

            def poll(self, board, now):
                return

            def force_recover(self):
                calls.append("goldbet")

        class LivePinnacle:
            book = "pinnacle"

            def poll(self, board, now):
                board.replace_sport(
                    "pinnacle",
                    "Soccer",
                    [q(book="pinnacle", received_at=now)],
                    now,
                )

            def force_recover(self, board, now):
                calls.append("pinnacle")

            def silent_seconds(self, now):
                return None

        scanner = self.scanner([DeadGoldbet(), LivePinnacle()])
        scanner._book_dead_at["goldbet"] = time.monotonic() - 5
        scanner._last_recover_at = 0.0
        scanner.run_once()
        self.assertEqual(calls, ["goldbet"])

    def test_watchdog_respects_cooldown(self):
        calls = []

        class Dead:
            book = "goldbet"

            def poll(self, board, now):
                return

            def force_recover(self):
                calls.append("goldbet")

        class Other:
            book = "pinnacle"

            def poll(self, board, now):
                board.replace_sport(
                    "pinnacle",
                    "Soccer",
                    [q(book="pinnacle", received_at=now)],
                    now,
                )

            def silent_seconds(self, now):
                return None

        scanner = self.scanner([Dead(), Other()])
        scanner._book_dead_at["goldbet"] = time.monotonic() - 5
        scanner._last_recover_at = time.monotonic()
        scanner.run_once()
        self.assertEqual(calls, [])


class SocketSilenceTests(unittest.TestCase):
    def source(self):
        return PinnacleSource(ScriptedApi([]), sports=("Soccer",), rps=20, refresh_interval=0)

    def test_a_socket_that_never_spoke_has_no_silence(self):
        self.assertIsNone(self.source().silent_seconds(NOW))

    def test_the_silence_counts_from_the_last_frame(self):
        source = self.source()
        source.last_message_at = NOW - timedelta(seconds=7)
        self.assertEqual(source.silent_seconds(NOW), 7.0)

    def test_a_handled_frame_resets_the_silence(self):
        source = self.source()
        source.last_message_at = NOW - timedelta(seconds=40)
        source.handle({"type": "heartbeat"}, QuoteBoard(), NOW)
        self.assertEqual(source.silent_seconds(NOW), 0.0)

    def test_the_protected_count_is_taken_once(self):
        source = self.source()
        source._protected = 3
        self.assertEqual(source.take_protected(), 3)
        self.assertEqual(source.take_protected(), 0)

    def test_a_snapshot_inside_the_window_keeps_the_pushed_price(self):
        source = PinnacleSource(
            ScriptedApi([]), sports=("Soccer",), rps=20, refresh_interval=0, protect=timedelta(seconds=3)
        )
        board = QuoteBoard()
        pushed = NOW
        board.replace_sport(
            "pinnacle", "Soccer", [q(book="pinnacle", side=UNDER, odds=Decimal("2.10"), received_at=pushed)], pushed
        )
        source._publish_merge(
            "Soccer",
            board,
            NOW + timedelta(seconds=2),
            [
                {
                    "event_id": 1,
                    "home": "Juventus",
                    "away": "Milan",
                    "event_type": "live",
                    "periods": {"num_0": {"number": 0, "description": "Game", "totals": {"2.5": {"points": 2.5, "over": 1.8, "under": 1.95}}}},
                    "state": {"home": {"score": 1}, "away": {"score": 0}},
                }
            ],
        )
        self.assertEqual(source.take_protected(), 1)
        kept = {(quote.side, quote.odds) for quote in board.active(NOW + timedelta(seconds=2), timedelta(seconds=60))}
        self.assertIn((UNDER, Decimal("2.100")), kept)



if __name__ == "__main__":
    unittest.main()
