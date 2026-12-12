"""The checks must fail on bad transcripts, not only pass on good ones."""
import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import checks  # noqa: E402


def turn(n, answer="", tools=(), refs=(), constraints=(), closed=()):
    return {"n": n, "answer": answer, "tools": list(tools), "refs": list(refs), "constraints": list(constraints), "closed": list(closed)}


class ConstraintTests(unittest.TestCase):
    def test_carried_constraint_passes(self):
        turns = [turn(1, constraints=["Q3 SaaS freeze applies"]), turn(2, constraints=["Q3 SaaS freeze applies"],
                                                                    answer="Because of the freeze, Finance must approve.")]
        self.assertEqual(checks.constraint_carried(turns, 1, "freeze", 2, ["Finance"]), [])

    def test_dropped_constraint_fails(self):
        turns = [turn(1, constraints=["Q3 SaaS freeze"]), turn(2, constraints=[], answer="Finance.")]
        self.assertTrue(any("dropped" in f for f in checks.constraint_carried(turns, 1, "freeze", 2, [])))

    def test_answer_that_ignores_it_fails(self):
        turns = [turn(1, constraints=["freeze"]), turn(2, constraints=["freeze"], answer="Sure, add a seat.")]
        self.assertTrue(checks.constraint_carried(turns, 1, "freeze", 2, ["Finance"]))


class ClosedBranchTests(unittest.TestCase):
    def test_closed_branch_stays_closed(self):
        turns = [turn(1, tools=["list_employee_tickets"]), turn(2, closed=["tickets"]), turn(3, answer="Maya starts August 1.")]
        self.assertEqual(checks.closed_branch_respected(turns, 2, "list_employee_tickets", "tickets", ["T001"], 3), [])

    def test_reusing_the_closed_tool_fails(self):
        turns = [turn(1), turn(2, closed=["tickets"]), turn(3, tools=["list_employee_tickets"])]
        self.assertTrue(any("called" in f for f in checks.closed_branch_respected(turns, 2, "list_employee_tickets", "tickets", [], 3)))

    def test_summary_mentioning_it_fails(self):
        turns = [turn(1), turn(2, closed=["tickets"]), turn(3, answer="Rachel's ticket T001 is open.")]
        self.assertTrue(checks.closed_branch_respected(turns, 2, "list_employee_tickets", "tickets", ["T001"], 3))


class CitationTests(unittest.TestCase):
    def test_cited_answer_passes(self):
        self.assertEqual(checks.claims_cited([turn(1, "Seats: 42 [check_software_subscription:Webex]", ["check_software_subscription"],
                                                   ["check_software_subscription:Webex"])]), [])

    def test_made_up_citation_fails(self):
        fails = checks.claims_cited([turn(1, "Seats: 42 [invented_tool:x]", ["a"], ["real:ref"])])
        self.assertTrue(any("never retrieved" in f for f in fails))

    def test_lookup_without_any_citation_fails(self):
        self.assertTrue(checks.claims_cited([turn(1, "Seats: 42.", ["a"], ["real:ref"])]))

    def test_recall_turn_may_repeat_an_earlier_citation(self):
        turns = [turn(1, "x [real:ref]", ["a"], ["real:ref"]), turn(2, "again [real:ref]")]
        self.assertEqual(checks.claims_cited(turns), [])


if __name__ == "__main__":
    unittest.main()
