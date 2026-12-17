import unittest
from datetime import datetime, timezone
from decimal import Decimal

from surebet_scanner.config import Settings
from surebet_scanner.engine import SurebetEngine
from surebet_scanner.match import MatchedEvent
from surebet_scanner.models import OVER, UNDER, Quote
from surebet_scanner.page_filter import LiveFilter

NOW = datetime(2026, 10, 20, 3, 0, tzinfo=timezone.utc)


def q(**kwargs) -> Quote:
    base = dict(
        book="goldbet",
        sport="Soccer",
        source_event_id="1",
        league="Serie A",
        home="Inter",
        away="Milan",
        period="FT",
        market="Total",
        line=Decimal("2.5"),
        side=OVER,
        odds=Decimal("2.10"),
        score="1-0",
        received_at=NOW,
    )
    base.update(kwargs)
    return Quote(**base)


def event(quotes, sport="Soccer"):
    return MatchedEvent(
        id=f"{sport}|goldbet:1|pinnacle:2|bet365:3",
        sport=sport,
        league="L",
        home="Inter",
        away="Milan",
        quotes=quotes,
        scores={"goldbet": "1-0", "pinnacle": "1-0", "bet365": "1-0"},
    )


def pair(sport="Soccer", period="FT", over=("goldbet", "2.10"), under=("pinnacle", "2.10")):
    return [
        q(sport=sport, period=period, book=over[0], side=OVER, odds=Decimal(over[1])),
        q(
            sport=sport,
            period=period,
            book=under[0],
            side=UNDER,
            odds=Decimal(under[1]),
            source_event_id="2",
        ),
    ]


class FilterScopedEngineTests(unittest.TestCase):
    def test_no_specs_scans_every_sport(self):
        rows = [event(pair("Soccer")), event(pair("Basketball", "Q1"), "Basketball")]
        result = SurebetEngine(Settings()).update(rows, NOW)
        self.assertEqual({item.sport for item in result.opened}, {"Soccer", "Basketball"})

    def test_a_basketball_filter_never_builds_soccer(self):
        rows = [event(pair("Soccer")), event(pair("Basketball", "Q1"), "Basketball")]
        spec = LiveFilter(sports=frozenset({"Basketball"}))
        result = SurebetEngine(Settings()).update(rows, NOW, [spec])
        self.assertEqual({item.sport for item in result.opened}, {"Basketball"})
        self.assertEqual({item.sport for item in result.compares}, {"Basketball"})

    def test_no_enabled_filter_builds_nothing(self):
        result = SurebetEngine(Settings()).update([event(pair())], NOW, [])
        self.assertEqual(result.opened, ())
        self.assertEqual(result.compares, ())

    def test_each_filter_keeps_its_own_period(self):
        rows = [
            event(pair("Basketball", "Q1"), "Basketball"),
            event(pair("Soccer", "1H"), "Soccer"),
        ]
        specs = [
            LiveFilter(sports=frozenset({"Basketball"}), periods=frozenset({"Q1"})),
            LiveFilter(sports=frozenset({"Soccer"}), periods=frozenset({"FT"})),
        ]
        result = SurebetEngine(Settings()).update(rows, NOW, specs)
        self.assertEqual([(item.sport, item.period) for item in result.opened], [("Basketball", "Q1")])

    def test_the_best_pair_is_picked_inside_the_filter(self):
        # bet365 has the best Under, but this filter does not allow that book.
        rows = [
            event(
                [
                    q(book="goldbet", side=OVER, odds=Decimal("2.10")),
                    q(book="pinnacle", side=UNDER, odds=Decimal("2.05"), source_event_id="2"),
                    q(book="bet365", side=UNDER, odds=Decimal("2.40"), source_event_id="3"),
                ]
            )
        ]
        wide = SurebetEngine(Settings()).update(rows, NOW, [LiveFilter()])
        narrow = SurebetEngine(Settings()).update(
            rows, NOW, [LiveFilter(books=frozenset({"goldbet", "pinnacle"}))]
        )
        self.assertEqual({leg.book for leg in wide.opened[0].legs}, {"goldbet", "bet365"})
        self.assertEqual({leg.book for leg in narrow.opened[0].legs}, {"goldbet", "pinnacle"})

    def test_a_cheaper_pair_is_found_when_the_best_breaks_the_odds_cap(self):
        rows = [
            event(
                [
                    q(book="goldbet", side=OVER, odds=Decimal("2.10")),
                    q(book="pinnacle", side=UNDER, odds=Decimal("2.05"), source_event_id="2"),
                    q(book="bet365", side=UNDER, odds=Decimal("6.00"), source_event_id="3"),
                ]
            )
        ]
        result = SurebetEngine(Settings()).update(rows, NOW, [LiveFilter(max_odds=Decimal("5.0"))])
        self.assertEqual(len(result.opened), 1)
        self.assertEqual({leg.book for leg in result.opened[0].legs}, {"goldbet", "pinnacle"})

    def test_overlapping_filters_report_one_row(self):
        rows = [event(pair())]
        specs = [LiveFilter(), LiveFilter(sports=frozenset({"Soccer"}))]
        result = SurebetEngine(Settings()).update(rows, NOW, specs)
        self.assertEqual(len(result.opened), 1)

    def test_min_age_does_not_hide_a_new_row_from_the_engine(self):
        rows = [event(pair())]
        result = SurebetEngine(Settings()).update(rows, NOW, [LiveFilter(min_age=Decimal("30"))])
        self.assertEqual(len(result.opened), 1)


    def test_checked_same_line_requires_matching_pinnacle_and_diff_range(self):
        rows = [
            event(
                [
                    q(book="goldbet", side=OVER, odds=Decimal("2.10")),
                    q(book="pinnacle", side=OVER, odds=Decimal("2.00"), source_event_id="2"),
                    q(book="pinnacle", side=UNDER, odds=Decimal("2.10"), source_event_id="2"),
                ]
            )
        ]
        ok = LiveFilter(compare_same_line=True)
        self.assertEqual(len(SurebetEngine(Settings()).update(rows, NOW, [ok]).opened), 1)

        low = LiveFilter(compare_same_line=True, min_same_line_diff=Decimal("0.11"))
        self.assertEqual(SurebetEngine(Settings()).update(rows, NOW, [low]).opened, ())

        missing = [
            event(
                [
                    q(book="goldbet", side=OVER, odds=Decimal("2.10")),
                    q(book="pinnacle", side=UNDER, odds=Decimal("2.10"), source_event_id="2"),
                ]
            )
        ]
        self.assertEqual(SurebetEngine(Settings()).update(missing, NOW, [ok]).opened, ())

    def test_unchecked_same_line_skips_the_pinnacle_bar(self):
        rows = [
            event(
                [
                    q(book="goldbet", side=OVER, odds=Decimal("2.10")),
                    q(book="pinnacle", side=UNDER, odds=Decimal("2.10"), source_event_id="2"),
                ]
            )
        ]
        result = SurebetEngine(Settings()).update(rows, NOW, [LiveFilter()])
        self.assertEqual(len(result.opened), 1)
        self.assertIn("same_line_skipped", result.opened[0].flags)

if __name__ == "__main__":
    unittest.main()
