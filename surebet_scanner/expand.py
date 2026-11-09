"""Handicap middles with different home and away lines.

The engine keeps its own same-line path. This module only adds the handicap
pairs where the home leg and the away leg open a band. The home leg is the
lower line and the away leg is the higher line. A whole line pushes when the
margin equals it, so the pushed stake is refunded while the other leg pays.
A quarter line is split in two and stays out.

The line key is the home line on both books. Goldbet keys the away side by its
own away line, so the away line is the opposite sign there. Pinnacle keys the
away side by the same home line, so the away line is the opposite sign too.
"""

from __future__ import annotations

from decimal import Decimal

from .models import (
    AWAY,
    GAME_SPREAD,
    HOME,
    SET_SPREAD,
    SPREAD,
    Leg,
    Quote,
    Surebet,
    line_token,
)

_ONE = Decimal(1)
# A European handicap has a draw outcome, so the band between the two lines
# loses both legs and never pays. Only the two-way Asian handicaps are listed.
_HANDICAP_MARKETS = frozenset({SPREAD, SET_SPREAD, GAME_SPREAD})


def _is_single_line(line: Decimal) -> bool:
    """A whole or half line settles in one step; a quarter line is split."""
    doubled = line * 2
    return doubled == doubled.to_integral_value()


def _is_whole_line(line: Decimal) -> bool:
    return line == line.to_integral_value()


def _away_line(line: Decimal) -> Decimal:
    """The away side of a key.

    Both books key the away side by the home line: Pinnacle repeats the home
    line on the away row, and Goldbet negates its own away line. So the away
    line is the opposite sign of the key on every book.
    """
    return -line


def _best_handicap(home: list[Quote], away: list[Quote]) -> tuple[Quote, Quote] | None:
    """Pick the highest profit pair whose legs come from different books."""
    winner: tuple[Quote, Quote] | None = None
    winner_implied: Decimal | None = None
    for home_quote in home:
        for away_quote in away:
            if home_quote.book == away_quote.book:
                continue
            implied = _ONE / home_quote.odds + _ONE / away_quote.odds
            if winner_implied is None or implied < winner_implied:
                winner = (home_quote, away_quote)
                winner_implied = implied
    return winner


def _leg(quote: Quote, implied: Decimal) -> Leg:
    """The leg shows its own line: the key for the home side, the opposite for away."""
    line = quote.line if quote.side == HOME else _away_line(quote.line)
    return Leg(
        book=quote.book,
        side=quote.side,
        odds=quote.odds,
        stake=(_ONE / quote.odds) / implied,
        received_at=quote.received_at,
        source_event_id=quote.source_event_id,
        home=quote.home,
        away=quote.away,
        goldbet=quote.goldbet,
        line=line_token(line),
        market=quote.market,
        period=quote.period,
    )


def _settle(quote: Quote, margin: int) -> str:
    """Settle one handicap leg at the given home margin."""
    if quote.side == HOME:
        threshold = -quote.line
        if margin > threshold:
            return "win"
        if margin == threshold:
            return "push"
        return "lose"
    if quote.side == AWAY:
        threshold = _away_line(quote.line)
        if margin < threshold:
            return "win"
        if margin == threshold:
            return "push"
        return "lose"
    return "lose"


def _net(quote: Quote, margin: int) -> Decimal:
    status = _settle(quote, margin)
    if status == "win":
        return quote.odds
    if status == "push":
        return _ONE
    return Decimal(0)


def _profit(home: Quote, away: Quote, home_stake: Decimal, away_stake: Decimal, margin: int) -> Decimal:
    return _net(home, margin) * home_stake + _net(away, margin) * away_stake - _ONE


def _surebet(event, identity, period, market, line, legs, profit, detected, flags, middle, middle_size) -> Surebet:
    return Surebet(
        id=identity,
        sport=event.sport,
        league=event.league,
        home=event.home,
        away=event.away,
        period=period,
        market=market,
        line=line,
        legs=legs,
        profit=profit,
        detected_at=detected,
        flags=flags,
        kind="middle",
        middle=middle,
        middle_size=middle_size,
    )


def _floor(value: Decimal) -> int:
    return int(value.to_integral_value(rounding="ROUND_FLOOR"))


def _ceil(value: Decimal) -> int:
    return int(value.to_integral_value(rounding="ROUND_CEILING"))


def _handicap_view(
    event,
    period,
    market,
    home_line,
    away_line,
    chosen,
    now,
    flags,
    settings,
    opened,
    found,
    views,
) -> None:
    """The band is the middle, so the two outer margins are the lowest."""
    home, away = chosen
    implied = _ONE / home.odds + _ONE / away.odds
    home_stake = (_ONE / home.odds) / implied
    away_stake = (_ONE / away.odds) / implied
    lower = -home_line
    upper = _away_line(away_line)
    if lower >= upper:
        return
    middle_margin = _floor(lower) + 1
    if middle_margin >= upper:
        return
    middle = _profit(home, away, home_stake, away_stake, middle_margin)
    scenarios = [
        _profit(home, away, home_stake, away_stake, _ceil(lower) - 1),
        _profit(home, away, home_stake, away_stake, _floor(upper) + 1),
    ]
    if _is_whole_line(lower):
        scenarios.append(_profit(home, away, home_stake, away_stake, int(lower)))
    if _is_whole_line(upper):
        scenarios.append(_profit(home, away, home_stake, away_stake, int(upper)))
    profit = min(scenarios)
    size = upper - lower
    line = f"{line_token(lower)}-{line_token(upper)}"
    identity = f"{event.id}|{period}|{market}|{line}"
    legs = (_leg(home, implied), _leg(away, implied))
    views.append(
        _surebet(event, identity, period, market, line, legs, profit, now, flags, middle, size)
    )
    if profit < settings.min_profit:
        return
    previous = opened.get(identity)
    detected = previous.detected_at if previous else now
    found[identity] = _surebet(
        event, identity, period, market, line, legs, profit, detected, flags, middle, size
    )


def collect_handicap_middles(event, now, flags, settings, opened, found, views) -> None:
    """Collect the handicap pairs where the home and away lines open a band."""
    grouped: dict[tuple[str, str], dict[str, dict[Decimal, list[Quote]]]] = {}
    for quote in event.quotes:
        if quote.market not in _HANDICAP_MARKETS or quote.line is None:
            continue
        if quote.side not in {HOME, AWAY}:
            continue
        if now - quote.received_at > settings.max_leg_age:
            continue
        if not _is_single_line(quote.line):
            continue
        sides = grouped.setdefault((quote.period, quote.market), {})
        sides.setdefault(quote.side, {}).setdefault(quote.line, []).append(quote)
    for (period, market), sides in grouped.items():
        home = sides.get(HOME)
        away = sides.get(AWAY)
        if not home or not away:
            continue
        for home_line in sorted(home):
            for away_line in sorted(away):
                upper = _away_line(away_line)
                if -home_line >= upper:
                    continue
                chosen = _best_handicap(home[home_line], away[away_line])
                if chosen is None:
                    continue
                _handicap_view(
                    event,
                    period,
                    market,
                    home_line,
                    away_line,
                    chosen,
                    now,
                    flags,
                    settings,
                    opened,
                    found,
                    views,
                )
