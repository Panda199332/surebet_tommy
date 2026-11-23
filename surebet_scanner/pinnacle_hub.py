"""One central Pinnacle collector that any number of scanners can attach to.

The hub owns the Pinnacle WebSocket and REST calls. It keeps a local QuoteBoard,
publishes only the contract markets, and streams event changes to local scanner
clients every tenth of a second. Scanners keep their own matching and engines.

    python -m surebet_scanner.pinnacle_hub
"""

from __future__ import annotations

import argparse
import json
import logging
import threading
import time
from datetime import datetime, timedelta, timezone

from websockets.exceptions import ConnectionClosed
from websockets.sync.server import ServerConnection, serve

from .board import QuoteBoard
from .config import Settings, load_env_file
from .market_contract import PROTOCOL_VERSION, contract_hash, filter_quotes
from .pinnacle import PinnacleApi, PinnacleSource
from .pinnacle_wire import quote_key, quote_signature, to_wire

logger = logging.getLogger("surebet.hub")

RECOVER_COOLDOWN = 10.0


class HubBoard(QuoteBoard):
    """A board that keeps only the quotes the shared contract may publish."""

    def replace_sport(self, book, sport, quotes, now) -> None:
        super().replace_sport(book, sport, filter_quotes(quotes), now)

    def replace_event(self, book, sport, source_ids, quotes, now) -> None:
        super().replace_event(book, sport, source_ids, filter_quotes(quotes), now)

    def merge_quotes(self, book, sport, quotes, now, protect=timedelta(seconds=3)) -> int:
        return super().merge_quotes(book, sport, filter_quotes(quotes), now, protect)


class HubClient:
    def __init__(self, conn: ServerConnection):
        self.conn = conn
        self._lock = threading.Lock()

    def send(self, payload: dict) -> bool:
        data = json.dumps(payload, separators=(",", ":"), ensure_ascii=False)
        try:
            with self._lock:
                self.conn.send(data)
            return True
        except (ConnectionClosed, OSError):
            return False

    def close(self) -> None:
        try:
            self.conn.close()
        except Exception:
            pass


class HubServer:
    def __init__(
        self,
        source: PinnacleSource,
        board: HubBoard,
        *,
        bind: str,
        port: int,
        interval: float,
        token: str = "",
    ):
        self.source = source
        self.board = board
        self.bind = bind
        self.port = port
        self.interval = max(0.02, min(5.0, float(interval)))
        self.token = token
        self._clients: list[HubClient] = []
        self._clients_lock = threading.Lock()
        self._stop = threading.Event()
        self._last: dict[str, dict[tuple, tuple]] = {}
        self._last_status: dict[str, tuple] = {}
        self._protected_total = 0
        self._recover_lock = threading.Lock()
        self._last_recover = 0.0
        self._server = None

    def run(self) -> None:
        self.source.start(self.board)
        thread: threading.Thread | None = None
        try:
            self._server = serve(
                self._handler,
                self.bind,
                self.port,
                process_request=self._process_request,
                ping_interval=20,
                ping_timeout=20,
                max_size=16 * 1024 * 1024,
            )
            thread = threading.Thread(target=self._server.serve_forever, name="pinnacle-hub-ws", daemon=True)
            thread.start()
            logger.info(
                "pinnacle hub listening ws://%s:%s contract=%s",
                self.bind,
                self.port,
                contract_hash(),
            )
            while not self._stop.is_set():
                now = _now()
                self.source.poll(self.board, now)
                self._protected_total += self.source.take_protected()
                self.broadcast_once(now)
                self._stop.wait(self.interval)
        finally:
            self.stop()
            if thread is not None:
                thread.join(timeout=5)

    def stop(self) -> None:
        self._stop.set()
        if self._server is not None:
            try:
                self._server.shutdown()
            except Exception:
                pass
        for client in self._clients_snapshot():
            client.close()
        try:
            self.source.stop()
        except Exception:
            pass

    def broadcast_once(self, now: datetime) -> None:
        for sport in self.source.sports:
            self._broadcast_sport(sport, now)
        self._broadcast(self.health(now))

    def health(self, now: datetime) -> dict:
        sports = {}
        for sport in self.source.sports:
            snap = self.board.snapshot("pinnacle", sport)
            if snap is None:
                sports[sport] = {"status": "failed", "excluded": False, "last_success_ms": None}
                continue
            status = "stale" if snap.excluded else snap.status
            sports[sport] = {
                "status": status,
                "excluded": snap.excluded,
                "last_success_ms": _age_ms(snap.last_success, now),
            }
        connected = bool(getattr(getattr(self.source, "feed", None), "connected", False))
        return {
            "type": "health",
            "connected": connected,
            "stale": bool(getattr(self.source, "feed_stale", False)),
            "silent_s": self.source.silent_seconds(now),
            "protected_total": self._protected_total,
            "sports": sports,
        }

    def _broadcast_sport(self, sport: str, now: datetime) -> None:
        snap = self.board.snapshot("pinnacle", sport)
        current: dict[tuple, tuple] = {}
        events: dict[str, list] = {}
        if snap is not None and not snap.excluded:
            for quote in snap.quotes:
                key = quote_key(quote)
                current[key] = quote_signature(quote)
                events.setdefault(str(quote.source_event_id), []).append(quote)
        previous = self._last.get(sport, {})
        status = "missing" if snap is None else ("stale" if snap.excluded else snap.status)
        state = (status, bool(snap.excluded) if snap is not None else False)
        status_changed = self._last_status.get(sport) != state
        changed = {key[0] for key, signature in current.items() if previous.get(key) != signature}
        disappeared = {key[0] for key in previous if key not in current}
        changed |= disappeared & set(events)
        gone = disappeared - set(events)
        many = len(changed) > max(10, len(events) // 2)
        if status_changed or many:
            for client in self._clients_snapshot():
                if not self._send_snapshot(client, sport, now):
                    self._remove(client)
        else:
            for event_id in sorted(changed):
                rows = [to_wire(quote, now) for quote in events.get(event_id, ())]
                if rows:
                    self._broadcast(
                        {
                            "type": "event",
                            "sport": sport,
                            "source_ids": [event_id],
                            "quotes": rows,
                        }
                    )
            if gone:
                self._broadcast(
                    {"type": "remove", "sport": sport, "source_ids": sorted(gone)}
                )
        self._last[sport] = current
        self._last_status[sport] = state

    def _handler(self, conn: ServerConnection) -> None:
        client = HubClient(conn)
        try:
            client.send(
                {
                    "type": "hello",
                    "protocol": PROTOCOL_VERSION,
                    "contract": contract_hash(),
                    "sports": list(self.source.sports),
                }
            )
            now = _now()
            for sport in self.source.sports:
                self._send_snapshot(client, sport, now)
            client.send(self.health(now))
            self._add(client)
            for raw in conn:
                try:
                    message = json.loads(raw)
                except (TypeError, json.JSONDecodeError):
                    continue
                if not isinstance(message, dict):
                    continue
                if message.get("type") == "recover":
                    self._request_recover()
                elif message.get("type") == "ping":
                    client.send({"type": "pong"})
        except ConnectionClosed:
            pass
        except Exception:
            logger.exception("pinnacle hub client failed")
        finally:
            self._remove(client)

    def _send_snapshot(self, client: HubClient, sport: str, now: datetime) -> bool:
        snap = self.board.snapshot("pinnacle", sport)
        if snap is None:
            payload = {
                "type": "snapshot",
                "sport": sport,
                "status": "failed",
                "excluded": False,
                "last_success_ms": None,
                "quotes": [],
            }
        else:
            payload = {
                "type": "snapshot",
                "sport": sport,
                "status": "stale" if snap.excluded else snap.status,
                "excluded": snap.excluded,
                "last_success_ms": _age_ms(snap.last_success, now),
                "quotes": [to_wire(quote, now) for quote in snap.quotes],
            }
        return client.send(payload)

    def _broadcast(self, payload: dict) -> None:
        for client in self._clients_snapshot():
            if not client.send(payload):
                self._remove(client)

    def _add(self, client: HubClient) -> None:
        with self._clients_lock:
            self._clients.append(client)
        logger.info("pinnacle hub client connected")

    def _remove(self, client: HubClient) -> None:
        with self._clients_lock:
            if client in self._clients:
                self._clients.remove(client)
                logger.info("pinnacle hub client disconnected")
        client.close()

    def _clients_snapshot(self) -> list[HubClient]:
        with self._clients_lock:
            return list(self._clients)

    def _process_request(self, conn, request):
        if not self.token:
            return None
        if request.headers.get("Authorization") != f"Bearer {self.token}":
            return conn.respond(401, "unauthorized\n")
        return None

    def _request_recover(self) -> None:
        now = time.monotonic()
        with self._recover_lock:
            if now - self._last_recover < RECOVER_COOLDOWN:
                return
            self._last_recover = now
        logger.warning("pinnacle hub recover requested")

        def recover() -> None:
            try:
                self.source.force_recover(self.board, _now())
            except Exception:
                logger.exception("pinnacle hub recover failed")

        threading.Thread(target=recover, name="pinnacle-hub-recover", daemon=True).start()


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _age_ms(value: datetime | None, now: datetime) -> int | None:
    if value is None:
        return None
    return int(max(0.0, (now - value).total_seconds()) * 1000)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Central Pinnacle hub for one or more scanners")
    parser.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    load_env_file()
    settings = Settings.from_env()
    if not settings.pinnacle_key:
        logger.error("PINNAPI_KEY is missing so the pinnacle hub will not start")
        return 1
    api = PinnacleApi(settings.pinnacle_base, settings.pinnacle_key)
    source = PinnacleSource(
        api,
        rps=settings.pinnacle_rps,
        refresh_interval=settings.pinnacle_refresh,
        protect=settings.pinnacle_protect,
    )
    board = HubBoard()
    hub = HubServer(
        source,
        board,
        bind=settings.pinnacle_hub_bind,
        port=settings.pinnacle_hub_port,
        interval=settings.pinnacle_hub_interval,
        token=settings.pinnacle_hub_token,
    )
    try:
        hub.run()
    except KeyboardInterrupt:
        return 0
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
