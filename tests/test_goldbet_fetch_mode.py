"""Who sends the goldbet api request: the Edge page or a direct TLS client."""

import os
import time
import unittest
from contextlib import contextmanager
from pathlib import Path
from unittest.mock import patch

import surebet_scanner.goldbet_live as goldbet_live
from curl_cffi import CurlOpt
from surebet_scanner.config import (
    DEFAULT_GOLDBET_FETCH,
    DEFAULT_GOLDBET_IMPERSONATE,
    Settings,
)
from surebet_scanner.goldbet_live import (
    CdpSession,
    GoldbetLiveSource,
    curl_proxy,
    normalize_fetch_mode,
)
from surebet_scanner.scanner import build

ENV = ("SUREBET_GOLDBET_FETCH", "SUREBET_GOLDBET_TLS_IMPERSONATE")
LEO = "{\"leo\":[]}"


@contextmanager
def _env(**values):
    """The mode environment exactly as the test sets it, then as it was before."""
    saved = {name: os.environ[name] for name in ENV if name in os.environ}
    for name in ENV:
        os.environ.pop(name, None)
    os.environ.update(values)
    try:
        yield
    finally:
        for name in ENV:
            os.environ.pop(name, None)
        os.environ.update(saved)


class FetchSettingTests(unittest.TestCase):
    def test_the_browser_is_the_default(self):
        with _env():
            settings = Settings.from_env()
        self.assertEqual(DEFAULT_GOLDBET_FETCH, "browser")
        self.assertEqual(settings.goldbet_fetch, "browser")
        self.assertEqual(settings.goldbet_tls_impersonate, DEFAULT_GOLDBET_IMPERSONATE)

    def test_tls_mode_comes_from_the_environment(self):
        with _env(SUREBET_GOLDBET_FETCH="TLS"):
            self.assertEqual(Settings.from_env().goldbet_fetch, "tls")

    def test_an_unknown_mode_keeps_the_browser(self):
        with _env(SUREBET_GOLDBET_FETCH="curl"):
            self.assertEqual(Settings.from_env().goldbet_fetch, "browser")

    def test_impersonate_comes_from_the_environment(self):
        with _env(SUREBET_GOLDBET_TLS_IMPERSONATE="edge101"):
            self.assertEqual(Settings.from_env().goldbet_tls_impersonate, "edge101")

    def test_a_blank_impersonate_keeps_chrome(self):
        with _env(SUREBET_GOLDBET_TLS_IMPERSONATE="  "):
            self.assertEqual(Settings.from_env().goldbet_tls_impersonate, "chrome")


class ModeNameTests(unittest.TestCase):
    def test_known_modes_survive_the_name(self):
        self.assertEqual(normalize_fetch_mode("tls"), "tls")
        self.assertEqual(normalize_fetch_mode(" Browser "), "browser")

    def test_unknown_modes_read_through_the_browser(self):
        self.assertEqual(normalize_fetch_mode("curl"), "browser")
        self.assertEqual(normalize_fetch_mode(None), "browser")
        self.assertEqual(normalize_fetch_mode(""), "browser")

    def test_socks5_is_named_socks5h_for_curl(self):
        self.assertEqual(curl_proxy("socks5://127.0.0.1:1080"), "socks5h://127.0.0.1:1080")
        self.assertEqual(curl_proxy("SOCKS5://127.0.0.1:1080"), "socks5h://127.0.0.1:1080")

    def test_other_proxies_are_untouched(self):
        self.assertEqual(curl_proxy("http://user:secret@127.0.0.1:8080"), "http://user:secret@127.0.0.1:8080")
        self.assertEqual(curl_proxy("socks5h://127.0.0.1:1080"), "socks5h://127.0.0.1:1080")
        self.assertEqual(curl_proxy(""), "")


class TlsRequestTests(unittest.TestCase):
    class Response:
        status_code = 200
        text = LEO

    def setUp(self):
        goldbet_live._TLS_POOLS.clear()
        goldbet_live._DNS_CACHE.clear()
        self._real_resolve = goldbet_live.resolve_host
        patcher = patch.object(goldbet_live, "resolve_host", lambda host, ttl=0: ("93.184.216.34",))
        patcher.start()
        self.addCleanup(patcher.stop)

    def tearDown(self):
        goldbet_live._TLS_POOLS.clear()
        goldbet_live._DNS_CACHE.clear()

    def _session(self, sessions, error=None):
        response = self.Response()

        class Fake:
            def __init__(self, **options):
                self.options = options
                self.calls = []
                self.closed = False
                sessions.append(self)

            def get(self, url, **options):
                self.calls.append((url, options))
                if error is not None:
                    raise error
                return response

            def close(self):
                self.closed = True

        return Fake

    def test_the_request_carries_the_browser_headers_and_a_socks5h_proxy(self):
        sessions = []
        with patch("curl_cffi.requests.Session", self._session(sessions)):
            status, body = goldbet_live._goldbet_get_tls(
                "https://www.goldbet.it/api/x",
                [("sid", "1"), ("_abck", "v")],
                "agent",
                "socks5://127.0.0.1:1080",
            )
        self.assertEqual((status, body), (200, LEO))
        session = sessions[0]
        # The proxy resolves the name, so only curl's own lookup cache is set.
        self.assertEqual(session.options["proxy"], "socks5h://127.0.0.1:1080")
        self.assertEqual(session.options["impersonate"], "chrome")
        self.assertEqual(
            session.options["curl_options"], {CurlOpt.DNS_CACHE_TIMEOUT: int(goldbet_live.DNS_TTL)}
        )
        url, options = session.calls[0]
        self.assertEqual(url, "https://www.goldbet.it/api/x")
        self.assertEqual(options["headers"]["cookie"], "sid=1; _abck=v")
        self.assertEqual(options["headers"]["user-agent"], "agent")
        self.assertEqual(options["headers"]["x-verticale"], "8")
        self.assertEqual(options["accept_encoding"], goldbet_live.TLS_ACCEPT_ENCODING)
        self.assertTrue(options["discard_cookies"])

    def test_a_direct_request_pins_the_resolved_address(self):
        sessions = []
        with patch("curl_cffi.requests.Session", self._session(sessions)):
            goldbet_live._goldbet_get_tls("https://www.goldbet.it/api/x", [], "agent", "")
        self.assertNotIn("proxy", sessions[0].options)
        self.assertEqual(
            sessions[0].options["curl_options"][CurlOpt.RESOLVE],
            ["www.goldbet.it:443:93.184.216.34"],
        )

    def test_an_unresolved_name_falls_back_to_the_curl_cache(self):
        sessions = []
        with (
            patch.object(goldbet_live, "resolve_host", lambda host, ttl=0: ()),
            patch("curl_cffi.requests.Session", self._session(sessions)),
        ):
            goldbet_live._goldbet_get_tls("https://www.goldbet.it/api/x", [], "agent", "")
        self.assertEqual(
            sessions[0].options["curl_options"], {CurlOpt.DNS_CACHE_TIMEOUT: int(goldbet_live.DNS_TTL)}
        )

    def test_a_name_is_resolved_once_per_ttl(self):
        calls = []

        def fake(host, port, **kwargs):
            calls.append(host)
            return [(2, 1, 6, "", ("93.184.216.34", 443))]

        goldbet_live._DNS_CACHE.clear()
        with (
            patch.object(goldbet_live, "resolve_host", self._real_resolve),
            patch.object(goldbet_live.socket, "getaddrinfo", fake),
        ):
            first = goldbet_live.resolve_host("www.goldbet.it")
            second = goldbet_live.resolve_host("www.goldbet.it")
            expired = goldbet_live.resolve_host("www.goldbet.it", ttl=0)
        self.assertEqual(first, ("93.184.216.34",))
        self.assertEqual(second, first)
        self.assertEqual(expired, first)
        self.assertEqual(calls, ["www.goldbet.it", "www.goldbet.it"])

    def test_no_proxy_sends_no_proxy_option(self):
        sessions = []
        with patch("curl_cffi.requests.Session", self._session(sessions)):
            goldbet_live._goldbet_get_tls("https://www.goldbet.it/api/x", [], "agent", "")
        self.assertNotIn("proxy", sessions[0].options)
        self.assertEqual(sessions[0].calls[0][1]["headers"]["user-agent"], "agent")

    def test_the_impersonated_browser_can_be_changed(self):
        sessions = []
        with patch("curl_cffi.requests.Session", self._session(sessions)):
            goldbet_live._goldbet_get_tls(
                "https://www.goldbet.it/api/x", [], "agent", "", impersonate="edge101"
            )
        self.assertEqual(sessions[0].options["impersonate"], "edge101")

    def test_a_second_request_reuses_the_open_connection(self):
        sessions = []
        with patch("curl_cffi.requests.Session", self._session(sessions)):
            goldbet_live._goldbet_get_tls("https://www.goldbet.it/api/x", [], "agent", "")
            goldbet_live._goldbet_get_tls("https://www.goldbet.it/api/y", [], "agent", "")
        self.assertEqual(len(sessions), 1)
        self.assertEqual(len(sessions[0].calls), 2)
        self.assertFalse(sessions[0].closed)

    def test_a_failed_request_does_not_keep_the_connection(self):
        sessions = []
        with patch("curl_cffi.requests.Session", self._session(sessions, error=OSError("proxy"))):
            with self.assertRaises(OSError):
                goldbet_live._goldbet_get_tls("https://www.goldbet.it/api/x", [], "agent", "")
        self.assertTrue(sessions[0].closed)
        self.assertEqual(goldbet_live._tls_pool("", "chrome", "www.goldbet.it").qsize(), 0)



class SessionModeTests(unittest.TestCase):
    PAGE_ROWS = [{"id": "1", "ok": True, "body": LEO}]

    def _session(self, mode="browser", page_rows=None):
        session = CdpSession("", lambda payload: None, fetch_mode=mode)
        session._cookies = [("sid", "1")]
        session._user_agent = "agent"
        session._evaluate = lambda expression, await_promise=False: list(
            self.PAGE_ROWS if page_rows is None else page_rows
        )
        return session

    def test_a_session_reads_through_the_page_by_default(self):
        self.assertEqual(CdpSession("", lambda payload: None).fetch_mode, "browser")

    def test_browser_mode_never_sends_a_request(self):
        session = self._session()
        calls = []

        def tls(*args, **kwargs):
            calls.append(args)
            return 200, LEO

        with patch.object(goldbet_live, "_goldbet_get_tls", tls):
            rows = session.fetch_overviews([1])
        self.assertEqual(rows, self.PAGE_ROWS)
        self.assertEqual(calls, [])
        self.assertFalse(session._http_down)

    def test_tls_mode_sends_the_request_with_the_session_cookies(self):
        session = self._session("tls")
        session._evaluate = lambda expression, await_promise=False: self.fail("the page must not be used")
        seen = []

        def tls(url, cookies, agent, proxy, **options):
            seen.append((url, cookies, agent, proxy, options.get("impersonate")))
            return 200, LEO

        with patch.object(goldbet_live, "_goldbet_get_tls", tls):
            rows = session.fetch_overviews([2])
        self.assertEqual(rows, [{"id": "2", "ok": True, "body": LEO, "status": 200, "via": "tls"}])
        self.assertIn("idDiscipline=2", seen[0][0])
        self.assertEqual(seen[0][1], [("sid", "1")])
        self.assertEqual(seen[0][2], "agent")
        self.assertEqual(seen[0][4], "chrome")

    def test_tls_mode_sends_details_with_the_same_client(self):
        session = self._session("tls")
        session._evaluate = lambda expression, await_promise=False: self.fail("the page must not be used")

        def tls(url, cookies, agent, proxy, **options):
            self.assertIn("getDetailsEventLive/1/10", url)
            return 200, LEO

        with patch.object(goldbet_live, "_goldbet_get_tls", tls):
            rows = session.fetch_details([{"sid": "1", "eid": "10"}])
        self.assertEqual(rows, [{"eid": "10", "ok": True, "body": LEO, "status": 200, "via": "tls"}])

    def test_a_blocked_tls_request_falls_back_and_keeps_the_mode(self):
        session = self._session("tls")
        calls = []

        def blocked(url, *args, **kwargs):
            calls.append(url)
            return 403, "<html>Access Denied</html>"

        with patch.object(goldbet_live, "_goldbet_get_tls", blocked):
            first = session.fetch_overviews([1])
            second = session.fetch_overviews([1])
        self.assertEqual(first, self.PAGE_ROWS)
        self.assertEqual(second, self.PAGE_ROWS)
        self.assertEqual(len(calls), 1)
        self.assertTrue(session._http_down)
        self.assertEqual(session.fetch_mode, "tls")

    def test_a_direct_answer_that_fails_every_sport_falls_back_to_the_page(self):
        session = self._session("tls")
        calls = []

        def failing(url, *args, **kwargs):
            calls.append(url)
            return 502, "bad gateway"

        with patch.object(goldbet_live, "_goldbet_get_tls", failing):
            rows = session.fetch_overviews([1])
        self.assertEqual(rows, self.PAGE_ROWS)
        self.assertEqual(len(calls), 1)
        self.assertTrue(session._http_down)

    def test_a_missing_curl_cffi_reads_through_the_page(self):
        session = self._session("tls")
        calls = []

        def tls(*args, **kwargs):
            calls.append(args)
            raise AssertionError("the direct client must not be used")

        with (
            patch.object(goldbet_live, "tls_available", lambda: False),
            patch.object(goldbet_live, "_goldbet_get_tls", tls),
        ):
            rows = session.fetch_overviews([1])
        self.assertEqual(rows, self.PAGE_ROWS)
        self.assertEqual(calls, [])
        self.assertFalse(session._http_down)
        self.assertEqual(session.fetch_mode, "tls")

    def test_a_missing_curl_cffi_logs_tls_skip_once(self):
        session = self._session("tls")
        misses = []

        with (
            patch.object(goldbet_live, "tls_available", lambda: False),
            patch.object(
                goldbet_live,
                "log_fetch_miss",
                lambda kind, **fields: misses.append((kind, fields)),
            ),
        ):
            session.fetch_overviews([1])
            session.fetch_overviews([1])
        skips = [row for row in misses if row[1].get("error") == "tls_skip:no_curl"]
        self.assertEqual(len(skips), 1)
        self.assertEqual(session._tls_skip_logged, "no_curl")

    def test_empty_cookies_are_not_cached_so_tls_can_retry(self):
        session = self._session("tls")
        session._cookies = None
        reads = []

        def read():
            reads.append(1)
            if len(reads) == 1:
                return []
            return [("sid", "1")]

        session._read_cookie_pairs = read
        tls_calls = []

        def tls(url, cookies, agent, proxy, **options):
            tls_calls.append(list(cookies))
            return 200, LEO

        with patch.object(goldbet_live, "_goldbet_get_tls", tls):
            first = session.fetch_overviews([1])
            self.assertEqual(first, self.PAGE_ROWS)
            self.assertEqual(tls_calls, [])
            self.assertIsNone(session._cookies)
            session._evaluate = lambda expression, await_promise=False: self.fail(
                "the page must not be used after cookies appear"
            )
            second = session.fetch_overviews([1])
        self.assertEqual(second[0].get("via"), "tls")
        self.assertEqual(tls_calls, [[("sid", "1")]])
        self.assertEqual(len(reads), 2)

    def test_a_reopened_page_tries_tls_again(self):
        session = self._session("tls")
        session._http_down = True
        session.clear_cookies()
        self.assertFalse(session._http_down)
        self.assertIsNone(session._tls_skip_logged)


class SourceWiringTests(unittest.TestCase):
    def test_build_passes_the_mode_to_the_source(self):
        settings = Settings(
            books=("goldbet",),
            goldbet_path="",
            goldbet_proxy="",
            goldbet_fetch="tls",
            goldbet_tls_impersonate="edge101",
            pinnacle_key="",
            alias_path=str(Path("data") / "test-aliases-do-not-write.json"),
        )
        with patch("surebet_scanner.goldbet_live.run_browser", lambda source: None):
            scanner = build(settings)
        try:
            source = scanner.sources[0]
            self.assertIsInstance(source, GoldbetLiveSource)
            self.assertEqual(source.fetch_mode, "tls")
            self.assertEqual(source.impersonate, "edge101")
        finally:
            scanner.close()

    def test_tls_mode_opens_one_edge_and_one_worker_per_sport(self):
        source = GoldbetLiveSource(runner=lambda _source: None, fetch_mode="tls", impersonate="edge101")
        sessions = []
        opened = []
        asked = []
        nav = []

        class Fake:
            def __init__(self, proxy, on_leo, fetch_mode="", impersonate=""):
                self.mode = fetch_mode
                self.agent = impersonate
                sessions.append(self)

            def open(self):
                opened.append(1)

            def process_alive(self):
                return True

            def reconnect(self):
                return None

            def drop_sockets(self):
                return None

            def close(self):
                return None

            def goto(self, url):
                nav.append(url)

        def runner(current, session, sleep, sport_ids=None, loop_floor=None, *, skip_nav=False):
            asked.append((sport_ids, loop_floor, skip_nav))
            # Stop after every sport worker has reported in.
            if len(asked) >= 3:
                current._stop.set()

        with (
            patch.object(goldbet_live, "CdpSession", Fake),
            patch.object(goldbet_live, "run_session", runner),
        ):
            goldbet_live.run_browser(source)
        self.assertEqual(len(sessions), 1)
        self.assertEqual(opened, [1])
        self.assertEqual(
            sorted(asked),
            [
                ((1,), source.interval, True),
                ((2,), goldbet_live.BASKETBALL_OVERVIEW_PAUSE, True),
                ((5,), source.interval, True),
            ],
        )
        self.assertEqual(sessions[0].mode, "tls")
        self.assertEqual(sessions[0].agent, "edge101")
        self.assertTrue(nav)

    def test_browser_mode_opens_one_edge_per_sport(self):
        source = GoldbetLiveSource(runner=lambda _source: None, fetch_mode="browser")
        sessions = []
        asked = []

        class Fake:
            def __init__(self, proxy, on_leo, fetch_mode="", impersonate=""):
                self.mode = fetch_mode
                sessions.append(self)

            def open(self):
                return None

            def process_alive(self):
                return True

            def reconnect(self):
                return None

            def drop_sockets(self):
                return None

            def close(self):
                return None

        def runner(current, session, sleep, sport_ids=None, loop_floor=None):
            asked.append(sport_ids)
            deadline = time.monotonic() + 2
            while len(sessions) < 3 and time.monotonic() < deadline:
                time.sleep(0.005)
            current._stop.set()

        with (
            patch.object(goldbet_live, "CdpSession", Fake),
            patch.object(goldbet_live, "run_session", runner),
        ):
            goldbet_live.run_browser(source)
        self.assertEqual(len(sessions), 3)
        self.assertTrue(all(session.mode == "browser" for session in sessions))
        self.assertEqual(sorted(asked), [(1,), (2,), (5,)])


    def test_an_unknown_source_mode_reads_through_the_browser(self):
        source = GoldbetLiveSource(runner=lambda _source: None, fetch_mode="nope")
        self.assertEqual(source.fetch_mode, "browser")

    def test_one_edge_keeps_the_sports_from_the_settings(self):
        soccer_only = GoldbetLiveSource(runner=lambda _source: None, sports=("Soccer",))
        self.assertEqual(goldbet_live._id_groups(soccer_only), (((1,), soccer_only.interval),))
        every_sport = GoldbetLiveSource(runner=lambda _source: None)
        self.assertEqual(
            goldbet_live._id_groups(every_sport),
            (((2,), goldbet_live.BASKETBALL_OVERVIEW_PAUSE), ((1, 5), every_sport.interval)),
        )



if __name__ == "__main__":
    unittest.main()

