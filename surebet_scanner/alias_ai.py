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

ENDPOINT = "https://api.openai.com/v1/chat/completions"
REJECT_TTL = 7 * 24 * 3600.0
# Below this, a "same" answer is treated as unsure and is not written to aliases.
DEFAULT_MIN_CONFIDENCE = 0.85
SYSTEM_PROMPT = (
    "You are given one team from two sportsbooks, with the sport and the competition. "
    "Say whether the two names are the same team. Spelling, translations, "
    "abbreviations, sponsors and club suffixes may differ. A women's team, a reserve "
    "team and a youth team are never the same as the senior team. Answer only with "
    'JSON: {"same": true|false, "confidence": 0.0-1.0}'
)


class AliasResolver:
    """A queue, one background worker and a cache of what was already decided."""

    def __init__(
        self,
        aliases,
        enabled: bool = True,
        api_key: str = "",
        model: str = "gpt-4o-mini",
        timeout: float = 15.0,
        max_per_hour: int = 120,
        dry_run: bool = False,
        min_confidence: float = DEFAULT_MIN_CONFIDENCE,
        ask=None,
        clock=None,
        endpoint: str = ENDPOINT,
    ):
        self.aliases = aliases
        self.enabled = bool(enabled)
        self.api_key = api_key or ""
        self.model = model or "gpt-4o-mini"
        self.timeout = max(1.0, float(timeout))
        self.max_per_hour = max(0, int(max_per_hour))
        self.dry_run = bool(dry_run)
        self.min_confidence = min(1.0, max(0.0, float(min_confidence)))
        self.endpoint = endpoint
        self._ask = ask
        self._clock = clock or time.time
        self._queue: queue.Queue = queue.Queue(maxsize=2000)
        self._results: list[dict] = []
        self._lock = threading.Lock()
        self._seen: set[tuple] = set()
        self._thread: threading.Thread | None = None
        self._stop = threading.Event()
        self._hour_started = 0.0
        self._asked_this_hour = 0
        self.counts = {
            "asked": 0,
            "same": 0,
            "different": 0,
            "unsure": 0,
            "failed": 0,
            "skipped": 0,
            "queued": 0,
        }

    # -- what the scanner does, never blocking the cycle --------------------
    def ready(self) -> bool:
        """Whether a question can reach a model at all."""
        return bool(self.enabled and (self.api_key or self._ask is not None))

    def submit(self, candidates) -> int:
        """Queues the undecided team pairs of this cycle, each pair at most once."""
        if not self.ready():
            return 0
        now = self._clock()
        queued = 0
        for candidate in candidates:
            for job in self._jobs(candidate, now):
                key = job_key(job)
                with self._lock:
                    if key in self._seen:
                        continue
                    self._seen.add(key)
                try:
                    self._queue.put_nowait(job)
                except queue.Full:
                    with self._lock:
                        self._seen.discard(key)
                    self.counts["skipped"] += 1
                    continue
                queued += 1
        self.counts["queued"] += queued
        return queued

    def drain(self) -> int:
        """Applies what the worker decided. Called from the cycle that owns the book."""
        with self._lock:
            rows, self._results = self._results, []
        applied = 0
        now = self._clock()
        for row in rows:
            if row["failed"]:
                self.counts["failed"] += 1
                continue
            if row["same"] is True:
                confidence = _confidence(row.get("confidence"))
                if confidence is None or confidence < self.min_confidence:
                    self.counts["unsure"] += 1
                    logger.info(
                        "alias resolver unsure %s = %s (confidence=%s need>=%s)",
                        row["left_name"],
                        row["right_name"],
                        confidence,
                        self.min_confidence,
                    )
                    applied += 1
                    continue
                self.counts["same"] += 1
                if self.dry_run:
                    logger.info(
                        "alias resolver would learn %s = %s (%s)",
                        row["left_name"],
                        row["right_name"],
                        confidence,
                    )
                    applied += 1
                    continue
                self.aliases.learn_llm(row["left_book"], row["left_name"], row["canonical"])
                self.aliases.learn_llm(row["right_book"], row["right_name"], row["canonical"])
                logger.info(
                    "alias resolver learned %s = %s (%s)",
                    row["left_name"],
                    row["right_name"],
                    confidence,
                )
                applied += 1
                continue
            if row["same"] is False:
                self.counts["different"] += 1
                if not self.dry_run:
                    self.aliases.reject(
                        (row["left_book"], row["left_name"]),
                        (row["right_book"], row["right_name"]),
                        now,
                    )
                applied += 1
                continue
            self.counts["unsure"] += 1
        if applied and not self.dry_run:
            self.aliases.save()
        return applied

    def start(self) -> None:
        if not self.enabled or self._thread is not None:
            return
        if not self.api_key and self._ask is None:
            logger.info(
                "alias resolver is idle: set OPENAI_API_KEY in .env "
                "(SUREBET_LLM_RESOLVE=1, SUREBET_LLM_DRYRUN=0 to store aliases)"
            )
            return
        self._stop.clear()
        self._thread = threading.Thread(target=self._run, name="alias-resolver", daemon=True)
        self._thread.start()
        logger.info(
            "alias resolver started model=%s dry_run=%s min_confidence=%s max_per_hour=%s",
            self.model,
            self.dry_run,
            self.min_confidence,
            self.max_per_hour,
        )

    def stop(self) -> None:
        self._stop.set()
        thread = self._thread
        if thread is not None and thread.is_alive():
            thread.join(timeout=5)
        self._thread = None

    def stats(self) -> dict:
        return dict(self.counts)

    # -- the wire ----------------------------------------------------------
    def _run(self) -> None:
        while not self._stop.is_set():
            try:
                job = self._queue.get(timeout=0.5)
            except queue.Empty:
                continue
            if not self._budget():
                self.counts["skipped"] += 1
                continue
            self.counts["asked"] += 1
            try:
                answer = self._ask(job) if self._ask is not None else self._post(job)
            except Exception:
                logger.warning("alias resolver request failed")
                answer = None
            row = {
                "left_book": job["left_book"],
                "left_name": job["left_name"],
                "right_book": job["right_book"],
                "right_name": job["right_name"],
                "canonical": job["canonical"],
                "confidence": None,
                "same": None,
                "failed": False,
            }
            if answer is None:
                row["failed"] = True
            else:
                row["same"] = answer.get("same") if isinstance(answer, dict) else None
                row["confidence"] = answer.get("confidence") if isinstance(answer, dict) else None
            with self._lock:
                self._results.append(row)

    def _budget(self) -> bool:
        """At most `max_per_hour` questions, measured over a rolling hour."""
        if self.max_per_hour <= 0:
            return False
        now = self._clock()
        if now - self._hour_started >= 3600:
            self._hour_started = now
            self._asked_this_hour = 0
        if self._asked_this_hour >= self.max_per_hour:
            return False
        self._asked_this_hour += 1
        return True


    # -- one job per team, so a learned name is reused by every later fixture --
    def _jobs(self, candidate, now: float) -> list[dict]:
        left, right = candidate.left, candidate.right
        if left.sport != right.sport:
            return []
        jobs = []
        for left_name, right_name in ((left.home, right.home), (left.away, right.away)):
            left_name = str(left_name or "").strip()
            right_name = str(right_name or "").strip()
            if not left_name or not right_name:
                continue
            if self.aliases.known(left.book, left_name) and self.aliases.known(right.book, right_name):
                continue
            if self.aliases.is_rejected(
                (left.book, left_name), (right.book, right_name), now, REJECT_TTL
            ):
                continue
            jobs.append(
                {
                    "sport": left.sport,
                    "left_league": left.league,
                    "right_league": right.league,
                    "left_book": left.book,
                    "left_name": left_name,
                    "right_book": right.book,
                    "right_name": right_name,
                    "canonical": " ".join(tokens(left_name)) or left_name.casefold(),
                }
            )
        return jobs

    def _post(self, job: dict) -> dict:
        """Asks the model about one team and returns its verdict."""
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
                            "left_league": job["left_league"],
                            "right_league": job["right_league"],
                            "left_name": job["left_name"],
                            "right_name": job["right_name"],
                        },
                        ensure_ascii=False,
                    ),
                },
            ],
        }
        request = urllib.request.Request(
            self.endpoint,
            data=json.dumps(body).encode("utf-8"),
            headers={
                "authorization": "Bearer " + self.api_key,
                "content-type": "application/json",
            },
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
    """The pair a job is about, so the same pair is never queued twice."""
    return (job["left_book"], job["left_name"], job["right_book"], job["right_name"])


def _confidence(value: object) -> float | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None
