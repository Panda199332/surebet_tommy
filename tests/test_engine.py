import unittest
from datetime import datetime, timedelta, timezone
from decimal import Decimal

from surebet_scanner.config import Settings
from surebet_scanner.engine import SurebetEngine
from surebet_scanner.match import MatchedEvent
from surebet_scanner.models import (
    AWAY,
    DOUBLE_CHANCE,
    DRAW,
    HOME,
    MONEYLINE,
    ONE_TWO,
    ONE_X,
    OVER,
    UNDER,
    X_TWO,
    GoldbetPick,
    Quote,
)

NOW = datetime(2026, 10, 20, 3, 0, tzinfo=timezone.utc)


def q(**kwargs) -> Quote:
    base = dict(
        book="goldbet",
        sport="Tennis",
        source_event_id="1",
        league="ATP",
        home="Sinner",
        away="Alcaraz",
        period="FT",
        market="Moneyline",
        line=None,
        side=HOME,
        odds=Decimal("1.95"),
        score="1-0",
        received_at=NOW,
    )
    base.update(kwargs)
    return Quote(**base)


def event(quotes, scores=None, sport="Tennis", home="Sinner", away="Alcaraz"):
    books = []
    for quote in quotes:
        if quote.book not in books:
            books.append(quote.book)
    return MatchedEvent(
        id="Tennis|" + "|".join(f"{book}:1" for book in books),
        sport=sport,
        league="ATP",
        home=home,
        away=away,
        quotes=quotes,
        scores=scores or {book: "1-0" for book in books},
    )


class EngineTests(unittest.TestCase):
    def setUp(self):
        self.engine = SurebetEngine(Settings())

    def test_two_way_profit_and_stakes(self):
        result = self.engine.update(
            [
                event(
                    [
                        q(book="goldbet", market="Total", line=Decimal("22.5"), side=OVER, odds=Decimal("1.95")),
                        q(book="pinnacle", market="Total", line=Decimal("22.5"), side=UNDER, odds=Decimal("2.15"), source_event_id="2"),
                    ]
                )
            ],
            NOW,
        )
        self.assertEqual(len(result.opened), 1)
        sure = result.opened[0]
        implied = Decimal(1) / Decimal("1.95") + Decimal(1) / Decimal("2.15")
        self.assertEqual(sure.profit, Decimal(1) / implied - 1)
        self.assertAlmostEqual(float(sum(leg.stake for leg in sure.legs)), 1.0, places=9)
        self.assertGreater(sure.profit, Decimal("0.02"))
        self.assertEqual({leg.book for leg in sure.legs}, {"goldbet", "pinnacle"})

    def test_goldbet_pick_follows_only_the_goldbet_leg(self):
        pick = GoldbetPick(sel_id="11", odds_id="22", mark_id="33", event_id="31", aams_id="A1")
        result = self.engine.update(
            [
                event(
                    [
                        q(book="goldbet", market="Total", line=Decimal("22.5"), side=OVER, odds=Decimal("2.10"), goldbet=pick),
                        q(book="pinnacle", market="Total", line=Decimal("22.5"), side=UNDER, odds=Decimal("2.10"), source_event_id="2"),
                    ]
                )
            ],
            NOW,
        )
        legs = {leg.book: leg for leg in result.opened[0].legs}
        self.assertEqual(legs["goldbet"].goldbet, pick)
        self.assertIsNone(legs["pinnacle"].goldbet)

    def test_profit_threshold(self):
        low = self.engine.update(
            [
                event(
                    [
                        q(market="Total", line=Decimal("22.5"), side=OVER, odds=Decimal("2.008")),
                        q(book="pinnacle", market="Total", line=Decimal("22.5"), side=UNDER, odds=Decimal("2.008"), source_event_id="2"),
                    ]
                )
            ],
            NOW,
        )
        self.assertEqual(low.opened, ())
        self.assertEqual(len(low.compares), 1)
        self.assertEqual(low.compares[0].profit, Decimal("0.004"))
        self.assertEqual(len(low.compares[0].legs), 2)
        high = SurebetEngine(Settings()).update(
            [
                event(
                    [
                        q(market="Total", line=Decimal("22.5"), side=OVER, odds=Decimal("2.01")),
                        q(book="pinnacle", market="Total", line=Decimal("22.5"), side=UNDER, odds=Decimal("2.01"), source_event_id="2"),
                    ]
                )
            ],
            NOW,
        )
        self.assertEqual(len(high.opened), 1)
        self.assertEqual(high.opened[0].profit, Decimal("0.005"))

    def test_same_book_and_different_lines_are_not_surebets(self):
        same = self.engine.update(
            [
                event(
                    [
                        q(market="Total", line=Decimal("22.5"), side=OVER, odds=Decimal("3")),
                        q(market="Total", line=Decimal("22.5"), side=UNDER, odds=Decimal("3")),
                        q(book="pinnacle", market="Total", line=Decimal("22.5"), side=OVER, odds=Decimal("1.50"), source_event_id="2"),
                        q(book="pinnacle", market="Total", line=Decimal("22.5"), side=UNDER, odds=Decimal("1.50"), source_event_id="2"),
                    ]
                )
            ],
            NOW,
        )
        self.assertEqual(same.opened, ())
        self.assertEqual(same.compared, 1)

        lines = SurebetEngine(Settings()).update(
            [
                event(
                    [
                        q(market="Total", line=Decimal("2.5"), side=OVER, odds=Decimal("2.10")),
                        q(
                            book="pinnacle",
                            market="Total",
                            line=Decimal("2.25"),
                            side=UNDER,
                            odds=Decimal("2.10"),
                            source_event_id="2",
                        ),
                    ]
                )
            ],
            NOW,
        )
        self.assertEqual(lines.opened, ())
        self.assertEqual(lines.compared, 0)

    def test_best_odds_are_taken_per_book_not_per_side(self):
        result = self.engine.update(
            [
                event(
                    [
                        q(market="Total", line=Decimal("2.5"), side=OVER, odds=Decimal("2.10")),
                        q(market="Total", line=Decimal("2.5"), side=UNDER, odds=Decimal("2.10")),
                        q(
                            book="pinnacle",
                            market="Total",
                            line=Decimal("2.5"),
                            side=OVER,
                            odds=Decimal("2.09"),
                            source_event_id="2",
                        ),
                        q(
                            book="pinnacle",
                            market="Total",
                            line=Decimal("2.5"),
                            side=UNDER,
                            odds=Decimal("2.09"),
                            source_event_id="2",
                        ),
                    ]
                )
            ],
            NOW,
        )
        self.assertEqual(result.compared, 1)
        self.assertEqual(len(result.opened), 1)
        sure = result.opened[0]
        implied = Decimal(1) / Decimal("2.10") + Decimal(1) / Decimal("2.09")
        self.assertEqual(sure.profit, Decimal(1) / implied - 1)
        self.assertEqual({leg.book for leg in sure.legs}, {"goldbet", "pinnacle"})
        legs = {leg.book: leg for leg in sure.legs}
        self.assertEqual(legs["goldbet"].side, OVER)
        self.assertEqual(legs["goldbet"].odds, Decimal("2.10"))
        self.assertEqual(legs["pinnacle"].side, UNDER)
        self.assertEqual(legs["pinnacle"].odds, Decimal("2.09"))

    def test_highest_profit_combination_is_chosen(self):
        result = self.engine.update(
            [
                event(
                    [
                        q(market="Total", line=Decimal("2.5"), side=OVER, odds=Decimal("2.00")),
                        q(
                            book="pinnacle",
                            market="Total",
                            line=Decimal("2.5"),
                            side=UNDER,
                            odds=Decimal("2.20"),
                            source_event_id="2",
                        ),
                        q(
                            book="soft",
                            market="Total",
                            line=Decimal("2.5"),
                            side=OVER,
                            odds=Decimal("2.10"),
                            source_event_id="3",
                        ),
                        q(
                            book="soft",
                            market="Total",
                            line=Decimal("2.5"),
                            side=UNDER,
                            odds=Decimal("2.10"),
                            source_event_id="3",
                        ),
                    ]
                )
            ],
            NOW,
        )
        self.assertEqual(len(result.opened), 1)
        sure = result.opened[0]
        self.assertEqual({leg.book for leg in sure.legs}, {"soft", "pinnacle"})
        legs = {leg.book: leg for leg in sure.legs}
        self.assertEqual(legs["soft"].side, OVER)
        self.assertEqual(legs["soft"].odds, Decimal("2.10"))
        self.assertEqual(legs["pinnacle"].side, UNDER)
        self.assertEqual(legs["pinnacle"].odds, Decimal("2.20"))
        implied = Decimal(1) / Decimal("2.10") + Decimal(1) / Decimal("2.20")
        self.assertEqual(sure.profit, Decimal(1) / implied - 1)

    def test_only_full_time_moneyline_opens(self):
        opened = self.engine.update(
            [
                event(
                    [
                        q(market="Total", line=Decimal("22.5"), side=OVER, odds=Decimal("2.10")),
                        q(
                            book="pinnacle",
                            market="Total",
                            line=Decimal("22.5"),
                            side=UNDER,
                            odds=Decimal("2.10"),
                            source_event_id="2",
                        ),
                    ]
                )
            ],
            NOW,
        )
        self.assertEqual(len(opened.opened), 1)
        self.assertEqual(opened.opened[0].market, "Total")
        self.assertEqual(opened.opened[0].period, "FT")

        match_winner = SurebetEngine(Settings()).update(
            [
                event(
                    [
                        q(side=HOME, odds=Decimal("2.10")),
                        q(book="pinnacle", side=AWAY, odds=Decimal("2.10"), source_event_id="2"),
                    ]
                )
            ],
            NOW,
        )
        self.assertEqual(len(match_winner.opened), 1)
        self.assertEqual({leg.side for leg in match_winner.opened[0].legs}, {HOME, AWAY})

        blocked = [
            [
                q(period="Q1", side=HOME, odds=Decimal("2.10")),
                q(book="pinnacle", period="Q1", side=AWAY, odds=Decimal("2.10"), source_event_id="2"),
            ],
            [
                q(market="Total", period="Set1", line=Decimal("9.5"), side=OVER, odds=Decimal("2.10")),
                q(
                    book="pinnacle",
                    market="Total",
                    period="Set1",
                    line=Decimal("9.5"),
                    side=UNDER,
                    odds=Decimal("2.10"),
                    source_event_id="2",
                ),
            ],
        ]
        for quotes in blocked:
            result = SurebetEngine(Settings()).update([event(quotes)], NOW)
            self.assertEqual(result.opened, ())
            self.assertEqual(result.compared, 0)

    def test_tennis_set_moneyline_opens_on_the_same_set(self):
        opened = self.engine.update(
            [
                event(
                    [
                        q(period="Set2", side=HOME, odds=Decimal("2.10")),
                        q(book="pinnacle", period="Set2", side=AWAY, odds=Decimal("2.10"), source_event_id="2"),
                    ]
                )
            ],
            NOW,
        )
        self.assertEqual(len(opened.opened), 1)
        self.assertEqual(opened.opened[0].period, "Set2")
        self.assertEqual(opened.opened[0].market, "Moneyline")
        sets = SurebetEngine(Settings()).update(
            [
                event(
                    [
                        q(period="Set2", market="SetTotal", line=Decimal("9.5"), side=OVER, odds=Decimal("2.10")),
                        q(
                            book="pinnacle",
                            period="Set2",
                            market="SetTotal",
                            line=Decimal("9.5"),
                            side=UNDER,
                            odds=Decimal("2.10"),
                            source_event_id="2",
                        ),
                    ]
                )
            ],
            NOW,
        )
        self.assertEqual(len(sets.opened), 1)
        self.assertEqual(sets.opened[0].market, "SetTotal")
        self.assertEqual(sets.opened[0].period, "Set2")

        mixed = SurebetEngine(Settings()).update(
            [
                event(
                    [
                        q(period="Set1", side=HOME, odds=Decimal("2.10")),
                        q(book="pinnacle", period="Set2", side=AWAY, odds=Decimal("2.10"), source_event_id="2"),
                    ]
                )
            ],
            NOW,
        )
        self.assertEqual(mixed.opened, ())
        self.assertEqual(mixed.compared, 0)

        soccer = SurebetEngine(Settings()).update(
            [
                event(
                    [
                        q(sport="Soccer", period="Set1", side=HOME, odds=Decimal("2.10")),
                        q(
                            book="pinnacle",
                            sport="Soccer",
                            period="Set1",
                            side=AWAY,
                            odds=Decimal("2.10"),
                            source_event_id="2",
                        ),
                    ],
                    sport="Soccer",
                )
            ],
            NOW,
        )
        self.assertEqual(soccer.opened, ())

    def test_basketball_spread_never_opens_a_same_line_surebet(self):
        opened = self.engine.update(
            [
                event(
                    [
                        q(sport="Basketball", market="Spread", line=Decimal("-22.5"), side=HOME, odds=Decimal("2.10")),
                        q(
                            book="pinnacle",
                            sport="Basketball",
                            market="Spread",
                            line=Decimal("-22.5"),
                            side=AWAY,
                            odds=Decimal("2.10"),
                            source_event_id="2",
                        ),
                    ],
                    sport="Basketball",
                )
            ],
            NOW,
        )
        self.assertEqual(opened.opened, ())
        self.assertEqual(opened.compared, 0)

        blocked = [
            [
                q(sport="Basketball", market="Spread", line=Decimal("-22.5"), side=HOME, odds=Decimal("2.10")),
                q(
                    book="pinnacle",
                    sport="Basketball",
                    market="Spread",
                    line=Decimal("-12.5"),
                    side=AWAY,
                    odds=Decimal("2.10"),
                    source_event_id="2",
                ),
            ],
        ]
        result = SurebetEngine(Settings()).update([event(blocked[0], sport="Basketball")], NOW)
        self.assertEqual(result.opened, ())
        self.assertEqual(result.compared, 0)

        soccer = SurebetEngine(Settings()).update(
            [
                event(
                    [
                        q(sport="Soccer", market="Spread", line=Decimal("-1.5"), side=HOME, odds=Decimal("2.10"), score="0-0"),
                        q(
                            book="pinnacle",
                            sport="Soccer",
                            market="Spread",
                            line=Decimal("-1.5"),
                            side=AWAY,
                            odds=Decimal("2.10"),
                            source_event_id="2",
                            score="0-0",
                        ),
                    ],
                    sport="Soccer",
                )
            ],
            NOW,
        )
        self.assertEqual(soccer.opened, ())
        self.assertEqual(soccer.compared, 0)

    def test_soccer_full_time_handicap_and_tennis_game_handicap(self):
        half = SurebetEngine(Settings()).update(
            [
                event(
                    [
                        q(sport="Soccer", period="1H", market="Spread", line=Decimal("-0.5"), side=HOME, odds=Decimal("2.10"), score="0-0"),
                        q(
                            book="pinnacle",
                            sport="Soccer",
                            period="1H",
                            market="Spread",
                            line=Decimal("-0.5"),
                            side=AWAY,
                            odds=Decimal("2.10"),
                            source_event_id="2",
                            score="0-0",
                        ),
                    ],
                    sport="Soccer",
                )
            ],
            NOW,
        )
        self.assertEqual(half.opened, ())
        self.assertEqual(half.compared, 0)

        games = SurebetEngine(Settings()).update(
            [
                event(
                    [
                        q(sport="Tennis", market="GameSpread", line=Decimal("-1.5"), side=HOME, odds=Decimal("2.10")),
                        q(
                            book="pinnacle",
                            sport="Tennis",
                            market="GameSpread",
                            line=Decimal("-1.5"),
                            side=AWAY,
                            odds=Decimal("2.10"),
                            source_event_id="2",
                        ),
                        q(sport="Tennis", market="SetSpread", line=Decimal("-1.5"), side=HOME, odds=Decimal("1.90")),
                        q(
                            book="pinnacle",
                            sport="Tennis",
                            market="SetSpread",
                            line=Decimal("-1.5"),
                            side=AWAY,
                            odds=Decimal("1.90"),
                            source_event_id="2",
                        ),
                        q(
                            book="pinnacle",
                            sport="Tennis",
                            market="Spread",
                            line=Decimal("-1.5"),
                            side=AWAY,
                            odds=Decimal("2.20"),
                            source_event_id="2",
                        ),
                    ],
                    sport="Tennis",
                )
            ],
            NOW,
        )
        self.assertEqual(games.compared, 0)
        self.assertEqual(games.opened, ())

    def test_soccer_half_and_team_total_compare_on_the_same_line(self):
        def leg(**kwargs):
            fields = dict(sport="Soccer", home="Long An", away="Thai Nguyen", score="0-0")
            fields.update(kwargs)
            return q(**fields)

        def matched(quotes):
            return event(
                quotes,
                sport="Soccer",
                home="Long An",
                away="Thai Nguyen",
                scores={"goldbet": "0-0", "pinnacle": "0-0"},
            )

        half = SurebetEngine(Settings()).update(
            [
                matched(
                    [
                        leg(period="1H", side=HOME, odds=Decimal("2.20")),
                        leg(period="1H", side=DRAW, odds=Decimal("3.40")),
                        leg(book="pinnacle", source_event_id="2", period="1H", side=AWAY, odds=Decimal("3.60")),
                    ]
                )
            ],
            NOW,
        )
        self.assertEqual(half.compared, 1)
        self.assertEqual(half.opened, ())
        self.assertEqual(half.compares[0].period, "1H")
        self.assertEqual(half.compares[0].market, "Moneyline")

        total = SurebetEngine(Settings()).update(
            [
                matched(
                    [
                        leg(period="1H", market="Total", line=Decimal("1.5"), side=OVER, odds=Decimal("2.10")),
                        leg(
                            book="pinnacle",
                            source_event_id="2",
                            period="1H",
                            market="Total",
                            line=Decimal("1.5"),
                            side=UNDER,
                            odds=Decimal("2.10"),
                        ),
                    ]
                )
            ],
            NOW,
        )
        self.assertEqual(len(total.opened), 1)
        self.assertEqual(total.opened[0].line, "1.5")
        self.assertEqual(total.opened[0].period, "1H")

        home = SurebetEngine(Settings()).update(
            [
                matched(
                    [
                        leg(market="HomeTotal", line=Decimal("0.5"), side=OVER, odds=Decimal("2.05")),
                        leg(
                            book="pinnacle",
                            source_event_id="2",
                            market="HomeTotal",
                            line=Decimal("0.5"),
                            side=UNDER,
                            odds=Decimal("2.05"),
                        ),
                    ]
                )
            ],
            NOW,
        )
        self.assertEqual(home.opened, ())
        self.assertEqual(home.compared, 0)

        blocked = [
            matched(
                [
                    leg(period="1H", market="Total", line=Decimal("2.5"), side=OVER, odds=Decimal("2.10")),
                    leg(
                        book="pinnacle",
                        source_event_id="2",
                        period="1H",
                        market="Total",
                        line=Decimal("1.5"),
                        side=UNDER,
                        odds=Decimal("2.10"),
                    ),
                ]
            ),
            matched(
                [
                    leg(market="HomeTotal", line=Decimal("0.5"), side=OVER, odds=Decimal("2.05")),
                    leg(
                        book="pinnacle",
                        source_event_id="2",
                        market="AwayTotal",
                        line=Decimal("0.5"),
                        side=UNDER,
                        odds=Decimal("2.05"),
                    ),
                ]
            ),
        ]
        for item in blocked:
            result = SurebetEngine(Settings()).update([item], NOW)
            self.assertEqual(result.compared, 0)
            self.assertEqual(result.opened, ())

    def test_basketball_half_quarter_and_team_total_compare_on_the_same_line(self):
        def leg(**kwargs):
            fields = dict(sport="Basketball", home="Pelicans", away="Nuggets", score="20-18")
            fields.update(kwargs)
            return q(**fields)

        def matched(quotes):
            return event(
                quotes,
                sport="Basketball",
                home="Pelicans",
                away="Nuggets",
                scores={"goldbet": "20-18", "pinnacle": "20-18"},
            )

        def pair(period, market, line, side_a, side_b):
            return matched(
                [
                    leg(period=period, market=market, line=line, side=side_a, odds=Decimal("2.10")),
                    leg(
                        book="pinnacle",
                        source_event_id="2",
                        period=period,
                        market=market,
                        line=line,
                        side=side_b,
                        odds=Decimal("2.10"),
                    ),
                ]
            )

        opened_cases = [
            ("FT", "Total", Decimal("220.5"), OVER, UNDER),
            ("FT", "Moneyline", None, HOME, AWAY),
            ("1H", "Total", Decimal("116.5"), OVER, UNDER),
            ("2H", "Total", Decimal("108.5"), OVER, UNDER),
            ("Q1", "Total", Decimal("58.5"), OVER, UNDER),
            ("Q4", "Total", Decimal("52.5"), OVER, UNDER),
        ]
        for period, market, line, side_a, side_b in opened_cases:
            result = SurebetEngine(Settings()).update([pair(period, market, line, side_a, side_b)], NOW)
            self.assertEqual(len(result.opened), 1, msg=f"{period} {market}")
            self.assertEqual(result.opened[0].period, period)
            self.assertEqual(result.opened[0].market, market)

        blocked = [
            pair("1H", "Spread", Decimal("-3.5"), HOME, AWAY),
            pair("Q1", "Moneyline", None, HOME, AWAY),
            pair("1H", "Moneyline", None, HOME, AWAY),
            pair("FT", "HomeTotal", Decimal("117.5"), OVER, UNDER),
            pair("1H", "HomeTotal", Decimal("56.5"), OVER, UNDER),
            matched(
                [
                    leg(period="Q1", market="Moneyline", side=HOME, odds=Decimal("2.10")),
                    leg(
                        book="pinnacle",
                        source_event_id="2",
                        period="Q2",
                        market="Moneyline",
                        side=AWAY,
                        odds=Decimal("2.10"),
                    ),
                ]
            ),
            matched(
                [
                    leg(period="Q3", market="Total", line=Decimal("41.5"), side=OVER, odds=Decimal("2.10")),
                    leg(
                        book="pinnacle",
                        source_event_id="2",
                        period="Q3",
                        market="Total",
                        line=Decimal("40.5"),
                        side=UNDER,
                        odds=Decimal("2.10"),
                    ),
                ]
            ),
        ]
        for item in blocked:
            result = SurebetEngine(Settings()).update([item], NOW)
            self.assertEqual(result.compared, 0)
            self.assertEqual(result.opened, ())

    def test_full_time_total_opens_when_the_line_matches(self):
        opened = self.engine.update(
            [
                event(
                    [
                        q(market="Total", line=Decimal("2.5"), side=OVER, odds=Decimal("2.10")),
                        q(
                            book="pinnacle",
                            market="Total",
                            line=Decimal("2.5"),
                            side=UNDER,
                            odds=Decimal("2.10"),
                            source_event_id="2",
                        ),
                    ]
                )
            ],
            NOW,
        )
        self.assertEqual(len(opened.opened), 1)
        self.assertEqual(opened.opened[0].market, "Total")
        self.assertEqual(opened.opened[0].period, "FT")
        self.assertEqual(opened.opened[0].line, "2.5")
        self.assertEqual({leg.side for leg in opened.opened[0].legs}, {OVER, UNDER})

        flat = SurebetEngine(Settings()).update(
            [
                event(
                    [
                        q(market="Total", line=Decimal("2.5"), side=OVER, odds=Decimal("2.00")),
                        q(
                            book="pinnacle",
                            market="Total",
                            line=Decimal("2.5"),
                            side=UNDER,
                            odds=Decimal("1.50"),
                            source_event_id="2",
                        ),
                    ]
                )
            ],
            NOW,
        )
        self.assertEqual(flat.opened, ())
        self.assertEqual(len(flat.compares), 1)
        self.assertLess(flat.compares[0].profit, 0)

    def test_middle_opens_when_the_under_line_is_above_the_over_line(self):
        result = SurebetEngine(Settings()).update(
            [
                event(
                    [
                        q(market="Total", line=Decimal("2.5"), side=OVER, odds=Decimal("2.10")),
                        q(
                            book="pinnacle",
                            market="Total",
                            line=Decimal("3.5"),
                            side=UNDER,
                            odds=Decimal("2.10"),
                            source_event_id="2",
                        ),
                    ]
                )
            ],
            NOW,
        )
        self.assertEqual(result.compared, 0)
        self.assertEqual(len(result.compares), 1)
        self.assertEqual(len(result.opened), 1)
        middle = result.opened[0]
        self.assertEqual(middle.kind, "middle")
        self.assertEqual(middle.period, "FT")
        self.assertEqual(middle.market, "Total")
        self.assertEqual(middle.line, "2.5-3.5")
        implied = Decimal(1) / Decimal("2.10") + Decimal(1) / Decimal("2.10")
        self.assertEqual(middle.profit, Decimal(1) / implied - 1)
        self.assertEqual(middle.middle, Decimal(2) / implied - 1)
        self.assertEqual(middle.middle_size, Decimal("1"))
        self.assertEqual([(leg.book, leg.side) for leg in middle.legs], [("goldbet", OVER), ("pinnacle", UNDER)])
        self.assertEqual([leg.line for leg in middle.legs], ["2.5", "3.5"])
        self.assertAlmostEqual(float(sum(leg.stake for leg in middle.legs)), 1.0, places=9)
        self.assertEqual(result.compares[0].kind, "middle")
        self.assertEqual(result.compares[0].detected_at, NOW)

    def test_middle_requires_the_under_line_above_the_over_line(self):
        for upper, lower in ((Decimal("3.5"), Decimal("2.5")), (Decimal("4"), Decimal("2"))):
            hole = [
                q(market="Total", line=upper, side=OVER, odds=Decimal("2.10")),
                q(
                    book="pinnacle",
                    market="Total",
                    line=lower,
                    side=UNDER,
                    odds=Decimal("2.10"),
                    source_event_id="2",
                ),
            ]
            blocked = SurebetEngine(Settings()).update([event(hole)], NOW)
            self.assertEqual(blocked.opened, (), msg=f"{upper} {lower}")
            self.assertEqual(blocked.compares, (), msg=f"{upper} {lower}")

        same = [
            q(market="Total", line=Decimal("2.5"), side=OVER, odds=Decimal("2.10")),
            q(
                book="pinnacle",
                market="Total",
                line=Decimal("2.5"),
                side=UNDER,
                odds=Decimal("2.10"),
                source_event_id="2",
            ),
        ]
        paired = SurebetEngine(Settings()).update([event(same)], NOW)
        self.assertEqual([item.kind for item in paired.opened], ["surebet"])
        self.assertEqual(paired.opened[0].line, "2.5")

    def test_middle_requires_two_books(self):
        one_book = [
            q(market="Total", line=Decimal("2.5"), side=OVER, odds=Decimal("2.10")),
            q(market="Total", line=Decimal("3.5"), side=UNDER, odds=Decimal("2.10")),
            q(book="pinnacle", market="Moneyline", side=HOME, odds=Decimal("2.10"), source_event_id="2"),
        ]
        result = SurebetEngine(Settings()).update([event(one_book)], NOW)
        self.assertEqual(result.opened, ())
        self.assertEqual(result.compares, ())

    def test_middle_accepts_integer_lines_and_the_push_refunds(self):
        result = SurebetEngine(Settings(max_middle_gap=None)).update(
            [
                event(
                    [
                        q(market="Total", line=Decimal("2"), side=OVER, odds=Decimal("2.10")),
                        q(
                            book="pinnacle",
                            market="Total",
                            line=Decimal("4"),
                            side=UNDER,
                            odds=Decimal("2.10"),
                            source_event_id="2",
                        ),
                    ]
                )
            ],
            NOW,
        )
        self.assertEqual(len(result.opened), 1)
        middle = result.opened[0]
        self.assertEqual(middle.kind, "middle")
        self.assertEqual(middle.line, "2-4")
        self.assertEqual([leg.line for leg in middle.legs], ["2", "4"])
        implied = Decimal(1) / Decimal("2.10") + Decimal(1) / Decimal("2.10")
        self.assertEqual(middle.profit, Decimal(1) / implied - 1)
        self.assertEqual(middle.middle, Decimal(2) / implied - 1)
        self.assertEqual(middle.middle_size, Decimal("2"))

        over = next(leg for leg in middle.legs if leg.side == OVER)
        under = next(leg for leg in middle.legs if leg.side == UNDER)
        over_win = over.stake * (over.odds - 1)
        under_win = under.stake * (under.odds - 1)
        nets = {
            "below": under_win - over.stake,
            "over_pushes": under_win,
            "band": over_win + under_win,
            "under_pushes": over_win,
            "above": over_win - under.stake,
        }
        self.assertEqual(min(nets.values()), middle.profit)
        self.assertGreater(nets["over_pushes"], middle.profit)
        self.assertGreater(nets["under_pushes"], middle.profit)
        self.assertGreater(nets["band"], middle.profit)

    def test_middle_rejects_quarter_lines(self):
        for lower, upper in ((Decimal("2.25"), Decimal("3.75")), (Decimal("2.75"), Decimal("4.25"))):
            result = SurebetEngine(Settings()).update(
                [
                    event(
                        [
                            q(market="Total", line=lower, side=OVER, odds=Decimal("2.10")),
                            q(
                                book="pinnacle",
                                market="Total",
                                line=upper,
                                side=UNDER,
                                odds=Decimal("2.10"),
                                source_event_id="2",
                            ),
                        ]
                    )
                ],
                NOW,
            )
            self.assertEqual(result.opened, (), msg=f"{lower} {upper}")
            self.assertEqual(result.compares, (), msg=f"{lower} {upper}")

    def test_middle_gap_is_at_most_one_against_pinnacle(self):
        cases = [
            (False, Decimal("2.5"), Decimal("3.5"), True),
            (False, Decimal("2.5"), Decimal("4.5"), False),
            (True, Decimal("2.5"), Decimal("3.5"), True),
            (True, Decimal("2.5"), Decimal("4.5"), False),
        ]
        for gold_over, over_line, under_line, opens in cases:
            gold = "goldbet" if gold_over else "pinnacle"
            pinnacle = "pinnacle" if gold_over else "goldbet"
            result = SurebetEngine(Settings()).update(
                [
                    event(
                        [
                            q(
                                book=gold,
                                market="Total",
                                line=over_line,
                                side=OVER,
                                odds=Decimal("2.10"),
                                source_event_id="1" if gold == "goldbet" else "2",
                            ),
                            q(
                                book=pinnacle,
                                market="Total",
                                line=under_line,
                                side=UNDER,
                                odds=Decimal("2.10"),
                                source_event_id="2" if pinnacle == "pinnacle" else "1",
                            ),
                        ]
                    )
                ],
                NOW,
            )
            self.assertEqual(
                len(result.opened),
                1 if opens else 0,
                msg=f"{gold} over {over_line} / {pinnacle} under {under_line}",
            )
            if opens:
                self.assertEqual(result.opened[0].middle_size, Decimal("1"))
            else:
                self.assertEqual(result.compares, ())

    def test_same_whole_line_opens_with_push_structure(self):
        rows = [
            q(market="Total", line=Decimal("2"), side=OVER, odds=Decimal("2.10")),
            q(
                book="pinnacle",
                market="Total",
                line=Decimal("2"),
                side=UNDER,
                odds=Decimal("2.10"),
                source_event_id="2",
            ),
        ]
        result = SurebetEngine(Settings()).update([event(rows)], NOW)
        self.assertEqual(len(result.opened), 1)
        self.assertEqual(result.opened[0].line, "2")
        self.assertEqual(result.opened[0].kind, "surebet")
        self.assertEqual(result.opened[0].structure, "win+lose|push+push")

    def test_same_line_quarter_line_is_not_a_surebet(self):
        for line in (Decimal("2.25"),):
            rows = [
                q(market="Total", line=line, side=OVER, odds=Decimal("2.10")),
                q(
                    book="pinnacle",
                    market="Total",
                    line=line,
                    side=UNDER,
                    odds=Decimal("2.10"),
                    source_event_id="2",
                ),
            ]
            result = SurebetEngine(Settings()).update([event(rows)], NOW)
            self.assertEqual(result.opened, (), msg=f"{line}")
            self.assertEqual(result.compares, (), msg=f"{line}")
            self.assertEqual(result.compared, 1, msg=f"{line}")

        half = SurebetEngine(Settings()).update(
            [
                event(
                    [
                        q(market="Total", line=Decimal("2.5"), side=OVER, odds=Decimal("2.10")),
                        q(
                            book="pinnacle",
                            market="Total",
                            line=Decimal("2.5"),
                            side=UNDER,
                            odds=Decimal("2.10"),
                            source_event_id="2",
                        ),
                    ]
                )
            ],
            NOW,
        )
        self.assertEqual([item.kind for item in half.opened], ["surebet"])
        self.assertEqual(half.opened[0].line, "2.5")

    def test_three_way_whole_line_still_opens(self):
        rows = [
            q(sport="Soccer", market="EuropeanHandicap", line=Decimal("-1"), side=HOME, odds=Decimal("3.10"), score="0-0"),
            q(
                book="pinnacle",
                sport="Soccer",
                market="EuropeanHandicap",
                line=Decimal("-1"),
                side=DRAW,
                odds=Decimal("3.10"),
                source_event_id="2",
                score="0-0",
            ),
            q(
                book="betfair",
                sport="Soccer",
                market="EuropeanHandicap",
                line=Decimal("-1"),
                side=AWAY,
                odds=Decimal("3.10"),
                source_event_id="3",
                score="0-0",
            ),
        ]
        result = SurebetEngine(Settings()).update([event(rows, sport="Soccer")], NOW)
        self.assertEqual([item.kind for item in result.opened], ["surebet"])
        self.assertEqual(result.opened[0].line, "-1")
        self.assertEqual(result.compared, 1)

    def test_middle_stays_open_and_closes_when_the_pair_disappears(self):
        engine = SurebetEngine(Settings())
        first = engine.update(
            [
                event(
                    [
                        q(market="Total", line=Decimal("2.5"), side=OVER, odds=Decimal("2.10")),
                        q(
                            book="pinnacle",
                            market="Total",
                            line=Decimal("3.5"),
                            side=UNDER,
                            odds=Decimal("2.10"),
                            source_event_id="2",
                        ),
                    ]
                )
            ],
            NOW,
        )
        self.assertEqual(len(first.opened), 1)
        self.assertEqual(first.opened[0].detected_at, NOW)

        later = NOW + timedelta(seconds=1)
        second = engine.update(
            [
                event(
                    [
                        q(market="Total", line=Decimal("2.5"), side=OVER, odds=Decimal("2.06"), received_at=later),
                        q(
                            book="pinnacle",
                            market="Total",
                            line=Decimal("3.5"),
                            side=UNDER,
                            odds=Decimal("2.14"),
                            received_at=later,
                            source_event_id="2",
                        ),
                    ]
                )
            ],
            later,
        )
        self.assertEqual(len(second.opened), 1)
        self.assertEqual(second.opened[0].detected_at, NOW)
        self.assertEqual(second.closed, ())

        third = engine.update(
            [event([q(market="Total", line=Decimal("2.5"), side=OVER, odds=Decimal("2.10"))])],
            later,
        )
        self.assertEqual(third.opened, ())
        self.assertEqual([item.id for item in third.closed], [first.opened[0].id])

    def test_soccer_1x2_opens_when_all_three_sides_match(self):
        result = self.engine.update(
            [
                event(
                    [
                        q(sport="Soccer", side=HOME, odds=Decimal("3.40"), score="1-0"),
                        q(sport="Soccer", side=DRAW, odds=Decimal("3.60"), score="1-0"),
                        q(sport="Soccer", book="pinnacle", side=AWAY, odds=Decimal("3.50"), source_event_id="2", score="1-0"),
                    ],
                    sport="Soccer",
                    scores={"goldbet": "1-0", "pinnacle": "1-0"},
                )
            ],
            NOW,
        )
        self.assertEqual(len(result.opened), 1)
        self.assertEqual(result.opened[0].market, "Moneyline")
        self.assertEqual(result.opened[0].period, "FT")
        self.assertEqual({leg.side for leg in result.opened[0].legs}, {HOME, DRAW, AWAY})

    def test_soccer_1x2_does_not_open(self):
        result = self.engine.update(
            [
                event(
                    [
                        q(sport="Soccer", side=HOME, odds=Decimal("3.50")),
                        q(sport="Soccer", book="pinnacle", side=HOME, odds=Decimal("3.10"), source_event_id="2"),
                        q(sport="Soccer", book="pinnacle", side=AWAY, odds=Decimal("3.20"), source_event_id="2"),
                        q(sport="Soccer", book="soft", side=HOME, odds=Decimal("3.40"), source_event_id="3"),
                    ],
                    sport="Soccer",
                    scores={"goldbet": "1-0", "pinnacle": "1-0", "soft": "1-0"},
                )
            ],
            NOW,
        )
        self.assertEqual(result.opened, ())
        self.assertEqual(result.compared, 0)
        self.assertEqual(result.compares, ())

    def test_missing_score_stale_leg_and_score_mismatch(self):
        unknown = self.engine.update(
            [event([q(), q(book="pinnacle", side=AWAY, odds=Decimal("2.15"))], scores={"goldbet": "1-0", "pinnacle": ""})],
            NOW,
        )
        self.assertEqual(unknown.opened, ())

        # Both sides differ → still a hard mismatch (not a one-side feed lag).
        mismatch = self.engine.update(
            [event([q(), q(book="pinnacle", side=AWAY, odds=Decimal("2.15"))], scores={"goldbet": "2-1", "pinnacle": "0-0"})],
            NOW,
        )
        self.assertEqual(mismatch.opened, ())

        # One-side lag within tolerance must not block a tip (NBA-style delay).
        lagged = SurebetEngine(Settings()).update(
            [
                event(
                    [
                        q(
                            sport="Basketball",
                            market="Total",
                            period="Q1",
                            line=Decimal("22.5"),
                            side=OVER,
                            odds=Decimal("2.10"),
                        ),
                        q(
                            sport="Basketball",
                            book="pinnacle",
                            market="Total",
                            period="Q1",
                            line=Decimal("22.5"),
                            side=UNDER,
                            odds=Decimal("2.15"),
                            source_event_id="2",
                        ),
                    ],
                    scores={"goldbet": "52-52", "pinnacle": "52-54"},
                    sport="Basketball",
                )
            ],
            NOW,
        )
        self.assertEqual(len(lagged.opened), 1)

        # Soccer stays exact: a one-goal lag is a different market moment.
        soccer_lag = SurebetEngine(Settings()).update(
            [
                event(
                    [
                        q(sport="Soccer", side=HOME, odds=Decimal("3.40"), score="1-0"),
                        q(
                            sport="Soccer",
                            book="pinnacle",
                            side=DRAW,
                            odds=Decimal("3.60"),
                            source_event_id="2",
                            score="2-0",
                        ),
                        q(
                            sport="Soccer",
                            book="soft",
                            side=AWAY,
                            odds=Decimal("3.50"),
                            source_event_id="3",
                            score="1-0",
                        ),
                    ],
                    sport="Soccer",
                    scores={"goldbet": "1-0", "pinnacle": "2-0", "soft": "1-0"},
                )
            ],
            NOW,
        )
        self.assertEqual(soccer_lag.opened, ())

        # Gap above tolerance on one side still refuses.
        too_far = SurebetEngine(Settings()).update(
            [
                event(
                    [
                        q(
                            sport="Basketball",
                            market="Total",
                            period="Q1",
                            line=Decimal("22.5"),
                            side=OVER,
                            odds=Decimal("2.10"),
                        ),
                        q(
                            sport="Basketball",
                            book="pinnacle",
                            market="Total",
                            period="Q1",
                            line=Decimal("22.5"),
                            side=UNDER,
                            odds=Decimal("2.15"),
                            source_event_id="2",
                        ),
                    ],
                    scores={"goldbet": "52-52", "pinnacle": "52-55"},
                    sport="Basketball",
                )
            ],
            NOW,
        )
        self.assertEqual(too_far.opened, ())

        old = self.engine.update(
            [
                event(
                    [
                        q(market="Total", line=Decimal("22.5"), side=OVER, odds=Decimal("2.10"), received_at=NOW - timedelta(seconds=12)),
                        q(
                            book="pinnacle",
                            market="Total",
                            line=Decimal("22.5"),
                            side=UNDER,
                            odds=Decimal("2.15"),
                            received_at=NOW,
                            source_event_id="2",
                        ),
                    ]
                )
            ],
            NOW,
        )
        self.assertEqual(old.opened, ())

    def test_detected_at_stays_while_the_market_stays_open(self):
        first = self.engine.update(
            [
                event(
                    [
                        q(market="Total", line=Decimal("22.5"), side=OVER, odds=Decimal("2.10")),
                        q(
                            book="pinnacle",
                            market="Total",
                            line=Decimal("22.5"),
                            side=UNDER,
                            odds=Decimal("2.15"),
                            source_event_id="2",
                        ),
                    ]
                )
            ],
            NOW,
        )
        self.assertEqual(first.opened[0].detected_at, NOW)
        later = NOW + timedelta(seconds=1)
        second = self.engine.update(
            [
                event(
                    [
                        q(market="Total", line=Decimal("22.5"), side=OVER, odds=Decimal("1.96"), received_at=later),
                        q(
                            book="pinnacle",
                            market="Total",
                            line=Decimal("22.5"),
                            side=UNDER,
                            odds=Decimal("2.16"),
                            received_at=later,
                            source_event_id="2",
                        ),
                    ]
                )
            ],
            later,
        )
        self.assertEqual(second.opened[0].detected_at, NOW)
        self.assertEqual(second.closed, ())

    def test_double_chance_codes_follow_the_book_and_drop_when_implied_reaches_one(self):
        def leg(book, market, side, odds, source="1"):
            return q(
                book=book,
                sport="Soccer",
                home="Alianza",
                away="Marathon",
                market=market,
                side=side,
                odds=Decimal(odds),
                source_event_id=source,
                score="0-0",
            )

        def matched(quotes):
            return event(
                quotes,
                sport="Soccer",
                home="Alianza",
                away="Marathon",
                scores={"goldbet": "0-0", "pinnacle": "0-0"},
            )

        both = SurebetEngine(Settings()).update(
            [
                matched(
                    [
                        leg("goldbet", MONEYLINE, HOME, "2.20"),
                        leg("pinnacle", DOUBLE_CHANCE, X_TWO, "2.20", "9"),
                        leg("pinnacle", MONEYLINE, HOME, "2.20", "9"),
                        leg("goldbet", DOUBLE_CHANCE, X_TWO, "2.20"),
                    ]
                )
            ],
            NOW,
        )
        self.assertEqual({item.market for item in both.compares}, {"DC-01", "DC-02"})
        self.assertEqual({item.market for item in both.opened}, {"DC-01", "DC-02"})

        only_first = SurebetEngine(Settings()).update(
            [matched([leg("goldbet", MONEYLINE, HOME, "2.20"), leg("pinnacle", DOUBLE_CHANCE, X_TWO, "2.20", "9")])],
            NOW,
        )
        self.assertEqual({item.market for item in only_first.compares}, {"DC-01"})

        excluded = SurebetEngine(Settings()).update(
            [matched([leg("goldbet", MONEYLINE, HOME, "2.10"), leg("pinnacle", DOUBLE_CHANCE, X_TWO, "1.50", "9")])],
            NOW,
        )
        self.assertEqual(excluded.compares, ())
        self.assertEqual(excluded.opened, ())

        tied = SurebetEngine(Settings()).update(
            [matched([leg("goldbet", MONEYLINE, HOME, "2.00"), leg("pinnacle", DOUBLE_CHANCE, X_TWO, "2.00", "9")])],
            NOW,
        )
        self.assertEqual(tied.compares, ())

        low = SurebetEngine(Settings()).update(
            [matched([leg("goldbet", MONEYLINE, HOME, "2.002"), leg("pinnacle", DOUBLE_CHANCE, X_TWO, "2.002", "9")])],
            NOW,
        )
        self.assertEqual({item.market for item in low.compares}, {"DC-01"})
        self.assertEqual(low.opened, ())

        rest = SurebetEngine(Settings()).update(
            [
                matched(
                    [
                        leg("goldbet", MONEYLINE, DRAW, "2.20"),
                        leg("pinnacle", DOUBLE_CHANCE, ONE_TWO, "2.20", "9"),
                        leg("pinnacle", MONEYLINE, DRAW, "2.20", "9"),
                        leg("goldbet", DOUBLE_CHANCE, ONE_TWO, "2.20"),
                        leg("goldbet", MONEYLINE, AWAY, "2.20"),
                        leg("pinnacle", DOUBLE_CHANCE, ONE_X, "2.20", "9"),
                        leg("pinnacle", MONEYLINE, AWAY, "2.20", "9"),
                        leg("goldbet", DOUBLE_CHANCE, ONE_X, "2.20"),
                    ]
                )
            ],
            NOW,
        )
        self.assertEqual({item.market for item in rest.compares}, {"DC-03", "DC-04", "DC-05", "DC-06"})
        draw = next(item for item in rest.opened if item.market == "DC-03")
        self.assertEqual([(leg.book, leg.side) for leg in draw.legs], [("goldbet", "Draw"), ("pinnacle", "12")])


if __name__ == "__main__":
    unittest.main()
