"""Tests for the background alias resolver.

The network is replaced by a fake `ask`, so every rule of the queue, the cache and
the tiers is checked without a single request. One fixture is one job: both teams
are learned or rejected together.
"""

import tempfile
import time
import unittest
import urllib.error
from decimal import Decimal
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace

from surebet_scanner.alias_ai import SYSTEM_PROMPT, AliasResolver
from surebet_scanner.match import AliasBook, EventMatcher, RawEvent
from surebet_scanner.models import Quote

NOW = datetime(2026, 10, 20, 3, 0, tzinfo=timezone.utc)


def event(book, home, away="Rival", sport="Basketball", league="UAAP", score=""):
    return RawEvent(book, sport, book + "-1", league, home, away, score, [])


def candidate(left, right, score=0.5):
    return SimpleNamespace(left=left, right=right, score=score, sport=left.sport)


def drain_until(resolver, expected=1, timeout=3.0):
    """Waits for the worker, then applies what it decided."""
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if resolver.drain() >= expected:
            return True
        time.sleep(0.02)
    return False


class ResolverTests(unittest.TestCase):
    def test_a_same_answer_learns_both_teams_and_never_asks_again(self):
        book = AliasBook()
        asked = []

        def ask(job):
            asked.append(job)
            return {"same": True, "confidence": 0.93}

        resolver = AliasResolver(book, ask=ask)
        pair = candidate(event("goldbet", "Ateneo", "La Salle"), event("pinnacle", "ADMU", "DLSU"))
        self.assertEqual(resolver.submit([pair]), 1)
        resolver.start()
        try:
            self.assertTrue(drain_until(resolver, 1))
        finally:
            resolver.stop()
        self.assertEqual(book.lookup("goldbet", "Ateneo"), "ateneo")
        self.assertEqual(book.lookup("pinnacle", "ADMU"), "ateneo")
        self.assertEqual(book.lookup("goldbet", "La Salle"), "la salle")
        self.assertEqual(book.lookup("pinnacle", "DLSU"), "la salle")
        self.assertEqual(len(asked), 1)
        self.assertEqual(asked[0]["left_home"], "Ateneo")
        self.assertEqual(asked[0]["right_away"], "DLSU")
        again = candidate(event("goldbet", "Ateneo", "La Salle"), event("pinnacle", "ADMU", "DLSU"))
        self.assertEqual(resolver.submit([again]), 0)

    def test_fixture_job_carries_leagues_and_scores(self):
        book = AliasBook()
        asked = []

        def ask(job):
            asked.append(job)
            return {"same": True, "confidence": 0.9}

        resolver = AliasResolver(book, ask=ask)
        pair = candidate(
            event("goldbet", "Bodoe", "Glimt U19", sport="Soccer", league="Norway U19", score="1-0"),
            event("pinnacle", "Bodo", "Glimt", sport="Soccer", league="Norway Youth", score="1-0"),
        )
        self.assertEqual(resolver.submit([pair]), 1)
        resolver.start()
        try:
            self.assertTrue(drain_until(resolver, 1))
        finally:
            resolver.stop()
        self.assertEqual(asked[0]["left_league"], "Norway U19")
        self.assertEqual(asked[0]["right_league"], "Norway Youth")
        self.assertEqual(asked[0]["left_score"], "1-0")
        self.assertEqual(asked[0]["right_score"], "1-0")
        self.assertIn("youth/U19", SYSTEM_PROMPT)

    def test_a_learned_pair_links_on_the_next_cycle(self):
        book = AliasBook()
        for raw_book, raw, canonical in (
            ("goldbet", "Ateneo", "ateneo"),
            ("pinnacle", "ADMU", "ateneo"),
            ("goldbet", "La Salle", "la salle"),
            ("pinnacle", "DLSU", "la salle"),
        ):
            book.learn_llm(raw_book, raw, canonical)
        quotes = []
        for book_name, event_id, home, away in (
            ("goldbet", "1", "Ateneo", "La Salle"),
            ("pinnacle", "9", "ADMU", "DLSU"),
        ):
            for side, price in (("Home", "2.00"), ("Away", "2.00")):
                quotes.append(
                    Quote(
                        book=book_name,
                        sport="Basketball",
                        source_event_id=event_id,
                        league="UAAP",
                        home=home,
                        away=away,
                        period="FT",
                        market="Moneyline",
                        line=None,
                        side=side,
                        odds=Decimal(price),
                        score="",
                        received_at=NOW,
                    )
                )
        matched = EventMatcher(book).match(quotes)
        self.assertEqual(len(matched), 1)
        self.assertEqual(matched[0].home.casefold(), "ateneo")

    def test_soccer_candidates_are_queued_before_other_sports(self):
        book = AliasBook()
        asked = []

        def ask(job):
            asked.append(job["sport"])
            return {"same": False, "confidence": 0.9}

        resolver = AliasResolver(book, ask=ask, submit_limit=2)
        basketball = candidate(
            event("goldbet", "Lakers", "Celtics", sport="Basketball"),
            event("pinnacle", "LAL", "BOS", sport="Basketball"),
            score=0.9,
        )
        soccer = candidate(
            event("goldbet", "Inter", "Milan", sport="Soccer", league="Serie A"),
            event("pinnacle", "Internazionale", "AC Milan", sport="Soccer", league="Serie A"),
            score=0.5,
        )
        # Basketball scores higher, but Soccer must fill the submit budget first.
        self.assertEqual(resolver.submit([basketball, soccer]), 2)
        resolver.start()
        try:
            self.assertTrue(drain_until(resolver, 2))
        finally:
            resolver.stop()
        self.assertEqual(asked, ["Soccer", "Basketball"])

    def test_tennis_candidates_are_queued_before_basketball(self):
        book = AliasBook()
        asked = []

        def ask(job):
            asked.append(job["sport"])
            return {"same": False, "confidence": 0.9}

        resolver = AliasResolver(book, ask=ask, submit_limit=2)
        basketball = candidate(
            event("goldbet", "Lakers", "Celtics", sport="Basketball"),
            event("pinnacle", "LAL", "BOS", sport="Basketball"),
            score=0.9,
        )
        tennis = candidate(
            event("goldbet", "Van Wyk, K", "Bondioli, F", sport="Tennis", league="ITF"),
            event("pinnacle", "Karen Van Wyk", "Federico Bondioli", sport="Tennis", league="ITF"),
            score=0.5,
        )
        self.assertEqual(resolver.submit([basketball, tennis]), 2)
        resolver.start()
        try:
            self.assertTrue(drain_until(resolver, 2))
        finally:
            resolver.stop()
        self.assertEqual(asked, ["Tennis", "Basketball"])

    def test_a_different_answer_is_kept_and_not_asked_again(self):
        book = AliasBook()

        def ask(job):
            return {"same": False, "confidence": 0.8}

        resolver = AliasResolver(book, ask=ask)
        pair = candidate(event("goldbet", "Ateneo", "La Salle"), event("pinnacle", "ADMU", "DLSU"))
        resolver.submit([pair])
        resolver.start()
        try:
            self.assertTrue(drain_until(resolver, 1))
        finally:
            resolver.stop()
        self.assertEqual(book.llm, {})
        self.assertTrue(
            book.is_rejected(("goldbet", "Ateneo"), ("pinnacle", "ADMU"), time.time(), 3600)
        )
        self.assertTrue(
            book.is_rejected(("goldbet", "La Salle"), ("pinnacle", "DLSU"), time.time(), 3600)
        )
        self.assertEqual(resolver.submit([pair]), 0)
        self.assertEqual(resolver.stats()["different"], 1)

    def test_a_dry_run_learns_nothing(self):
        book = AliasBook()
        resolver = AliasResolver(
            book, ask=lambda job: {"same": True, "confidence": 0.9}, dry_run=True
        )
        resolver.submit([candidate(event("goldbet", "A"), event("pinnacle", "B"))])
        resolver.start()
        try:
            drain_until(resolver, 1)
        finally:
            resolver.stop()
        self.assertEqual(book.llm, {})
        self.assertEqual(resolver.stats()["same"], 1)

    def test_low_confidence_same_is_not_learned(self):
        book = AliasBook()
        resolver = AliasResolver(
            book, ask=lambda job: {"same": True, "confidence": 0.5}, min_confidence=0.75
        )
        resolver.submit([candidate(event("goldbet", "A"), event("pinnacle", "B"))])
        resolver.start()
        try:
            self.assertTrue(drain_until(resolver, 1))
        finally:
            resolver.stop()
        self.assertEqual(book.llm, {})
        self.assertEqual(resolver.stats()["unsure"], 1)
        self.assertEqual(resolver.stats()["same"], 0)

    def test_no_key_and_no_ask_leaves_the_resolver_idle(self):
        resolver = AliasResolver(AliasBook())
        resolver.start()
        self.assertIsNone(resolver._thread)

    def test_a_disabled_resolver_queues_nothing(self):
        resolver = AliasResolver(AliasBook(), enabled=False, ask=lambda job: None)
        pair = candidate(event("goldbet", "A"), event("pinnacle", "B"))
        self.assertEqual(resolver.submit([pair]), 0)

    def test_a_failed_request_is_counted_and_learns_nothing(self):
        book = AliasBook()

        def ask(job):
            raise OSError("network down")

        resolver = AliasResolver(book, ask=ask)
        resolver.submit([candidate(event("goldbet", "Ateneo"), event("pinnacle", "ADMU"))])
        resolver.start()
        try:
            drain_until(resolver, 1)
        finally:
            resolver.stop()
        self.assertEqual(book.llm, {})
        self.assertEqual(resolver.stats()["failed"], 1)

    def test_the_budget_stops_asking(self):
        resolver = AliasResolver(
            AliasBook(), ask=lambda job: {"same": True}, max_per_hour=0, workers=1
        )
        resolver.submit([candidate(event("goldbet", "A"), event("pinnacle", "B"))])
        resolver.start()
        try:
            self.assertFalse(drain_until(resolver, 1, timeout=0.5))
        finally:
            resolver.stop()
        self.assertGreaterEqual(resolver.stats()["skipped"], 1)
        self.assertEqual(resolver.stats()["asked"], 0)


class _Clock:
    """A movable clock so the budget and backoff rules can be tested without waiting."""

    def __init__(self, now=1000.0):
        self.now = now

    def __call__(self):
        return self.now


class RetryTests(unittest.TestCase):
    def test_an_unsure_answer_is_not_asked_again(self):
        book = AliasBook()
        asked = []

        def ask(job):
            asked.append(job["left_name"])
            return {"same": True, "confidence": 0.4}

        resolver = AliasResolver(book, ask=ask, min_confidence=0.75)
        pair = candidate(event("goldbet", "A"), event("pinnacle", "B"))
        resolver.submit([pair])
        resolver.start()
        try:
            self.assertTrue(drain_until(resolver, 1))
        finally:
            resolver.stop()
        self.assertEqual(len(asked), 1)
        self.assertEqual(resolver.stats()["unsure"], 1)
        self.assertEqual(resolver.submit([pair]), 0)

    def test_a_budget_blocked_job_is_requeued_not_lost(self):
        book = AliasBook()
        clock = _Clock()
        asked = []

        def ask(job):
            asked.append(job["left_name"])
            return {"same": True, "confidence": 0.9}

        resolver = AliasResolver(book, ask=ask, max_per_hour=1, workers=1, clock=clock)
        first = candidate(event("goldbet", "A", "C"), event("pinnacle", "B", "D"))
        second = candidate(event("goldbet", "E", "G"), event("pinnacle", "F", "H"))
        resolver.submit([first, second])
        resolver.start()
        try:
            self.assertTrue(drain_until(resolver, 1, timeout=2.0))
            self.assertEqual(len(asked), 1)
            self.assertGreaterEqual(resolver.queue_depth, 1)
            clock.now += 3601.0
            self.assertTrue(drain_until(resolver, 1, timeout=3.0))
        finally:
            resolver.stop()
        self.assertEqual(len(asked), 2)
        self.assertGreaterEqual(resolver.stats()["budget_wait"], 1)

    def test_a_rate_limit_waits_then_asks_again(self):
        book = AliasBook()
        clock = _Clock()
        calls = []

        def ask(job):
            calls.append(job["left_name"])
            if len(calls) == 1:
                raise urllib.error.HTTPError(
                    "https://api.openai.com",
                    429,
                    "Too Many Requests",
                    {"Retry-After": "2"},
                    None,
                )
            return {"same": True, "confidence": 0.9}

        resolver = AliasResolver(book, ask=ask, workers=1, clock=clock)
        pair = candidate(event("goldbet", "A", "C"), event("pinnacle", "B", "D"))
        resolver.submit([pair])
        resolver.start()
        try:
            deadline = time.monotonic() + 2.0
            while time.monotonic() < deadline and resolver.stats()["rate_limited"] < 1:
                time.sleep(0.02)
            self.assertEqual(resolver.stats()["rate_limited"], 1)
            clock.now += 3.0
            self.assertTrue(drain_until(resolver, 1, timeout=3.0))
        finally:
            resolver.stop()
        self.assertEqual(len(calls), 2)
        self.assertEqual(book.lookup("goldbet", "A"), "a")
        self.assertEqual(book.lookup("goldbet", "C"), "c")

    def test_an_auth_failure_stops_the_workers_and_blocks_submit(self):
        book = AliasBook()

        def ask(job):
            raise urllib.error.HTTPError(
                "https://api.openai.com", 401, "Unauthorized", {}, None
            )

        resolver = AliasResolver(book, ask=ask, workers=2)
        pair = candidate(event("goldbet", "A"), event("pinnacle", "B"))
        resolver.submit([pair])
        resolver.start()
        try:
            deadline = time.monotonic() + 2.0
            while time.monotonic() < deadline and not resolver._auth_failed:
                time.sleep(0.02)
            self.assertTrue(resolver._auth_failed)
            resolver.drain()
        finally:
            resolver.stop()
        self.assertEqual(resolver.stats()["auth_failed"], 1)
        self.assertEqual(resolver.submit([pair]), 0)


class AliasFileTests(unittest.TestCase):
    def test_the_llm_tier_and_the_rejections_survive_a_save(self):
        folder = tempfile.mkdtemp()
        path = Path(folder) / "aliases.json"
        book = AliasBook.load(path)
        book.learn_llm("goldbet", "Ateneo", "ateneo")
        book.reject(("goldbet", "A"), ("pinnacle", "B"), 100.0)
        book.save()
        loaded = AliasBook.load(path)
        self.assertEqual(loaded.lookup("goldbet", "Ateneo"), "ateneo")
        self.assertTrue(loaded.is_rejected(("pinnacle", "B"), ("goldbet", "A"), 200.0, 3600))

    def test_an_operator_alias_is_never_replaced_by_a_learned_one(self):
        book = AliasBook()
        book.manual[("goldbet", "Ateneo")] = "operator"
        self.assertFalse(book.learn_llm("goldbet", "Ateneo", "ateneo"))
        self.assertEqual(book.lookup("goldbet", "Ateneo"), "operator")


if __name__ == "__main__":
    unittest.main()
