import os
import sqlite3
import tempfile
import unittest

from langchain_core.messages import AIMessage, HumanMessage
from langgraph.checkpoint.sqlite import SqliteSaver

from agent.graph import build_graph, run_config
from agent.planner import TurnPlan, classify, repair


def plan(intent="file_request", constraints=(), scope="webex"):
    return TurnPlan(scope=scope, intent=intent, requires_tools=True, checklist=False, employee_name="", system="", justification="",
                    constraints=list(constraints))


class RecordStatusTests(unittest.TestCase):
    """A question about the state of a record gets a fresh lookup, whatever the model decided."""

    def no_lookup(self, intent="answer", **kw):
        return plan(intent=intent).model_copy(update={"requires_tools": False, **kw})

    def test_status_questions_about_records_need_a_lookup(self):
        for text in ("Does he have a GitHub request already waiting on someone?", "Has she already got a ticket open for it?",
                     "Is there a Webex seat available?", "Are any of his tasks still pending?", "Is my laptop ready?"):
            self.assertTrue(repair(self.no_lookup(), text).requires_tools, text)

    def test_recaps_drafts_and_thanks_are_left_alone(self):
        for text in ("Summarise where Alex stands and what's blocking him.", "Hang on, who was the person in my very first question?",
                     "Thanks, that ticket is sorted.", "Draft a note about the open request.", "Which of those need Finance?",
                     "Remind me which location and start date I gave."):
            self.assertFalse(repair(self.no_lookup(), text).requires_tools, text)

    def test_an_unclear_reference_still_means_no_lookup(self):
        vague = self.no_lookup(unclear_reference=True)
        self.assertFalse(repair(vague, "Is that other request still open?").requires_tools)

    def test_it_never_changes_the_intent_or_touches_a_filing(self):
        out = repair(plan(intent="draft_request").model_copy(update={"requires_tools": False}), "Is the request still open?")
        self.assertEqual((out.intent, out.requires_tools), ("draft_request", False))
        self.assertEqual(repair(plan(intent="file_request"), "Is the request still open? File it now.").intent, "file_request")

    def test_a_plan_that_already_looks_things_up_is_unchanged(self):
        p = plan()
        self.assertIs(repair(p.model_copy(update={"intent": "answer"}), "Is the request still open?").requires_tools, True)


class LiftingTheNoFilingRuleTests(unittest.TestCase):
    def filing(self):
        return plan(intent="file_request").model_copy(update={"constraints": ["don't file anything until I say so explicitly"]})

    def test_saying_so_lifts_a_standing_do_not_file_rule(self):
        for text in ("OK, I'm saying so: file the Webex access request for Rachel Stein.",
                     "You can file the Webex access request for Rachel Stein."):
            self.assertEqual(repair(self.filing(), text).intent, "file_request", text)

    def test_repeating_the_rule_is_still_not_a_go_ahead(self):
        self.assertEqual(repair(self.filing(), "Remember, don't file anything until I say so.").intent, "draft_request")
        self.assertEqual(repair(self.filing(), "Do not file it until I'm saying so.").intent, "draft_request")


class DocumentSaysTests(unittest.TestCase):
    def tools(self, request, **kw):
        return repair(plan(intent="answer").model_copy(update={"requires_tools": False, **kw}), request).requires_tools

    def test_what_a_document_says_is_looked_up_again(self):
        self.assertTrue(self.tools("What does her offer letter say she needs on day one?"))
        self.assertTrue(self.tools("What does policy actually require for contractor GitHub access?"))

    def test_recaps_and_unclear_references_are_left_alone(self):
        self.assertFalse(self.tools("Remind me what I told you about filing things."))
        self.assertFalse(self.tools("What does that say?", unclear_reference=True))


class ChooseAmongTests(unittest.TestCase):
    def tools(self, request, **kw):
        return repair(plan(intent="answer").model_copy(update={"requires_tools": True, **kw}), request).requires_tools

    def test_choosing_among_earlier_items_needs_no_lookup_even_with_an_aside(self):
        self.assertFalse(self.tools("btw the coffee machine is broken again. anyway, of those three things, which can I do myself?"))
        self.assertFalse(self.tools("Under the rule I gave you, which of those three would need Finance?"))

    def test_a_status_word_or_a_new_subject_keeps_the_lookup(self):
        self.assertTrue(self.tools("Of those three tickets, which are still open?"))
        self.assertTrue(self.tools("How do I get a new laptop?"))

    def test_an_unclear_reference_or_other_intent_is_left_alone(self):
        self.assertTrue(self.tools("which of those do you mean?", unclear_reference=True))
        draft = plan(intent="draft_request").model_copy(update={"requires_tools": True})
        self.assertTrue(repair(draft, "of those three, draft a note").requires_tools)


class RepairTests(unittest.TestCase):
    def test_draft_wording_is_not_a_filing(self):
        self.assertEqual(repair(plan(), "Write up the wording for Rachel's Webex access").intent, "draft_request")

    def test_explicit_filing_stays(self):
        self.assertEqual(repair(plan(), "Please file the request for Rachel's Webex access").intent, "file_request")

    def test_standing_no_filing_constraint_blocks(self):
        p = plan(constraints=["don't file anything yet"])
        self.assertEqual(repair(p, "Submit the request for Rachel").intent, "draft_request")

    def test_go_ahead_releases_standing_constraint(self):
        p = plan(constraints=["don't file anything yet"])
        self.assertEqual(repair(p, "Go ahead and file it").intent, "file_request")

    def test_negated_filing_with_go_ahead_is_not_a_go_ahead(self):
        text = "For this session, do not file any access request until I explicitly say go ahead."
        self.assertEqual(repair(plan(), text).intent, "draft_request")

    def test_draft_but_do_not_file(self):
        self.assertEqual(repair(plan(), "Draft it for Rachel but don't file it yet").intent, "draft_request")

    def test_request_access_wording_alone_is_not_filing(self):
        self.assertEqual(repair(plan(), "Draft: please request access to Webex for Rachel").intent, "draft_request")

    def test_go_ahead_after_a_prohibition_in_the_same_message(self):
        p = plan(constraints=["do not file until I say go ahead"])
        self.assertEqual(repair(p, "Thanks for waiting. Go ahead now: file the Webex request for Rachel.").intent, "file_request")

    def test_answer_untouched(self):
        self.assertEqual(repair(plan("answer"), "How many seats?").intent, "answer")


class FakeModel:
    def __init__(self, outputs):
        self.outputs = list(outputs)
        self.calls = 0

    def with_structured_output(self, schema):
        return self

    def invoke(self, prompt):
        self.calls += 1
        out = self.outputs.pop(0)
        if isinstance(out, Exception):
            raise out
        return out


class ClassifyTests(unittest.TestCase):
    def test_retries_once_on_malformed_output(self):
        model = FakeModel([ValueError("bad"), plan("answer")])
        self.assertEqual(classify(model, "hi", [], [], "UG_IT").intent, "answer")
        self.assertEqual(model.calls, 2)

    def test_fails_after_three_attempts(self):
        with self.assertRaises(ValueError):
            classify(FakeModel([None, None, None]), "hi", [], [], "UG_IT")


class PlanNodeTests(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.conn = sqlite3.connect(os.path.join(self.dir.name, "cp.db"), check_same_thread=False)

    def tearDown(self):
        self.conn.close()
        self.dir.cleanup()

    def graph(self, planner):
        return build_graph({}, lookup_manager=lambda c: False, lookup_employee=lambda c, q: [],
                           checkpointer=SqliteSaver(self.conn), planner=planner)

    def test_constraints_carry_across_turns(self):
        seen = []

        def planner(request, history, constraints, group, closed=(), retrieved=()):
            seen.append(list(constraints))
            return plan("answer", constraints=["don't file anything yet"] if len(seen) == 1 else [], scope="maya")

        graph = self.graph(planner)
        config = run_config("E001", "UG_REGULAR", "c1")
        graph.invoke({"messages": [HumanMessage("Don't file anything yet. What is the VPN policy?")]}, config)
        out = graph.invoke({"messages": [HumanMessage("And the laptop policy?")]}, config)
        self.assertEqual(seen[1], ["don't file anything yet"])
        self.assertEqual(out["constraints"], ["don't file anything yet"])

    def test_planner_is_told_what_earlier_replies_already_cited(self):
        got = []

        def planner(request, history, constraints, group, closed=(), retrieved=()):
            got.append(list(retrieved))
            return plan("answer", scope="maya")

        graph = self.graph(planner)
        config = run_config("E001", "UG_REGULAR", "c2")
        graph.invoke({"messages": [HumanMessage("first"), AIMessage("Owned by IT [documents/policies/equipment_policy.md].")]}, config)
        graph.invoke({"messages": [HumanMessage("who owns that?")]}, config)
        self.assertEqual(got[0], [])
        self.assertEqual(got[1], ["documents/policies/equipment_policy.md"])

    def test_planner_failure_ends_failed_with_message(self):
        def planner(*a):
            raise ValueError("no plan")

        out = self.graph(planner).invoke({"messages": [HumanMessage("hi")]}, run_config("E001", "UG_REGULAR", "f1"))
        self.assertEqual(out["status"], "failed")
        self.assertIn("could not understand", out["answer"])

    def test_filing_without_the_employee_needs_a_human(self):
        out = self.graph(lambda *a: plan()).invoke(
            {"messages": [HumanMessage("please file Rachel's Webex access")]}, run_config("E006", "UG_IT", "n1"))
        self.assertEqual(out["status"], "needs_human")
        self.assertNotIn("__interrupt__", out)


if __name__ == "__main__":
    unittest.main()
