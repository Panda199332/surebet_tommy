import unittest
from datetime import datetime, timedelta, timezone
from decimal import Decimal

from surebet_scanner import pinnacle as pinnacle_mod
from surebet_scanner.board import QuoteBoard
from surebet_scanner.pinnacle import PinnacleSource

NOW = datetime(2026, 12, 17, 0, 0, tzinfo=timezone.utc)


def event(odds_home=1.9, odds_away=2.0, score=(1, 0)):
    return {
        "event_id": 1,
        "home": "Juventus",
        "away": "Milan",
        "is_have_odds": True,
        "periods": {
            "num_0": {
                "description": "Game",
                "money_line": {"home": odds_home, "away": odds_away},
            }
        },
        "state": {"home": {"score": score[0]}, "away": {"score": score[1]}},
    }


def snapshot(events):
    return {"type": "snapshot", "sport_id": 1, "events": events}


def live(home_odds):
    return {
        "type": "live",
        "sport_id": 1,
        "op": "upd",
        "rec": {
            "event_id": 1,
            "periods": {
                "num_0": {
                    "description": "Game",
                    "money_line": {"home": home_odds, "away": 2.0},
                }
            },
        },
    }


class PinnacleBootstrapTests(unittest.TestCase):
    def test_ws_messages_are_buffered_until_rest_bootstrap_is_applied(self):
        source = PinnacleSource(api=object(), sports=("Soccer",), refresh_interval=0)
        board = QuoteBoard()
        source.begin_bootstrap(("Soccer",))
        source.handle(live(2.5), board, NOW)
        self.assertEqual(board.active(NOW, timedelta(seconds=8)), [])

        source.apply_bootstrap("Soccer", [event()], board, NOW)
        quotes = board.active(NOW, timedelta(seconds=8))
        home = next(quote for quote in quotes if quote.side == "Home")
        self.assertEqual(home.odds, Decimal("2.500"))

    def test_failed_bootstrap_replays_ws_snapshot(self):
        source = PinnacleSource(api=object(), sports=("Soccer",), refresh_interval=0)
        board = QuoteBoard()
        source.begin_bootstrap(("Soccer",))
        source.handle(snapshot([event()]), board, NOW)
        self.assertEqual(board.active(NOW, timedelta(seconds=8)), [])

        source.abort_bootstrap("Soccer", board)
        self.assertTrue(board.active(NOW, timedelta(seconds=8)))

    def test_fragmented_websocket_text_is_reassembled(self):
        def frame(fin, opcode, payload):
            data = payload.encode("utf-8")
            first = (0x80 if fin else 0) | opcode
            return bytes([first, len(data)]) + data

        raw = frame(False, 1, '{"type":"snap') + frame(True, 0, 'shot"}')
        conn = pinnacle_mod._FeedConn(None, raw)
        self.assertEqual(pinnacle_mod._recv_text(conn), '{"type":"snapshot"}')


if __name__ == "__main__":
    unittest.main()
