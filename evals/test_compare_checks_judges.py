import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import compare_checks_judges as cj  # noqa: E402


class Flag(unittest.TestCase):
    def test_agreement_is_not_flagged(self):
        self.assertEqual(cj.flag({"turn_passed": 1.0, "completeness": 0.9, "correctness": 0.8}), "")
        self.assertEqual(cj.flag({"turn_passed": 0.0, "completeness": 0.4, "correctness": 0.9}), "")

    def test_checks_pass_but_a_judge_is_low(self):
        self.assertEqual(cj.flag({"turn_passed": 1.0, "completeness": 0.9, "faithfulness": 0.3}), "judge stricter")

    def test_a_check_fails_but_every_judge_is_happy(self):
        self.assertEqual(cj.flag({"turn_passed": 0.0, "completeness": 1.0, "correctness": 0.9}), "check stricter")

    def test_one_happy_judge_is_not_enough_to_overrule_a_failed_check(self):
        self.assertEqual(cj.flag({"turn_passed": 0.0, "completeness": 1.0}), "")

    def test_a_turn_without_judge_or_check_scores_is_left_alone(self):
        self.assertEqual(cj.flag({"turn_passed": 1.0}), "")
        self.assertEqual(cj.flag({"completeness": 0.1}), "")


if __name__ == "__main__":
    unittest.main()
