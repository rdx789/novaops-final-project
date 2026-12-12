import os
import sys
import unittest
from types import SimpleNamespace

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import judge_fill as jf  # noqa: E402

PROMPT = [{"role": "user", "content": "Q: {{request}}\nEVIDENCE: {{tool_results}}\nSTATE: {{state}}\nA: {{answer}}"}]
SPAN = SimpleNamespace(id="s1", input="is a seat free?", output="Yes, 3 seats.",
                       metadata={"evidence": [{"id": "E1", "ref": "r", "text": "seats 3"}], "state": {"constraints": ["no filing"]}})


class JudgeFill(unittest.TestCase):
    def test_variables_follow_the_evaluator_mapping(self):
        v = jf.variables_of(SPAN)
        self.assertEqual((v["request"], v["answer"]), ("is a seat free?", "Yes, 3 seats."))
        self.assertEqual(v["tool_results"][0]["id"], "E1")
        self.assertEqual(v["state"], {"constraints": ["no filing"]})

    def test_render_fills_every_placeholder(self):
        body = jf.render(PROMPT, jf.variables_of(SPAN))
        self.assertNotIn("{{", body)
        self.assertIn("seats 3", body)
        self.assertIn("no filing", body)

    def test_routing_follows_the_rules_in_langfuse(self):
        def span(name, **md):
            return SimpleNamespace(name=name, metadata=md)
        self.assertEqual(jf.applicable_judges(span("turn", used_evidence="true", write_context="false")),
                         ["completeness", "correctness", "faithfulness"])
        self.assertEqual(jf.applicable_judges(span("turn", used_evidence="false", write_context="true")),
                         ["completeness", "correctness", "overstatement"])
        self.assertEqual(jf.applicable_judges(span("approval", write_context="true")), ["overstatement"])

    def test_a_span_from_before_the_routing_metadata_is_routed_by_its_evidence(self):
        old = SimpleNamespace(name="turn", metadata={"evidence": [{"id": "E1"}]})
        self.assertEqual(jf.applicable_judges(old), ["completeness", "correctness", "faithfulness"])
        self.assertEqual(jf.applicable_judges(SimpleNamespace(name="turn", metadata={"evidence": []})), ["completeness", "correctness"])

    def test_missing_metadata_does_not_crash(self):
        body = jf.render(PROMPT, jf.variables_of(SimpleNamespace(id="s", input="q", output="a", metadata=None)))
        self.assertNotIn("{{", body)

    def test_clamp_keeps_tenths_in_range(self):
        self.assertEqual((jf.clamp(1.2), jf.clamp(-0.1), jf.clamp(0.74)), (1.0, 0.0, 0.7))

    def test_only_missing_judges_are_pushed_with_a_stable_id(self):
        pushed = []
        out = jf.fill_trace("T1", SPAN, ["faithfulness"], {"faithfulness": PROMPT, "correctness": PROMPT},
                            lambda prompt: jf.JudgeScore(reasoning="ok", score=0.8), lambda **kw: pushed.append(kw))
        self.assertEqual(out, {"faithfulness": "filled"})
        self.assertEqual(len(pushed), 1)
        p = pushed[0]
        self.assertEqual((p["name"], p["value"], p["trace_id"], p["observation_id"]), ("faithfulness", 0.8, "T1", "s1"))
        self.assertEqual(p["score_id"], "gapfill-T1-faithfulness")
        self.assertEqual(p["metadata"]["source"], "local-gap-fill")

    def test_a_failed_call_leaves_the_gap_and_does_not_stop_the_rest(self):
        pushed, calls = [], []

        def judge(prompt):
            calls.append(prompt)
            if len(calls) == 1:
                raise RuntimeError("Too many requests")
            return jf.JudgeScore(reasoning="fine", score=1.0)

        out = jf.fill_trace("T2", SPAN, ["completeness", "correctness"], {"completeness": PROMPT, "correctness": PROMPT},
                            judge, lambda **kw: pushed.append(kw))
        self.assertTrue(out["completeness"].startswith("failed: RuntimeError"))
        self.assertEqual(out["correctness"], "filled")
        self.assertEqual([p["name"] for p in pushed], ["correctness"])      # nothing invented for the failure


if __name__ == "__main__":
    unittest.main()
