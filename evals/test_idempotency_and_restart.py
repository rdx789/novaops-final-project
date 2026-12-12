"""Offline, real SQL: replaying a request creates no second row, nothing is written before an approval,
and a pending approval survives the process dying. Uses the server's own database layer (in memory) and
the real graph with a SQLite checkpoint file; only the model (planner) is stubbed.

    .venv/bin/python -m unittest discover -s evals -p "test_idempotency_and_restart.py" -q"""
import os
import sqlite3
import sys
import tempfile
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
sys.path.insert(0, os.path.join(ROOT, "server"))

import db  # noqa: E402
from langchain_core.messages import HumanMessage  # noqa: E402
from langgraph.checkpoint.sqlite import SqliteSaver  # noqa: E402
from langgraph.types import Command  # noqa: E402

from agent.graph import build_graph, run_config  # noqa: E402
from agent.planner import TurnPlan  # noqa: E402

EMPLOYEE, IT_APPROVER = "E003", "E006"  # Noam Sharon has no Webex request in the seed
CONNECTIONS = []


def write(**kw):
    return db.create_access_request(kw["employee_id"], kw["software"], kw["business_justification"], kw["access_level"], kw["approval_id"])


def make_graph(path):
    conn = sqlite3.connect(path, check_same_thread=False)
    CONNECTIONS.append(conn)
    plan = lambda *a: TurnPlan(scope="webex", intent="file_request", requires_tools=True, checklist=False,
                               employee_name="Noam Sharon", system="Webex", justification="Customer calls")
    return build_graph({"create_access_request": write}, lookup_manager=lambda c: False,
                       lookup_employee=lambda c, q: [{"employee_id": EMPLOYEE, "full_name": "Noam Sharon"}],
                       checkpointer=SqliteSaver(conn), planner=plan)


def rows(table, where="1=1"):
    return db._conn().execute(f"SELECT COUNT(*) FROM {table} WHERE {where}").fetchone()[0]


def requests_for_employee():
    return rows("access_requests", f"employee_id = '{EMPLOYEE}'")


def start(graph, thread):
    return graph.invoke({"messages": [HumanMessage("file the Webex request for Noam")]}, run_config(IT_APPROVER, "UG_IT", thread))


def approve(graph, thread, approved=True):
    config = run_config(IT_APPROVER, "UG_IT", thread)
    intent = graph.get_state(config).values["handoff"]
    rec = db.record_approval(IT_APPROVER, intent["employee_id"], intent["system"], intent["access_level"], approved, intent["idempotency_key"])
    return graph.invoke(Command(resume={"approved": approved, "approver_id": IT_APPROVER, "approval_id": rec["approval_id"]}), config)


class ReplayIdempotencyTests(unittest.TestCase):
    def setUp(self):
        db.reset()
        self.dir = tempfile.TemporaryDirectory()
        self.graph = make_graph(os.path.join(self.dir.name, "cp.db"))

    def tearDown(self):
        while CONNECTIONS:
            CONNECTIONS.pop().close()
        self.dir.cleanup()

    def test_nothing_is_written_before_an_approval(self):
        before = requests_for_employee()
        out = start(self.graph, "t1")
        self.assertEqual(out["status"], "pending")
        self.assertEqual(requests_for_employee(), before)

    def test_a_rejection_writes_nothing(self):
        before = requests_for_employee()
        start(self.graph, "t1")
        out = approve(self.graph, "t1", approved=False)
        self.assertEqual((out["status"], requests_for_employee()), ("blocked", before))

    def test_replaying_the_same_request_creates_exactly_one_row(self):
        before, audit = requests_for_employee(), rows("audit_log")
        start(self.graph, "t1")
        first = approve(self.graph, "t1")
        self.assertEqual(first["status"], "completed")
        self.assertEqual(requests_for_employee(), before + 1)
        # The same request again, on a new thread with its own approval: reuses the row, adds none.
        start(self.graph, "t2")
        second = approve(self.graph, "t2")
        self.assertEqual(requests_for_employee(), before + 1)
        self.assertTrue(second["released"]["already_exists"])
        self.assertEqual(second["released"]["request_id"], first["released"]["request_id"])
        self.assertEqual(rows("audit_log"), audit + 1)  # one filing event, not two

    def test_resuming_a_finished_thread_does_not_write_again(self):
        start(self.graph, "t1")
        approve(self.graph, "t1")
        count = requests_for_employee()
        config = run_config(IT_APPROVER, "UG_IT", "t1")
        self.assertFalse(self.graph.get_state(config).next)  # nothing is waiting any more
        self.assertEqual(requests_for_employee(), count)


class RestartSurvivalTests(unittest.TestCase):
    def setUp(self):
        db.reset()
        self.dir = tempfile.TemporaryDirectory()
        self.path = os.path.join(self.dir.name, "cp.db")

    def tearDown(self):
        while CONNECTIONS:
            CONNECTIONS.pop().close()
        self.dir.cleanup()

    def test_a_pending_approval_survives_the_process_dying(self):
        before = requests_for_employee()
        start(make_graph(self.path), "t1")
        while CONNECTIONS:  # the process dies: every connection and graph object is gone
            CONNECTIONS.pop().close()
        revived = make_graph(self.path)  # a new process, only the checkpoint file remains
        config = run_config(IT_APPROVER, "UG_IT", "t1")
        self.assertIn("approval_gate", revived.get_state(config).next)
        self.assertEqual(requests_for_employee(), before)
        out = approve(revived, "t1")
        self.assertEqual(out["status"], "completed")
        self.assertEqual(requests_for_employee(), before + 1)


if __name__ == "__main__":
    unittest.main()
