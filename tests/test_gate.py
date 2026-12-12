import os
import sqlite3
import tempfile
import unittest

from langgraph.checkpoint.sqlite import SqliteSaver
from langchain_core.messages import HumanMessage
from langgraph.types import Command

from agent.graph import ABOUT_A_PERSON, build_graph, loadout, release_write, run_config
from agent.planner import TurnPlan
from agent.schemas import AccessDecision

KEY = "abc123"
HANDOFF = {"employee_id": "E001", "employee_name": "Maya Cohen", "system": "Webex", "justification": "Customer calls",
           "access_level": "standard_user", "thread_id": "t1", "idempotency_key": KEY}
EMPLOYEES = {"Maya Cohen": [{"employee_id": "E001", "full_name": "Maya Cohen"}],
             "Maya": [{"employee_id": "E001", "full_name": "Maya Cohen"}, {"employee_id": "E020", "full_name": "Maya Rosen"}]}


def lookup_employee(caller, query):
    return EMPLOYEES.get(query, [])


class Writer:
    def __init__(self, result=None, error=None):
        self.calls, self.result, self.error = [], result or {"request_id": "AR900", "already_exists": False}, error

    def __call__(self, **kwargs):
        self.calls.append(kwargs)
        if self.error:
            raise self.error
        return self.result


CONNECTIONS = []


def make(writer, path, scope="webex", name="Maya Cohen"):
    conn = sqlite3.connect(path, check_same_thread=False)
    CONNECTIONS.append(conn)
    saver = SqliteSaver(conn)
    planner = lambda *a: TurnPlan(scope=scope, intent="file_request", requires_tools=True, checklist=False, employee_name=name,
                                  system="Webex", justification="Customer calls")
    return build_graph({"create_access_request": writer}, lookup_manager=lambda c: c == "E004",
                       lookup_employee=lookup_employee, checkpointer=saver, planner=planner)


def start(graph, caller="E006", group="UG_IT", thread="t1"):
    return graph.invoke({"messages": [HumanMessage("please file it")]}, run_config(caller, group, thread))


class GateTests(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.path = os.path.join(self.dir.name, "cp.db")

    def tearDown(self):
        while CONNECTIONS:
            CONNECTIONS.pop().close()
        self.dir.cleanup()

    def test_pauses_without_writing(self):
        writer = Writer()
        out = start(make(writer, self.path))
        self.assertIn("__interrupt__", out)
        self.assertEqual(writer.calls, [])

    def test_approved_writes_once(self):
        writer = Writer()
        graph = make(writer, self.path)
        start(graph)
        out = graph.invoke(Command(resume={"approved": True, "approver_id": "E006", "approval_id": "APV001"}), run_config("E006", "UG_IT", "t1"))
        self.assertEqual(len(writer.calls), 1)
        self.assertEqual(out["status"], "completed")
        self.assertIn("AR900", out["answer"])

    def test_rejected_never_writes(self):
        writer = Writer()
        graph = make(writer, self.path)
        start(graph)
        out = graph.invoke(Command(resume={"approved": False, "approver_id": "E006", "approval_id": "APV001"}), run_config("E006", "UG_IT", "t1"))
        self.assertEqual(writer.calls, [])
        self.assertEqual(out["status"], "blocked")

    def test_pending_approval_survives_restart(self):
        start(make(Writer(), self.path))
        writer = Writer()  # a fresh process: new graph, new connection, same file
        out = make(writer, self.path).invoke(
            Command(resume={"approved": True, "approver_id": "E006", "approval_id": "APV001"}), run_config("E006", "UG_IT", "t1"))
        self.assertEqual(len(writer.calls), 1)
        self.assertEqual(out["status"], "completed")

    def test_replay_reports_existing_request(self):
        writer = Writer({"request_id": "AR001", "already_exists": True})
        graph = make(writer, self.path)
        start(graph)
        out = graph.invoke(Command(resume={"approved": True, "approver_id": "E006", "approval_id": "APV001"}), run_config("E006", "UG_IT", "t1"))
        self.assertIn("already existed", out["answer"])

    def test_write_failure_is_reported_not_raised(self):
        graph = make(Writer(error=ConnectionError("down")), self.path)
        start(graph)
        out = graph.invoke(Command(resume={"approved": True, "approver_id": "E006", "approval_id": "APV001"}), run_config("E006", "UG_IT", "t1"))
        self.assertEqual(out["status"], "failed")
        self.assertIn("ConnectionError", out["answer"])

    def test_next_run_does_not_inherit_old_approval(self):
        writer = Writer()
        graph = make(writer, self.path)
        start(graph)
        graph.invoke(Command(resume={"approved": True, "approver_id": "E006", "approval_id": "APV001"}), run_config("E006", "UG_IT", "t1"))
        out = start(graph)  # same thread, new request: must pause again with a fresh handoff
        self.assertIn("__interrupt__", out)
        self.assertEqual(len(writer.calls), 1)

    def test_maya_hands_off_without_pausing_her_thread(self):
        writer = Writer()
        out = make(writer, self.path, "maya").invoke(
            {"messages": [HumanMessage("please file it")]}, run_config("E001", "UG_REGULAR", "m1"))
        self.assertNotIn("__interrupt__", out)
        self.assertEqual((out["status"], out["handoff"]["employee_id"], writer.calls), ("pending", "E001", []))

    def test_webex_side_consumes_a_typed_handoff_and_pauses(self):
        writer = Writer()
        graph = make(writer, self.path)
        out = graph.invoke({"incoming_handoff": HANDOFF, "messages": [HumanMessage("handoff received")]},
                           run_config("E006", "UG_IT", "h1"))
        self.assertIn("__interrupt__", out)
        self.assertEqual(graph.get_state(run_config("E006", "UG_IT", "h1")).values["handoff"]["idempotency_key"], KEY)
        resumed = graph.invoke(Command(resume={"approved": True, "approver_id": "E004", "approval_id": "APV001"}),
                               run_config("E006", "UG_IT", "h1"))
        self.assertEqual((resumed["status"], len(writer.calls)), ("completed", 1))

    def test_invalid_incoming_handoff_fails_without_pausing(self):
        out = make(Writer(), self.path).invoke({"incoming_handoff": {"employee_id": "E001"}, "messages": [HumanMessage("x")]},
                                               run_config("E006", "UG_IT", "h2"))
        self.assertEqual(out["status"], "failed")
        self.assertNotIn("__interrupt__", out)


class ReleaseTests(unittest.TestCase):
    def test_approval_without_a_server_approval_id_fails_closed(self):
        writer = Writer()
        out = release_write({"handoff": HANDOFF, "approval": {"approved": True, "key": KEY}}, writer)
        self.assertEqual((out["status"], writer.calls), ("failed", []))

    def test_no_approval_fails_closed(self):
        writer = Writer()
        out = release_write({"handoff": HANDOFF, "approval": None}, writer)
        self.assertEqual((out["status"], writer.calls), ("failed", []))

    def test_approval_for_another_request_fails_closed(self):
        writer = Writer()
        out = release_write({"handoff": HANDOFF, "approval": {"approved": True, "key": "other"}}, writer)
        self.assertEqual((out["status"], writer.calls), ("failed", []))


class ScopeTests(unittest.TestCase):
    def test_write_tool_never_in_any_loadout(self):
        for group in ("UG_REGULAR", "UG_HR", "UG_IT"):
            self.assertNotIn("create_access_request", loadout(group))

    def test_a_question_about_a_person_is_recognised_but_a_seat_question_is_not(self):
        for text in ("Alex Kim, the data integration contractor: what's his situation?", "Summarise where Alex Kim stands.",
                     "what's blocking him?"):
            self.assertTrue(ABOUT_A_PERSON.search(text), text)
        for text in ("Now the Webex seat: is one actually available for her?", "How do I get my software licenses sorted?"):
            self.assertFalse(ABOUT_A_PERSON.search(text), text)

    def test_hr_and_inventory_tools_by_group(self):
        self.assertNotIn("search_hr_documents", loadout("UG_IT"))
        self.assertIn("search_hr_documents", loadout("UG_HR"))
        self.assertNotIn("check_asset_inventory", loadout("UG_REGULAR"))
        self.assertIn("check_asset_inventory", loadout("UG_IT"))

    def test_thread_is_bound_to_caller(self):
        self.assertNotEqual(run_config("E001", "UG_REGULAR", "t1")["configurable"]["thread_id"],
                            run_config("E002", "UG_REGULAR", "t1")["configurable"]["thread_id"])

    def test_unknown_group_rejected(self):
        with self.assertRaises(ValueError):
            run_config("E001", "UG_ADMIN", "t1")

    def test_access_granted_is_always_false(self):
        with self.assertRaises(Exception):
            AccessDecision(employee_id="E001", software="Webex", status="completed", access_granted=True, reason="x")


if __name__ == "__main__":
    unittest.main()
