import os
import unittest
from unittest import mock

from agent import app

KEYS = {"LANGFUSE_PUBLIC_KEY": "pk", "LANGFUSE_SECRET_KEY": "sk"}
CFG = {"configurable": {"thread_id": "E1:t"}}


class TracingSwitch(unittest.TestCase):
    def test_on_when_keys_present(self):
        with mock.patch.dict(os.environ, KEYS, clear=True):
            self.assertTrue(app.tracing_on())

    def test_off_without_keys(self):
        with mock.patch.dict(os.environ, {}, clear=True):
            self.assertFalse(app.tracing_on())

    def test_off_when_switched_off(self):
        for value in ("off", "0", "False", " NO "):
            with mock.patch.dict(os.environ, {**KEYS, "NOVAOPS_LANGFUSE": value}, clear=True):
                self.assertFalse(app.tracing_on(), value)

    def test_switched_off_run_never_touches_langfuse(self):
        calls = []
        with mock.patch.dict(os.environ, {**KEYS, "NOVAOPS_LANGFUSE": "off"}, clear=True):
            out = app._traced(CFG, "E1", "G", "t", "turn", lambda cfg: calls.append(cfg), lambda: {"answer": "ok"},
                              request="hi", state=lambda: {})
        self.assertEqual(out["answer"], "ok")
        self.assertEqual(out["usage"]["calls"], 0)
        self.assertEqual(len(calls[0]["callbacks"]), 1)      # only the token meter: no Langfuse handler

    def test_extra_metadata_is_accepted_when_off(self):
        with mock.patch.dict(os.environ, {**KEYS, "NOVAOPS_LANGFUSE": "off"}, clear=True):
            out = app._traced(CFG, "E1", "G", "t", "turn", lambda cfg: None, lambda: {"answer": "ok"}, extra={"scenario": "S2", "turn": 1})
        self.assertNotIn("trace_id", out)       # no span, so nothing to score

    def test_a_second_turn_on_a_busy_conversation_is_refused(self):
        seen = []

        def first(cfg):
            # while the first turn runs, a second one arrives on the same thread
            seen.append(app._traced(CFG, "E1", "G", "t", "turn", lambda c: seen.append("ran"), lambda: {"answer": "x"}))

        with mock.patch.dict(os.environ, {"NOVAOPS_LANGFUSE": "off"}, clear=True):
            out = app._traced(CFG, "E1", "G", "t", "turn", first, lambda: {"answer": "first"})
            again = app._traced(CFG, "E1", "G", "t", "turn", lambda c: seen.append("ran-after"), lambda: {"answer": "second"})
        self.assertEqual(out["answer"], "first")
        self.assertEqual(seen[0]["status"], "failed")
        self.assertIn("still being processed", seen[0]["answer"])
        self.assertNotIn("ran", seen)                       # the refused turn never touched the graph
        self.assertEqual(again["answer"], "second")         # and the slot is free again afterwards

    def test_a_failing_turn_releases_the_conversation(self):
        def boom(cfg):
            raise RuntimeError("model down")
        with mock.patch.dict(os.environ, {"NOVAOPS_LANGFUSE": "off"}, clear=True):
            with self.assertRaises(RuntimeError):
                app._traced(CFG, "E1", "G", "t", "turn", boom, lambda: {})
            out = app._traced(CFG, "E1", "G", "t", "turn", lambda c: None, lambda: {"answer": "ok"})
        self.assertEqual(out["answer"], "ok")


class RunTag(unittest.TestCase):
    def test_no_tag_by_default(self):
        with mock.patch.dict(os.environ, {}, clear=True):
            self.assertEqual(app.run_tags(), [])

    def test_the_tag_comes_from_the_environment_trimmed_and_capped(self):
        with mock.patch.dict(os.environ, {"NOVAOPS_RUN_TAG": "  submission "}, clear=True):
            self.assertEqual(app.run_tags(), ["submission"])
        with mock.patch.dict(os.environ, {"NOVAOPS_RUN_TAG": "x" * 90}, clear=True):
            self.assertEqual(len(app.run_tags()[0]), 40)


class RoutingMetadata(unittest.TestCase):
    RESULT = {"tools_used": ["get_employee"], "status": "completed", "request_id": "9f3c", "pending_approval": None,
              "handoff": None, "decision": None}

    def test_a_read_with_evidence_runs_faithfulness_but_not_overstatement(self):
        out = app.routing_metadata({"evidence": [{"id": "E1"}]}, self.RESULT, "turn")
        self.assertEqual((out["used_evidence"], out["write_context"]), ("true", "false"))
        self.assertEqual(out["trail"]["tools"], ["get_employee"])

    def test_a_recap_has_no_evidence(self):
        self.assertEqual(app.routing_metadata({"evidence": []}, self.RESULT, "turn")["used_evidence"], "false")

    def test_a_proposed_or_filed_request_is_a_write_context(self):
        for values, patch in (({}, {"handoff": {"software": "Webex"}}), ({"released": {"request_id": "AR9"}}, {}), ({}, {"status": "pending"})):
            self.assertEqual(app.routing_metadata(values, {**self.RESULT, **patch}, "turn")["write_context"], "true", (values, patch))

    def test_the_per_turn_correlation_id_is_not_a_filed_request(self):
        out = app.routing_metadata({"request_id": "9f3c"}, {**self.RESULT, "request_id": "9f3c"}, "turn")
        self.assertEqual(out["write_context"], "false")
        self.assertEqual(out["trail"]["filed_request_id"], "")

    def test_the_filed_request_id_reaches_the_trail(self):
        out = app.routing_metadata({"released": {"request_id": "AR9"}}, self.RESULT, "turn")
        self.assertEqual(out["trail"]["filed_request_id"], "AR9")

    def test_an_approval_or_handoff_span_is_always_a_write_context(self):
        for name in ("approval", "handoff"):
            self.assertEqual(app.routing_metadata({}, self.RESULT, name)["write_context"], "true")


class TracePayload(unittest.TestCase):
    def test_carries_evidence_and_standing_rules(self):
        values = {"evidence": [{"id": "E1", "tool": "t", "args": {}, "ref": "doc#1", "text": "body"}],
                  "constraints": ["do not file yet"], "closed_topics": ["tickets"], "scope": "webex"}
        out = app.trace_payload(values)
        self.assertEqual(out["evidence"], [{"id": "E1", "ref": "doc#1", "text": "body"}])
        self.assertEqual(out["state"], {"constraints": ["do not file yet"], "closed_topics": ["tickets"], "scope": "webex"})

    def test_empty_state_is_still_a_valid_payload(self):
        out = app.trace_payload({})
        self.assertEqual(out["evidence"], [])
        self.assertEqual(out["state"]["constraints"], [])

    def test_evidence_rows_are_capped(self):
        rows = [{"id": f"E{i}", "ref": "r", "text": "x"} for i in range(app.MAX_TRACE_EVIDENCE + 5)]
        self.assertEqual(len(app.trace_payload({"evidence": rows})["evidence"]), app.MAX_TRACE_EVIDENCE)


if __name__ == "__main__":
    unittest.main()
