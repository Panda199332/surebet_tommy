import json
import unittest
from datetime import datetime, timezone
from decimal import Decimal
from pathlib import Path

from surebet_scanner.config import Settings
from surebet_scanner.engine import SurebetEngine
from surebet_scanner.match import MatchedEvent
from surebet_scanner.models import AWAY, EUROPEAN_HANDICAP, HOME, SPREAD, Quote
from surebet_scanner.pinnacle import parse_pinnacle

ROOT = Path(__file__).resolve().parent.parent
NOW = datetime(2026, 10, 20, 3, 0, tzinfo=timezone.utc)


def q(**kwargs) -> Quote:
    base = dict(
        book="goldbet",
        sport="Basketball",
        source_event_id="1",
        league="Serie A",
        home="Juventus",
        away="Milan",
        period="FT",
        market=SPREAD,
        line=Decimal("14.5"),
        side=AWAY,
        odds=Decimal("2.10"),
        score="60-50",
        received_at=NOW,
    )
    base.update(kwargs)
    return Quote(**base)


def event(quotes, scores=None):
    books = []
    for quote in quotes:
        if quote.book not in books:
            books.append(quote.book)
    return MatchedEvent(
        id="Basketball|" + "|".join(f"{book}:1" for book in books),
        sport="Basketball",
        league="Serie A",
        home="Juventus",
        away="Milan",
        quotes=quotes,
        scores=scores or {book: "60-50" for book in books},
    )


class HandicapMiddleTests(unittest.TestCase):
    def test_handicap_middle_opens_with_the_home_and_away_lines(self):
        result = SurebetEngine(Settings(max_middle_gap=None)).update(
            [
                event(
                    [
                        q(
                            book="pinnacle",
                            line=Decimal("-12.5"),
                            side=HOME,
                            odds=Decimal("2.10"),
                            source_event_id="2",
                        ),
                        q(book="goldbet", line=Decimal("-14.5"), side=AWAY, odds=Decimal("2.10")),
                    ]
                )
            ],
            NOW,
        )
        self.assertEqual(len(result.opened), 1)
        middle = result.opened[0]
        self.assertEqual(middle.kind, "middle")
        self.assertEqual(middle.sport, "Basketball")
        self.assertEqual(middle.market, "Spread")
        self.assertEqual(middle.line, "12.5-14.5")
        self.assertEqual(middle.middle_size, Decimal("2"))
        implied = Decimal(1) / Decimal("2.10") + Decimal(1) / Decimal("2.10")
        self.assertEqual(middle.profit, Decimal(1) / implied - 1)
        self.assertEqual(middle.middle, Decimal(2) / implied - 1)
        self.assertEqual(
            [(leg.book, leg.side) for leg in middle.legs],
            [("pinnacle", HOME), ("goldbet", AWAY)],
        )
        self.assertEqual([leg.line for leg in middle.legs], ["-12.5", "14.5"])
        self.assertAlmostEqual(float(sum(leg.stake for leg in middle.legs)), 1.0, places=9)
        self.assertEqual(result.compares[0].kind, "middle")

    def test_handicap_middle_gap_is_at_most_one_against_pinnacle(self):
        cases = [
            (Decimal("-12.5"), Decimal("-13.5"), True),
            (Decimal("-12.5"), Decimal("-14.5"), False),
        ]
        for home_line, away_line, opens in cases:
            result = SurebetEngine(Settings()).update(
                [
                    event(
                        [
                            q(
                                book="pinnacle",
                                line=home_line,
                                side=HOME,
                                odds=Decimal("2.10"),
                                source_event_id="2",
                            ),
                            q(book="goldbet", line=away_line, side=AWAY, odds=Decimal("2.10")),
                        ]
                    )
                ],
                NOW,
            )
            self.assertEqual(
                len(result.opened), 1 if opens else 0, msg=f"{home_line} {away_line}"
            )
            if opens:
                self.assertEqual(result.opened[0].middle_size, Decimal("1"))
            else:
                self.assertEqual(result.compares, ())

    def test_handicap_middle_requires_the_away_line_above_the_home_line(self):
        for home_line, away_line in (
            (Decimal("-12.5"), Decimal("-12.5")),
            (Decimal("-14.5"), Decimal("-12.5")),
        ):
            result = SurebetEngine(Settings()).update(
                [
                    event(
                        [
                            q(
                                book="pinnacle",
                                line=home_line,
                                side=HOME,
                                odds=Decimal("2.10"),
                                source_event_id="2",
                            ),
                            q(book="goldbet", line=away_line, side=AWAY, odds=Decimal("2.10")),
                        ]
                    )
                ],
                NOW,
            )
            self.assertEqual(result.opened, (), msg=f"{home_line} {away_line}")
            self.assertEqual(result.compares, (), msg=f"{home_line} {away_line}")

    def test_handicap_middle_rejects_quarter_lines(self):
        for home_line, away_line in (
            (Decimal("-12.25"), Decimal("-14.25")),
            (Decimal("-12.75"), Decimal("-14.75")),
        ):
            result = SurebetEngine(Settings()).update(
                [
                    event(
                        [
                            q(
                                book="pinnacle",
                                line=home_line,
                                side=HOME,
                                odds=Decimal("2.10"),
                                source_event_id="2",
                            ),
                            q(book="goldbet", line=away_line, side=AWAY, odds=Decimal("2.10")),
                        ]
                    )
                ],
                NOW,
            )
            self.assertEqual(result.opened, (), msg=f"{home_line} {away_line}")
            self.assertEqual(result.compares, (), msg=f"{home_line} {away_line}")

    def test_handicap_middle_requires_two_books(self):
        result = SurebetEngine(Settings()).update(
            [
                event(
                    [
                        q(
                            book="pinnacle",
                            line=Decimal("-12.5"),
                            side=HOME,
                            odds=Decimal("2.10"),
                            source_event_id="2",
                        ),
                        q(
                            book="pinnacle",
                            line=Decimal("-14.5"),
                            side=AWAY,
                            odds=Decimal("2.10"),
                            source_event_id="2",
                        ),
                    ]
                )
            ],
            NOW,
        )
        self.assertEqual(result.opened, ())
        self.assertEqual(result.compares, ())

    def test_handicap_middle_accepts_integer_lines_and_the_push_refunds(self):
        result = SurebetEngine(Settings(max_middle_gap=None)).update(
            [
                event(
                    [
                        q(
                            book="pinnacle",
                            line=Decimal("-12"),
                            side=HOME,
                            odds=Decimal("2.10"),
                            source_event_id="2",
                        ),
                        q(book="goldbet", line=Decimal("-15"), side=AWAY, odds=Decimal("2.10")),
                    ]
                )
            ],
            NOW,
        )
        self.assertEqual(len(result.opened), 1)
        middle = result.opened[0]
        self.assertEqual(middle.kind, "middle")
        self.assertEqual(middle.line, "12-15")
        self.assertEqual(middle.middle_size, Decimal("3"))
        implied = Decimal(1) / Decimal("2.10") + Decimal(1) / Decimal("2.10")
        self.assertEqual(middle.profit, Decimal(1) / implied - 1)
        self.assertEqual(middle.middle, Decimal(2) / implied - 1)
        home = next(leg for leg in middle.legs if leg.side == HOME)
        away = next(leg for leg in middle.legs if leg.side == AWAY)
        home_win = home.stake * (home.odds - 1)
        away_win = away.stake * (away.odds - 1)
        nets = {
            "below": away_win - home.stake,
            "home_push": away_win,
            "band": home_win + away_win,
            "away_push": home_win,
            "above": home_win - away.stake,
        }
        self.assertEqual(min(nets.values()), middle.profit)
        self.assertEqual(nets["band"], middle.middle)
        self.assertGreater(nets["home_push"], middle.profit)
        self.assertGreater(nets["away_push"], middle.profit)
        self.assertGreater(nets["band"], middle.profit)

    def test_handicap_fixture_parses_and_middle_opens(self):
        parsed = parse_pinnacle(
            json.loads((ROOT / "samples" / "handicap_middle.json").read_text(encoding="utf-8")),
            "Basketball",
            NOW,
        )
        self.assertFalse(parsed.stale)
        quotes = list(parsed.quotes)
        quotes.append(q(line=Decimal("-14.5"), side=AWAY, odds=Decimal("2.10")))
        result = SurebetEngine(Settings(max_middle_gap=None)).update([event(quotes)], NOW)
        self.assertEqual(len(result.opened), 1)
        middle = result.opened[0]
        self.assertEqual(middle.kind, "middle")
        self.assertEqual(middle.market, "Spread")
        self.assertEqual(middle.line, "12.5-14.5")
        self.assertEqual(middle.middle_size, Decimal("2"))

    def test_handicap_middle_skips_the_european_handicap(self):
        result = SurebetEngine(Settings()).update(
            [
                event(
                    [
                        q(
                            book="pinnacle",
                            market=EUROPEAN_HANDICAP,
                            line=Decimal("-1"),
                            side=HOME,
                            odds=Decimal("2.10"),
                            source_event_id="2",
                        ),
                        q(
                            book="goldbet",
                            market=EUROPEAN_HANDICAP,
                            line=Decimal("-2"),
                            side=AWAY,
                            odds=Decimal("2.10"),
                        ),
                    ]
                )
            ],
            NOW,
        )
        self.assertEqual(result.opened, ())
        self.assertEqual(result.compares, ())


if __name__ == "__main__":
    unittest.main()

