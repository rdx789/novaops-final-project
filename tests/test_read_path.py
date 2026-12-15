import json
import os
import sqlite3
import tempfile
import json
import unittest
from unittest import mock

from langchain_core.messages import AIMessage, HumanMessage
from langgraph.checkpoint.sqlite import SqliteSaver

from agent import answer as read
from agent.graph import build_graph, loadout, run_config
from agent.planner import TurnPlan
from agent.schemas import Distilled

TASKS = [json.dumps({"task_id": "OT002", "description": "Create Okta profile", "owner_group": "IT", "status": "pending"}),
         json.dumps({"task_id": "OT005", "description": "Request Webex licence", "owner_group": "IT", "status": "blocked"})]


class Spec:
    def __init__(self, name):
        self.name = name


class ScriptedModel:
    """Chat model that replays AI replies, and a structured call that replays Distilled objects."""

    def __init__(self, replies, distilled=None):
        self.replies, self.distilled, self.seen = list(replies), distilled, []

    def bind_tools(self, specs, **kwargs):
        self.specs = specs
        return self

    def invoke(self, messages):
        self.seen.append(messages)
        return self.replies.pop(0)

    def with_structured_output(self, schema):
        outer = self

        class Structured:
            def invoke(self, prompt):
                outer.prompt = prompt
                return outer.distilled

        return Structured()


def call(name, args, id="c1"):
    return AIMessage("", tool_calls=[{"name": name, "args": args, "id": id}])


class LoopTests(unittest.TestCase):
    def run_loop(self, model, executor, specs=("list_onboarding_tasks",)):
        messages = [HumanMessage("what is open?")]
        return read.run_tool_loop(model, [Spec(n) for n in specs], executor, messages)

    def test_tool_result_becomes_numbered_evidence_the_model_can_cite(self):
        model = ScriptedModel([call("list_onboarding_tasks", {"employee_id": "E001"}), AIMessage("Two tasks.")])
        draft, evidence, used, errors = self.run_loop(model, lambda n, a: TASKS)
        self.assertEqual((draft, used[0]["name"], errors), ("Two tasks.", "list_onboarding_tasks", []))
        self.assertEqual([e["id"] for e in evidence], ["E1", "E2"])
        self.assertEqual(evidence[1]["ref"], "list_onboarding_tasks:OT005")

    def test_repeated_identical_call_is_not_run_twice(self):
        calls = []
        model = ScriptedModel([call("list_onboarding_tasks", {"employee_id": "E001"}, "a"),
                               call("list_onboarding_tasks", {"employee_id": "E001"}, "b"), AIMessage("done")])
        self.run_loop(model, lambda n, a: calls.append(1) or TASKS)
        self.assertEqual(len(calls), 1)

    def test_a_refusal_goes_back_to_the_model_and_is_recorded(self):
        def refuse(name, args):
            raise RuntimeError("check_asset_inventory is not available to this caller")

        model = ScriptedModel([call("check_asset_inventory", {}), AIMessage("I cannot see that.")])
        draft, evidence, used, errors = self.run_loop(model, refuse, ("check_asset_inventory",))
        self.assertEqual((draft, evidence), ("I cannot see that.", []))
        self.assertIn("not available to this caller", errors[0])
        self.assertEqual(read.error_status(errors), "blocked")
        self.assertIn("ERROR", model.seen[-1][-1].content)

    def test_throttling_on_the_closing_round_is_retried_not_fatal(self):
        from botocore.exceptions import ClientError

        class Throttled(ScriptedModel):
            def __init__(self, replies):
                super().__init__(replies)
                self.failed = False

            def invoke(self, messages):
                if len(self.replies) == 1 and not self.failed:   # the last scripted reply is the closing round
                    self.failed = True
                    raise ClientError({"Error": {"Code": "ThrottlingException", "Message": "Too many requests"}}, "Converse")
                return super().invoke(messages)

        replies = [call("list_onboarding_tasks", {"employee_id": f"E{i}"}, str(i)) for i in range(read.MAX_ROUNDS - 1)]
        model = Throttled([*replies, AIMessage("Here is the answer.")])
        with mock.patch("time.sleep"):      # tenacity's backoff would otherwise wait for real
            draft, _, used, errors = self.run_loop(model, lambda n, a: TASKS)
        self.assertEqual(draft, "Here is the answer.")
        self.assertTrue(model.failed)

    def test_each_system_a_summary_lists_gets_one_knowledge_base_search(self):
        summary = {"id": "E1", "tool": "search_hr_documents", "args": {}, "ref": "documents/employment/x_preboarding_summary.md",
                   "text": json.dumps({"text": "Role: AE\nRequired systems: Okta, Salesforce\nStart: 2026-07-01"})}
        calls, used, evidence = [], [], [summary]

        def call_tool(name, args):
            calls.append(args["query"])
            return [json.dumps({"source": f"documents/it_kb/{args['query'].split()[0].lower()}.md", "text": "steps"})]

        out = read._system_searches([Spec("search_knowledge_base")], call_tool, evidence, used, [], {})
        self.assertEqual(calls, ["Okta access request", "Salesforce access request"])
        self.assertIn("documents/it_kb/salesforce.md", [e["ref"] for e in evidence])
        self.assertIn("steps", out)
        again = read._system_searches([Spec("search_knowledge_base")], call_tool, evidence, used, [], {("search_knowledge_base", json.dumps({"query": "Okta access request"}, sort_keys=True)): "x"})
        self.assertEqual(calls.count("Okta access request"), 1)   # already searched: not repeated

    def test_no_knowledge_base_tool_means_no_system_searches(self):
        row = {"id": "E1", "tool": "t", "args": {}, "ref": "r", "text": "Required systems: Okta"}
        self.assertEqual(read._system_searches([Spec("get_employee")], lambda n, a: [], [row], [], [], {}), "")

    def test_an_endless_tool_loop_is_cut_off(self):
        model = ScriptedModel([call("list_onboarding_tasks", {"employee_id": f"E{i}"}, str(i)) for i in range(20)])
        draft, evidence, used, errors = self.run_loop(model, lambda n, a: TASKS)
        self.assertEqual((draft, len(used)), ("", read.MAX_ROUNDS))
        self.assertEqual(read.error_status(errors), "failed")


class CitationTests(unittest.TestCase):
    EVIDENCE = [{"id": "E1", "ref": "handbook/making-a-career.md", "text": "x", "tool": "t", "args": {}},
                {"id": "E2", "ref": "policies/equipment_policy.md", "text": "y", "tool": "t", "args": {}}]

    def test_markers_become_sources_and_unknown_ones_disappear(self):
        text, cited = read.render("Six months [E1]. Laptop [E2] [E9].", self.EVIDENCE)
        self.assertEqual(text, "Six months [handbook/making-a-career.md]. Laptop [policies/equipment_policy.md].")
        self.assertEqual(cited, ["E1", "E2"])

    def test_no_valid_marker_means_nothing_cited(self):
        self.assertEqual(read.render("Six months [E7].", self.EVIDENCE)[1], [])

    def test_ids_listed_in_citations_are_attached_when_the_text_has_no_marker(self):
        text, cited = read.cite_from_field("Six months.", ["E2", "E9", "E2"], self.EVIDENCE)
        self.assertEqual((text, cited), ("Six months. [policies/equipment_policy.md]", ["E2"]))

    def test_citations_naming_no_evidence_cite_nothing(self):
        self.assertEqual(read.cite_from_field("Six months.", ["E9"], self.EVIDENCE), ("Six months.", []))

    def test_fallback_says_only_what_the_records_say(self):
        text = read.extractive_fallback(self.EVIDENCE, ["monitor policy"])
        self.assertIn("[handbook/making-a-career.md]", text)
        self.assertIn("Not found: monitor policy", text)


class ChecklistTests(unittest.TestCase):
    def evidence(self):
        return [{"id": f"E{i}", "tool": "list_onboarding_tasks", "args": {"employee_id": "E001"}, "ref": f"list_onboarding_tasks:{json.loads(t)['task_id']}", "text": t}
                for i, t in enumerate(TASKS, 1)]

    def test_every_item_cites_its_row_and_a_blocked_one_carries_a_reason(self):
        c = read.build_checklist(self.evidence(), [{"task_id": "OT005", "reason": "Webex is at 42 of 40 seats."}], "completed")
        self.assertEqual(c["employee_id"], "E001")
        self.assertTrue(all(i["sources"] for i in c["items"]))
        self.assertEqual(c["items"][1]["blocker"], "Webex is at 42 of 40 seats.")
        self.assertIsNone(c["items"][0]["blocker"])

    def test_a_blocked_item_without_a_found_reason_says_so(self):
        c = read.build_checklist(self.evidence(), [], "completed")
        self.assertIn("no reason is recorded", c["items"][1]["blocker"])

    def test_no_task_rows_no_checklist(self):
        self.assertIsNone(read.build_checklist([], [], "completed"))


class ScopeTests(unittest.TestCase):
    def test_a_closed_topic_takes_its_tool_away(self):
        self.assertNotIn("list_employee_tickets", loadout("UG_HR", ["tickets"]))
        self.assertIn("check_asset_inventory", loadout("UG_HR", ["tickets"]))

    def test_closing_assets_hides_inventory_but_not_other_tools(self):
        tools = loadout("UG_IT", ["assets"])
        self.assertNotIn("check_asset_inventory", tools)
        self.assertIn("list_employee_tickets", tools)


class GraphTurnTests(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.conn = sqlite3.connect(os.path.join(self.dir.name, "cp.db"), check_same_thread=False)
        self.executed = []

    def tearDown(self):
        self.conn.close()
        self.dir.cleanup()

    def graph(self, model, plans, executor=None):
        def call_tool(caller, name, args):
            self.executed.append((caller, name))
            return (executor or (lambda n, a: TASKS))(name, args)

        return build_graph({}, lookup_manager=lambda c: False, lookup_employee=lambda c, q: [],
                           checkpointer=SqliteSaver(self.conn), model=model,
                           planner=lambda *a: plans.pop(0), read_tools=lambda caller: [Spec("list_onboarding_tasks"), Spec("check_asset_inventory")],
                           call_tool=call_tool)

    def plan(self, **kw):
        base = dict(scope="maya", intent="answer", requires_tools=True, checklist=False, employee_name="",
                    system="", justification="")
        return TurnPlan(**{**base, **kw})

    def test_a_cited_answer_and_a_typed_checklist(self):
        model = ScriptedModel([call("list_onboarding_tasks", {"employee_id": "E001"}), AIMessage("2 tasks, 1 blocked")],
                              Distilled(answer="Okta is pending [E1]. Webex is blocked at 42 of 40 seats [E2].",
                                        citations=["E1", "E2"], blockers=[{"task_id": "OT005", "reason": "42 of 40 seats", "evidence_ids": ["E2"]}]))
        g = self.graph(model, [self.plan(checklist=True)])
        out = g.invoke({"messages": [HumanMessage("what is on the checklist of E001?")]}, run_config("E004", "UG_HR", "t1"))
        self.assertEqual(out["status"], "completed")
        self.assertIn("[list_onboarding_tasks:OT005]", out["answer"])
        self.assertEqual(out["checklist"]["items"][1]["blocker"], "42 of 40 seats")
        self.assertEqual(out["tools_used"][0]["name"], "list_onboarding_tasks")
        self.assertEqual(out["messages"][-1].content, out["answer"])  # the reply joins the history

    def test_an_answer_with_no_valid_citation_is_replaced_by_the_evidence(self):
        model = ScriptedModel([call("list_onboarding_tasks", {"employee_id": "E001"}), AIMessage("draft")],
                              Distilled(answer="Everything is fine [E99].", citations=["E99"]))
        out = self.graph(model, [self.plan()]).invoke({"messages": [HumanMessage("status of E001?")]}, run_config("E004", "UG_HR", "t2"))
        self.assertIn("could not produce a reliable summary", out["answer"])
        self.assertIn("OT005", out["answer"])

    def test_ids_in_the_citations_field_save_an_answer_with_no_inline_marker(self):
        model = ScriptedModel([call("list_onboarding_tasks", {"employee_id": "E001"}), AIMessage("draft")],
                              Distilled(answer="Okta is pending and Webex is blocked at 42 of 40 seats.", citations=["E1"]))
        out = self.graph(model, [self.plan()]).invoke({"messages": [HumanMessage("status of E001?")]}, run_config("E004", "UG_HR", "t2b"))
        self.assertNotIn("could not produce a reliable summary", out["answer"])
        self.assertIn("Webex is blocked at 42 of 40 seats.", out["answer"])
        self.assertRegex(out["answer"], r"\[list_onboarding_tasks:[A-Za-z0-9_]+\]")

    def test_a_recap_uses_no_tools(self):
        model = ScriptedModel([AIMessage("You said Israel, starting 2026-08-01.")])
        g = self.graph(model, [self.plan(requires_tools=False)])
        out = g.invoke({"messages": [HumanMessage("remind me what I told you")]}, run_config("E004", "UG_HR", "t3"))
        self.assertEqual((out["loadout"], self.executed, out["status"]), ([], [], "completed"))
        self.assertIn("Israel", out["answer"])

    def test_drafting_a_request_uses_no_tools_and_files_nothing(self):
        model = ScriptedModel([AIMessage("Draft: please grant Rachel Webex.")])
        g = self.graph(model, [self.plan(intent="draft_request")])
        out = g.invoke({"messages": [HumanMessage("draft it")]}, run_config("E006", "UG_IT", "t4"))
        self.assertEqual((out["loadout"], self.executed, out["handoff"]), ([], [], None))

    def test_a_refused_tool_with_no_evidence_is_blocked_not_invented(self):
        def refuse(name, args):
            raise RuntimeError("check_asset_inventory is not available to this caller (needs UG_HR or UG_IT).")

        model = ScriptedModel([call("check_asset_inventory", {}), AIMessage("I cannot see the inventory.")])
        out = self.graph(model, [self.plan()], refuse).invoke({"messages": [HumanMessage("laptop?")]}, run_config("E001", "UG_REGULAR", "t5"))
        self.assertEqual(out["status"], "blocked")
        self.assertIn("not available to this caller", out["answer"])

    def test_a_closed_topic_stays_closed_on_the_next_turn(self):
        model = ScriptedModel([AIMessage("ok"), AIMessage("ok")])
        plans = [self.plan(requires_tools=True, closed_topics=["tickets"]), self.plan(requires_tools=True, closed_topics=["tickets"])]
        g = self.graph(model, plans)
        g.invoke({"messages": [HumanMessage("drop the ticket")]}, run_config("E004", "UG_HR", "t6"))
        out = g.invoke({"messages": [HumanMessage("laptop?")]}, run_config("E004", "UG_HR", "t6"))
        self.assertNotIn("list_employee_tickets", out["loadout"])

    def test_history_reaches_the_model_on_a_later_turn(self):
        model = ScriptedModel([AIMessage("Maya starts 2026-08-01."), AIMessage("2026-08-01.")])
        g = self.graph(model, [self.plan(requires_tools=False), self.plan(requires_tools=False)])
        cfg = run_config("E004", "UG_HR", "t7")
        g.invoke({"messages": [HumanMessage("Maya starts 2026-08-01")]}, cfg)
        g.invoke({"messages": [HumanMessage("when does she start?")]}, cfg)
        later = [m.content for m in model.seen[-1]]
        self.assertTrue(any("Maya starts 2026-08-01." in c for c in later))


if __name__ == "__main__":
    unittest.main()


class KeyFactTests(unittest.TestCase):
    EVIDENCE = [{"id": "E1", "ref": "making-a-career.md"}]

    def test_a_date_the_reply_left_out_is_appended_with_its_source(self):
        out = read.add_missing_key_facts("Cycles run twice a year.", ["Approved March promotions take effect April 1. [E1]"], self.EVIDENCE)
        self.assertIn("April 1", out)
        self.assertIn("[making-a-career.md]", out)

    def test_a_fact_the_reply_already_states_is_not_repeated(self):
        reply = "March promotions take effect April 1."
        self.assertEqual(read.add_missing_key_facts(reply, ["March promotions take effect April 1. [E1]"], self.EVIDENCE), reply)

    def test_a_fact_with_no_valid_citation_is_dropped(self):
        self.assertEqual(read.add_missing_key_facts("x", ["Takes effect April 1. [E9]"], self.EVIDENCE), "x")


class EvidenceDateTests(unittest.TestCase):
    ROW = {"id": "E1", "ref": "making-a-career.md", "text": '{"text": "NovaOps promotion cycles run twice per year. March proposals take effect April 1. Coffee is free on 2026-01-05."}'}

    def test_the_effective_date_next_to_the_question_topic_is_appended(self):
        out = read.add_evidence_dates("Promotions run twice a year.", "How do I get promoted?", [self.ROW])
        self.assertIn("April 1", out)
        self.assertNotIn("Coffee", out)
        self.assertIn("[making-a-career.md]", out)

    def test_a_date_the_reply_already_has_is_not_repeated(self):
        reply = "Proposals take effect April 1."
        self.assertEqual(read.add_evidence_dates(reply, "How do I get promoted?", [self.ROW]), reply)

    def test_nothing_is_added_when_the_row_is_unrelated_to_the_question(self):
        self.assertEqual(read.add_evidence_dates("x", "Where is the printer?", [self.ROW]), "x")


class FallbackReadableTests(unittest.TestCase):
    def test_fallback_shows_words_and_fields_not_raw_json(self):
        doc = json.dumps({"document": "x", "source": "s.md", "text": "# MFA Reset\n\nKB **ID**: 3\n\n## Symptoms\n\nUser reports."})
        rec = json.dumps({"employee_id": "E002", "full_name": "Daniel", "note": None})
        out = read.extractive_fallback([{"text": doc, "ref": "s.md"}, {"text": rec, "ref": "get_employee:E002"}], [])
        self.assertIn("MFA Reset KB ID : 3 Symptoms User reports. [s.md]", out)
        self.assertIn("employee_id: E002, full_name: Daniel [get_employee:E002]", out)
        self.assertNotIn("{", out)


class SiblingSearchTests(unittest.TestCase):
    def test_one_document_search_also_runs_the_other_offered_ones_with_the_same_query(self):
        ran = []

        def run(name, args):
            ran.append((name, args["query"]))
            return [json.dumps({"source": f"{name}.md", "text": "x"})]
        specs = [Spec(n) for n in ("search_policy_guidance", "search_contracts", "search_knowledge_base", "get_employee")]
        model = ScriptedModel([call("search_contracts", {"query": "webex sla"}), AIMessage("ok")])
        _, evidence, used, _ = read.run_tool_loop(model, specs, run, [HumanMessage("x")])
        self.assertEqual(sorted(n for n, _ in ran), ["search_contracts", "search_knowledge_base", "search_policy_guidance"])
        self.assertEqual({q for _, q in ran}, {"webex sla"})
        self.assertEqual(len(evidence), 3)

    def test_a_long_pasted_question_searches_with_the_planner_topics(self):
        queries = []

        def run(name, args):
            queries.append((name, args.get("query")))
            return [json.dumps({"employee_id": "E002", "source": "a.md"})]
        specs = [Spec("get_employee"), Spec("search_policy_guidance")]
        model = ScriptedModel([call("get_employee", {"query": "Daniel"}), AIMessage("ok")])
        read.run_tool_loop(model, specs, run, [HumanMessage("x" * 400)], topics="mfa reset; new phone")
        self.assertIn(("search_policy_guidance", "mfa reset; new phone"), queries)

    def test_a_refused_sibling_is_recorded_and_the_answer_continues(self):
        def run(name, args):
            if name == "search_hr_documents":
                raise RuntimeError("not available to the caller")
            return [json.dumps({"source": "a.md", "text": "x"})]
        specs = [Spec(n) for n in ("search_policy_guidance", "search_hr_documents")]
        model = ScriptedModel([call("search_policy_guidance", {"query": "q"}), AIMessage("ok")])
        draft, _, _, errors = read.run_tool_loop(model, specs, run, [HumanMessage("x")])
        self.assertEqual(draft, "ok")
        self.assertEqual(len(errors), 1)


class GuessedIdTests(unittest.TestCase):
    def loop(self, replies, known, results):
        ran = []

        def run(name, args):
            ran.append(args)
            return [json.dumps(results)]
        out = read.run_tool_loop(ScriptedModel(replies), [], run, [HumanMessage("x")], known)
        return out, ran

    def test_an_id_the_model_made_up_is_refused_and_never_sent_to_the_server(self):
        (draft, evidence, used, errors), ran = self.loop(
            [call("list_employee_tickets", {"employee_id": "E012"}), AIMessage("no tickets")], {"E004"}, {"ticket_id": "T1"})
        self.assertEqual((ran, used, evidence), ([], [], []))

    def test_an_id_from_the_conversation_or_caller_is_allowed(self):
        _, ran = self.loop([call("list_employee_tickets", {"employee_id": "E010"}), AIMessage("ok")], {"E004", "E010"}, {"ticket_id": "T1"})
        self.assertEqual(ran, [{"employee_id": "E010"}])

    def test_an_id_found_by_get_employee_is_allowed_afterwards(self):
        replies = [call("get_employee", {"query": "Rachel"}, "a"), call("list_employee_tickets", {"employee_id": "E010"}, "b"), AIMessage("ok")]
        _, ran = self.loop(replies, {"E004"}, {"employee_id": "E010", "full_name": "Rachel Stein", "ticket_id": "T1"})
        self.assertEqual(len(ran), 2)


class ClosedTopicFilterTests(unittest.TestCase):
    EARLIER = ["Her ticket T001 is open [list_employee_tickets:T001]."]

    def test_a_sentence_carrying_a_closed_topics_record_id_is_dropped(self):
        out = read.drop_closed_topic_sentences("Maya starts August 1. Rachel's ticket T001 is still open. Okta is pending.",
                                               self.EARLIER, {"list_employee_tickets"})
        self.assertEqual(out, "Maya starts August 1. Okta is pending.")

    def test_nothing_is_dropped_while_the_topic_is_open(self):
        text = "Rachel's ticket T001 is open."
        self.assertEqual(read.drop_closed_topic_sentences(text, self.EARLIER, set()), text)

    def test_other_topics_ids_are_kept(self):
        text = "Task OT005 is blocked."
        self.assertEqual(read.drop_closed_topic_sentences(text, self.EARLIER + ["x [list_onboarding_tasks:OT005]"], {"list_employee_tickets"}), text)
