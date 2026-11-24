"""Team name normalization and score comparison."""

from __future__ import annotations

import re
import unicodedata
from difflib import SequenceMatcher

_SPACE = re.compile(r"[^a-z0-9\s]+")
# Words that carry the age or the gender of a side, never its identity. A pair whose
# markers disagree is refused before any name score is compared, so a women's fixture
# can never be taken for the senior one of the same club.
AGE_MARKERS = frozenset({"u15", "u16", "u17", "u18", "u19", "u20", "u21", "u22", "u23"})
GENDER_MARKERS = frozenset(
    {"women", "womens", "woman", "femminile", "feminine", "ladies", "girls", "donna", "donne"}
)
RESERVE_MARKERS = frozenset({"reserve", "reserves", "reservas", "primavera", "youth", "berretti", "ii"})
_SCORE = re.compile(r"^\s*(\d+)\s*[-:]\s*(\d+)\s*$")
# Goldbet sometimes glues a broken separator into a tennis player label.
_TENNIS_JUNK = re.compile(r"/\s*-+|-+\s*/")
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


def _tennis_clean(name: str) -> str:
    """Strip board junk and accents; keep commas so `Last, Given` can still flip."""
    text = _TENNIS_JUNK.sub(" ", name or "")
    text = unicodedata.normalize("NFKD", text)
    text = "".join(ch for ch in text if not unicodedata.combining(ch))
    # Keep comma for flip; drop other punctuation the board glues into labels.
    text = re.sub(r"[^a-zA-Z0-9,\s]+", " ", text)
    return re.sub(r"\s+", " ", text).strip()


def normalize_tennis_name(name: str) -> str:
    """Flip `Last, Given` to `Given Last` and strip board junk like `/-`.

    Goldbet prints ITF players as `Searle, H` or `Van Wyk, K` while Pinnacle uses
    `Henry Searle` / `Karen Van Wyk`. The comma form is flipped so both sides share
    the same word order before scoring. Single-letter initials stay in the string;
    `tokens()` still drops them, and `tennis_player_score` reads them separately.
    """
    text = _tennis_clean(name)
    if "," not in text:
        return text
    last, _, given = text.partition(",")
    last, given = last.strip(), given.strip()
    # A second comma (broken double labels) is not a clean flip — keep order, strip commas.
    if "," in given:
        return re.sub(r"\s+", " ", text.replace(",", " ")).strip()
    if last and given:
        return f"{given} {last}".strip()
    return last or given


def _tennis_comma_parts(name: str) -> tuple[tuple[str, ...], tuple[str, ...]] | None:
    """Surname tokens and given/initial tokens from a `Last, Given` label, or None."""
    text = _tennis_clean(name).casefold()
    if "," not in text:
        return None
    last, _, given = text.partition(",")
    # Refuse broken multi-comma boards; those go through plain Jaccard after normalize.
    if "," in given:
        return None
    surnames = tuple(part for part in last.split() if part and part not in _DROP)
    givens = tuple(part for part in given.split() if part and part not in _DROP)
    if not surnames:
        return None
    return surnames, givens


def _endswith_tokens(words: tuple[str, ...], tail: tuple[str, ...]) -> bool:
    if not tail or len(words) < len(tail):
        return False
    return words[-len(tail) :] == tail


def _initials_match_givens(initials: tuple[str, ...], other: tuple[str, ...]) -> bool:
    """True when each single-letter initial matches the start of a leading given name."""
    letters = [part for part in initials if len(part) == 1]
    if not letters:
        return False
    leading = [part for part in other if len(part) > 1]
    if len(letters) > len(leading):
        return False
    return all(letter == given[0] for letter, given in zip(letters, leading))


def tennis_player_score(left: str, right: str) -> float:
    """How close two tennis player labels are, including Goldbet's `Last, I` form.

    Starts from the same club/player Jaccard used elsewhere (after comma flip), then
    boosts pairs where a multi-word surname matches and the initial fits the other's
    given name. Short single surnames with only an initial stay below auto-link so
    `Smith, J` does not auto-link every John/Jack Smith; those wait for an alias.
    """
    flipped_left = normalize_tennis_name(left)
    flipped_right = normalize_tennis_name(right)
    score = player_score(tokens(flipped_left), tokens(flipped_right))
    for raw, other in ((left, right), (right, left)):
        parts = _tennis_comma_parts(raw)
        if parts is None:
            continue
        surnames, givens = parts
        other_tokens = tokens(normalize_tennis_name(other))
        if not _endswith_tokens(other_tokens, surnames):
            # Other side may itself be comma-flipped into the same surname tail.
            other_flipped = tokens(normalize_tennis_name(other))
            if not _endswith_tokens(other_flipped, surnames):
                continue
            other_tokens = other_flipped
        full_givens = tuple(part for part in givens if len(part) > 1)
        initials = tuple(part for part in givens if len(part) == 1)
        if full_givens and all(part in other_tokens for part in full_givens):
            score = max(score, 0.95)
            continue
        if initials and _initials_match_givens(initials, other_tokens):
            # Two+ surname words (Van Wyk) are distinctive even when each is short.
            if len(surnames) >= 2 or max(len(part) for part in surnames) >= 6:
                score = max(score, 0.9)
            else:
                score = max(score, 0.78)
            continue
        if not givens:
            score = max(score, 0.85)
    return score


def sport_player_score(sport: str, left: str, right: str) -> float:
    """Name score for one side of a fixture, using tennis rules only for Tennis."""
    if (sport or "").strip() == "Tennis":
        return tennis_player_score(left, right)
    return player_score(tokens(left), tokens(right))


def _tokens_match(left: str, right: str) -> bool:
    """Same word through a club suffix: kepez and kepezspor, belediye and belediyespor."""
    if left == right:
        return True
    shorter, longer = (left, right) if len(left) <= len(right) else (right, left)
    # Four letters cover common club spellings (bodo/bodoe) without linking tiny tokens.
    return len(shorter) >= 4 and longer.startswith(shorter)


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


def markers(word_tokens: tuple[str, ...]) -> frozenset[str]:
    """The age, gender and reserve words of a name."""
    found = set()
    for word in word_tokens:
        if word in AGE_MARKERS or word in GENDER_MARKERS or word in RESERVE_MARKERS:
            found.add(word)
    return frozenset(found)


def gender(word_tokens: tuple[str, ...]) -> str:
    """Which side of the draw the name belongs to: `women` or `men`."""
    return "women" if any(word in GENDER_MARKERS for word in word_tokens) else "men"


def clash(left: tuple[str, ...], right: tuple[str, ...]) -> str:
    """Why two names can never be the same team, or an empty text when they may.

    Only a disagreement that can be read from the names is refused: a women's fixture
    against a men's one, or two different age groups of the same club. A marker on one
    side alone is not a refusal, because a book often leaves it out.
    """
    if gender(left) != gender(right):
        return "gender"
    ages_left = {word for word in left if word in AGE_MARKERS}
    ages_right = {word for word in right if word in AGE_MARKERS}
    if ages_left and ages_right and not (ages_left & ages_right):
        return "age"
    return ""


def similarity(left: tuple[str, ...], right: tuple[str, ...]) -> float:
    """How close two names are letter by letter, whatever the word order."""
    a = " ".join(sorted(left))
    b = " ".join(sorted(right))
    if not a or not b:
        return 0.0
    return SequenceMatcher(None, a, b).ratio()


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
    if score < 0.82:
        # Letters that differ by a few characters, an abbreviation or a translated
        # word: close enough to ask an operator or a resolver about, never close
        # enough to link on its own, so the cap stays below the auto threshold.
        # A name whose mascot differs is two teams of one place, not a spelling
        # variant, so only names that end on the same word are read this way.
        same_mascot = left_tokens[-1:] and right_tokens[-1:] and _tokens_match(
            left_tokens[-1], right_tokens[-1]
        )
        ratio = similarity(left_tokens, right_tokens) if same_mascot else 0.0
        if ratio >= 0.82 and min(len(" ".join(left_tokens)), len(" ".join(right_tokens))) >= 8:
            score = max(score, min(0.78, ratio))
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


def parsed_scores_compatible(
    left: tuple[int, int], right: tuple[int, int], tolerance: int = 2
) -> bool:
    """Same rule as scores_compatible, for already-parsed (home, away) pairs.

    One feed may lag by a point or two on a single side. Differences on both sides
    mean a different moment (or match) and never pass.
    """
    if left == right:
        return True
    if left[0] != right[0] and left[1] != right[1]:
        return False
    return score_gap(left, right) <= tolerance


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
    return parsed_scores_compatible(a, b, tolerance)


def swap_score_text(score: str) -> str:
    parsed = parse_score(score)
    if parsed is None:
        return score
    return f"{parsed[1]}-{parsed[0]}"
