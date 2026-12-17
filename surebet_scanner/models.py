"""Common quotes and surebets.

Book raw text ends inside the adapter, and only Quote lives on the board.
The market key is period + market + line, and side is outside the key.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal
from typing import TYPE_CHECKING, Optional

if TYPE_CHECKING:
    from .ev import EvResult


# Live books only request these sports (no Tennis overview/detail/Pin subscribe).
SPORTS = ("Soccer", "Basketball")
# Parsers and markets still know Tennis so historical fixtures and unit tests parse.
ALL_SPORTS = ("Soccer", "Basketball", "Tennis")

MONEYLINE = "Moneyline"
SPREAD = "Spread"
TOTAL = "Total"
HOME_TOTAL = "HomeTotal"
AWAY_TOTAL = "AwayTotal"
SET_SPREAD = "SetSpread"
GAME_SPREAD = "GameSpread"
SET_TOTAL = "SetTotal"
EUROPEAN_HANDICAP = "EuropeanHandicap"
DRAW_NO_BET = "DrawNoBet"
DOUBLE_CHANCE = "DoubleChance"

HOME = "Home"
DRAW = "Draw"
AWAY = "Away"
OVER = "Over"
UNDER = "Under"
ONE_X = "1X"
X_TWO = "X2"
ONE_TWO = "12"
DC_CODES = ("DC-01", "DC-03", "DC-05")

PERIODS = frozenset(
    {"FT", "1H", "2H", "Q1", "Q2", "Q3", "Q4", "Set1", "Set2", "Set3", "Set4", "Set5"}
)

SET_PERIODS = frozenset({"Set1", "Set2", "Set3", "Set4", "Set5"})

ODDS_QUANT = Decimal("0.001")
LINE_QUANT = Decimal("0.01")


def parse_decimal(value: object) -> Optional[Decimal]:
    if isinstance(value, Decimal):
        return value
    if isinstance(value, bool) or value is None:
        return None
    if isinstance(value, (int, float)):
        return Decimal(str(value))
    if isinstance(value, str):
        text = value.strip().replace(",", ".")
        if not text:
            return None
        try:
            return Decimal(text)
        except Exception:
            return None
    return None


def line_token(line: Optional[Decimal]) -> str:
    if line is None:
        return ""
    text = format(line, "f")
    if "." in text:
        text = text.rstrip("0").rstrip(".")
    if text in {"", "-0"}:
        return "0"
    return text


@dataclass(frozen=True)
class MarketKey:
    period: str
    market: str
    line: str

    def __str__(self) -> str:
        if self.line:
            return f"{self.period} {self.market} {self.line}"
        return f"{self.period} {self.market}"


@dataclass(frozen=True)
class GoldbetPick:
    """Feed values put into one Goldbet insertBet event. Login and amount stay on the client."""

    sel_id: str = ""
    odds_id: str = ""
    mark_id: str = ""
    mark_type_id: str = ""
    sel_name: str = ""
    spread_id: str = ""
    mark_name: str = ""
    event_id: str = ""
    discipline_id: str = ""
    aams_id: str = ""
    tournament_id: str = ""
    event_name: str = ""
    sport_name: str = ""
    first_team: str = ""
    second_team: str = ""
    league_name: str = ""

    def as_dict(self) -> dict:
        return {
            "selId": self.sel_id,
            "oddsId": self.odds_id,
            "markId": self.mark_id,
            "markTypId": self.mark_type_id,
            "selName": self.sel_name,
            "spreadId": self.spread_id,
            "markName": self.mark_name,
            "evtId": self.event_id,
            "disId": self.discipline_id,
            "aamsId": self.aams_id,
            "tId": self.tournament_id,
            "evtName": self.event_name,
            "masterAamsEventName": self.event_name,
            "sportName": self.sport_name,
            "firstTeam": self.first_team,
            "secondTeam": self.second_team,
            "tName": self.league_name,
            "isLive": True,
        }


@dataclass(frozen=True)
class Quote:
    book: str
    sport: str
    source_event_id: str
    league: str
    home: str
    away: str
    period: str
    market: str
    line: Optional[Decimal]
    side: str
    odds: Decimal
    score: str
    received_at: datetime
    goldbet: Optional[GoldbetPick] = None
    # The market text the book sent, kept so a derivative market (corners, cards,
    # team totals) can be refused even when its key would look ordinary.
    label: str = ""
    # When the odds last changed, kept apart from the last confirmation time.
    price_changed_at: Optional[datetime] = None

    @property
    def key(self) -> MarketKey:
        return MarketKey(self.period, self.market, line_token(self.line))


@dataclass(frozen=True)
class Leg:
    book: str
    side: str
    odds: Decimal
    stake: Decimal
    received_at: datetime
    source_event_id: str
    home: str
    away: str
    goldbet: Optional[GoldbetPick] = None
    line: Optional[str] = None
    market: Optional[str] = None
    period: Optional[str] = None


@dataclass(frozen=True)
class Surebet:
    id: str
    sport: str
    league: str
    home: str
    away: str
    period: str
    market: str
    line: str
    legs: tuple[Leg, ...]
    profit: Decimal
    detected_at: datetime
    flags: tuple[str, ...]
    kind: str = "surebet"
    middle: Decimal = Decimal(0)
    middle_size: Decimal = Decimal(0)
    structure: str = ""
    # Shadow-mode validation of the goldbet leg against Pinnacle. It never
    # changes whether the signal opens; it only says what the price is worth.
    ev: Optional["EvResult"] = None


@dataclass(frozen=True)
class CycleResult:
    opened: tuple[Surebet, ...]
    closed: tuple[Surebet, ...]
    compared: int
    compares: tuple[Surebet, ...] = ()
