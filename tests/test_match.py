import json
import shutil
import tempfile
import unittest
from datetime import datetime, timezone
from decimal import Decimal
from pathlib import Path

from surebet_scanner.match import AliasBook, EventMatcher, orient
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

class AliasConflictTests(unittest.TestCase):
    """Learned names that disagree must not block a fixture the names already link."""

    def vasco_book(self) -> AliasBook:
        book = AliasBook()
        book.auto[("goldbet", "CR Vasco da Gama RJ")] = "cr vasco da gama rj"
        book.auto[("pinnacle", "Vasco da Gama")] = "cr vasco da gama rj"
        book.auto[("goldbet", "SC Internacional RS")] = "internacional rs"
        book.auto[("pinnacle", "Internacional")] = "internacional"
        return book

    def test_conflicting_auto_aliases_fall_back_to_the_names(self):
        book = self.vasco_book()
        book.auto[("goldbet", "SC Internacional RS")] = "something else"
        linked = EventMatcher(book).match(
            [
                q(home="CR Vasco da Gama RJ", away="SC Internacional RS", score="1-1"),
                q(book="pinnacle", source_event_id="9", home="Vasco da Gama", away="Internacional", score="1-1"),
            ]
        )
        self.assertEqual(len(linked), 1)

    def test_confirmed_aliases_that_disagree_still_refuse(self):
        book = AliasBook()
        book.manual[("goldbet", "Juventus")] = "juventus"
        book.manual[("pinnacle", "Juventus")] = "juve stabia"
        linked = EventMatcher(book).match(
            [
                q(home="Juventus", away="Milan"),
                q(book="pinnacle", source_event_id="9", home="Juventus", away="Milan"),
            ]
        )
        self.assertEqual(linked, [])

    def test_an_unlinked_pair_with_disagreeing_aliases_says_alias_conflict(self):
        book = AliasBook()
        book.auto[("goldbet", "Alpha United")] = "alpha"
        book.auto[("pinnacle", "Beta City")] = "beta"
        matcher = EventMatcher(book)
        matcher.match(
            [
                q(home="Alpha United", away="Milan"),
                q(book="pinnacle", source_event_id="9", home="Beta City", away="Milan"),
            ]
        )
        reasons = {row.reason for row in matcher.unmatched}
        self.assertEqual(reasons, {"alias_conflict"})

    def test_region_code_variants_get_one_canonical_on_load(self):
        folder = Path(tempfile.mkdtemp())
        path = folder / "aliases.json"
        try:
            path.write_text(
                json.dumps(
                    {
                        "auto": [
                            {"book": "goldbet", "raw": "SC Internacional RS", "canonical": "internacional rs"},
                            {"book": "pinnacle", "raw": "Internacional", "canonical": "internacional"},
                            {"book": "goldbet", "raw": "Internacional", "canonical": "internacional"},
                            {"book": "goldbet", "raw": "Sport", "canonical": "sp"},
                        ]
                    }
                ),
                encoding="utf-8",
            )
            book = AliasBook.load(path)
            self.assertEqual(book.lookup("goldbet", "SC Internacional RS"), "internacional")
            self.assertEqual(book.lookup("goldbet", "Sport"), "sp")
            self.assertTrue(book.dirty)
        finally:
            shutil.rmtree(folder, ignore_errors=True)

    def test_learned_names_are_kept_per_sport(self):
        folder = Path(tempfile.mkdtemp())
        path = folder / "aliases.json"
        try:
            book = AliasBook.load(path)
            EventMatcher(book).match(
                [
                    q(home="Juventus FC", away="Milan"),
                    q(book="pinnacle", source_event_id="4", home="Juventus", away="Milan"),
                ]
            )
            self.assertEqual(book.lookup("goldbet", "Juventus FC", "Soccer"), "juventus")
            self.assertIsNone(book.lookup("goldbet", "Juventus FC", "Basketball"))
            saved = json.loads(path.read_text(encoding="utf-8"))
            self.assertTrue(all(row.get("sport") == "Soccer" for row in saved["auto"]))
            reloaded = AliasBook.load(path)
            self.assertEqual(reloaded.lookup("goldbet", "Juventus FC", "Soccer"), "juventus")
        finally:
            shutil.rmtree(folder, ignore_errors=True)

    def test_a_new_name_reuses_the_canonical_a_member_already_has(self):
        book = AliasBook()
        book.auto_sport[("Soccer", "pinnacle", "Internacional")] = "internacional"
        EventMatcher(book).match(
            [
                q(home="SC Internacional RS", away="Milan"),
                q(book="pinnacle", source_event_id="9", home="Internacional", away="Milan"),
            ]
        )
        self.assertEqual(book.lookup("goldbet", "SC Internacional RS", "Soccer"), "internacional")


class AliasSaveTests(unittest.TestCase):
    def test_threads_that_learn_and_save_at_once_do_not_break_the_file(self):
        import threading

        folder = Path(tempfile.mkdtemp())
        path = folder / "aliases.json"
        errors: list[BaseException] = []
        try:
            book = AliasBook.load(path)

            def work(index: int) -> None:
                try:
                    for number in range(60):
                        book.learn("goldbet", f"team {index} {number}", f"club {index} {number}", "Soccer")
                        book.reject(("goldbet", f"a{index}{number}"), ("pinnacle", "b"), 1.0)
                        book.save()
                except BaseException as exc:
                    errors.append(exc)

            threads = [threading.Thread(target=work, args=(index,)) for index in range(6)]
            for thread in threads:
                thread.start()
            for thread in threads:
                thread.join()
            self.assertEqual(errors, [])
            book.save()
            saved = json.loads(path.read_text(encoding="utf-8"))
            self.assertEqual(len(saved["auto"]), 360)
            self.assertFalse(path.with_suffix(".json.tmp").exists())
        finally:
            shutil.rmtree(folder, ignore_errors=True)

    def test_a_locked_file_is_not_fatal_and_is_saved_later(self):
        from unittest import mock

        folder = Path(tempfile.mkdtemp())
        path = folder / "aliases.json"
        try:
            book = AliasBook.load(path)
            book.learn("goldbet", "Juventus FC", "juventus", "Soccer")
            with mock.patch("surebet_scanner.match.os.replace", side_effect=PermissionError(5, "denied")):
                with self.assertLogs("surebet", level="WARNING"):
                    book.save()
            self.assertTrue(book.dirty)
            book.save()
            self.assertFalse(book.dirty)
            self.assertEqual(AliasBook.load(path).lookup("goldbet", "Juventus FC", "Soccer"), "juventus")
        finally:
            shutil.rmtree(folder, ignore_errors=True)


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
