"""Which markets may reach the boards.

The live page offers a small set of markets per sport, and nothing else is ever
compared or published. A quote is kept only when its sport, market and period are
in ALLOWED. The quote text is also read: a name that mentions a derivative market
(corners, cards, both teams to score, team totals, scorers, extra time, penalty
shootouts) is refused even when its key would otherwise fit, so a corner market
that arrives under a normal name cannot slip in.

Adding a market means editing this file only: the parsers, the page filter and the
scanner all read the same table.
"""

from __future__ import annotations

import re

from .models import (
    DC_CODES,
    DOUBLE_CHANCE,
    DRAW_NO_BET,
    EUROPEAN_HANDICAP,
    MONEYLINE,
    SET_TOTAL,
    TOTAL,
)

SOCCER_MARKETS = frozenset(
    {MONEYLINE, DOUBLE_CHANCE, EUROPEAN_HANDICAP, DRAW_NO_BET, TOTAL, *DC_CODES}
)
BASKETBALL_MARKETS = frozenset({TOTAL})
TENNIS_MARKETS = frozenset({TOTAL, SET_TOTAL})

SOCCER_PERIODS = frozenset({"FT", "1H", "2H"})
# The screenshots offer the half and the quarter only, not the full time.
BASKETBALL_PERIODS = frozenset({"1H", "2H", "Q1", "Q2", "Q3", "Q4"})
TENNIS_PERIODS = frozenset({"FT", "Set1", "Set2", "Set3", "Set4", "Set5"})

# (market, period) pairs the boards may ever hold, per sport.
ALLOWED: dict[str, frozenset[tuple[str, str]]] = {
    "Soccer": frozenset((market, period) for market in SOCCER_MARKETS for period in SOCCER_PERIODS),
    "Basketball": frozenset(
        (market, period) for market in BASKETBALL_MARKETS for period in BASKETBALL_PERIODS
    ),
    "Tennis": frozenset(
        (market, period) for market in TENNIS_MARKETS for period in TENNIS_PERIODS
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


def derivative(text: str) -> bool:
    """Whether the quote text names a derivative market, whatever its key is."""
    return bool(DENY_LABEL.search(text or ""))


def markets_of(sport: str) -> frozenset[str]:
    """The market codes the boards may hold for one sport."""
    return frozenset(market for market, _period in ALLOWED.get(sport, frozenset()))


def periods_of(sport: str) -> frozenset[str]:
    """The periods the boards may hold for one sport."""
    return frozenset(period for _market, period in ALLOWED.get(sport, frozenset()))
