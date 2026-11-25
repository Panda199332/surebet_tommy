"""Market contract table shared by scan_common."""

from __future__ import annotations

import unittest

from surebet_scanner.models import (
    DRAW_NO_BET,
    EUROPEAN_HANDICAP,
    MONEYLINE,
    SET_TOTAL,
    TOTAL,
)
from surebet_scanner.scan_common import market_supported


class ContractTableTests(unittest.TestCase):
    def test_supported_rows(self):
        rows = {
            "Soccer": {
                TOTAL: ("FT", "1H"),
                DRAW_NO_BET: ("FT", "1H"),
                MONEYLINE: ("FT", "1H"),
                EUROPEAN_HANDICAP: ("FT", "1H"),
            },
            "Basketball": {TOTAL: ("1H", "Q1", "Q2", "Q3")},
            "Tennis": {TOTAL: ("FT",), SET_TOTAL: ("Set1", "Set2", "Set3", "Set4", "Set5")},
        }
        for sport, markets in rows.items():
            for market, periods in markets.items():
                for period in periods:
                    self.assertTrue(market_supported(sport, market, period), (sport, market, period))

    def test_out_of_contract(self):
        cases = (
            ("Soccer", TOTAL, "Q1"),
            ("Basketball", TOTAL, "FT"),
            ("Tennis", TOTAL, "1H"),
            ("Soccer", "CrossMarket", "FT"),
        )
        for sport, market, period in cases:
            self.assertFalse(market_supported(sport, market, period), (sport, market, period))


if __name__ == "__main__":
    unittest.main()
