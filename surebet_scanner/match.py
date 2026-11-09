"""Groups events of the same sport.

Above the threshold is auto-linked, the middle waits for an alias, and below is
unlinked. One event enters only one family per book.
"""

from __future__ import annotations

import json
import logging
from dataclasses import dataclass, field, replace
from pathlib import Path

from .models import AWAY_TOTAL, EUROPEAN_HANDICAP, GAME_SPREAD, HOME_TOTAL, SET_SPREAD, SPREAD, Quote
from .names import player_score, scores_agree, swap_score_text, tokens

logger = logging.getLogger("surebet")

AUTO = 0.82
REVIEW = 0.45
LEAGUE_BONUS = 0.05

_FLIP_SIDE = {"Home": "Away", "Away": "Home", "1X": "X2", "X2": "1X"}
_FLIP_MARKET = {HOME_TOTAL: AWAY_TOTAL, AWAY_TOTAL: HOME_TOTAL}


@dataclass
class RawEvent:
    book: str
    sport: str
    source_event_id: str
    league: str
    home: str
    away: str
    score: str
    quotes: list[Quote]

    @property
    def uid(self) -> str:
        return f"{self.book}:{self.source_event_id}"


@dataclass
class Pending:
    sport: str
    left: str
    right: str
    score: float


@dataclass
class MatchedEvent:
    id: str
    sport: str
    league: str
    home: str
    away: str
    quotes: list[Quote]
    scores: dict[str, str]


@dataclass
class _Member:
    event: RawEvent
    flipped: bool


@dataclass
class AliasBook:
    path: Path | None = None
    manual: dict[tuple[str, str], str] = field(default_factory=dict)
    auto: dict[tuple[str, str], str] = field(default_factory=dict)
    pending: list[dict] = field(default_factory=list)
    dirty: bool = False

    @classmethod
    def load(cls, path: str | Path | None) -> "AliasBook":
        book = cls(path=Path(path) if path else None)
        if book.path is None or not book.path.exists():
            return book
        try:
            payload = json.loads(book.path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            logger.warning("could not read the aliases file")
            return book
        if not isinstance(payload, dict):
            return book
        book.manual = _rows(payload.get("manual"))
        book.auto = _rows(payload.get("auto"))
        pending = payload.get("pending")
        if isinstance(pending, list):
            book.pending = [row for row in pending if isinstance(row, dict)]
        return book

    def lookup(self, book: str, raw: str) -> str | None:
        if (book, raw) in self.manual:
            return self.manual[(book, raw)]
        return self.auto.get((book, raw))

    def learn(self, book: str, raw: str, canonical: str) -> None:
        if not raw or not canonical:
            return
        if (book, raw) in self.manual or (book, raw) in self.auto:
            return
        self.auto[(book, raw)] = canonical
        self.dirty = True

    def set_pending(self, rows: list[Pending]) -> None:
        payload = [
            {"sport": row.sport, "left": row.left, "right": row.right, "score": round(row.score, 3)}
            for row in rows[:200]
        ]
        if payload != self.pending[:200]:
            self.pending = payload
            self.dirty = True

    def save(self) -> None:
        if self.path is None or not self.dirty:
            return
        self.path.parent.mkdir(parents=True, exist_ok=True)
        body = {
            "manual": _dump(self.manual),
            "auto": _dump(self.auto),
            "pending": self.pending,
        }
        tmp = self.path.with_suffix(self.path.suffix + ".tmp")
        tmp.write_text(json.dumps(body, ensure_ascii=False, indent=2), encoding="utf-8")
        tmp.replace(self.path)
        self.dirty = False


def _rows(value: object) -> dict[tuple[str, str], str]:
    out: dict[tuple[str, str], str] = {}
    if not isinstance(value, list):
        return out
    for row in value:
        if not isinstance(row, dict):
            continue
        book = row.get("book")
        raw = row.get("raw")
        canonical = row.get("canonical")
        if book and raw and canonical:
            out[(str(book), str(raw))] = str(canonical)
    return out


def _dump(table: dict[tuple[str, str], str]) -> list[dict]:
    return [
        {"book": book, "raw": raw, "canonical": canonical}
        for (book, raw), canonical in sorted(table.items())
    ]


class EventMatcher:
    def __init__(self, aliases: AliasBook | None = None):
        self.aliases = aliases or AliasBook()
        self.pending: list[Pending] = []

    def match(self, quotes: list[Quote]) -> list[MatchedEvent]:
        events = _events(quotes)
        by_sport: dict[str, list[RawEvent]] = {}
        for event in events:
            by_sport.setdefault(event.sport, []).append(event)

        matched: list[MatchedEvent] = []
        pending: list[Pending] = []
        for sport, group in by_sport.items():
            found, waiting = self._cluster(sport, group)
            matched.extend(found)
            pending.extend(waiting)
        self.pending = pending
        self.aliases.set_pending(pending)
        self.aliases.save()
        return matched

    def _cluster(self, sport: str, events: list[RawEvent]) -> tuple[list[MatchedEvent], list[Pending]]:
        pairs = []
        for i, left in enumerate(events):
            for right in events[i + 1 :]:
                if left.book == right.book:
                    continue
                first, second = left, right
                if first.book > second.book:
                    first, second = second, first
                scored = _score_pair(first, second, self.aliases)
                if scored is None:
                    continue
                value, flipped = scored
                if value < REVIEW:
                    continue
                pairs.append((value, first, second, flipped))
        pairs.sort(key=lambda item: (-item[0], item[1].uid, item[2].uid))

        clusters: list[dict[str, _Member]] = []
        index: dict[str, int] = {}
        pending: list[Pending] = []

        for value, left, right, flipped in pairs:
            left_at = index.get(left.uid)
            right_at = index.get(right.uid)
            if value < AUTO:
                if left_at is None and right_at is None:
                    pending.append(
                        Pending(
                            sport,
                            f"{left.book}:{left.home}/{left.away}",
                            f"{right.book}:{right.home}/{right.away}",
                            value,
                        )
                    )
                continue
            if left_at is not None and right_at is not None:
                continue
            if left_at is None and right_at is None:
                cluster = {
                    left.book: _Member(left, False),
                    right.book: _Member(right, flipped),
                }
                if left.book == right.book:
                    continue
                index[left.uid] = len(clusters)
                index[right.uid] = len(clusters)
                clusters.append(cluster)
                continue
            if left_at is not None and right_at is None:
                cluster = clusters[left_at]
                if right.book in cluster:
                    continue
                root_flip = cluster[left.book].flipped
                cluster[right.book] = _Member(right, root_flip ^ flipped)
                index[right.uid] = left_at
                continue
            if right_at is not None and left_at is None:
                cluster = clusters[right_at]
                if left.book in cluster:
                    continue
                root_flip = cluster[right.book].flipped
                cluster[left.book] = _Member(left, root_flip ^ flipped)
                index[left.uid] = right_at

        results = []
        for cluster in clusters:
            if len(cluster) < 2:
                continue
            results.append(self._finish(sport, cluster))
        return results, pending

    def _finish(self, sport: str, cluster: dict[str, _Member]) -> MatchedEvent:
        root = next(member for member in cluster.values() if not member.flipped)
        if all(member.flipped for member in cluster.values()):
            root = next(iter(cluster.values()))
        home_can = self.aliases.lookup(root.event.book, root.event.home) or root.event.home
        away_can = self.aliases.lookup(root.event.book, root.event.away) or root.event.away
        home_key = self.aliases.lookup(root.event.book, root.event.home) or " ".join(tokens(root.event.home))
        away_key = self.aliases.lookup(root.event.book, root.event.away) or " ".join(tokens(root.event.away))
        quotes: list[Quote] = []
        scores: dict[str, str] = {}
        for member in cluster.values():
            self.aliases.learn(member.event.book, _aligned(member, "home"), home_key)
            self.aliases.learn(member.event.book, _aligned(member, "away"), away_key)
            for quote in member.event.quotes:
                quotes.append(orient(quote, member.flipped))
            scores[member.event.book] = (
                swap_score_text(member.event.score) if member.flipped else member.event.score
            )
        members = sorted(member.event.uid for member in cluster.values())
        return MatchedEvent(
            id=f"{sport}|{'|'.join(members)}",
            sport=sport,
            league=root.event.league,
            home=home_can,
            away=away_can,
            quotes=quotes,
            scores=scores,
        )


def orient(quote: Quote, flipped: bool) -> Quote:
    if not flipped:
        return quote
    side = _FLIP_SIDE.get(quote.side, quote.side)
    market = _FLIP_MARKET.get(quote.market, quote.market)
    line = quote.line
    if quote.market in {SPREAD, SET_SPREAD, GAME_SPREAD, EUROPEAN_HANDICAP} and line is not None:
        line = -line
    return replace(
        quote,
        market=market,
        side=side,
        line=line,
        home=quote.away,
        away=quote.home,
        score=swap_score_text(quote.score),
    )


def _aligned(member: _Member, side: str) -> str:
    event = member.event
    if side == "home":
        return event.away if member.flipped else event.home
    return event.home if member.flipped else event.away


def _events(quotes: list[Quote]) -> list[RawEvent]:
    grouped: dict[tuple[str, str, str], list[Quote]] = {}
    for quote in quotes:
        grouped.setdefault((quote.book, quote.sport, quote.source_event_id), []).append(quote) # grouped by (book, sport, source_id)
    events = []
    for (book, sport, source_id), rows in grouped.items():
        head = rows[0] # every quote has the same shared information like league, home team and away team
        score = next((row.score for row in rows if row.score.strip()), "")
        events.append(
            RawEvent(book, sport, source_id, head.league, head.home, head.away, score, rows)
        )
    return events


def _name_score(book_a: str, raw_a: str, book_b: str, raw_b: str, aliases: AliasBook) -> float:
    alias_a = aliases.lookup(book_a, raw_a)
    alias_b = aliases.lookup(book_b, raw_b)
    if alias_a and alias_b:
        return 1.0 if alias_a.casefold() == alias_b.casefold() else 0.0
    left = tokens(alias_a or raw_a)
    right = tokens(alias_b or raw_b)
    return player_score(left, right)


def _score_pair(left: RawEvent, right: RawEvent, aliases: AliasBook) -> tuple[float, bool] | None:
    direct = (
        _name_score(left.book, left.home, right.book, right.home, aliases)
        + _name_score(left.book, left.away, right.book, right.away, aliases)
    ) / 2
    swapped = (
        _name_score(left.book, left.home, right.book, right.away, aliases)
        + _name_score(left.book, left.away, right.book, right.home, aliases)
    ) / 2
    flipped = swapped > direct
    best = swapped if flipped else direct
    if not scores_agree(left.score, right.score, flipped):
        return None
    if best >= REVIEW:
        league = player_score(tokens(left.league), tokens(right.league))
        if league >= 0.5:
            best = min(1.0, best + LEAGUE_BONUS)
    return best, flipped
