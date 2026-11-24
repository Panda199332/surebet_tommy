"""Learns the team names the score cannot link, with a background resolver.

The matcher hands over the pairs it could not decide. They are asked in the
background, so a slow answer never holds the scan. `same` becomes an `llm` alias and
the next cycle links the pair with no question at all; `different` is stored as a
rejection for a week so the same pair is never asked twice; `unsure` is left alone.
An operator's manual alias always wins, and a cycle never waits for the network.

Nothing is asked about a pair that is already known, rejected, or ruled out by the
sport. Everything learned is written to the same aliases file, in its own tier, so
every decision can be read and removed by hand.
"""

from __future__ import annotations

import json
import logging
import queue
import threading
import time
import urllib.error
import urllib.request

from .names import tokens

logger = logging.getLogger("surebet")

from .config import OPENAI_CHAT_URL, DEFAULT_OPENAI_MODEL

ENDPOINT = OPENAI_CHAT_URL
REJECT_TTL = 7 * 24 * 3600.0
# Below this, a "same" answer is treated as unsure and is not written to aliases.
DEFAULT_MIN_CONFIDENCE = 0.75
SYSTEM_PROMPT = (
    "You are given one live fixture from two sportsbooks: both team names, "
    "competitions and scores. Say whether they are the same match. Spelling, "
    "translations, abbreviations, sponsors and club suffixes may differ. "
    "A women's team is never the same as the men's team of the same club. "
    "A youth/U19/academy side in a youth competition is not the senior club in a "
    "senior competition. If both competitions are youth/U19/academy competitions, "
    "a U19 (or age) marker on only one team name still allows the same club. "
    'Answer only with JSON: {"same": true|false, "confidence": 0.0-1.0}'
)


class AliasResolver:
    """A queue, a few background workers and a cache of what was already decided."""

    def __init__(
        self,
        aliases,
        enabled: bool = True,
        api_key: str = "",
        model: str = DEFAULT_OPENAI_MODEL,
        timeout: float = 15.0,
        max_per_hour: int = 800,
        workers: int = 4,
        retry_max: int = 4,
        submit_limit: int = 200,
        dry_run: bool = False,
        min_confidence: float = DEFAULT_MIN_CONFIDENCE,
        ask=None,
        clock=None,
        endpoint: str = ENDPOINT,
        headers: dict[str, str] | None = None,
        provider: str = "",
    ):
        self.aliases = aliases
        self.enabled = bool(enabled)
        self.api_key = api_key or ""
        self.model = model or DEFAULT_OPENAI_MODEL
        self.timeout = max(1.0, float(timeout))
        self.max_per_hour = max(0, int(max_per_hour))
        self.workers = max(1, int(workers))
        self.retry_max = max(0, int(retry_max))
        self.submit_limit = max(1, int(submit_limit))
        self.dry_run = bool(dry_run)
        self.min_confidence = min(1.0, max(0.0, float(min_confidence)))
        self.endpoint = endpoint or ENDPOINT
        self.headers = dict(headers or {})
        self.provider = (provider or "").strip()
        self._ask = ask
        self._clock = clock or time.time
        self._queue: queue.Queue = queue.Queue(maxsize=2000)
        self._results: list[dict] = []
        self._lock = threading.Lock()
        self._budget_lock = threading.Lock()
        self._pending: set[tuple] = set()
        self._retry_at: dict[tuple, float] = {}
        self._attempts: dict[tuple, int] = {}
        self._skip: set[tuple] = set()
        self._thread: threading.Thread | None = None
        self._threads: list[threading.Thread] = []
        self._stop = threading.Event()
        self._blocked_until = 0.0
        self._auth_failed = False
        self._hour_started = 0.0
        self._asked_this_hour = 0
        self.counts = {
            "asked": 0,
            "same": 0,
            "different": 0,
            "unsure": 0,
            "failed": 0,
            "retried": 0,
            "gave_up": 0,
            "skipped": 0,
            "budget_wait": 0,
            "rate_limited": 0,
            "auth_failed": 0,
            "queued": 0,
        }

    # -- what the scanner does, never blocking the cycle --------------------
    def ready(self) -> bool:
        """Whether a question can reach a model at all."""
        return bool(self.enabled and (self.api_key or self._ask is not None))

    def submit(self, candidates) -> int:
        """Queues the undecided team pairs this cycle, within the queue and budget rules."""
        if not self.ready() or self._auth_failed:
            return 0
        now = self._clock()
        with self._lock:
            if len(self._pending) >= self._queue.maxsize:
                return 0
        queued = 0
        # Soccer then Tennis: both lose the most events to name gaps; basketball names
        # usually already link without an alias.
        def _sport_rank(sport: str) -> int:
            if sport == "Soccer":
                return 0
            if sport == "Tennis":
                return 1
            return 2

        ordered = sorted(
            candidates,
            key=lambda candidate: (
                _sport_rank(getattr(candidate, "sport", "")),
                -getattr(candidate, "score", 0.0),
                getattr(candidate, "sport", ""),
            ),
        )
        for candidate in ordered:
            for job in self._jobs(candidate, now):
                if queued >= self.submit_limit:
                    break
                key = job_key(job)
                with self._lock:
                    if key in self._skip or key in self._pending:
                        continue
                    retry_at = self._retry_at.get(key)
                    if retry_at is not None and now < retry_at:
                        continue
                try:
                    self._queue.put_nowait(job)
                except queue.Full:
                    with self._lock:
                        self.counts["skipped"] += 1
                        self.counts["queued"] += queued
                    return queued
                with self._lock:
                    self._pending.add(key)
                    self._retry_at.pop(key, None)
                queued += 1
            if queued >= self.submit_limit:
                break
        with self._lock:
            self.counts["queued"] += queued
        return queued

    def drain(self) -> int:
        """Applies what the workers decided. Called from the cycle that owns the book."""
        with self._lock:
            rows, self._results = self._results, []
        applied = 0
        now = self._clock()
        for row in rows:
            key = _row_key(row)
            with self._lock:
                self._pending.discard(key)
            if row.get("auth_failed"):
                with self._lock:
                    self.counts["auth_failed"] += 1
                self._forget(key, skip=True)
                continue
            if row["failed"]:
                with self._lock:
                    self.counts["failed"] += 1
                self._schedule_retry(key, now)
                continue
            if row["same"] is True:
                confidence = _confidence(row.get("confidence"))
                if confidence is None or confidence < self.min_confidence:
                    with self._lock:
                        self.counts["unsure"] += 1
                    self._forget(key, skip=True)
                    logger.info(
                        "alias resolver unsure %s = %s (confidence=%s need>=%s)",
                        row["left_name"],
                        row["right_name"],
                        confidence,
                        self.min_confidence,
                    )
                    applied += 1
                    continue
                with self._lock:
                    self.counts["same"] += 1
                self._forget(key, skip=self.dry_run)
                if self.dry_run:
                    logger.info(
                        "alias resolver would learn %s = %s (%s)",
                        row["left_name"],
                        row["right_name"],
                        confidence,
                    )
                    applied += 1
                    continue
                _learn_fixture(self.aliases, row)
                logger.info(
                    "alias resolver learned fixture %s = %s (%s)",
                    row["left_name"],
                    row["right_name"],
                    confidence,
                )
                applied += 1
                continue
            if row["same"] is False:
                with self._lock:
                    self.counts["different"] += 1
                self._forget(key, skip=self.dry_run)
                if not self.dry_run:
                    _reject_fixture(self.aliases, row, now)
                applied += 1
                continue
            with self._lock:
                self.counts["unsure"] += 1
            self._forget(key, skip=True)
        if applied and not self.dry_run:
            self.aliases.save()
        return applied

    def _schedule_retry(self, key: tuple, now: float) -> None:
        with self._lock:
            attempt = self._attempts.get(key, 0) + 1
            self._attempts[key] = attempt
            if attempt > self.retry_max:
                self._retry_at.pop(key, None)
                self._skip.add(key)
                self.counts["gave_up"] += 1
                return
            self._retry_at[key] = now + self._retry_delay(attempt)
            self.counts["retried"] += 1

    def _forget(self, key: tuple, *, skip: bool) -> None:
        with self._lock:
            self._retry_at.pop(key, None)
            self._attempts.pop(key, None)
            if skip:
                self._skip.add(key)

    @staticmethod
    def _retry_delay(attempt: int) -> float:
        return min(300.0, 5.0 * (2 ** max(0, attempt - 1)))

    @property
    def pending_count(self) -> int:
        with self._lock:
            return len(self._pending)

    @property
    def queue_depth(self) -> int:
        return self._queue.qsize()

    def start(self) -> None:
        if not self.enabled or self._thread is not None:
            return
        if not self.api_key and self._ask is None:
            logger.info(
                "alias resolver is idle: set OPENROUTER_API_KEY or OPENAI_API_KEY in .env "
                "(SUREBET_LLM_PROVIDER=openrouter|openai, SUREBET_LLM_RESOLVE=1, "
                "SUREBET_LLM_DRYRUN=0 to store aliases)"
            )
            return
        self._stop.clear()
        self._threads = [
            threading.Thread(target=self._run, name=f"alias-resolver-{index}", daemon=True)
            for index in range(self.workers)
        ]
        for thread in self._threads:
            thread.start()
        self._thread = self._threads[0]
        logger.info(
            "alias resolver started provider=%s model=%s endpoint=%s dry_run=%s "
            "min_confidence=%s max_per_hour=%s workers=%s",
            self.provider or "custom",
            self.model,
            self.endpoint,
            self.dry_run,
            self.min_confidence,
            self.max_per_hour,
            self.workers,
        )

    def stop(self) -> None:
        self._stop.set()
        for thread in self._threads:
            if thread.is_alive():
                thread.join(timeout=5)
        self._threads = []
        self._thread = None

    def stats(self) -> dict:
        data = dict(self.counts)
        data["queue_depth"] = self.queue_depth
        data["pending"] = self.pending_count
        with self._lock:
            data["skipped_keys"] = len(self._skip)
        return data

    # -- the wire ----------------------------------------------------------
    def _run(self) -> None:
        while not self._stop.is_set():
            if self._auth_failed:
                return
            now = self._clock()
            if now < self._blocked_until:
                self._stop.wait(min(1.0, self._blocked_until - now))
                continue
            try:
                job = self._queue.get(timeout=0.5)
            except queue.Empty:
                continue
            if self._auth_failed:
                self._requeue(job)
                return
            if not self._budget():
                with self._lock:
                    self.counts["skipped"] += 1
                    self.counts["budget_wait"] += 1
                self._requeue(job)
                self._stop.wait(1.0)
                continue
            with self._lock:
                self.counts["asked"] += 1
            answer = None
            auth_failed = False
            try:
                answer = self._ask(job) if self._ask is not None else self._post(job)
            except urllib.error.HTTPError as error:
                code = getattr(error, "code", None)
                if code in (401, 403):
                    auth_failed = True
                    self._auth_failed = True
                    logger.error(
                        "alias resolver auth failed (HTTP %s); workers stopped", code
                    )
                elif code == 429:
                    delay = _retry_after(error, 60.0)
                    self._blocked_until = max(self._blocked_until, self._clock() + delay)
                    with self._lock:
                        self.counts["rate_limited"] += 1
                    logger.warning("alias resolver rate limited; waiting %.0fs", delay)
                    self._requeue(job)
                    continue
                else:
                    logger.warning("alias resolver request failed (HTTP %s)", code)
            except Exception:
                logger.warning("alias resolver request failed")
            row = {
                "left_book": job["left_book"],
                "left_name": job["left_name"],
                "right_book": job["right_book"],
                "right_name": job["right_name"],
                "left_home": job["left_home"],
                "left_away": job["left_away"],
                "right_home": job["right_home"],
                "right_away": job["right_away"],
                "home_canonical": job["home_canonical"],
                "away_canonical": job["away_canonical"],
                "confidence": None,
                "same": None,
                "failed": False,
                "auth_failed": auth_failed,
            }
            if auth_failed or answer is None:
                row["failed"] = True
            else:
                row["same"] = answer.get("same") if isinstance(answer, dict) else None
                row["confidence"] = answer.get("confidence") if isinstance(answer, dict) else None
            with self._lock:
                self._results.append(row)

    def _requeue(self, job: dict) -> bool:
        """Puts a job back when the budget or the server asks us to wait."""
        try:
            self._queue.put(job, timeout=1.0)
            return True
        except queue.Full:
            key = job_key(job)
            with self._lock:
                self._pending.discard(key)
            self._schedule_retry(key, self._clock())
            return False

    def _budget(self) -> bool:
        """At most `max_per_hour` questions, measured over a rolling hour."""
        if self.max_per_hour <= 0:
            return False
        with self._budget_lock:
            now = self._clock()
            if now - self._hour_started >= 3600:
                self._hour_started = now
                self._asked_this_hour = 0
            if self._asked_this_hour >= self.max_per_hour:
                return False
            self._asked_this_hour += 1
            return True


    # -- one job per fixture: both teams + leagues + scores go to the model --
    def _jobs(self, candidate, now: float) -> list[dict]:
        left, right = candidate.left, candidate.right
        if left.sport != right.sport:
            return []
        left_home = str(left.home or "").strip()
        left_away = str(left.away or "").strip()
        right_home = str(right.home or "").strip()
        right_away = str(right.away or "").strip()
        if not left_home or not left_away or not right_home or not right_away:
            return []
        home_known = self.aliases.known(left.book, left_home) and self.aliases.known(
            right.book, right_home
        )
        away_known = self.aliases.known(left.book, left_away) and self.aliases.known(
            right.book, right_away
        )
        if home_known and away_known:
            return []
        if self.aliases.is_rejected(
            (left.book, left_home), (right.book, right_home), now, REJECT_TTL
        ) or self.aliases.is_rejected(
            (left.book, left_away), (right.book, right_away), now, REJECT_TTL
        ):
            return []
        return [
            {
                "sport": left.sport,
                "left_league": left.league,
                "right_league": right.league,
                "left_score": left.score,
                "right_score": right.score,
                "left_book": left.book,
                "right_book": right.book,
                "left_home": left_home,
                "left_away": left_away,
                "right_home": right_home,
                "right_away": right_away,
                "left_name": f"{left_home} / {left_away}",
                "right_name": f"{right_home} / {right_away}",
                "home_canonical": " ".join(tokens(left_home)) or left_home.casefold(),
                "away_canonical": " ".join(tokens(left_away)) or left_away.casefold(),
            }
        ]

    def _post(self, job: dict) -> dict:
        """Asks the model about one fixture and returns its verdict."""
        body = {
            "model": self.model,
            "temperature": 0,
            "response_format": {"type": "json_object"},
            "messages": [
                {"role": "system", "content": SYSTEM_PROMPT},
                {
                    "role": "user",
                    "content": json.dumps(
                        {
                            "sport": job["sport"],
                            "left": {
                                "league": job["left_league"],
                                "score": job.get("left_score") or "",
                                "home": job["left_home"],
                                "away": job["left_away"],
                            },
                            "right": {
                                "league": job["right_league"],
                                "score": job.get("right_score") or "",
                                "home": job["right_home"],
                                "away": job["right_away"],
                            },
                        },
                        ensure_ascii=False,
                    ),
                },
            ],
        }
        headers = {
            "authorization": "Bearer " + self.api_key,
            "content-type": "application/json",
        }
        headers.update(self.headers)
        request = urllib.request.Request(
            self.endpoint,
            data=json.dumps(body).encode("utf-8"),
            headers=headers,
            method="POST",
        )
        try:
            with urllib.request.urlopen(request, timeout=self.timeout) as response:
                payload = json.loads(response.read().decode("utf-8", "replace"))
        except urllib.error.HTTPError:
            raise
        choices = payload.get("choices") or [{}]
        message = choices[0].get("message") if isinstance(choices[0], dict) else {}
        content = (message or {}).get("content") or "{}"
        return json.loads(content)


def job_key(job: dict) -> tuple:
    """The fixture a job is about, so the same pair is never queued twice."""
    return (job["left_book"], job["left_name"], job["right_book"], job["right_name"])


def _row_key(row: dict) -> tuple:
    """The fixture a drained row is about, so its pending slot is released."""
    return (row["left_book"], row["left_name"], row["right_book"], row["right_name"])


def _learn_fixture(aliases, row: dict) -> None:
    """Writes both team names of a same-fixture answer into the llm alias tier."""
    aliases.learn_llm(row["left_book"], row["left_home"], row["home_canonical"])
    aliases.learn_llm(row["right_book"], row["right_home"], row["home_canonical"])
    aliases.learn_llm(row["left_book"], row["left_away"], row["away_canonical"])
    aliases.learn_llm(row["right_book"], row["right_away"], row["away_canonical"])


def _reject_fixture(aliases, row: dict, now: float) -> None:
    """Remembers both team pairs as different so the fixture is not asked again."""
    aliases.reject(
        (row["left_book"], row["left_home"]),
        (row["right_book"], row["right_home"]),
        now,
    )
    aliases.reject(
        (row["left_book"], row["left_away"]),
        (row["right_book"], row["right_away"]),
        now,
    )


def _retry_after(error: object, default: float) -> float:
    """Honours a Retry-After header when one is sent, capped at five minutes."""
    headers = getattr(error, "headers", None)
    value = None
    if headers is not None:
        try:
            value = headers.get("Retry-After")
        except Exception:
            value = None
    try:
        seconds = float(value)
    except (TypeError, ValueError):
        return default
    return max(1.0, min(300.0, seconds))


def _confidence(value: object) -> float | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None
