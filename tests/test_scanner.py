import json
import logging
import os
import shutil
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path

from surebet_scanner.board import QuoteBoard
from surebet_scanner.config import Settings
from surebet_scanner.engine import SurebetEngine
from surebet_scanner.goldbet import GoldbetFileSource
from surebet_scanner.match import EventMatcher
from surebet_scanner.models import OVER, UNDER, CycleResult, Quote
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

    def markets(self, sport_id):
        self.calls += 1
        item = self.responses.pop(0)
        if item == "429":
            raise RateLimit()
        if item == "err":
            raise PinnacleError(500)
        return item


def _snapshot(events, sport_id=1):
    return {"type": "snapshot", "stream": "live", "sport_id": sport_id, "events": events}


def scanner_with(gold, pinn, clock):
    settings = Settings(alias_path=str(Path("data") / "test-aliases-do-not-write.json"))
    matcher = EventMatcher()
    engine = SurebetEngine(settings)
    sink = SurebetSink()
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
                                    "money_line": {"home": 1.9, "away": 1.9},
                                }
                            },
                            "state": {"home": {"score": 0}, "away": {"score": 0}},
                        }
                    ]
                },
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
                                    "money_line": {"home": 1.8, "away": 2.0},
                                }
                            },
                            "state": {"home": {"score": 0}, "away": {"score": 0}},
                        }
                    ]
                },
            ]
        )
        source = PinnacleSource(api, sports=("Soccer",), rps=20)
        board = QuoteBoard()
        source.handle(_snapshot(api.responses[0]["events"]), board, NOW)
        self.assertTrue(board.active(NOW + timedelta(seconds=1), timedelta(seconds=8)))
        source.handle({"type": "status", "feed": "live", "stale": True}, board, NOW + timedelta(seconds=1))
        self.assertEqual(board.active(NOW + timedelta(seconds=1), timedelta(seconds=8)), [])
        self.assertTrue(source.feed_stale)
        source.poll(board, NOW + timedelta(seconds=1))
        source.backfill(board, NOW + timedelta(seconds=1))
        self.assertEqual(api.calls, 0)
        source.handle({"type": "status", "feed": "live", "stale": False}, board, NOW + timedelta(seconds=1))
        self.assertTrue(board._snaps[("pinnacle", "Soccer")].excluded)
        source.handle(_snapshot(api.responses[1]["events"]), board, NOW + timedelta(seconds=1))
        self.assertFalse(board._snaps[("pinnacle", "Soccer")].excluded)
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


class LoopTests(unittest.TestCase):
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
            odds = Decimal("1.80") if phase["n"] == 1 else Decimal("2.10")
            return "ok", [q(book="pinnacle", source_event_id="9", side="Under", odds=odds)]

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
            return "ok", [q(book="pinnacle", source_event_id="9", side="Under", odds=Decimal("2.10"))]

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
        self.assertIn("매칭 Soccer goldbet Juventus/Milan 1-0 #1 = pinnacle Juventus/Milan 1-0 #9", text)
        with self.assertLogs("surebet", level=logging.INFO) as again:
            sink.publish(empty, QuoteBoard(), linked, matcher.pending)
        self.assertNotIn("매칭 Soccer", "\n".join(again.output))
        with self.assertLogs("surebet", level=logging.INFO) as gone:
            sink.publish(empty, QuoteBoard(), [], [])
        self.assertIn("매칭 해제 Soccer|goldbet:1|pinnacle:9", "\n".join(gone.output))

        review = EventMatcher()
        waiting = review.match(
            [
                q(home="Inter", away="Milan"),
                q(book="pinnacle", source_event_id="9", home="Internazionale", away="AC Milan"),
            ]
        )
        self.assertEqual(waiting, [])
        with self.assertLogs("surebet", level=logging.INFO) as held:
            SurebetSink().publish(empty, QuoteBoard(), waiting, review.pending)
        held_text = "\n".join(held.output)
        self.assertIn("매칭 대기 Soccer", held_text)
        self.assertIn("Internazionale", held_text)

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
        self.assertIn("비교 Soccer Juventus vs Milan FT Total", text)
        self.assertIn("goldbet Over 1.50", text)
        self.assertIn("pinnacle Under 2.20", text)
        self.assertIn("%", text)
        with self.assertLogs("surebet", level=logging.INFO) as again:
            sink.publish(first, board, linked, [])
        self.assertNotIn("비교 Soccer", "\n".join(again.output))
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
                self.assertEqual(text.count("매칭 Soccer goldbet Juventus/Milan 1-0 #1"), 1)
                self.assertNotIn("주기 linked", text)
                sink.publish(empty, QuoteBoard(), [], [])
                text = path.read_text(encoding="utf-8")
                self.assertIn("매칭 해제 Soccer|goldbet:1|pinnacle:9", text)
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
            text = pinnacle_mod.RAW_LOG_PATH.read_text(encoding="utf-8")
            self.assertIn("Juventus", text)
            self.assertIn("sport_id=1", text)
            self.assertNotIn("x-portal-apikey", text)
        finally:
            pinnacle_mod._reset_raw_logger()
            pinnacle_mod.RAW_LOG_PATH = previous
            shutil.rmtree(folder, ignore_errors=True)


if __name__ == "__main__":
    unittest.main()
