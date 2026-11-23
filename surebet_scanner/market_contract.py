"""The market contract the Pinnacle hub and its clients agree on.

The hub keeps the transport and parser, but the set of quote markets it may
publish is the same table the scanners compare. The page-only DC-xx codes are
not quote markets, so they stay out of this fingerprint.
"""

from __future__ import annotations

import hashlib
import json

from . import markets
from .models import DC_CODES, Quote, SPREAD

PROTOCOL_VERSION = 1

# Soccer Asian handicap is never a board market; it is only the Pinnacle leg of
# a Goldbet EH/DNB cross. This rule names the book so a soft-book spread cannot
# slip through the hub.
CROSS_PERIODS = frozenset({"FT", "1H"})
CROSS_ONLY = frozenset({("pinnacle", "Soccer", SPREAD)})


def _quote_rows(sport: str) -> frozenset[tuple[str, str]]:
    return frozenset(
        (market, period)
        for market, period in markets.ALLOWED.get(sport, frozenset())
        if market not in DC_CODES
    )


def cross_only(book: str, sport: str, market: str, period: str) -> bool:
    return period in CROSS_PERIODS and (book, sport, market) in CROSS_ONLY


def keeps(quote: Quote) -> bool:
    """Whether the hub may publish this quote."""
    if quote.market in DC_CODES:
        return False
    return (quote.market, quote.period) in _quote_rows(quote.sport) or cross_only(
        quote.book, quote.sport, quote.market, quote.period
    )


def filter_quotes(quotes) -> list[Quote]:
    return [quote for quote in quotes if keeps(quote)]


def contract_table() -> dict:
    """The contract in a JSON-friendly shape, for logs and the hello message."""
    return {
        "quote_markets": {
            sport: sorted([market, period] for market, period in _quote_rows(sport))
            for sport in markets.ALLOWED
        },
        "cross_periods": sorted(CROSS_PERIODS),
        "cross_only_books": sorted([book, sport, market] for book, sport, market in CROSS_ONLY),
    }


def contract_hash() -> str:
    """A stable fingerprint of every rule the hub and a scanner must share."""
    payload = json.dumps(contract_table(), sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()[:16]


def main(argv: list[str] | None = None) -> int:
    import argparse

    parser = argparse.ArgumentParser(description="Print the shared market contract")
    parser.add_argument("--hash", action="store_true", help="print only the contract hash")
    args = parser.parse_args(argv)
    if args.hash:
        print(contract_hash())
    else:
        print(json.dumps({"hash": contract_hash(), **contract_table()}, indent=2, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
