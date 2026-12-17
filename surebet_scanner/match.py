"""Groups events of the same sport.

Above the threshold is auto-linked, the middle waits for an alias, and below is
unlinked. One event enters only one family per book.
"""

from __future__ import annotations

import json
import logging
from dataclasses import dataclass, field, replace
from pathlib import Path

from .config import DEFAULT_SCORE_TOLERANCE, DEFAULT_SCORE_TOLERANCE_BY_SPORT
from .models import AWAY_TOTAL, EUROPEAN_HANDICAP, GAME_SPREAD, HOME_TOTAL, SET_SPREAD, SPREAD, Quote
from .names import (
    clash,
    player_score,
    scores_agree,
    scores_compatible,
    sport_player_score,
    swap_score_text,
    tokens,
)

logger = logging.getLogger("surebet")

AUTO = 0.82
REVIEW = 0.45
LEAGUE_BONUS = 0.05
HIGH_SIDE = 0.90
ONE_SIDE_BONUS = 0.45
MIN_OTHER_SIDE = 0.60
FORCED_SCORE = 0.85
PENDING_CAP = AUTO - 0.01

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


@dataclass(frozen=True)
class Unmatched:
    """An event no event of the other book took, and the closest one it could have taken.

    The reason says which rule refused it, so a missing match is read from the log
    instead of guessed: `no_candidate` (the other book has no event in the sport),
    `name_below_review` (the names are too different to even ask — checked before
    the score), `score_disagree` (the names fit but the scores do not),
    `pending_alias` (close enough to ask an operator, not close enough to link) and
    `already_matched` (the counterpart went to another event first).
    """

    event: RawEvent
    reason: str
    nearest: RawEvent | None = None
    score: float = 0.0

    def text(self) -> str:
        """One log line: the event, why it is alone, and the closest name pair."""
        event = self.event
        head = (
            f"{event.book} {event.sport} \"{event.home} - {event.away}\" "
            f"league={event.league or '-'} score={event.score or '-'} "
            f"#{event.source_event_id} reason={self.reason}"
        )
        if self.nearest is None:
            return head + " nearest=-"
        return (
            head
            + f" nearest={self.nearest.uid} \"{self.nearest.home} - {self.nearest.away}\""
            + f" name={self.score:.3f}"
        )


@dataclass(frozen=True)
class Candidate:
    """A pair of events of two books that only a name resolver can decide.

    The score already agrees, the sport is the same and no marker contradicts the
    pair, so the only thing left is the name, which is what a resolver reads.
    """

    sport: str
    left: RawEvent
    right: RawEvent
    score: float


@dataclass(frozen=True)
class PairComparison:
    sport: str
    left: RawEvent
    right: RawEvent
    score: float
    flipped: bool
    agree: bool
    marker: str


@dataclass
class MatchedEvent:
    id: str
    sport: str
    league: str
    home: str
    away: str
    quotes: list[Quote]
    scores: dict[str, str]
    raw_names: dict[str, tuple[str, str]] = field(default_factory=dict)
    source_ids: dict[str, str] = field(default_factory=dict)
    flipped: dict[str, bool] = field(default_factory=dict)


@dataclass
class _Member:
    event: RawEvent
    flipped: bool


@dataclass
class AliasBook:
    """The alias tiers, strongest first: `manual`, `llm`, `auto`.

    `manual` is what an operator typed and always wins. `llm` is what the background
    resolver learned and is never overwritten by a score-based learning. `auto` is the
    weakest tier and only keeps names the matcher linked with a high score. `leagues`
    holds the same three tiers for competition names, and `rejects` keeps the pairs a
    resolver said are not the same team, so they are not asked again.
    """

    path: Path | None = None
    manual: dict[tuple[str, str], str] = field(default_factory=dict)
    llm: dict[tuple[str, str], str] = field(default_factory=dict)
    auto: dict[tuple[str, str], str] = field(default_factory=dict)
    leagues: dict[tuple[str, str], str] = field(default_factory=dict)
    rejects: dict[tuple[str, str, str, str], float] = field(default_factory=dict)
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
        book.llm = _rows(payload.get("llm"))
        book.auto = _rows(payload.get("auto"))
        book.leagues = _rows(payload.get("leagues"))
        book.rejects = _reject_rows(payload.get("rejects"))
        pending = payload.get("pending")
        if isinstance(pending, list):
            book.pending = [row for row in pending if isinstance(row, dict)]
        return book

    def lookup(self, book: str, raw: str) -> str | None:
        if (book, raw) in self.manual:
            return self.manual[(book, raw)]
        if (book, raw) in self.llm:
            return self.llm[(book, raw)]
        return self.auto.get((book, raw))

    def league_lookup(self, book: str, raw: str) -> str | None:
        return self.leagues.get((book, raw))

    def learn(self, book: str, raw: str, canonical: str) -> None:
        if not raw or not canonical:
            return
        if (book, raw) in self.manual or (book, raw) in self.llm or (book, raw) in self.auto:
            return
        self.auto[(book, raw)] = canonical
        self.dirty = True

    def learn_llm(self, book: str, raw: str, canonical: str) -> bool:
        """Stores what the resolver learned, below an operator and above a score.

        Nothing an operator typed is ever replaced, and a name already resolved is not
        learned again, so the same pair is asked at most once.
        """
        if not raw or not canonical:
            return False
        if (book, raw) in self.manual or (book, raw) in self.llm:
            return False
        self.llm[(book, raw)] = canonical
        self.auto.pop((book, raw), None)
        self.dirty = True
        return True

    def learn_league(self, book: str, raw: str, canonical: str) -> bool:
        if not raw or not canonical or (book, raw) in self.leagues:
            return False
        self.leagues[(book, raw)] = canonical
        self.dirty = True
        return True

    def reject(self, left: tuple[str, str], right: tuple[str, str], at: float) -> None:
        """Keeps a pair the resolver refused, so it is not asked again within the TTL."""
        key = _pair_key(left, right)
        if key in self.rejects:
            return
        self.rejects[key] = float(at)
        self.dirty = True

    def is_rejected(self, left: tuple[str, str], right: tuple[str, str], now: float, ttl: float) -> bool:
        key = _pair_key(left, right)
        at = self.rejects.get(key)
        return at is not None and now - at < ttl

    def known(self, book: str, raw: str) -> bool:
        return (book, raw) in self.manual or (book, raw) in self.llm or (book, raw) in self.auto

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
            "llm": _dump(self.llm),
            "auto": _dump(self.auto),
            "leagues": _dump(self.leagues),
            "rejects": _dump_rejects(self.rejects),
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


def _pair_key(left: tuple[str, str], right: tuple[str, str]) -> tuple[str, str, str, str]:
    """The two names of a pair in one order, so a rejection is found either way round."""
    first, second = (left, right) if left <= right else (right, left)
    return (first[0], first[1], second[0], second[1])


def _reject_rows(value: object) -> dict[tuple[str, str, str, str], float]:
    out: dict[tuple[str, str, str, str], float] = {}
    if not isinstance(value, list):
        return out
    for row in value:
        if not isinstance(row, dict):
            continue
        try:
            key = (str(row["left_book"]), str(row["left_name"]), str(row["right_book"]), str(row["right_name"]))
            out[key] = float(row.get("at") or 0.0)
        except (KeyError, TypeError, ValueError):
            continue
    return out


def _dump_rejects(table: dict[tuple[str, str, str, str], float]) -> list[dict]:
    return [
        {"left_book": key[0], "left_name": key[1], "right_book": key[2], "right_name": key[3], "at": at}
        for key, at in sorted(table.items())
    ]


class EventMatcher:
    def __init__(
        self,
        aliases: AliasBook | None = None,
        score_tolerances: dict[str, int] | None = None,
    ):
        self.aliases = aliases or AliasBook()
        # Same per-sport lag table the tip score gate uses (Soccer exact, Basketball 1–2).
        self.score_tolerances = dict(DEFAULT_SCORE_TOLERANCE_BY_SPORT)
        if score_tolerances:
            self.score_tolerances.update(
                {str(sport): int(value) for sport, value in score_tolerances.items()}
            )
        self.pending: list[Pending] = []
        # Every event this cycle that no event of the other book took, with the
        # closest candidate and the rule that refused it.
        self.unmatched: list[Unmatched] = []
        # The pairs a resolver may be asked about: the name is too far for the score,
        # the score agrees, and no marker rules the pair out.
        self.candidates: list[Candidate] = []
        self.comparisons: list[PairComparison] = []
        self.compared_goldbet: dict[str, RawEvent] = {}
        self._near: dict[str, tuple[RawEvent, float, bool, bool]] = {}

    def score_tolerance_for(self, sport: str) -> int:
        """One-side live score lag allowed when deciding whether two books agree."""
        return int(self.score_tolerances.get(sport, DEFAULT_SCORE_TOLERANCE))

    def match(self, quotes: list[Quote]) -> list[MatchedEvent]:
        events = _events(quotes)
        self.unmatched = []
        self.candidates = []
        self.comparisons = []
        self.compared_goldbet = {}
        self._near = {}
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

    def _note_near(self, left: RawEvent, right: RawEvent, value: float, agree: bool, flipped: bool) -> None:
        """Remembers the closest candidate of each side, preferring a score that agreed."""
        for me, other in ((left, right), (right, left)):
            current = self._near.get(me.uid)
            if current is None or (agree, value) > (current[2], current[1]):
                self._near[me.uid] = (other, value, agree, flipped)

    def _explain(self, events: list[RawEvent], used: set[str]) -> list[Unmatched]:
        """Why each event that no cluster took is alone."""
        rows: list[Unmatched] = []
        for event in events:
            if event.uid in used:
                continue
            near = self._near.get(event.uid)
            if near is None:
                rows.append(Unmatched(event, "no_candidate"))
                continue
            other, value, agree, flipped = near
            flip = flipped if event.book < other.book else not flipped
            marker = marker_clash(event, other, flip, self.aliases)
            if marker:
                reason = "marker_mismatch"
            elif value < REVIEW:
                # Names that do not fit must not be blamed on the score: the nearest
                # candidate is then a different match, and score_disagree was drowning
                # the real reason in drop.log (Nets → Argentine women's league, etc.).
                reason = "name_below_review"
            elif not agree:
                reason = "score_disagree"
            elif value < AUTO:
                reason = "pending_alias"
            else:
                reason = "already_matched"
            rows.append(Unmatched(event, reason, other, value))
            if agree and reason in {"name_below_review", "pending_alias"}:
                self.candidates.append(Candidate(event.sport, event, other, value))
        return rows


    def _cluster(self, sport: str, events: list[RawEvent]) -> tuple[list[MatchedEvent], list[Pending]]:
        pairs = []
        for event in events:
            if event.book == "goldbet":
                self.compared_goldbet[event.uid] = event
        for i, left in enumerate(events):
            for right in events[i + 1 :]:
                if left.book == right.book:
                    continue
                first, second = left, right
                if first.book > second.book:
                    first, second = second, first
                value, flipped, agree = explain_pair(
                    first,
                    second,
                    self.aliases,
                    tolerance=self.score_tolerance_for(sport),
                )
                marker = marker_clash(first, second, flipped, self.aliases)
                self.comparisons.append(
                    PairComparison(sport, first, second, value, flipped, agree, marker)
                )
                self._note_near(first, second, value, agree, flipped)
                if not agree or value < REVIEW:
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
        self.unmatched.extend(self._explain(events, set(index)))
        return results, pending

    def match_pinnacle_event(
        self,
        pinnacle: RawEvent,
        goldbet_events: list[RawEvent],
    ) -> tuple[MatchedEvent | None, list[PairComparison]]:
        """Choose the highest-scoring Goldbet event for one Pinnacle event."""
        comparisons: list[PairComparison] = []
        best: tuple[float, RawEvent, bool] | None = None
        best_low: tuple[float, RawEvent, bool] | None = None
        for goldbet in goldbet_events:
            value, flipped, agree = explain_pair(
                goldbet,
                pinnacle,
                self.aliases,
                tolerance=self.score_tolerance_for(pinnacle.sport),
            )
            marker = marker_clash(goldbet, pinnacle, flipped, self.aliases)
            comparisons.append(
                PairComparison(
                    pinnacle.sport, goldbet, pinnacle, value, flipped, agree, marker
                )
            )
            if marker or not agree:
                continue
            if value < AUTO:
                if value > 0 and (best_low is None or value > best_low[0]):
                    best_low = (value, goldbet, flipped)
                continue
            if best is None or value > best[0]:
                best = (value, goldbet, flipped)
        if best is None:
            if best_low is not None:
                value, goldbet, flipped = best_low
                self.candidates.append(
                    Candidate(pinnacle.sport, goldbet, pinnacle, value)
                )
            return None, comparisons
        _value, goldbet, flipped = best
        cluster = {
            goldbet.book: _Member(goldbet, False),
            pinnacle.book: _Member(pinnacle, flipped),
        }
        return self._finish(pinnacle.sport, cluster), comparisons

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
        raw_names: dict[str, tuple[str, str]] = {}
        source_ids: dict[str, str] = {}
        flipped: dict[str, bool] = {}
        for member in cluster.values():
            self.aliases.learn(member.event.book, _aligned(member, "home"), home_key)
            self.aliases.learn(member.event.book, _aligned(member, "away"), away_key)
            for quote in member.event.quotes:
                quotes.append(orient(quote, member.flipped))
            scores[member.event.book] = (
                swap_score_text(member.event.score) if member.flipped else member.event.score
            )
            raw_names[member.event.book] = (member.event.home, member.event.away)
            source_ids[member.event.book] = str(member.event.source_event_id)
            flipped[member.event.book] = bool(member.flipped)
        members = sorted(member.event.uid for member in cluster.values())
        return MatchedEvent(
            id=f"{sport}|{'|'.join(members)}",
            sport=sport,
            league=root.event.league,
            home=home_can,
            away=away_can,
            quotes=quotes,
            scores=scores,
            raw_names=raw_names,
            source_ids=source_ids,
            flipped=flipped,
        )


def refresh_match(match: MatchedEvent, quotes: list[Quote]) -> MatchedEvent | None:
    """Replaces a registered match's quotes with the board's latest ones."""
    if not match.source_ids:
        return match
    grouped: dict[tuple[str, str], list[Quote]] = {}
    for quote in quotes:
        grouped.setdefault((quote.book, str(quote.source_event_id)), []).append(quote)
    refreshed: list[Quote] = []
    scores: dict[str, str] = {}
    for book, source_id in match.source_ids.items():
        rows = grouped.get((book, source_id))
        if not rows:
            return None
        flip = bool(match.flipped.get(book, False))
        refreshed.extend(orient(quote, flip) for quote in rows)
        raw_score = next((row.score for row in rows if row.score.strip()), "")
        scores[book] = swap_score_text(raw_score) if flip else raw_score
    return replace(match, quotes=refreshed, scores=scores)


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


def _name_score(
    book_a: str,
    raw_a: str,
    book_b: str,
    raw_b: str,
    aliases: AliasBook,
    sport: str = "",
) -> float:
    alias_a = aliases.lookup(book_a, raw_a)
    alias_b = aliases.lookup(book_b, raw_b)
    if alias_a and alias_b:
        return 1.0 if alias_a.casefold() == alias_b.casefold() else 0.0
    left = alias_a or raw_a
    right = alias_b or raw_b
    return sport_player_score(sport, left, right)


def _combine(home: float, away: float) -> float:
    """The score of a fixture from the score of its two sides.

    The average alone is too kind: one side that matches perfectly would carry a pair
    whose other side is a different club. A very low side therefore caps the fixture,
    which keeps the pair out of the auto tier and leaves it for review.
    """
    best = (home + away) / 2
    low = min(home, away)
    if low < 0.4:
        best = min(best, low + 0.15)
    return best


def marker_clash(left: RawEvent, right: RawEvent, flipped: bool, aliases: AliasBook) -> str:
    """Whether the two events differ in a word that decides the fixture, and which one.

    A women's match never becomes the men's one of the same club and two age groups of
    one club never become each other, however close the rest of the name reads.
    """
    left_home = tokens(aliases.lookup(left.book, left.home) or left.home)
    left_away = tokens(aliases.lookup(left.book, left.away) or left.away)
    right_home = tokens(aliases.lookup(right.book, right.away if flipped else right.home) or right.home)
    right_away = tokens(aliases.lookup(right.book, right.home if flipped else right.away) or right.away)
    found = {clash(left_home, right_home), clash(left_away, right_away)}
    found.discard("")
    return "+".join(sorted(found))


def _league_score(left: RawEvent, right: RawEvent, aliases: AliasBook) -> float:
    a = aliases.league_lookup(left.book, left.league) or left.league
    b = aliases.league_lookup(right.book, right.league) or right.league
    return player_score(tokens(a), tokens(b))


def explain_pair(
    left: RawEvent,
    right: RawEvent,
    aliases: AliasBook,
    tolerance: int = DEFAULT_SCORE_TOLERANCE,
) -> tuple[float, bool, bool]:
    """The name score of a pair, whether it is flipped, and whether the scores agree.

    It keeps every pair, including the ones the matcher refuses, so the drop log can
    name the closest candidate and its score instead of only saying "no match".
    `tolerance` is the one-side live lag the sport allows (Soccer 0, Basketball 2).
    """
    sport = left.sport or right.sport
    direct_home = _name_score(left.book, left.home, right.book, right.home, aliases, sport)
    direct_away = _name_score(left.book, left.away, right.book, right.away, aliases, sport)
    swapped_home = _name_score(left.book, left.home, right.book, right.away, aliases, sport)
    swapped_away = _name_score(left.book, left.away, right.book, right.home, aliases, sport)
    direct = (direct_home + direct_away) / 2
    swapped = (swapped_home + swapped_away) / 2
    flipped = swapped > direct
    home, away = (swapped_home, swapped_away) if flipped else (direct_home, direct_away)
    best = _combine(home, away)
    exact = scores_agree(left.score, right.score, flipped)
    agree = exact or scores_compatible(left.score, right.score, flipped, tolerance)
    if marker_clash(left, right, flipped, aliases):
        return 0.0, flipped, agree
    if agree and best >= REVIEW:
        if _league_score(left, right, aliases) >= 0.5:
            best = min(1.0, best + LEAGUE_BONUS)
    high_side = max(home, away) >= HIGH_SIDE
    other_side = min(home, away)
    if high_side:
        best = min(1.0, best + ONE_SIDE_BONUS)
        if other_side < MIN_OTHER_SIDE:
            best = min(best, PENDING_CAP)
        elif agree:
            best = FORCED_SCORE
            agree = True
    return best, flipped, agree

