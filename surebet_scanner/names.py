"""Team name normalization and score comparison."""

from __future__ import annotations

import re
import unicodedata

_SPACE = re.compile(r"[^a-z0-9\s]+")
_SCORE = re.compile(r"^\s*(\d+)\s*[-:]\s*(\d+)\s*$")
# Club words that carry no identity. Age and gender markers stay: they keep a
# youth or a women's fixture from being taken for the senior one.
_DROP = frozenset(
    {
        "fc",
        "afc",
        "sfc",
        "ac",
        "as",
        "us",
        "ss",
        "sc",
        "cf",
        "cd",
        "ud",
        "rc",
        "sd",
        "ca",
        "ec",
        "aa",
        "bc",
        "bk",
        "calcio",
        "club",
        "the",
        "team",
    }
)


def tokens(name: str) -> tuple[str, ...]:
    text = unicodedata.normalize("NFKD", name)
    text = "".join(ch for ch in text if not unicodedata.combining(ch))
    text = _SPACE.sub(" ", text.casefold())
    out = []
    for part in text.split():
        if len(part) <= 1 or part in _DROP:
            continue
        out.append(part)
    return tuple(out)


def _tokens_match(left: str, right: str) -> bool:
    """Same word through a club suffix: kepez and kepezspor, belediye and belediyespor."""
    if left == right:
        return True
    shorter, longer = (left, right) if len(left) <= len(right) else (right, left)
    return len(shorter) >= 5 and longer.startswith(shorter)


def _shared(left: tuple[str, ...], right: tuple[str, ...]) -> set[str]:
    found = set(left) & set(right)
    for word in left:
        if word in found:
            continue
        if any(_tokens_match(word, other) for other in right):
            found.add(word)
    return found


def jaccard(left: tuple[str, ...], right: tuple[str, ...]) -> float:
    a, b = set(left), set(right)
    if not a or not b:
        return 0.0
    shared = _shared(left, right)
    return len(shared) / (len(a) + len(b) - len(shared))


def player_score(left_tokens: tuple[str, ...], right_tokens: tuple[str, ...]) -> float:
    score = jaccard(left_tokens, right_tokens)
    shared = _shared(left_tokens, right_tokens)
    a, b = set(left_tokens), set(right_tokens)
    subset = a <= b or b <= a
    if subset and any(len(tok) >= 4 for tok in shared):
        score = max(score, 0.9)
    if _same_mascot_suffix(left_tokens, right_tokens) or _acronym_of(left_tokens, right_tokens):
        score = max(score, 0.9)
    # A short name that is the front of the longer one, like kepez and kepezspor:
    # one side has at most two words, so two different mascots never meet here.
    if (
        shared
        and min(len(left_tokens), len(right_tokens)) == 1
        and _tokens_match(left_tokens[0], right_tokens[0])
        and any(len(tok) >= 4 for tok in shared)
    ):
        score = max(score, 0.85)
    return score


def _same_mascot_suffix(left: tuple[str, ...], right: tuple[str, ...]) -> bool:
    """Same team when at least two trailing tokens match and only one leading token differs each."""
    shared = 0
    while shared < len(left) and shared < len(right) and left[-1 - shared] == right[-1 - shared]:
        shared += 1
    return shared >= 2 and len(left) - shared == 1 and len(right) - shared == 1


def _acronym_of(left: tuple[str, ...], right: tuple[str, ...]) -> bool:
    """Same team when the trailing name matches and one side's single word is the initials of the other side's remaining words."""
    if len(left) < 2 or len(right) < 2 or left[-1] != right[-1] or len(left[-1]) < 4:
        return False
    return _initials(left[:-1], right[:-1]) or _initials(right[:-1], left[:-1])


def _initials(short: tuple[str, ...], long: tuple[str, ...]) -> bool:
    if len(short) != 1 or len(long) < 2:
        return False
    word = short[0]
    if len(word) != len(long):
        return False
    return word == "".join(part[0] for part in long)


def parse_score(score: str) -> tuple[int, int] | None:
    match = _SCORE.match(score or "")
    if not match:
        return None
    return int(match.group(1)), int(match.group(2))


def oriented_score(score: str, flipped: bool) -> tuple[int, int] | None:
    parsed = parse_score(score)
    if parsed is None:
        return None
    if flipped:
        return parsed[1], parsed[0]
    return parsed


def scores_agree(left: str, right: str, flipped: bool) -> bool:
    """Checks only when both scores are present. If one side is empty, it passes at the matching stage."""
    if not (left or "").strip() or not (right or "").strip():
        return True
    a = oriented_score(left, False)
    b = oriented_score(right, flipped)
    if a is None or b is None:
        return False
    return a == b


def score_gap(left: tuple[int, int], right: tuple[int, int]) -> int:
    """How far two scores are apart, side by side."""
    return max(abs(left[0] - right[0]), abs(left[1] - right[1]))


def scores_compatible(left: str, right: str, flipped: bool, tolerance: int = 2) -> bool:
    """Scores where one side is equal and the other is a moment behind.

    The two feeds do not update at the same moment, so one side can be a point or
    two behind while the names already agree. A score that differs on both sides is
    a different moment or a different match, so it never passes.
    """
    if not (left or "").strip() or not (right or "").strip():
        return True
    a = oriented_score(left, False)
    b = oriented_score(right, flipped)
    if a is None or b is None:
        return False
    if a == b:
        return True
    if a[0] != b[0] and a[1] != b[1]:
        return False
    return score_gap(a, b) <= tolerance


def swap_score_text(score: str) -> str:
    parsed = parse_score(score)
    if parsed is None:
        return score
    return f"{parsed[1]}-{parsed[0]}"
