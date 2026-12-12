import os
import sqlite3
import tempfile
import unittest
from unittest import mock

from langchain_core.messages import HumanMessage
from langgraph.checkpoint.sqlite import SqliteSaver
from langgraph.types import Command

os.environ.setdefault("NOVAOPS_LANGFUSE", "off")  # unit tests must not write spans into the submission project
from agent import app
from agent.graph import build_graph, resolve_handoff, run_config
from agent.planner import TurnPlan

PEOPLE = {
    "Maya": [{"employee_id": "E001", "full_name": "Maya Cohen"}, {"employee_id": "E020", "full_name": "Maya Rosen"}],
    "Maya Rosen": [{"employee_id": "E020", "full_name": "Maya Rosen"}, {"employee_id": "E021", "full_name": "Maya Rosenberg"}],
    "Rachel Stein": [{"employee_id": "E010", "full_name": "Rachel Stein"}],
    "E006": [{"employee_id": "E006", "full_name": "Yossi Katz"}],
}


def state(**plan):
    base = {"employee_name": "Rachel Stein", "system": "Webex", "justification": "Customer calls"}
    return {"caller_id": "E006", "thread_id": "E006:t1", "plan": {**base, **plan}}


def lookup(caller, query):
    return PEOPLE.get(query, [])


class ResolveTests(unittest.TestCase):
    def test_single_match_builds_a_typed_handoff(self):
        h = resolve_handoff(state(), lookup)["handoff"]
        self.assertEqual((h["employee_id"], h["employee_name"], h["system"]), ("E010", "Rachel Stein", "Webex"))

    def test_same_request_same_key_different_person_different_key(self):
        a = resolve_handoff(state(), lookup)["handoff"]["idempotency_key"]
        self.assertEqual(a, resolve_handoff(state(), lookup)["handoff"]["idempotency_key"])
        self.assertNotEqual(a, resolve_handoff(state(employee_name="E006"), lookup)["handoff"]["idempotency_key"])

    def test_shared_first_name_asks_which_one(self):
        out = resolve_handoff(state(employee_name="Maya"), lookup)
        self.assertEqual(out["status"], "needs_human")
        self.assertIn("Maya Cohen (E001)", out["answer"])
        self.assertIn("Maya Rosen (E020)", out["answer"])

    def test_exact_full_name_wins_over_a_longer_match(self):
        self.assertEqual(resolve_handoff(state(employee_name="Maya Rosen"), lookup)["handoff"]["employee_id"], "E020")

    def test_self_resolves_to_the_caller(self):
        self.assertEqual(resolve_handoff(state(employee_name="self"), lookup)["handoff"]["employee_id"], "E006")

    def test_missing_pieces_are_named(self):
        out = resolve_handoff(state(justification=None, system=None), lookup)
        self.assertEqual(out["status"], "needs_human")
        self.assertIn("the system", out["answer"])
        self.assertIn("a business reason", out["answer"])

    def test_unknown_person_and_lookup_failure(self):
        self.assertEqual(resolve_handoff(state(employee_name="Nobody"), lookup)["status"], "needs_human")

        def broken(caller, query):
            raise ConnectionError("down")

        self.assertEqual(resolve_handoff(state(), broken)["status"], "failed")


class Writer:
    def __init__(self):
        self.calls = []

    def __call__(self, **kwargs):
        self.calls.append(kwargs)
        return {"request_id": "AR900", "status": "pending_approval", "already_exists": False}


class WiringTests(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.conn = sqlite3.connect(os.path.join(self.dir.name, "cp.db"), check_same_thread=False)
        self.writer = Writer()
        self.turns = [TurnPlan(scope="webex", intent="file_request", requires_tools=True, checklist=False, employee_name="Rachel Stein",
                               system="Webex", justification="Customer calls")]
        self.graph = build_graph({"create_access_request": self.writer}, lookup_manager=lambda c: False,
                                 lookup_employee=lookup, checkpointer=SqliteSaver(self.conn),
                                 planner=lambda *a: self.turns[0])

    def tearDown(self):
        self.conn.close()
        self.dir.cleanup()

    def test_pause_reports_pending_with_the_person_named(self):
        r = app.run_turn(self.graph, "E006", "UG_IT", "t1", "please file Rachel Stein's Webex access")
        self.assertEqual(r["status"], "pending")
        self.assertEqual(r["pending_approval"]["employee_name"], "Rachel Stein")
        self.assertEqual(self.writer.calls, [])

    def test_a_second_filing_on_a_paused_thread_is_refused(self):
        app.run_turn(self.graph, "E006", "UG_IT", "t1", "please file it")
        again = app.run_turn(self.graph, "E006", "UG_IT", "t1", "and file another one")   # the stub planner still says "file"
        self.assertEqual(again["status"], "pending")
        self.assertIn("waiting for approval", again["answer"])
        self.assertEqual(self.writer.calls, [])

    def test_a_read_only_question_is_answered_while_a_request_waits_and_the_request_stays_paused(self):
        app.run_turn(self.graph, "E006", "UG_IT", "t1", "please file it")
        self.turns[0] = TurnPlan(scope="webex", intent="answer", requires_tools=False, checklist=False, employee_name="",
                                 system="", justification="recap")
        config = app.run_config("E006", "UG_IT", "t1")
        main_before = self.graph.get_state(config).values["messages"]
        r = app.run_turn(self.graph, "E006", "UG_IT", "t1", "thanks, summarise what we did")
        self.assertNotIn("waiting for approval", r["answer"])                      # a real reply, not the refusal
        self.assertEqual(r["pending_approval"]["employee_name"], "Rachel Stein")  # the request is still waiting
        self.assertTrue(app._pending(self.graph, config))                         # and the paused thread is untouched
        self.assertEqual(self.graph.get_state(config).values["messages"], main_before)
        self.assertEqual(self.writer.calls, [])
        with mock.patch.object(app.mcp_client, "record_approval", return_value={"approval_id": "APV003"}):
            done = app.resume_with_approval(self.graph, "E006", "UG_IT", "t1", "E004", True)
        self.assertEqual((done["status"], len(self.writer.calls)), ("completed", 1))  # it can still be approved, once

    def test_approval_files_once_and_result_is_typed_and_never_granted(self):
        app.run_turn(self.graph, "E006", "UG_IT", "t1", "please file it")
        with mock.patch.object(app.mcp_client, "record_approval", return_value={"approval_id": "APV001"}) as rec:
            r = app.resume_with_approval(self.graph, "E006", "UG_IT", "t1", "E004", True)
        rec.assert_called_once()
        self.assertEqual(len(self.writer.calls), 1)
        self.assertEqual(self.writer.calls[0]["approval_id"], "APV001")
        self.assertEqual(self.writer.calls[0]["caller_id"], "E006")
        d = r["decision"]
        self.assertEqual((r["status"], d["status"], d["access_granted"]), ("completed", "completed", False))
        self.assertIn("AR900", d["actions_taken"][0])

    def test_rejection_is_recorded_and_blocks(self):
        app.run_turn(self.graph, "E006", "UG_IT", "t1", "please file it")
        with mock.patch.object(app.mcp_client, "record_approval", return_value={"approval_id": "APV002"}):
            r = app.resume_with_approval(self.graph, "E006", "UG_IT", "t1", "E004", False)
        self.assertEqual((r["status"], self.writer.calls), ("blocked", []))
        self.assertEqual(r["decision"]["approval"], "rejected")

    def test_unauthorised_approver_leaves_the_thread_paused(self):
        app.run_turn(self.graph, "E006", "UG_IT", "t1", "please file it")
        with mock.patch.object(app.mcp_client, "record_approval", side_effect=app.mcp_client.ToolError("not an approver")):
            r = app.resume_with_approval(self.graph, "E006", "UG_IT", "t1", "E002", True)
        self.assertEqual(r["status"], "pending")
        self.assertIn("still waiting", r["answer"])
        self.assertTrue(app._pending(self.graph, run_config("E006", "UG_IT", "t1")))
        self.assertEqual(self.writer.calls, [])

    def test_resume_with_nothing_pending_reports_failed(self):
        r = app.resume_with_approval(self.graph, "E006", "UG_IT", "t9", "E004", True)
        self.assertEqual(r["status"], "failed")
        self.assertIn("No request is waiting", r["answer"])

    def test_non_dict_resume_value_is_not_an_approval(self):
        app.run_turn(self.graph, "E006", "UG_IT", "t1", "please file it")
        out = self.graph.invoke(Command(resume=True), run_config("E006", "UG_IT", "t1"))
        self.assertEqual((out["status"], self.writer.calls), ("blocked", []))

    def test_a_later_answer_turn_does_not_inherit_the_old_handoff(self):
        app.run_turn(self.graph, "E006", "UG_IT", "t1", "please file it")
        with mock.patch.object(app.mcp_client, "record_approval", return_value={"approval_id": "APV001"}):
            app.resume_with_approval(self.graph, "E006", "UG_IT", "t1", "E004", True)
        self.turns[0] = TurnPlan(scope="maya", intent="answer", requires_tools=True, checklist=False, employee_name="", system="", justification="")
        r = app.run_turn(self.graph, "E006", "UG_IT", "t1", "what is the vpn policy?")
        self.assertIsNone(self.graph.get_state(run_config("E006", "UG_IT", "t1")).values["handoff"])
        self.assertIsNone(r["decision"])


class OutageTests(unittest.TestCase):
    """Entry points never raise: an outage is a truthful status, and a pause is never lost."""

    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.conn = sqlite3.connect(os.path.join(self.dir.name, "cp.db"), check_same_thread=False)
        self.plan = TurnPlan(scope="webex", intent="file_request", requires_tools=True, checklist=False, employee_name="Rachel Stein",
                             system="Webex", justification="Customer calls")

    def tearDown(self):
        self.conn.close()
        self.dir.cleanup()

    def graph(self, lookup_manager=lambda c: False, writer=None):
        return build_graph({"create_access_request": writer or Writer()}, lookup_manager=lookup_manager,
                           lookup_employee=lookup, checkpointer=SqliteSaver(self.conn), planner=lambda *a: self.plan)

    def test_server_down_at_the_start_is_failed_not_raised(self):
        def down(caller):
            raise RuntimeError("MCP server down")

        r = app.run_turn(self.graph(lookup_manager=down), "E006", "UG_IT", "t1", "file it")
        self.assertEqual(r["status"], "failed")
        self.assertIn("MCP server down", r["answer"])

    def test_wrapped_network_error_shows_its_real_cause(self):
        def down(caller):
            raise ExceptionGroup("unhandled errors in a TaskGroup", [ConnectionError("connection refused")])

        r = app.run_turn(self.graph(lookup_manager=down), "E006", "UG_IT", "t1", "file it")
        self.assertIn("ConnectionError: connection refused", r["answer"])
        self.assertNotIn("TaskGroup", r["answer"])

    def test_unknown_group_is_failed_not_raised(self):
        self.assertEqual(app.run_turn(self.graph(), "E006", "UG_ADMIN", "t1", "hi")["status"], "failed")
        self.assertEqual(app.resume_with_approval(self.graph(), "E006", "UG_ADMIN", "t1", "E004", True)["status"], "failed")

    def test_server_outage_while_recording_keeps_the_pause(self):
        g = self.graph()
        app.run_turn(g, "E006", "UG_IT", "t1", "file it")
        with mock.patch.object(app.mcp_client, "record_approval", side_effect=ConnectionError("server down")):
            r = app.resume_with_approval(g, "E006", "UG_IT", "t1", "E004", True)
        self.assertEqual(r["status"], "pending")
        self.assertTrue(app._pending(g, run_config("E006", "UG_IT", "t1")))

    def test_crash_during_resume_leaves_it_retryable(self):
        writer = Writer()
        g = self.graph(writer=writer)
        app.run_turn(g, "E006", "UG_IT", "t1", "file it")
        real = g.invoke
        with mock.patch.object(app.mcp_client, "record_approval", return_value={"approval_id": "APV001"}):
            with mock.patch.object(g, "invoke", side_effect=sqlite3.OperationalError("database is locked")):
                r = app.resume_with_approval(g, "E006", "UG_IT", "t1", "E004", True)
            self.assertEqual((r["status"], writer.calls), ("pending", []))
            g.invoke = real
            self.assertEqual(app.resume_with_approval(g, "E006", "UG_IT", "t1", "E004", True)["status"], "completed")
        self.assertEqual(len(writer.calls), 1)

    def test_malformed_employee_record_is_failed_not_raised(self):
        out = resolve_handoff(state(), lambda caller, query: [{"employee_id": "E010"}])
        self.assertEqual(out["status"], "failed")

    def test_typed_result_failure_never_loses_the_answer(self):
        g = self.graph()
        app.run_turn(g, "E006", "UG_IT", "t1", "file it")
        with mock.patch("agent.graph.access_decision", side_effect=KeyError("employee_name")):
            with mock.patch.object(app.mcp_client, "record_approval", return_value={"approval_id": "APV001"}):
                r = app.resume_with_approval(g, "E006", "UG_IT", "t1", "E004", True)
        self.assertEqual(r["status"], "completed")
        self.assertIn("filed for approval", r["answer"])
        self.assertIn("could not be built", r["decision"]["blocking_reason"])


if __name__ == "__main__":
    unittest.main()
