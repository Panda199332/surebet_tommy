"""The Pinnacle hub, its wire format, and the scanner-side source."""

import socket
import threading
import time
import unittest
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from unittest import mock

from surebet_scanner.board import QuoteBoard
from surebet_scanner.config import PINNACLE_SOURCE_HUB, Settings
from surebet_scanner.market_contract import contract_hash
from surebet_scanner.models import (
    DOUBLE_CHANCE,
    DRAW,
    HOME,
    AWAY,
    OVER,
    Quote,
    SPREAD,
    TOTAL,
    UNDER,
    X_TWO,
)
from surebet_scanner.pinnacle_client import PinnacleHubSource
from surebet_scanner.pinnacle_hub import HubBoard, HubServer
from surebet_scanner.pinnacle_wire import from_wire, quote_key, to_wire

NOW = datetime(2026, 11, 23, 12, 0, tzinfo=timezone.utc)


def q(**kwargs) -> Quote:
    base = dict(
        book="pinnacle",
        sport="Soccer",
        source_event_id="1",
        league="Serie A",
        home="Inter",
        away="Milan",
        period="FT",
        market=TOTAL,
        line=Decimal("2.5"),
        side=OVER,
        odds=Decimal("1.95"),
        score="0-0",
        received_at=NOW,
    )
    base.update(kwargs)
    return Quote(**base)


class ContractFacadeTests(unittest.TestCase):
    def test_hash_is_stable(self):
        self.assertEqual(contract_hash(), contract_hash())
        self.assertEqual(len(contract_hash()), 16)


class HubBoardTests(unittest.TestCase):
    def test_only_contract_and_cross_only_quotes_are_kept(self):
        board = HubBoard()
        board.replace_sport(
            "pinnacle",
            "Soccer",
            [
                q(period="FT", line=Decimal("2.5")),
                q(period="2H", line=Decimal("1.5")),
                q(market=SPREAD, side=HOME, line=Decimal("0")),
                q(market=SPREAD, side=AWAY, line=Decimal("0"), period="2H"),
                q(market=DOUBLE_CHANCE, side=X_TWO, line=None),
            ],
            NOW,
        )
        snap = board.snapshot("pinnacle", "Soccer")
        assert snap is not None
        keys = {(quote.period, quote.market, quote.side) for quote in snap.quotes}
        self.assertIn(("FT", TOTAL, OVER), keys)
        self.assertIn(("FT", SPREAD, HOME), keys)
        self.assertIn(("FT", DOUBLE_CHANCE, X_TWO), keys)
        self.assertNotIn(("2H", TOTAL, OVER), keys)
        self.assertNotIn(("2H", SPREAD, AWAY), keys)

    def test_a_disallowed_event_update_removes_the_old_quotes(self):
        board = HubBoard()
        board.replace_sport("pinnacle", "Soccer", [q()], NOW)
        board.replace_event(
            "pinnacle",
            "Soccer",
            {"1"},
            [q(period="2H", line=Decimal("1.5"))],
            NOW,
        )
        snap = board.snapshot("pinnacle", "Soccer")
        assert snap is not None
        self.assertEqual(snap.quotes, [])


class WireTests(unittest.TestCase):
    def test_quote_round_trip_keeps_fields_and_age(self):
        quote = q(
            market=DOUBLE_CHANCE,
            side=X_TWO,
            line=None,
            odds=Decimal("2.10"),
            label="Double chance",
            received_at=NOW - timedelta(milliseconds=1500),
        )
        row = to_wire(quote, NOW)
        self.assertEqual(row["age_ms"], 1500)
        later = NOW + timedelta(seconds=10)
        back = from_wire(row, later)
        assert back is not None
        self.assertEqual(back.odds, Decimal("2.10"))
        self.assertEqual(back.market, DOUBLE_CHANCE)
        self.assertEqual(back.side, X_TWO)
        self.assertIsNone(back.line)
        self.assertEqual(back.received_at, later - timedelta(milliseconds=1500))
        self.assertEqual(quote_key(back), quote_key(quote))


class ClientApplyTests(unittest.TestCase):
    def source(self, board: QuoteBoard) -> PinnacleHubSource:
        source = PinnacleHubSource("ws://unused", contract=contract_hash())
        source._board = board
        source.handle_message(
            {"type": "hello", "protocol": 1, "contract": contract_hash(), "sports": ["Soccer"]},
            NOW,
        )
        return source

    def test_snapshot_event_and_remove(self):
        board = QuoteBoard()
        source = self.source(board)
        source.handle_message(
            {
                "type": "snapshot",
                "sport": "Soccer",
                "status": "ok",
                "quotes": [to_wire(q(), NOW), to_wire(q(side=UNDER, odds=Decimal("2.05")), NOW)],
            },
            NOW,
        )
        active = board.active(NOW, timedelta(seconds=10))
        self.assertEqual({quote.side for quote in active}, {OVER, UNDER})

        source.handle_message(
            {
                "type": "event",
                "sport": "Soccer",
                "source_ids": ["1"],
                "quotes": [
                    to_wire(q(odds=Decimal("1.90")), NOW),
                    to_wire(q(side=UNDER, odds=Decimal("2.10")), NOW),
                ],
            },
            NOW + timedelta(seconds=1),
        )
        active = board.active(NOW + timedelta(seconds=1), timedelta(seconds=10))
        self.assertEqual({quote.side: quote.odds for quote in active}, {OVER: Decimal("1.90"), UNDER: Decimal("2.10")})

        source.handle_message(
            {"type": "remove", "sport": "Soccer", "source_ids": ["1"]},
            NOW + timedelta(seconds=2),
        )
        self.assertEqual(board.active(NOW + timedelta(seconds=2), timedelta(seconds=10)), [])

    def test_stale_and_failed_snapshots_mark_the_sport(self):
        board = QuoteBoard()
        source = self.source(board)
        source.handle_message({"type": "snapshot", "sport": "Soccer", "status": "ok", "quotes": []}, NOW)
        source.handle_message({"type": "snapshot", "sport": "Soccer", "status": "stale", "quotes": []}, NOW)
        snap = board.snapshot("pinnacle", "Soccer")
        assert snap is not None
        self.assertTrue(snap.excluded)
        source.handle_message({"type": "snapshot", "sport": "Soccer", "status": "failed", "quotes": []}, NOW)
        snap = board.snapshot("pinnacle", "Soccer")
        assert snap is not None
        self.assertEqual(snap.status, "failed")

    def test_contract_mismatch_is_rejected(self):
        source = PinnacleHubSource("ws://unused", contract="different")
        source._board = QuoteBoard()
        source.handle_message(
            {"type": "hello", "protocol": 1, "contract": contract_hash(), "sports": ["Soccer"]},
            NOW,
        )
        self.assertTrue(source.feed_stale)
        self.assertFalse(source.connected)

    def test_restamps_only_while_the_hub_is_live(self):
        board = QuoteBoard()
        source = self.source(board)
        board.replace_sport("pinnacle", "Soccer", [q()], NOW)
        source.handle_message(
            {"type": "health", "connected": True, "stale": False, "silent_s": 0.0, "sports": {}},
            NOW,
        )
        live_at = NOW + timedelta(seconds=2)
        source.poll(board, live_at)
        active = board.active(live_at, timedelta(seconds=10))
        self.assertEqual(active[0].received_at, live_at)

        source.handle_message(
            {"type": "health", "connected": False, "stale": True, "silent_s": 1.0, "sports": {}},
            live_at,
        )
        later = live_at + timedelta(seconds=2)
        source.poll(board, later)
        active = board.active(later, timedelta(seconds=10))
        self.assertEqual(active[0].received_at, live_at)

    def test_silent_seconds_and_protected_delta(self):
        source = self.source(QuoteBoard())
        source.handle_message(
            {
                "type": "health",
                "connected": True,
                "stale": False,
                "silent_s": 2.0,
                "protected_total": 5,
                "sports": {},
            },
            NOW,
        )
        self.assertAlmostEqual(source.silent_seconds(NOW + timedelta(seconds=1)), 3.0)
        self.assertEqual(source.take_protected(), 5)
        source.handle_message(
            {
                "type": "health",
                "connected": True,
                "stale": False,
                "silent_s": 1.0,
                "protected_total": 7,
                "sports": {},
            },
            NOW,
        )
        self.assertEqual(source.take_protected(), 2)
        self.assertEqual(source.take_protected(), 0)


class _FakeFeed:
    connected = True


class _FakeSource:
    book = "pinnacle"

    def __init__(self, sports=("Soccer",)):
        self.sports = sports
        self.feed = _FakeFeed()
        self.feed_stale = False
        self.board = None

    def start(self, board):
        self.board = board

    def stop(self):
        return None

    def poll(self, board, now):
        return None

    def silent_seconds(self, now):
        return 0.0

    def take_protected(self):
        return 0

    def force_recover(self, board, now):
        return None


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


class HubSocketTests(unittest.TestCase):
    def test_two_clients_receive_the_same_snapshot(self):
        board = HubBoard()
        board.replace_sport(
            "pinnacle",
            "Soccer",
            [q(), q(side=UNDER, odds=Decimal("2.05"))],
            NOW,
        )
        source = _FakeSource()
        port = _free_port()
        hub = HubServer(source, board, bind="127.0.0.1", port=port, interval=0.1)
        thread = threading.Thread(target=hub.run, name="pinnacle-hub-test", daemon=True)
        thread.start()
        deadline = time.monotonic() + 5
        while hub._server is None and time.monotonic() < deadline:
            time.sleep(0.02)
        url = f"ws://127.0.0.1:{port}/feed"
        clients = [PinnacleHubSource(url, contract=contract_hash()) for _ in range(2)]
        boards = [QuoteBoard(), QuoteBoard()]
        try:
            for client, client_board in zip(clients, boards):
                client.start(client_board)
            deadline = time.monotonic() + 5
            moment = datetime.now(timezone.utc)
            while time.monotonic() < deadline:
                moment = datetime.now(timezone.utc)
                for client, item in zip(clients, boards):
                    client.poll(item, moment)
                if all(len(item.active(moment, timedelta(seconds=10))) == 2 for item in boards):
                    break
                time.sleep(0.02)
            for client, client_board in zip(clients, boards):
                active = client_board.active(moment, timedelta(seconds=10))
                self.assertEqual({quote.side for quote in active}, {OVER, UNDER})
                self.assertTrue(client.connected)
        finally:
            for client in clients:
                client.stop()
            hub.stop()
            thread.join(timeout=5)


class SettingsTests(unittest.TestCase):
    def test_hub_source_is_selectable(self):
        settings = Settings(pinnacle_source=PINNACLE_SOURCE_HUB)
        self.assertEqual(settings.pinnacle_source, "hub")
        self.assertIn("ws://", settings.pinnacle_hub_url)
        self.assertEqual(settings.pinnacle_hub_interval, 0.1)

    def test_build_uses_the_hub_without_a_pinnacle_key(self):
        from surebet_scanner.scanner import build

        with mock.patch("surebet_scanner.pinnacle_client.PinnacleHubSource") as hub_source:
            settings = Settings(
                books=("pinnacle",),
                pinnacle_source=PINNACLE_SOURCE_HUB,
                pinnacle_key="",
                alias_path="data/aliases.json",
            )
            scanner = build(settings)
            try:
                hub_source.assert_called_once()
                self.assertEqual(hub_source.call_args.kwargs["contract"], contract_hash())
            finally:
                scanner.close()


if __name__ == "__main__":
    unittest.main()
