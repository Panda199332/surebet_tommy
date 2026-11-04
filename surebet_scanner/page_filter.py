"""라이브 페이지가 목록을 더 좁힐 때 쓰는 규칙.

서버는 걸러지지 않은 목록을 주고, 페이지 스크립트는 이 모듈과 같은 판정을 한다.
수익 최소·최대는 퍼센트다. 비어 있으면 그 방향은 제한이 없다.
필터가 여러 개면 넘어온 필터 중 하나라도 통과하면 남긴다. 빈 목록은 거절이다.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal, InvalidOperation

from .models import GAME_SPREAD, SET_SPREAD, SET_TOTAL, SPREAD, TOTAL, HOME_TOTAL, AWAY_TOTAL, DC_CODES, Surebet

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
    "ml": frozenset({"Moneyline", *DC_CODES}),
    "handicap": frozenset({SPREAD, SET_SPREAD, GAME_SPREAD}),
    "total": frozenset({TOTAL, SET_TOTAL, HOME_TOTAL, AWAY_TOTAL}),
}
_LINE_MARKETS = MARKET_GROUPS["handicap"] | MARKET_GROUPS["total"]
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


def keep(surebet: Surebet, spec: LiveFilter, now: datetime) -> bool:
    if surebet.sport not in spec.sports or surebet.period not in spec.periods:
        return False
    group = _market_group(surebet.market)
    if group is None or group not in spec.markets:
        return False
    percent = surebet.profit * _HUNDRED
    if spec.min_profit is not None and percent < spec.min_profit:
        return False
    if spec.max_profit is not None and percent > spec.max_profit:
        return False
    age = Decimal(str((now - surebet.detected_at).total_seconds()))
    if spec.min_age is not None and age < spec.min_age:
        return False
    if spec.max_age is not None and age > spec.max_age:
        return False
    leg_books = {leg.book for leg in surebet.legs}
    if not leg_books or not leg_books <= spec.books:
        return False
    if not spec.required <= leg_books:
        return False
    for leg in surebet.legs:
        if spec.min_odds is not None and leg.odds < spec.min_odds:
            return False
        if spec.max_odds is not None and leg.odds > spec.max_odds:
            return False
    if group in {"handicap", "total"} and surebet.market in _LINE_MARKETS:
        digits = fraction_digits(surebet.line)
        if spec.hide_integer and digits == "0":
            return False
        if spec.hide_quarter and digits in {"25", "75"}:
            return False
    return True


def keep_any(surebet: Surebet, specs: list[LiveFilter], now: datetime) -> bool:
    return any(keep(surebet, spec, now) for spec in specs)


def parse_filter_specs(payload: object) -> list[LiveFilter]:
    """페이지가 보낸 켜진 필터 스펙. 배열이 아니면 팁을 내지 않도록 빈 목록이다."""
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
    """라인 토큰의 소수부. 2 와 -2 는 0, -1.25 는 25, 2.5 는 5."""
    text = (line or "").strip()
    if not text:
        return None
    if text[0] in "+-":
        text = text[1:]
    if "." not in text:
        return "0"
    digits = text.split(".", 1)[1].rstrip("0")
    return digits or "0"


def _market_group(market: str) -> str | None:
    for name, markets in MARKET_GROUPS.items():
        if market in markets:
            return name
    return None
