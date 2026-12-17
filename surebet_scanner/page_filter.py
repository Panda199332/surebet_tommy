"""Rules the live page uses to narrow the list further.

The server returns the unfiltered list, and the page script applies the same
decision as this module. Minimum and maximum profit are percentages. If empty,
that direction has no limit. With several filters, an item is kept if it passes
any one of them. An empty list is rejected.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta
from decimal import Decimal, InvalidOperation
from typing import Callable

from . import markets
from .clv import pinnacle_same_side
from .models import (
    DC_CODES,
    DRAW_NO_BET,
    EUROPEAN_HANDICAP,
    GAME_SPREAD,
    MONEYLINE,
    SET_SPREAD,
    SET_TOTAL,
    SPREAD,
    TOTAL,
    Surebet,
)

# Whole lines only push on these markets. Soccer EH prices the draw; ML/DNB/DC have no push line.
_PUSH_LINE_MARKETS = frozenset({TOTAL, SET_TOTAL, SPREAD, SET_SPREAD, GAME_SPREAD})

BOOKS = ("goldbet", "pinnacle", "bet365")
PAGE_SPORTS = ("Soccer", "Basketball", "Tennis")
PAGE_PERIODS = (
    "FT",
    "1H",
    "2H",
    "Q1",
    "Q2",
    "Q3",
    "Q4",
    "Set1",
    "Set2",
    "Set3",
    "Set4",
    "Set5",
)
MARKET_GROUPS = {
    "1x2": frozenset({MONEYLINE}),
    "double_chance": frozenset(DC_CODES),
    "european_handicap": frozenset({EUROPEAN_HANDICAP}),
    "draw_no_bet": frozenset({DRAW_NO_BET}),
    "handicap": frozenset({SPREAD, SET_SPREAD, GAME_SPREAD}),
    "total": frozenset({TOTAL, SET_TOTAL}),
    "cross_market": frozenset({"CrossMarket"}),
}
# Double chance and cross market are always allowed for their sport, without a
# checkbox. The other groups follow the chosen markets.
_ALWAYS_GROUPS = frozenset({"double_chance", "cross_market"})
# What each sport offers on the page. It is read from `markets.ALLOWED`, so the
# page, the scanner and the parsers can never drift apart: a market outside that
# table is never shown.
SPORT_MARKETS = {
    sport: frozenset(
        name for name, group in MARKET_GROUPS.items() if group & markets.markets_of(sport)
    )
    for sport in PAGE_SPORTS
}
SPORT_PERIODS = {sport: markets.periods_of(sport) for sport in PAGE_SPORTS}
_LINE_GROUPS = frozenset({"handicap", "total"})
_LINE_MARKETS = frozenset().union(*(MARKET_GROUPS[name] for name in _LINE_GROUPS))
_HUNDRED = Decimal(100)


@dataclass(frozen=True)
class LiveFilter:
    min_profit: Decimal | None = None
    max_profit: Decimal | None = None
    min_age: Decimal | None = None
    max_age: Decimal | None = None
    min_odds: Decimal | None = None
    max_odds: Decimal | None = None
    books: frozenset[str] = frozenset(BOOKS)
    required: frozenset[str] = frozenset()
    sports: frozenset[str] = frozenset(PAGE_SPORTS)
    periods: frozenset[str] = frozenset(PAGE_PERIODS)
    markets: frozenset[str] = frozenset(MARKET_GROUPS)
    hide_integer: bool = False
    hide_quarter: bool = False
    compare_same_line: bool = False
    min_same_line_diff: Decimal | None = Decimal("0.08")
    max_same_line_diff: Decimal | None = Decimal("0.5")


@dataclass(frozen=True)
class TipGate:
    """What the tips endpoint must refuse, because the client cannot see it.

    The client bets the goldbet leg and re-reads that price itself, so the two
    things it cannot verify are the reference leg the surebet is built on, and a
    goldbet selection it would drop without a word. `max_age=None` turns the
    Pinnacle reference checks off and leaves the goldbet checks. Integer lines
    push; without a push model they are refused when `block_integer` is on.
    A goldbet leg older than `goldbet_max_age` is held back: the site price has
    usually already moved, which is why tips looked worse than a faster feed.
    When `require_goldbet_longer` is on and matched quotes are passed in, a tip
    is held unless Goldbet is strictly longer than Pinnacle on the same
    market, period, line and side as the Goldbet selection. Soccer double chance,
    European handicap and CrossMarket (EH/DC surebet) tips skip that bar: they
    are surebets, not same-side edge picks. Tennis totals still compare and must
    clear `tennis_longer_margin` (not a one-tick edge). Tennis soft legs use the
    shorter `tennis_goldbet_max_age`. Middles are allowed (`block_middle` off by
    default); turn it on to hold them back.
    Tennis tips also refuse extreme leg odds and require a live match board for
    the longer check so a click cannot land on a dead late-match price.
    """

    max_age: timedelta | None = timedelta(seconds=10)
    goldbet_max_age: timedelta | None = timedelta(seconds=8)
    # Tennis totals move faster than soccer EH; keep soft legs under this age.
    tennis_goldbet_max_age: timedelta | None = timedelta(seconds=5)
    ws_max_silence: float | None = 20.0
    silent_seconds: Callable[[datetime], float | None] | None = None
    block_integer: bool = True
    block_middle: bool = False
    require_goldbet_longer: bool = True
    # Tennis Total/SetTotal: Goldbet must beat same-side Pin by at least this.
    tennis_longer_margin: Decimal | None = Decimal("0.12")
    # Tennis Total/SetTotal: a leg above this is usually a late/dead board price.
    extreme_odds_cap: Decimal | None = Decimal("4")

    def reason(self, surebet: Surebet, now: datetime, matches=None) -> str | None:
        """Why this surebet may not be a tip, or None when it may."""
        if _pick_incomplete(surebet):
            return "goldbet_pick_incomplete"
        if self.block_middle and surebet.kind == "middle":
            return "middle_blocked"
        if self.block_integer and surebet.kind != "middle" and integer_line_tip(surebet):
            return "integer_line_blocked"
        extreme = _tennis_extreme_odds_reason(surebet, self.extreme_odds_cap)
        if extreme is not None:
            return extreme
        soft_limit = self._soft_age_limit(surebet)
        if soft_limit is not None:
            gold_ages = [now - leg.received_at for leg in surebet.legs if leg.book == "goldbet"]
            if gold_ages and max(gold_ages) > soft_limit:
                return "goldbet_stale"
        if self.max_age is not None:
            ages = [now - leg.received_at for leg in surebet.legs if leg.book != "goldbet"]
            if ages and max(ages) > self.max_age:
                return "pinnacle_stale"
            if self.ws_max_silence is not None and self.silent_seconds is not None:
                silence = self.silent_seconds(now)
                if silence is not None and silence > self.ws_max_silence:
                    return "pinnacle_silent"
        # Tennis needs both soft and reference legs fresh together: if either
        # side already failed its age check above, we never reach here.
        if self.require_goldbet_longer and _tennis_total_tip(surebet):
            if matches is None:
                return "pinnacle_same_side_missing"
            longer = _goldbet_longer_reason(surebet, matches, self.tennis_longer_margin)
            if longer is not None:
                return longer
        elif self.require_goldbet_longer and matches is not None:
            longer = _goldbet_longer_reason(surebet, matches, None)
            if longer is not None:
                return longer
        return None

    def _soft_age_limit(self, surebet: Surebet) -> timedelta | None:
        if _tennis_total_tip(surebet) and self.tennis_goldbet_max_age is not None:
            return self.tennis_goldbet_max_age
        return self.goldbet_max_age


_LONGER_EXEMPT = frozenset({EUROPEAN_HANDICAP, *DC_CODES})
# CrossMarket wraps EH/DC surebet legs against a Pinnacle handicap; Pin has no
# matching EH face, so same-side longer would always miss and kill the tip.
_LONGER_EXEMPT_ITEMS = frozenset({EUROPEAN_HANDICAP, *DC_CODES, "CrossMarket"})
_TENNIS_TOTAL_MARKETS = frozenset({TOTAL, SET_TOTAL})


def _tennis_total_tip(surebet: Surebet) -> bool:
    return surebet.sport == "Tennis" and surebet.market in _TENNIS_TOTAL_MARKETS


def _tennis_extreme_odds_reason(surebet: Surebet, cap: Decimal | None) -> str | None:
    """Refuse Tennis totals whose board prices look like a late/dead line."""
    if cap is None or not _tennis_total_tip(surebet):
        return None
    for leg in surebet.legs:
        if leg.odds is not None and leg.odds > cap:
            return "extreme_odds"
    return None


def _goldbet_longer_reason(
    surebet: Surebet, matches, margin: Decimal | None = None
) -> str | None:
    """Refuse tips where Goldbet is not long enough vs same-side Pinnacle.

    Without `margin`, Goldbet must be strictly longer. With a margin (Tennis),
    Goldbet must beat Pin by at least that many decimal odds points.
    """
    if "same_line_skipped" in (surebet.flags or ()):
        return None
    if surebet.market in _LONGER_EXEMPT_ITEMS:
        return None
    gold = next((leg for leg in surebet.legs if leg.book == "goldbet"), None)
    if gold is None:
        return "goldbet_pick_incomplete"
    # Prefer the Goldbet leg's own market (cross/DC/middle); fall back to the item.
    market = gold.market or (
        MONEYLINE if surebet.market in DC_CODES else surebet.market
    )
    # EH/DC gold legs inside another label still skip: Pin has no same face.
    if market in _LONGER_EXEMPT:
        return None
    if not market:
        return "pinnacle_same_side_missing"
    period = gold.period or surebet.period
    line = gold.line if gold.line not in (None, "") else surebet.line
    if surebet.kind == "middle" and (gold.line in (None, "")):
        return "pinnacle_same_side_missing"
    pin = pinnacle_same_side(matches, surebet.id, gold.side, period, market, str(line or ""))
    if pin is None:
        return "pinnacle_same_side_missing"
    if margin is not None:
        if gold.odds < pin.odds + margin:
            return "goldbet_not_longer"
    elif gold.odds <= pin.odds:
        return "goldbet_not_longer"
    return None


def integer_line_tip(surebet: Surebet) -> bool:
    """True when the tip sits on a whole line that can push.

    Middles use a `lower-upper` line token; either end being whole counts. The
    engine also flags same-line integers with `push+push` in `structure`.
    European handicap, 1X2, DNB and DC are not push markets: an integer EH line
    still has a priced draw, so those tips must stay open.
    """
    if "push+push" in (surebet.structure or ""):
        return True
    if surebet.market not in _PUSH_LINE_MARKETS:
        return False
    for token in _line_tokens(surebet):
        if fraction_digits(token) == "0":
            return True
    return False


def _line_tokens(surebet: Surebet) -> list[str]:
    line = (surebet.line or "").strip()
    if line and surebet.kind == "middle":
        cut = line.find("-", 1 if line[:1] in "+-" else 0)
        if cut > 0:
            left, right = line[:cut], line[cut + 1 :]
            return [part for part in (left, right) if part]
    if line and "-" not in line[1:]:
        return [line]
    if line:
        cut = line.find("-", 1 if line[:1] in "+-" else 0)
        if cut > 0:
            return [part for part in (line[:cut], line[cut + 1 :]) if part]
        return [line]
    out = []
    for leg in surebet.legs:
        if leg.line:
            out.append(str(leg.line))
    return out


def _pick_incomplete(surebet: Surebet) -> bool:
    """Whether the goldbet selection lacks what the client needs to place the bet."""
    gold = next((leg for leg in surebet.legs if leg.book == "goldbet"), None)
    if gold is None or gold.goldbet is None:
        return True
    pick = gold.goldbet.as_dict()
    needed = ("selId", "evtId", "disId")
    return any(not pick.get(key) for key in needed)


def reject_reason(surebet: Surebet, spec: LiveFilter, now: datetime) -> str | None:
    """The first rule that removes a surebet, or None when the filter keeps it."""
    if surebet.sport not in spec.sports:
        return "sport"
    if surebet.period not in spec.periods:
        return "period"
    group = _market_group(surebet.market)
    if group is None:
        return "market_unknown"
    if not _chosen(group, spec.markets):
        return "market"
    if not _sport_allows(surebet.sport, group, surebet.period):
        return "sport_market_period"
    percent = surebet.profit * _HUNDRED
    if spec.min_profit is not None and percent < spec.min_profit:
        return "min_profit"
    if spec.max_profit is not None and percent > spec.max_profit:
        return "max_profit"
    age = Decimal(str((now - surebet.detected_at).total_seconds()))
    if spec.min_age is not None and age < spec.min_age:
        return "min_age"
    if spec.max_age is not None and age > spec.max_age:
        return "max_age"
    leg_books = {leg.book for leg in surebet.legs}
    if not leg_books or not leg_books <= spec.books:
        return "books"
    if not spec.required <= leg_books:
        return "required_book"
    for leg in surebet.legs:
        if spec.min_odds is not None and leg.odds < spec.min_odds:
            return "min_odds"
        if spec.max_odds is not None and leg.odds > spec.max_odds:
            return "max_odds"
    if group in _LINE_GROUPS and surebet.market in _LINE_MARKETS and surebet.kind != "middle":
        digits = fraction_digits(surebet.line)
        if spec.hide_integer and digits == "0":
            return "hide_integer"
        if spec.hide_quarter and digits in {"25", "75"}:
            return "hide_quarter"
    return None


def keep(surebet: Surebet, spec: LiveFilter, now: datetime) -> bool:
    return reject_reason(surebet, spec, now) is None


def keep_any(surebet: Surebet, specs: list[LiveFilter], now: datetime) -> bool:
    return any(keep(surebet, spec, now) for spec in specs)


def parse_filter_specs(payload: object) -> list[LiveFilter]:
    """The enabled filter specs sent by the page. Empty list when none are on."""
    if not isinstance(payload, list):
        return []
    found: list[LiveFilter] = []
    for item in payload:
        spec = _parse_spec(item)
        if spec is not None:
            found.append(spec)
    return found


def _parse_spec(item: object) -> LiveFilter | None:
    if not isinstance(item, dict):
        return None
    try:
        return LiveFilter(
            min_profit=_bound(item.get("minProfit")),
            max_profit=_bound(item.get("maxProfit")),
            min_age=_bound(item.get("minAge")),
            max_age=_bound(item.get("maxAge")),
            min_odds=_bound(item.get("minOdds")),
            max_odds=_bound(item.get("maxOdds")),
            books=_names(item, "books", BOOKS),
            required=_names(item, "required", ()),
            sports=_names(item, "sports", PAGE_SPORTS),
            periods=_names(item, "periods", PAGE_PERIODS),
            markets=_names(item, "markets", MARKET_GROUPS),
            hide_integer=bool(item.get("hideInteger")),
            hide_quarter=bool(item.get("hideQuarter")),
            compare_same_line=bool(item.get("compareSameLine")),
            min_same_line_diff=_bound(item.get("minSameLineDiff", "0.08")),
            max_same_line_diff=_bound(item.get("maxSameLineDiff", "0.5")),
        )
    except (InvalidOperation, ValueError, TypeError):
        return None


def _bound(value: object) -> Decimal | None:
    if value is None or value == "":
        return None
    return Decimal(str(value))


def _names(item: dict, key: str, default) -> frozenset[str]:
    if key not in item or item[key] is None:
        return frozenset(default)
    value = item[key]
    if not isinstance(value, list):
        raise TypeError(key)
    return frozenset(str(name) for name in value)


def fraction_digits(line: str) -> str | None:
    """Fractional part of a line token. 2 and -2 are 0, -1.25 is 25, 2.5 is 5."""
    text = (line or "").strip()
    if not text:
        return None
    if text[0] in "+-":
        text = text[1:]
    if "." not in text:
        return "0"
    digits = text.split(".", 1)[1].rstrip("0")
    return digits or "0"


def _chosen(group: str, markets: frozenset[str]) -> bool:
    if group in _ALWAYS_GROUPS:
        return True
    return group in markets


def _sport_allows(sport: str, group: str, period: str) -> bool:
    if group == "cross_market":
        return sport == "Soccer" and period in SPORT_PERIODS.get(sport, frozenset())
    offered = SPORT_MARKETS.get(sport, frozenset())
    return group in offered and period in SPORT_PERIODS.get(sport, frozenset())


def _market_group(market: str) -> str | None:
    for name, markets in MARKET_GROUPS.items():
        if market in markets:
            return name
    return None
