import unittest

from italy_quarter_moneyline import decide


class ItalyQuarterDecisionTests(unittest.TestCase):
    def test_compare_is_a_pass(self):
        self.assertEqual(decide(4, 4, 1), 0)

    def test_both_books_without_a_shared_game_is_reported(self):
        self.assertEqual(decide(4, 2, 0), 2)

    def test_a_missing_book_is_reported(self):
        self.assertEqual(decide(0, 3, 0), 3)
        self.assertEqual(decide(3, 0, 0), 3)


if __name__ == "__main__":
    unittest.main()
