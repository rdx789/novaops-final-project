"""The edges of what one turn may hold: oversized tool results, the plan log, the token meter."""
import json
import os
import tempfile
import unittest
from types import SimpleNamespace

from agent import answer as read
from agent.planlog import logged
from agent.planner import TurnPlan
from agent.usage import UsageMeter


class OversizedToolResults(unittest.TestCase):
    def test_one_huge_row_is_cut_to_the_row_limit(self):
        huge = json.dumps({"source": "handbook/x.md", "text": "y" * 200_000})
        rows = read._evidence_rows("search_handbook", {}, [huge], 1)
        self.assertEqual(len(rows), 1)
        self.assertLessEqual(len(rows[0]["text"]), read.MAX_TEXT)
        self.assertEqual(rows[0]["ref"], "handbook/x.md")          # the citation survives the cut

    def test_a_flood_of_rows_is_cut_to_the_row_count_limit(self):
        texts = [json.dumps({"task_id": f"T{i}", "description": "d"}) for i in range(100)]
        rows = read._evidence_rows("list_tasks", {}, texts, 1)
        self.assertEqual(len(rows), read.MAX_ROWS)
        self.assertEqual([r["id"] for r in rows][:2], ["E1", "E2"])

    def test_a_result_that_is_not_json_is_still_kept_and_cut(self):
        rows = read._evidence_rows("search_policy", {}, ["plain text " * 1000], 1)
        self.assertEqual(len(rows), 1)
        self.assertLessEqual(len(rows[0]["text"]), read.MAX_TEXT)


class PlanLog(unittest.TestCase):
    PLAN = TurnPlan(scope="maya", intent="answer", requires_tools=True, checklist=False, employee_name="", system="", justification="")

    def setUp(self):
        self.path = os.path.join(tempfile.mkdtemp(), "plans.jsonl")

    def test_every_call_is_recorded_with_its_exact_inputs(self):
        planner = logged(lambda *a: self.PLAN, self.path)
        planner("is a seat free?", ["human: hi"], ["no filing"], "UG_IT", ["tickets"], ["policies/x.md"])
        planner("and now?", [], [], "UG_IT", [], [])
        lines = [json.loads(line) for line in open(self.path)]
        self.assertEqual(len(lines), 2)
        self.assertEqual(lines[0]["request"], "is a seat free?")
        self.assertEqual((lines[0]["constraints"], lines[0]["closed"], lines[0]["retrieved"]), (["no filing"], ["tickets"], ["policies/x.md"]))
        self.assertTrue(lines[0]["plan"]["requires_tools"])

    def test_the_plan_is_returned_unchanged(self):
        self.assertIs(logged(lambda *a: self.PLAN, self.path)("q", [], [], "UG_IT", [], []), self.PLAN)

    def test_an_unwritable_log_does_not_fail_the_turn(self):
        planner = logged(lambda *a: self.PLAN, os.path.join(self.path, "no", "such", "dir", "p.jsonl"))
        self.assertIs(planner("q", [], [], "UG_IT", [], []), self.PLAN)


class TokenMeter(unittest.TestCase):
    @staticmethod
    def reply(i, o):
        return SimpleNamespace(generations=[[SimpleNamespace(message=SimpleNamespace(usage_metadata={"input_tokens": i, "output_tokens": o}))]])

    def test_it_sums_every_model_call_in_a_turn(self):
        meter = UsageMeter()
        meter.on_llm_end(self.reply(100, 20))
        meter.on_llm_end(self.reply(50, 5))
        self.assertEqual(meter.totals(), {"calls": 2, "input_tokens": 150, "output_tokens": 25})

    def test_a_reply_without_usage_counts_as_a_call_with_no_tokens(self):
        meter = UsageMeter()
        meter.on_llm_end(SimpleNamespace(generations=[[SimpleNamespace(message=SimpleNamespace(usage_metadata=None))]]))
        self.assertEqual(meter.totals(), {"calls": 1, "input_tokens": 0, "output_tokens": 0})


if __name__ == "__main__":
    unittest.main()
