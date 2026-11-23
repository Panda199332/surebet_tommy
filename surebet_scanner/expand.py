"""Cross-market pairs that settle on one home margin.

Goldbet's European handicap / DNB may meet Pinnacle's Asian handicap, and the
1X2 / double chance / European handicap legs may meet each other. A quarter line
is split in two and stays out; a whole line pushes and is settled per margin.
"""

from __future__ import annotations

from decimal import Decimal

from . import markets
from .diag import NULL_STATS
from .middle_audit import log_middle_audit
from .models import (
    AWAY,
    DOUBLE_CHANCE,
    DRAW,
    DRAW_NO_BET,
    EUROPEAN_HANDICAP,
    HOME,
    MONEYLINE,
    ONE_TWO,
    ONE_X,
    SPREAD,
    X_TWO,
    Leg,
    Quote,
    Surebet,
    line_token,
)

_ONE = Decimal(1)


def _is_single_line(line: Decimal) -> bool:
    """A whole or half line settles in one step; a quarter line is split."""
    doubled = line * 2
    return doubled == doubled.to_integral_value()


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


# --- Cross-market: Soccer 1X2, double chance, European handicap, Asian spread ---
#
# Two legs from different markets settle on the same home margin (home goals
# minus away goals) of one period. Every rule below is authored here, never read
# from a feed. A European handicap leg with home key h wins Home when
# margin + h > 0, Draw when it is 0 and Away when it is below 0. The away leg
# shows the opposite sign of the key. Draw no bet refunds on a draw. An Asian
# spread (home key L) wins Home when margin > -L and Away when margin < L, and
# refunds when the margin lands on the threshold. Goldbet European handicap /
# DNB may pair with Pinnacle Asian; DNB only with Asian 0. 1X2 with double
# chance is the DC-01..06 path in the engine, so that pair is skipped here.
CROSS_MARKET = "CrossMarket"
_CROSS_PERIODS = markets.CROSS_PERIODS
_CROSS_MARKETS = frozenset({MONEYLINE, DOUBLE_CHANCE, EUROPEAN_HANDICAP, DRAW_NO_BET, SPREAD})
# Both books refund a draw no bet stake on a draw (confirmed by the user; the feeds
# carry no settlement data). Set False to compare DNB pairs without opening them.
DNB_VERIFIED = True
_ZERO = Decimal(0)


def _cross_wins(quote: Quote, margin: int) -> bool | None:
    """True or False when the settlement is verified, None when it is not."""
    side = quote.side
    if quote.market == MONEYLINE:
        if side == HOME:
            return margin > 0
        if side == DRAW:
            return margin == 0
        if side == AWAY:
            return margin < 0
    elif quote.market == DOUBLE_CHANCE:
        if side == ONE_X:
            return margin >= 0
        if side == X_TWO:
            return margin <= 0
        if side == ONE_TWO:
            return margin != 0
    elif quote.market == DRAW_NO_BET:
        if side == HOME:
            return margin > 0
        if side == AWAY:
            return margin < 0
    elif quote.market == EUROPEAN_HANDICAP and quote.line is not None:
        if not _is_single_line(quote.line):
            return None
        shifted = margin + quote.line
        if side == HOME:
            return shifted > 0
        if side == DRAW:
            return shifted == 0
        if side == AWAY:
            return shifted < 0
    elif quote.market == SPREAD and quote.line is not None:
        if not _is_single_line(quote.line) or side not in {HOME, AWAY}:
            return None
        if side == HOME:
            return margin > -quote.line
        return margin < quote.line
    return None


def _cross_refund(quote: Quote, margin: int) -> bool:
    """Draw no bet refunds on a draw; Asian whole/half lines refund on the push."""
    if quote.market == DRAW_NO_BET:
        return margin == 0
    if quote.market == SPREAD and quote.line is not None and _is_single_line(quote.line):
        if quote.side == HOME:
            return margin == -quote.line
        if quote.side == AWAY:
            return margin == quote.line
    return False


def _cross_token(quote: Quote) -> str:
    """The line the leg is bet on: the key for home and draw, the opposite for away."""
    if quote.market not in {EUROPEAN_HANDICAP, SPREAD} or quote.line is None:
        return ""
    return line_token(_away_line(quote.line) if quote.side == AWAY else quote.line)


def _cross_name(quote: Quote) -> str:
    token = _cross_token(quote)
    return f"{quote.market}:{quote.side}" + (f" {token}" if token else "")


def _cross_leg(quote: Quote, implied: Decimal) -> Leg:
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
        line=_cross_token(quote),
        market=quote.market,
        period=quote.period,
    )


def _cross_surebet(event, identity, period, line, legs, profit, detected, flags, middle, size, structure):
    return Surebet(
        id=identity,
        sport=event.sport,
        league=event.league,
        home=event.home,
        away=event.away,
        period=period,
        market=CROSS_MARKET,
        line=line,
        legs=legs,
        profit=profit,
        detected_at=detected,
        flags=flags,
        kind="surebet",
        middle=middle,
        middle_size=size,
        structure=structure,
    )


def _cross_view(event, period, chosen, now, flags, settings, opened, found, views, stats=NULL_STATS) -> None:
    first, second = chosen
    implied = _ONE / first.odds + _ONE / second.odds
    stakes = ((_ONE / first.odds) / implied, (_ONE / second.odds) / implied)
    reach = int(max(abs(first.line or 0), abs(second.line or 0))) + 3
    nets = []
    both = []
    both_margins = []
    pushed = False
    for margin in range(-reach, reach + 1):
        wins = (_cross_wins(first, margin), _cross_wins(second, margin))
        if wins[0] is None or wins[1] is None:
            stats.count("scan", "settlement_unknown", event.sport, period, CROSS_MARKET, event.id)
            return
        refunds = tuple(_cross_refund(quote, margin) for quote in chosen)
        if not any(wins) and not any(refunds):
            # A margin where both legs lose is not a surebet.
            stats.count("scan", "margin_both_lose", event.sport, period, CROSS_MARKET, event.id)
            return
        # Both legs refunding (DNB draw + Asian push at 0) returns the stakes: net 0.
        paid = Decimal(0)
        for stake, quote, hit, refund in zip(stakes, chosen, wins, refunds):
            if hit:
                paid += stake * quote.odds
            elif refund:
                paid += stake
        nets.append(paid - _ONE)
        if all(wins):
            both.append(paid - _ONE)
            both_margins.append(margin)
        if any(refunds):
            pushed = True
    worst = min(nets)
    # DNB + Asian 0 breaks even when both refund on a draw; the tip profit is the
    # lowest winning margin, not the zero push.
    gains = [net for net in nets if net > 0]
    if worst < 0 or not gains:
        profit = worst
    elif worst == 0:
        profit = min(gains)
    else:
        profit = worst
    middle = max(both) if both else Decimal(0)
    size = Decimal(len(both))
    structure = "win+push" if pushed else ("win+win" if both else "win+lose")
    line = f"{_cross_name(first)} + {_cross_name(second)}"
    identity = f"{event.id}|{period}|{CROSS_MARKET}|{line}"
    legs = (_cross_leg(first, implied), _cross_leg(second, implied))
    item = _cross_surebet(event, identity, period, line, legs, profit, now, flags, middle, size, structure)
    views.append(item)
    reason = None
    if worst < 0 or not gains:
        reason = "not_profitable"
    elif profit < settings.min_profit:
        reason = "below_min_profit"
    elif not DNB_VERIFIED and any(quote.market == DRAW_NO_BET for quote in chosen):
        reason = "dnb_unverified"
    settlement = {
        "conditions": {
            "first": {
                "market": first.market,
                "side": first.side,
                "line": _cross_token(first),
            },
            "second": {
                "market": second.market,
                "side": second.side,
                "line": _cross_token(second),
            },
        },
        "win_conditions": [],
        "loss_conditions": [],
        "push_conditions": [],
        "quarter_line_split": False,
        "quarter_line_split_conditions": None,
        "simultaneous_hit_exists": bool(both_margins),
        "simultaneous_hit_low": min(both_margins) if both_margins else None,
        "simultaneous_hit_high": max(both_margins) if both_margins else None,
        "middle_verdict": (
            "middle" if both_margins and middle > 0 else "surebet" if profit > 0 else "not_profitable"
        ),
        "rejection_reason": reason,
    }
    log_middle_audit(
        item,
        event,
        first,
        second,
        None,
        None,
        profit,
        middle,
        size,
        now,
        source="scanner",
        reason=reason,
        market_kind="cross",
        structure=structure,
        settlement=settlement,
    )
    if worst < 0 or not gains:
        stats.count("scan", "not_profitable", event.sport, period, CROSS_MARKET, identity)
        return
    if profit < settings.min_profit:
        stats.item("scan", "below_min_profit", views[-1])
        return
    if not DNB_VERIFIED and any(quote.market == DRAW_NO_BET for quote in chosen):
        stats.item("scan", "dnb_unverified", views[-1])
        return
    previous = opened.get(identity)
    detected = previous.detected_at if previous else now
    found[identity] = _cross_surebet(
        event, identity, period, line, legs, profit, detected, flags, middle, size, structure
    )


def _cross_pair_allowed(left: tuple, right: tuple, left_quotes: list[Quote], right_quotes: list[Quote]) -> bool:
    """Whether these two keys may be compared.

    Goldbet European handicap / DNB may meet Pinnacle Asian. DNB only meets Asian 0
    on the opposite side. Other cross pairs keep the previous free book matching.
    """
    markets = {left[1], right[1]}
    if markets == {MONEYLINE, DOUBLE_CHANCE}:
        return False
    if DOUBLE_CHANCE in markets:
        # Goldbet does not quote a double chance: it is always the Pinnacle leg.
        dc_quotes = left_quotes if left[1] == DOUBLE_CHANCE else right_quotes
        if any(quote.book != "pinnacle" for quote in dc_quotes):
            return False
    if SPREAD not in markets:
        return True
    if left[1] == SPREAD:
        spread_key, other_key, spread_quotes, other_quotes = left, right, left_quotes, right_quotes
    else:
        spread_key, other_key, spread_quotes, other_quotes = right, left, right_quotes, left_quotes
    if other_key[1] not in {EUROPEAN_HANDICAP, DRAW_NO_BET}:
        return False
    if any(quote.book != "pinnacle" for quote in spread_quotes):
        return False
    if any(quote.book != "goldbet" for quote in other_quotes):
        return False
    if other_key[1] == DRAW_NO_BET:
        if spread_key[3] != _ZERO:
            return False
        if other_key[2] == spread_key[2]:
            return False
    return True


def collect_cross_market(event, now, flags, settings, opened, found, views, stats=NULL_STATS) -> None:
    """Collect Soccer pairs from two different markets that cover every margin."""
    if event.sport != "Soccer":
        return
    groups: dict[tuple, list[Quote]] = {}
    for quote in event.quotes:
        if quote.period not in _CROSS_PERIODS or quote.market not in _CROSS_MARKETS:
            continue
        if now - quote.received_at > settings.max_leg_age:
            stats.count("scan", "leg_too_old", event.sport, quote.period, quote.market, event.id)
            continue
        if _cross_wins(quote, 0) is None:
            stats.count("scan", "settlement_unknown", event.sport, quote.period, quote.market, event.id)
            continue
        groups.setdefault((quote.period, quote.market, quote.side, quote.line), []).append(quote)
    keys = sorted(
        groups,
        key=lambda key: (key[0], key[1], key[2], key[3] if key[3] is not None else Decimal(0)),
    )
    for index, left in enumerate(keys):
        for right in keys[index + 1 :]:
            if left[0] != right[0] or left[1] == right[1]:
                continue
            if not _cross_pair_allowed(left, right, groups[left], groups[right]):
                continue
            chosen = _best_handicap(groups[left], groups[right])
            if chosen is None:
                continue
            _cross_view(event, left[0], chosen, now, flags, settings, opened, found, views, stats)

