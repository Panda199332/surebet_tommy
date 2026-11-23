"""Which markets may reach the boards.

The live page offers a small set of markets per sport, and nothing else is ever
compared or published. A quote is kept only when its sport, market and period are
in ALLOWED. The quote text is also read: a name that mentions a derivative market
(corners, cards, both teams to score, team totals, scorers, extra time, penalty
shootouts) is refused even when its key would otherwise fit, so a corner market
that arrives under a normal name cannot slip in.

The book sends its own market names, and the allowlist below is the only way a name
becomes a market: a name that is not written here is refused, whatever it looks
like. A parser that guesses from the text and then vetoes what it remembers is one
new label away from a false surebet -- that is how a corner market became a full
time Total. Adding a market means editing this file only: the parsers, the page
filter and the scanner all read the same table.
"""

from __future__ import annotations

import re
import unicodedata

from .models import (
    DC_CODES,
    DOUBLE_CHANCE,
    DRAW_NO_BET,
    EUROPEAN_HANDICAP,
    MONEYLINE,
    SET_TOTAL,
    SPREAD,
    TOTAL,
)

SOCCER_MARKETS = frozenset(
    {MONEYLINE, DOUBLE_CHANCE, EUROPEAN_HANDICAP, DRAW_NO_BET, TOTAL, *DC_CODES}
)
BASKETBALL_MARKETS = frozenset({TOTAL})
TENNIS_MARKETS = frozenset({TOTAL, SET_TOTAL})

SOCCER_PERIODS = frozenset({"FT", "1H"})
# The screenshots offer the half and the quarter only, not the full time.
BASKETBALL_PERIODS = frozenset({"1H", "Q1", "Q2", "Q3"})
TENNIS_PERIODS = frozenset({"FT", "Set1", "Set2", "Set3", "Set4", "Set5"})

# (market, period) pairs the boards may ever hold, per sport. Tennis Total is
# full time only; the set total is the only set market.
ALLOWED: dict[str, frozenset[tuple[str, str]]] = {
    "Soccer": frozenset(
        (market, period) for market in SOCCER_MARKETS for period in SOCCER_PERIODS
    ),
    "Basketball": frozenset(
        (market, period) for market in BASKETBALL_MARKETS for period in BASKETBALL_PERIODS
    ),
    "Tennis": frozenset(
        {(TOTAL, "FT")}
        | {(SET_TOTAL, period) for period in TENNIS_PERIODS if period != "FT"}
    ),
}

# The text of a derivative market, in the languages the two books use.
DENY_LABEL = re.compile(
    r"corner|angolo|bandierina|"
    r"cartell|ammoniz|espulsion|bookings?|\bcards?\b|"
    r"entrambe|both\s+teams|\bbtts\b|"
    r"squadra\b|team\s+total|"
    r"marcatore|scorer|player\s+to\s+score|assist|"
    r"supplement|overtime|\bot\b|"
    r"rigori|penalt|shootout",
    re.IGNORECASE,
)


def allowed(sport: str, market: str, period: str) -> bool:
    """Whether this sport may ever hold this market and period."""
    return (market, period) in ALLOWED.get(sport, frozenset())


def quote_allowed(sport: str, market: str, period: str) -> bool:
    """Whether a raw quote may reach the engine.

    Soccer Asian handicap is not a standalone market: it is only used as the
    Pinnacle leg of a cross-market pair. It still has to pass this gate.
    """
    if allowed(sport, market, period):
        return True
    return sport == "Soccer" and market == SPREAD and period in SOCCER_PERIODS


def derivative(text: str) -> bool:
    """Whether the quote text names a derivative market, whatever its key is."""
    return bool(DENY_LABEL.search(text or ""))


# --- The Goldbet market names that may become a market --------------------------
#
# Every line is one spelling the book may send, and the value says what it is:
# (kind, period, scope). A name that is not written here never becomes an item, so a
# market the book adds tomorrow ("Under/Over Angoli", "1X2 + U/O") stays out until
# someone reads its real meaning and writes it down.

SCOPE_MATCH = "match"
SCOPE_GAME = "game"
SCOPE_SET = "set"

# The period the name does not say: read it from the selection labels ("1st Quarter",
# "1° Set"), and fall back to full time. GROUP_SET reads it from the group key, which
# is how "Vincente (escl. ritiro) Set" numbers its sets.
ANY_PERIOD = "*"
GROUP_SET = "group"

_TOTAL = "total"
_HOME_TOTAL = "home_total"
_AWAY_TOTAL = "away_total"
_MONEY = "money"
_DOUBLE = "double"
_DNB = "dnb"
_EUROPEAN = "european"
_SPREAD = "spread"

# The ordinal marks the book uses for halves and quarters ("1°", "1º", "1ª") read as
# separators: NFKD would turn "º" into a plain "o" before anything else could.
_FOLDED_MARKS = str.maketrans({"°": " ", "º": " ", "ª": " "})


def normalize_label(text: str) -> str:
    """The key a market name is looked up by.

    Case, accents, the degree sign and every punctuation mark the book varies ("1°T",
    "1º T", "Under / Over") are folded away, so one spelling is enough in the table
    but nothing else changes: "Under/Over Angoli" keeps the words that refuse it.
    """
    cleared = str(text or "").translate(_FOLDED_MARKS)
    folded = unicodedata.normalize("NFKD", cleared).casefold()
    folded = "".join(char for char in folded if not unicodedata.combining(char))
    folded = re.sub(r"\s*/\s*", "/", folded)
    folded = re.sub(r"[^a-z0-9/]+", " ", folded)
    return " ".join(folded.split())


def _entries(kind: str, period: str, scope: str, *names: str) -> dict[str, tuple[str, str, str]]:
    return {normalize_label(name): (kind, period, scope) for name in names}


def _quarterly(
    kind: str, scope: str, spellings: tuple[str, ...], word: str = "quarto"
) -> dict[str, tuple[str, str, str]]:
    table: dict[str, tuple[str, str, str]] = {}
    for number, period in enumerate(("Q1", "Q2", "Q3", "Q4"), start=1):
        for spelling in spellings:
            table[normalize_label(f"{spelling} {number} {word}")] = (kind, period, scope)
    return table


def _sets(kind: str, scope: str, spellings: tuple[str, ...]) -> dict[str, tuple[str, str, str]]:
    table: dict[str, tuple[str, str, str]] = {}
    for number in range(1, 6):
        for spelling in spellings:
            table[normalize_label(f"{spelling} {number}")] = (kind, f"Set{number}", scope)
    return table


_SOCCER_LABELS = {
    # Bare Under/Over reads the period from selection labels (else FT). Named
    # half markets keep an explicit period so a 1° Tempo row cannot become FT.
    **_entries(_TOTAL, ANY_PERIOD, SCOPE_MATCH, "Under/Over", "Over/Under", "U/O"),
    **_entries(
        _TOTAL,
        "1H",
        SCOPE_MATCH,
        "Under/Over 1° Tempo",
        "Over/Under 1° Tempo",
        "U/O 1° Tempo",
        "Under/Over Primo Tempo",
        "U/O 1T",
    ),
    **_entries(
        _TOTAL,
        "2H",
        SCOPE_MATCH,
        "Under/Over 2° Tempo",
        "Over/Under 2° Tempo",
        "U/O 2° Tempo",
        "Under/Over Secondo Tempo",
        "U/O 2T",
    ),
    **_entries(_MONEY, "FT", SCOPE_MATCH, "1X2", "Esito Finale", "Esito Finale 1X2"),
    **_entries(_MONEY, "1H", SCOPE_MATCH, "1X2 Primo Tempo"),
    **_entries(_MONEY, "2H", SCOPE_MATCH, "1X2 Secondo Tempo"),
    **_entries(_DOUBLE, "FT", SCOPE_MATCH, "Doppia Chance"),
    **_entries(_DOUBLE, "1H", SCOPE_MATCH, "Doppia Chance 1° Tempo", "DC 1° Tempo"),
    **_entries(_DOUBLE, "2H", SCOPE_MATCH, "Doppia Chance 2° Tempo", "DC 2° Tempo"),
    # Only the full time Draw No Bet is a market of the book. The half and the team
    # spellings ("Vincente A 0 ...") carry Si/No selections, so they cannot answer the
    # home and away sides the contract asks for and are not written down here.
    **_entries(_DNB, "FT", SCOPE_MATCH, "Draw No Bet", "DNB"),
    # "1X2 Hand" is what the book actually sends for the full time three way handicap;
    # it is the long name cut short, and every live payload of the day spelled it so.
    **_entries(_EUROPEAN, "FT", SCOPE_MATCH, "1X2 Handicap", "Handicap 1X2", "1X2 Hand"),
    **_entries(_EUROPEAN, "1H", SCOPE_MATCH, "1X2 Handicap 1° Tempo"),
    **_entries(_EUROPEAN, "2H", SCOPE_MATCH, "1X2 Handicap 2° Tempo"),
    **_entries(_SPREAD, ANY_PERIOD, SCOPE_MATCH, "Handicap"),
    **_entries(_HOME_TOTAL, "FT", SCOPE_MATCH, "Under/Over Casa", "U/O Casa"),
    **_entries(_HOME_TOTAL, "1H", SCOPE_MATCH, "Under/Over Casa 1° Tempo", "U/O Casa 1°T"),
    **_entries(_HOME_TOTAL, "2H", SCOPE_MATCH, "Under/Over Casa 2° Tempo", "U/O Casa 2°T"),
    **_entries(_AWAY_TOTAL, "FT", SCOPE_MATCH, "Under/Over Ospite", "U/O Ospite"),
    **_entries(
        _AWAY_TOTAL, "1H", SCOPE_MATCH, "Under/Over Ospite 1° Tempo", "U/O Ospite 1°T"
    ),
    **_entries(
        _AWAY_TOTAL, "2H", SCOPE_MATCH, "Under/Over Ospite 2° Tempo", "U/O Ospite 2°T"
    ),
}

_BASKETBALL_LABELS = {
    **_entries(_TOTAL, "FT", SCOPE_MATCH, "U/O", "Under/Over", "Over/Under"),
    **_entries(_TOTAL, "1H", SCOPE_MATCH, "Under/Over 1° Tempo", "Over/Under 1° Tempo"),
    **_entries(_TOTAL, "2H", SCOPE_MATCH, "Under/Over 2° Tempo", "Over/Under 2° Tempo"),
    **_quarterly(_TOTAL, SCOPE_MATCH, ("Under/Over", "Over/Under")),
    **_entries(_MONEY, ANY_PERIOD, SCOPE_MATCH, "Testa A Testa", "Money Line"),
    **_entries(_MONEY, "1H", SCOPE_MATCH, "Testa A Testa 1° Tempo", "DNB 1° Tempo"),
    **_entries(_MONEY, "2H", SCOPE_MATCH, "Testa A Testa 2° Tempo", "DNB 2° Tempo"),
    **_entries(_MONEY, "FT", SCOPE_MATCH, "DNB"),
    **_quarterly(_MONEY, SCOPE_MATCH, ("Testa A Testa",)),
    **_entries(_SPREAD, ANY_PERIOD, SCOPE_MATCH, "Testa A Testa Handicap"),
    **_entries(_SPREAD, "1H", SCOPE_MATCH, "T/T Handicap 1° Tempo"),
    **_entries(_SPREAD, "2H", SCOPE_MATCH, "T/T Handicap 2° Tempo"),
    **_quarterly(_SPREAD, SCOPE_MATCH, ("T/T Handicap",)),
    **_entries(_HOME_TOTAL, "FT", SCOPE_MATCH, "U/O Casa", "Under/Over Casa"),
    **_entries(_AWAY_TOTAL, "FT", SCOPE_MATCH, "U/O Ospite", "Under/Over Ospite"),
}

_TENNIS_LABELS = {
    **_entries(_TOTAL, "FT", SCOPE_GAME, "Numero Totale Giochi", "Under/Over Giochi"),
    **_sets(_TOTAL, SCOPE_GAME, ("U/O Giochi Set", "U/O Game Set")),
    **_entries(_MONEY, "FT", SCOPE_MATCH, "Vincente Incontro (escl. ritiro)"),
    **_entries(_MONEY, ANY_PERIOD, SCOPE_MATCH, "Vincitore"),
    **_entries(_MONEY, GROUP_SET, SCOPE_MATCH, "Vincente (escl. ritiro) Set"),
    **_entries(_SPREAD, ANY_PERIOD, SCOPE_SET, "Handicap Set"),
    **_entries(_SPREAD, ANY_PERIOD, SCOPE_GAME, "Handicap Giochi"),
}

# The only names that become an item, per sport. Everything else is refused, and the
# refusal is reported once per name so a market the book adds is visible instead of
# silently misread.
GOLDBET_LABELS: dict[str, dict[str, tuple[str, str, str]]] = {
    "Soccer": _SOCCER_LABELS,
    "Basketball": _BASKETBALL_LABELS,
    "Tennis": _TENNIS_LABELS,
}


def goldbet_label(sport: str, label: str) -> tuple[str, str, str] | None:
    """What the board calls this Goldbet market name, or None when it may not.

    The lookup is exact: a name the table does not hold is refused, however close it
    looks to a name that is held.
    """
    return GOLDBET_LABELS.get(sport, {}).get(normalize_label(label))


def markets_of(sport: str) -> frozenset[str]:
    """The market codes the boards may hold for one sport."""
    return frozenset(market for market, _period in ALLOWED.get(sport, frozenset()))


def periods_of(sport: str) -> frozenset[str]:
    """The periods the boards may hold for one sport."""
    return frozenset(period for _market, period in ALLOWED.get(sport, frozenset()))
