import json
import shutil
import tempfile
import unittest
from datetime import datetime, timezone
from decimal import Decimal
from pathlib import Path

from surebet_scanner.match import (
    AUTO,
    PENDING_CAP,
    AliasBook,
    EventMatcher,
    RawEvent,
    explain_pair,
    orient,
)
from surebet_scanner.names import (
    normalize_tennis_name,
    player_score,
    scores_compatible,
    sport_player_score,
    tennis_player_score,
    tokens,
)
from surebet_scanner.models import (
    AWAY_TOTAL,
    DOUBLE_CHANCE,
    GAME_SPREAD,
    HOME,
    HOME_TOTAL,
    ONE_TWO,
    ONE_X,
    SPREAD,
    X_TWO,
    Quote,
)

NOW = datetime(2026, 10, 20, 3, 0, tzinfo=timezone.utc)


def q(**kwargs) -> Quote:
    base = dict(
        book="goldbet",
        sport="Soccer",
        source_event_id="1",
        league="Serie A",
        home="Juventus",
        away="Milan",
        period="FT",
        market="Moneyline",
        line=None,
        side=HOME,
        odds=Decimal("2.00"),
        score="1-0",
        received_at=NOW,
    )
    base.update(kwargs)
    return Quote(**base)


class MatchTests(unittest.TestCase):
    def test_alias_links_italian_and_english_names(self):
        aliases = AliasBook()
        aliases.manual[("goldbet", "Inter")] = "inter"
        aliases.manual[("pinnacle", "Internazionale")] = "inter"
        aliases.manual[("goldbet", "Milan")] = "milan"
        aliases.manual[("pinnacle", "AC Milan")] = "milan"
        plain = EventMatcher()
        waiting = plain.match(
            [
                q(home="Inter", away="Milan"),
                q(book="pinnacle", source_event_id="9", home="Internazionale", away="AC Milan"),
            ]
        )
        self.assertEqual(len(waiting), 1)
        self.assertEqual(plain.pending, [])

        linked = EventMatcher(aliases).match(
            [
                q(home="Inter", away="Milan"),
                q(book="pinnacle", source_event_id="9", home="Internazionale", away="AC Milan"),
            ]
        )
        self.assertEqual(len(linked), 1)
        self.assertEqual(linked[0].home, "inter")
        self.assertEqual(linked[0].away, "milan")

    def test_reversed_tennis_links_and_score_mismatch_does_not(self):
        matcher = EventMatcher()
        linked = matcher.match(
            [
                q(
                    sport="Tennis",
                    home="Alcaraz",
                    away="Sinner",
                    score="0-1",
                    league="ATP",
                ),
                q(
                    book="pinnacle",
                    sport="Tennis",
                    source_event_id="5",
                    home="Jannik Sinner",
                    away="Carlos Alcaraz",
                    score="1-0",
                    league="WTA",
                ),
            ]
        )
        self.assertEqual(len(linked), 1)
        self.assertEqual(linked[0].home, "Alcaraz")
        self.assertEqual(linked[0].scores["pinnacle"], "0-1")

        blocked = matcher.match(
            [
                q(score="1-0"),
                q(book="pinnacle", source_event_id="8", score="4-0"),
            ]
        )
        self.assertEqual(blocked, [])

    def test_one_goldbet_event_links_one_pinnacle_family(self):
        linked = EventMatcher().match(
            [
                q(source_event_id="1"),
                q(book="pinnacle", source_event_id="10"),
                q(book="pinnacle", source_event_id="11"),
            ]
        )
        self.assertEqual(len(linked), 1)
        self.assertIn("pinnacle:10", linked[0].id)
        self.assertNotIn("pinnacle:11", linked[0].id)

    def test_auto_alias_is_saved_and_manual_wins(self):
        folder = Path(tempfile.mkdtemp())
        path = folder / "aliases.json"
        try:
            matcher = EventMatcher(AliasBook.load(path))
            matcher.match(
                [
                    q(home="Juventus FC", away="Milan"),
                    q(book="pinnacle", source_event_id="4", home="Juventus", away="Milan"),
                ]
            )
            saved = json.loads(path.read_text(encoding="utf-8"))
            raws = {row["raw"] for row in saved["auto"]}
            self.assertIn("Juventus FC", raws)
            self.assertIn("Juventus", raws)
            self.assertTrue(all(row["canonical"] == "juventus" for row in saved["auto"] if "Juventus" in row["raw"]))
        finally:
            shutil.rmtree(folder, ignore_errors=True)

        book = AliasBook()
        book.manual[("goldbet", "Inter")] = "inter"
        book.auto[("goldbet", "Inter")] = "wrong"
        book.learn("goldbet", "Inter", "other")
        self.assertEqual(book.lookup("goldbet", "Inter"), "inter")
        self.assertEqual(book.auto[("goldbet", "Inter")], "wrong")

    def test_school_abbreviation_links_when_the_mascot_matches(self):
        linked = EventMatcher().match(
            [
                q(
                    sport="Basketball",
                    league="UAAP",
                    home="Nu Bulldogs",
                    away="Ateneo Blue Eagles",
                    score="40-38",
                ),
                q(
                    book="pinnacle",
                    sport="Basketball",
                    source_event_id="9",
                    league="UAAP",
                    home="NU Bulldogs",
                    away="ADMU Blue Eagles",
                    score="40-38",
                ),
            ]
        )
        self.assertEqual(len(linked), 1)
        self.assertGreaterEqual(player_score(tokens("Ateneo Blue Eagles"), tokens("ADMU Blue Eagles")), 0.9)

    def test_university_initials_link_when_the_mascot_matches(self):
        linked = EventMatcher().match(
            [
                q(sport="Basketball", home="NU Bulldogs", away="Ateneo Blue Eagles", score="10-8"),
                q(
                    book="pinnacle",
                    sport="Basketball",
                    source_event_id="9",
                    home="National University Bulldogs",
                    away="Ateneo Blue Eagles",
                    score="10-8",
                ),
            ]
        )
        self.assertEqual(len(linked), 1)
        self.assertGreaterEqual(
            player_score(tokens("NU Bulldogs"), tokens("National University Bulldogs")),
            0.9,
        )

    def test_shared_place_name_does_not_link_a_different_mascot(self):
        score = player_score(tokens("Los Angeles Lakers"), tokens("Los Angeles Clippers"))
        self.assertLess(score, 0.82)
        linked = EventMatcher().match(
            [
                q(sport="Basketball", home="Boston Celtics", away="Los Angeles Lakers", score="20-18"),
                q(
                    book="pinnacle",
                    sport="Basketball",
                    source_event_id="9",
                    home="Boston Celtics",
                    away="Los Angeles Clippers",
                    score="20-18",
                ),
            ]
        )
        self.assertEqual(linked, [])

    def test_short_club_spelling_prefix_links(self):
        # Four-letter prefix covers bodo/bodoe without needing an LLM alias.
        self.assertGreaterEqual(player_score(tokens("Bodoe"), tokens("Bodo")), 0.82)

    def test_longer_school_prefix_does_not_share_the_mascot_score(self):
        score = player_score(tokens("Michigan State Spartans"), tokens("San Jose State Spartans"))
        self.assertLess(score, 0.82)
        linked = EventMatcher().match(
            [
                q(sport="Basketball", home="Duke", away="Michigan State Spartans", score="20-18"),
                q(
                    book="pinnacle",
                    sport="Basketball",
                    source_event_id="9",
                    home="Duke",
                    away="San Jose State Spartans",
                    score="20-18",
                ),
            ]
        )
        self.assertEqual(linked, [])

    def test_orient_flips_spread_and_keeps_total(self):
        spread = orient(
            q(
                home="Sinner",
                away="Alcaraz",
                market=SPREAD,
                line=Decimal("1.5"),
                side="Away",
                score="1-0",
            ),
            True,
        )
        self.assertEqual(spread.home, "Alcaraz")
        self.assertEqual(spread.away, "Sinner")
        self.assertEqual(spread.side, HOME)
        self.assertEqual(spread.line, Decimal("-1.5"))
        self.assertEqual(spread.score, "0-1")
        games = orient(
            q(sport="Tennis", market=GAME_SPREAD, line=Decimal("-6.5"), side="Home", score="1-0"),
            True,
        )
        self.assertEqual(games.side, "Away")
        self.assertEqual(games.line, Decimal("6.5"))
        total = orient(q(market="Total", line=Decimal("2.5"), side="Over", score="1-0"), True)
        self.assertEqual(total.market, "Total")
        self.assertEqual(total.side, "Over")
        self.assertEqual(total.line, Decimal("2.5"))
        home_goals = orient(
            q(market=HOME_TOTAL, line=Decimal("0.5"), side="Over", score="1-0"),
            True,
        )
        self.assertEqual(home_goals.market, AWAY_TOTAL)
        self.assertEqual(home_goals.side, "Over")
        self.assertEqual(home_goals.line, Decimal("0.5"))
        self.assertEqual(home_goals.home, "Milan")
        self.assertEqual(home_goals.away, "Juventus")
        away_goals = orient(
            q(market=AWAY_TOTAL, period="1H", line=Decimal("0.5"), side="Under", score="1-0"),
            True,
        )
        self.assertEqual(away_goals.market, HOME_TOTAL)
        self.assertEqual(away_goals.period, "1H")
        self.assertEqual(away_goals.side, "Under")
        self.assertEqual(away_goals.line, Decimal("0.5"))

    def test_orient_swaps_double_chance_sides(self):
        one_x = orient(q(market=DOUBLE_CHANCE, side=ONE_X, score="1-0"), True)
        self.assertEqual(one_x.side, X_TWO)
        self.assertEqual(one_x.market, DOUBLE_CHANCE)
        self.assertEqual(one_x.home, "Milan")
        self.assertEqual(one_x.away, "Juventus")
        self.assertEqual(one_x.score, "0-1")

        x_two = orient(q(market=DOUBLE_CHANCE, side=X_TWO, score="0-0"), True)
        self.assertEqual(x_two.side, ONE_X)
        self.assertEqual(x_two.score, "0-0")

        one_two = orient(q(market=DOUBLE_CHANCE, side=ONE_TWO, score="0-1"), True)
        self.assertEqual(one_two.side, ONE_TWO)
        self.assertEqual(one_two.home, "Milan")
        self.assertEqual(one_two.score, "1-0")

        unchanged = orient(q(market=DOUBLE_CHANCE, side=ONE_X, score="1-0"), False)
        self.assertEqual(unchanged.side, ONE_X)
        self.assertEqual(unchanged.home, "Juventus")


class OneSideNameBoostTests(unittest.TestCase):
    def raw(self, book, home, away, score="1-0", sport="Basketball"):
        return RawEvent(book, sport, book + ":1", "League", home, away, score, [])

    def test_one_exact_side_boosts_but_stays_below_auto_when_other_side_is_weak(self):
        score, _flipped, agree = explain_pair(
            self.raw("goldbet", "Perth Lynx", "Dandenong Rangers", "20-24"),
            self.raw("pinnacle", "Perth Lynx", "Southside Flyers", "20-24"),
            AliasBook(),
        )
        self.assertAlmostEqual(score, 0.60)
        self.assertTrue(agree)
        self.assertLess(score, AUTO)

    def test_one_exact_side_is_capped_below_auto_when_other_side_is_medium(self):
        score, _flipped, agree = explain_pair(
            self.raw("goldbet", "Boston Celtics", "Los Angeles Lakers", "20-18"),
            self.raw("pinnacle", "Boston Celtics", "Los Angeles Clippers", "20-18"),
            AliasBook(),
        )
        self.assertAlmostEqual(score, PENDING_CAP)
        self.assertTrue(agree)
        self.assertLess(score, AUTO)

    def test_one_exact_side_forces_085_when_other_side_is_at_least_060(self):
        score, _flipped, agree = explain_pair(
            self.raw("goldbet", "Same Team", "Alpha Beta Gamma Delta", "20-18"),
            self.raw("pinnacle", "Same Team", "Alpha Beta Gamma Epsilon", "20-18"),
            AliasBook(),
        )
        self.assertAlmostEqual(score, 0.85)
        self.assertTrue(agree)

    def test_score_disagreement_does_not_force_085(self):
        score, _flipped, agree = explain_pair(
            self.raw("goldbet", "Same Team", "Alpha Beta Gamma Delta", "1-0", sport="Soccer"),
            self.raw("pinnacle", "Same Team", "Alpha Beta Gamma Epsilon", "0-1", sport="Soccer"),
            AliasBook(),
        )
        self.assertNotAlmostEqual(score, 0.85)
        self.assertFalse(agree)


class UnmatchedReasonTests(unittest.TestCase):
    """Every event no other book took says why, with its closest candidate."""

    def explain(self, quotes):
        matcher = EventMatcher()
        matcher.match(quotes)
        return {(row.event.book, row.event.source_event_id): row for row in matcher.unmatched}

    def test_an_event_without_any_counterpart_says_no_candidate(self):
        rows = self.explain([q(home="Juventus", away="Milan")])
        self.assertEqual(rows[("goldbet", "1")].reason, "no_candidate")
        self.assertIsNone(rows[("goldbet", "1")].nearest)

    def test_a_name_that_fits_with_a_different_score_says_score_disagree(self):
        rows = self.explain(
            [
                q(home="Juventus", away="Milan", score="1-0"),
                q(book="pinnacle", source_event_id="9", home="Juventus", away="Milan", score="0-1"),
            ]
        )
        row = rows[("goldbet", "1")]
        self.assertEqual(row.reason, "score_disagree")
        self.assertEqual(row.nearest.uid, "pinnacle:9")
        self.assertAlmostEqual(row.score, 1.0)

    def test_two_different_teams_say_name_below_review(self):
        rows = self.explain(
            [
                q(home="Juventus", away="Milan"),
                q(book="pinnacle", source_event_id="9", home="Barcelona", away="Sevilla"),
            ]
        )
        row = rows[("goldbet", "1")]
        self.assertEqual(row.reason, "name_below_review")
        self.assertEqual(row.nearest.uid, "pinnacle:9")
        self.assertLess(row.score, 0.45)

    def test_different_teams_with_different_scores_still_say_name_below_review(self):
        rows = self.explain(
            [
                q(home="Brooklyn Nets", away="Philadelphia 76ers", score="0-0"),
                q(
                    book="pinnacle",
                    source_event_id="9",
                    home="Deportivo Berazategui",
                    away="Obras Sanitarias",
                    score="38-26",
                ),
            ]
        )
        row = rows[("goldbet", "1")]
        self.assertEqual(row.reason, "name_below_review")
        self.assertLess(row.score, 0.45)

    def test_a_partial_name_says_pending_alias(self):
        rows = self.explain(
            [
                q(home="New York Yankees", away="New York Mets"),
                q(book="pinnacle", source_event_id="9", home="New York Islanders", away="New York Rangers"),
            ]
        )
        row = rows[("goldbet", "1")]
        self.assertEqual(row.reason, "pending_alias")
        self.assertTrue(0.45 <= row.score < 0.82)

    def test_a_counterpart_taken_by_another_event_says_already_matched(self):
        rows = self.explain(
            [
                q(home="Juventus", away="Milan"),
                q(home="Juventus", away="Milan", source_event_id="2"),
                q(book="pinnacle", source_event_id="9", home="Juventus", away="Milan"),
            ]
        )
        self.assertEqual(list(rows), [("goldbet", "2")])
        self.assertEqual(rows[("goldbet", "2")].reason, "already_matched")

    def test_a_matched_event_is_not_reported(self):
        rows = self.explain(
            [
                q(home="Juventus", away="Milan"),
                q(book="pinnacle", source_event_id="9", home="Juventus", away="Milan"),
            ]
        )
        self.assertEqual(rows, {})

    def test_the_line_names_the_event_the_closest_pair_and_the_reason(self):
        matcher = EventMatcher()
        matcher.match(
            [
                q(home="Juventus", away="Milan", score="1-0"),
                q(book="pinnacle", source_event_id="9", home="Juventus", away="Milan", score="0-1"),
            ]
        )
        text = matcher.unmatched[0].text()
        self.assertIn('goldbet Soccer "Juventus - Milan"', text)
        self.assertIn("league=Serie A score=1-0 #1", text)
        self.assertIn("reason=score_disagree", text)
        self.assertIn('nearest=pinnacle:9 "Juventus - Milan" name=1.000', text)

    def test_the_list_is_rebuilt_on_every_cycle(self):
        matcher = EventMatcher()
        matcher.match([q(home="Juventus", away="Milan")])
        self.assertEqual(len(matcher.unmatched), 1)
        matcher.match(
            [
                q(home="Juventus", away="Milan"),
                q(book="pinnacle", source_event_id="9", home="Juventus", away="Milan"),
            ]
        )
        self.assertEqual(matcher.unmatched, [])


class LooseNameTests(unittest.TestCase):
    """The forms the two books use for the same club."""

    def test_a_club_word_spelled_out_links(self):
        self.assertGreaterEqual(player_score(tokens("Kepez Belediyespor"), tokens("Kepezspor")), 0.82)
        self.assertGreaterEqual(player_score(tokens("Rayong FC U21"), tokens("Rayong FC")), 0.82)

    def test_two_mascots_of_one_place_never_link(self):
        self.assertLess(player_score(tokens("Real Madrid"), tokens("Real Sociedad")), 0.82)
        self.assertLess(player_score(tokens("Los Angeles Lakers"), tokens("Los Angeles Clippers")), 0.82)

    def test_scores_with_one_side_equal_and_the_other_close_are_compatible(self):
        self.assertTrue(scores_compatible("20-18", "21-18", False))
        self.assertTrue(scores_compatible("20-18", "20-19", False))
        self.assertFalse(scores_compatible("20-18", "21-19", False))
        self.assertFalse(scores_compatible("20-18", "23-18", False))
        from surebet_scanner.names import parsed_scores_compatible

        self.assertTrue(parsed_scores_compatible((52, 52), (52, 54)))
        self.assertFalse(parsed_scores_compatible((52, 52), (52, 55)))
        self.assertFalse(parsed_scores_compatible((96, 79), (94, 77)))
        self.assertFalse(scores_compatible("1-0", "2-0", False, tolerance=0))
        self.assertTrue(scores_compatible("1-0", "2-0", False, tolerance=1))

    def test_soccer_matcher_requires_exact_scores(self):
        matcher = EventMatcher(score_tolerances={"Soccer": 0, "Basketball": 2})
        self.assertEqual(matcher.score_tolerance_for("Soccer"), 0)
        linked = matcher.match(
            [
                q(sport="Soccer", score="1-0"),
                q(book="pinnacle", sport="Soccer", source_event_id="8", score="2-0"),
            ]
        )
        self.assertEqual(linked, [])

    def test_a_score_that_differs_blocks_the_pair(self):
        matcher = EventMatcher()
        linked = matcher.match(
            [
                q(score="20-18"),
                q(book="pinnacle", source_event_id="8", score="21-19"),
            ]
        )
        self.assertEqual(linked, [])


class TennisNameTests(unittest.TestCase):
    """Goldbet `Last, I` labels against Pinnacle `First Last` forms."""

    def test_comma_form_flips_to_given_then_surname(self):
        self.assertEqual(normalize_tennis_name("Searle, H"), "H Searle")
        self.assertEqual(normalize_tennis_name("Van Wyk, K"), "K Van Wyk")
        cleaned = normalize_tennis_name("Grammatikopoulou,/- Allen, V").casefold()
        self.assertIn("allen", cleaned)
        self.assertIn("grammatikopoulou", cleaned)

    def test_multiword_surname_with_initial_scores_high(self):
        self.assertGreaterEqual(tennis_player_score("Van Wyk, K", "Karen Van Wyk"), 0.9)
        self.assertGreaterEqual(tennis_player_score("Bondioli, F", "Federico Bondioli"), 0.9)
        self.assertGreaterEqual(tennis_player_score("Fita Boluda, A", "Angela Fita Boluda"), 0.9)

    def test_short_surname_initial_stays_below_auto_without_full_given(self):
        # John/Jack ambiguity: leave for alias rather than auto-link every J Smith.
        self.assertLess(tennis_player_score("Li, J", "John Li"), 0.82)
        self.assertGreaterEqual(tennis_player_score("Li, J", "John Li"), 0.78)

    def test_sport_score_keeps_soccer_on_club_rules(self):
        self.assertEqual(
            sport_player_score("Soccer", "Real Madrid", "Real Sociedad"),
            player_score(tokens("Real Madrid"), tokens("Real Sociedad")),
        )
        self.assertGreaterEqual(sport_player_score("Tennis", "Van Wyk, K", "Karen Van Wyk"), 0.9)

    def test_matcher_links_goldbet_initial_to_pinnacle_full_name(self):
        linked = EventMatcher().match(
            [
                q(
                    sport="Tennis",
                    home="Van Wyk, K",
                    away="Bondioli, F",
                    score="0-0",
                    league="ITF",
                ),
                q(
                    book="pinnacle",
                    sport="Tennis",
                    source_event_id="9",
                    home="Karen Van Wyk",
                    away="Federico Bondioli",
                    score="0-0",
                    league="ITF",
                ),
            ]
        )
        self.assertEqual(len(linked), 1)

    def test_soccer_women_marker_still_blocks(self):
        matcher = EventMatcher()
        linked = matcher.match(
            [
                q(
                    sport="Soccer",
                    home="Dewa United Women",
                    away="Persital FC Women",
                    score="1-0",
                    league="Indonesia",
                ),
                q(
                    book="pinnacle",
                    sport="Soccer",
                    source_event_id="9",
                    home="Dewa United",
                    away="Persita Tangerang",
                    score="1-0",
                    league="Indonesia",
                ),
            ]
        )
        self.assertEqual(linked, [])
        self.assertTrue(any(row.reason == "marker_mismatch" for row in matcher.unmatched))


if __name__ == "__main__":
    unittest.main()
