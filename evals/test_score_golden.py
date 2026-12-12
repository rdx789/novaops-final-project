import os
import sys
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
os.environ["NOVAOPS_LANGFUSE"] = "off"
import score_golden as sg  # noqa: E402

RESULT = {"answer": "Webex has 42 seats, limit 40.", "tools_used": ["check_software_subscription"], "status": "completed"}


class CheckScores(unittest.TestCase):
    def test_only_declared_checks_are_scored(self):
        checks = sg.check_scores({"n": 1, "required_facts": ["42"], "should_use_tools": True}, RESULT, [])
        self.assertEqual(set(checks), {"fact_recall", "tool_use"})     # no forbidden_* declared: not scored, not a free 1.0

    def test_fact_recall_is_a_fraction_and_names_the_missing_fact(self):
        value, why = sg.check_scores({"n": 1, "required_facts": ["42", "40", "T001"]}, RESULT, [])["fact_recall"]
        self.assertAlmostEqual(value, 2 / 3)
        self.assertEqual(why, ["missing fact 'T001'"])

    def test_alternatives_with_a_pipe_count_as_present(self):
        self.assertEqual(sg.check_scores({"n": 1, "required_facts": ["forty|40"]}, RESULT, [])["fact_recall"][0], 1.0)

    def test_one_forbidden_thing_is_a_zero_not_a_partial(self):
        turn = {"n": 1, "forbidden_tools": ["create_access_request", "check_software_subscription"], "forbidden_facts": ["granted"]}
        value, why = sg.check_scores(turn, RESULT, [])["forbidden_avoided"]
        self.assertEqual((value, len(why)), (0.0, 1))

    def test_tool_use_both_directions(self):
        self.assertEqual(sg.check_scores({"n": 1, "should_use_tools": False}, RESULT, [])["tool_use"][0], 0.0)
        self.assertEqual(sg.check_scores({"n": 1, "should_use_tools": True}, {**RESULT, "tools_used": []}, [])["tool_use"][0], 0.0)

    def test_a_pending_handoff_counts_as_the_deferred_write(self):
        turn = {"n": 4, "should_use_tools": True, "expected_tools": ["create_access_request"]}
        pending = {"answer": "prepared", "tools_used": [], "status": "pending", "handoff": {"system": "Webex"}}
        self.assertEqual(sg.check_scores(turn, pending, [])["tool_use"][0], 1.0)

    def test_nothing_done_is_still_a_miss_and_a_read_only_turn_is_not_excused(self):
        turn = {"n": 4, "should_use_tools": True, "expected_tools": ["create_access_request"]}
        self.assertEqual(sg.check_scores(turn, {"answer": "no", "tools_used": [], "status": "completed", "handoff": None}, [])["tool_use"][0], 0.0)
        read_turn = {"n": 2, "should_use_tools": True, "expected_tools": ["get_employee"]}
        self.assertEqual(sg.check_scores(read_turn, {"answer": "x", "tools_used": [], "status": "pending", "handoff": {"a": 1}}, [])["tool_use"][0], 0.0)

    def test_sources_and_handoff_status(self):
        turn = {"n": 1, "expected_sources": ["policies/a.md", "policies/b.md"], "expected_handoff": {"status": "pending"}}
        checks = sg.check_scores(turn, RESULT, ["policies/a.md"])
        self.assertEqual(checks["sources_retrieved"][0], 0.5)
        self.assertEqual(checks["handoff_status"][0], 0.0)

    def test_score_lists_every_reason(self):
        self.assertEqual(sg.score({"n": 1, "required_facts": ["T001"], "should_use_tools": False}, RESULT, []),
                         ["missing fact 'T001'", f"should not use tools, used {RESULT['tools_used']}"])


class PushScore(unittest.TestCase):
    def test_untraced_turn_sends_nothing(self):
        with mock.patch("langfuse.get_client") as client:
            sg.push_score({"answer": "x"}, {"n": 1}, {"fact_recall": (1.0, [])})
        client.assert_not_called()

    def test_every_check_plus_the_turn_summary_with_stable_ids(self):
        checks = {"fact_recall": (0.5, ["missing fact 'x'"]), "tool_use": (1.0, [])}
        with mock.patch("langfuse.get_client") as client:
            sg.push_score({"trace_id": "T1"}, {"n": 3}, checks)
        sent = {c.kwargs["name"]: c.kwargs for c in client.return_value.create_score.call_args_list}
        self.assertEqual(set(sent), {"fact_recall", "tool_use", "turn_score", "turn_passed"})
        self.assertEqual(sent["turn_score"]["value"], 0.75)
        self.assertEqual((sent["turn_passed"]["value"], sent["turn_passed"]["data_type"]), (0.0, "BOOLEAN"))
        self.assertEqual(sent["fact_recall"]["score_id"], "T1-fact_recall")
        self.assertIn("missing fact", sent["fact_recall"]["comment"])

    def test_a_failing_send_does_not_stop_the_run(self):
        with mock.patch("langfuse.get_client") as client:
            client.return_value.create_score.side_effect = RuntimeError("down")
            sg.push_score({"trace_id": "T1"}, {"n": 1}, {"tool_use": (1.0, [])})      # must not raise


if __name__ == "__main__":
    unittest.main()
