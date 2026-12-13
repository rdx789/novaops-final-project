"""Offline tests for the standalone renewal workflow: real SQLite (a file, so the process can "die" between stages), the two
mock ports, and a fake extractor in place of the model. The persisted rows are the oracle."""
import os
import subprocess
import sys
import tempfile
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

from renewal import extract as rx  # noqa: E402
from renewal import workflow as wf  # noqa: E402
from renewal.ports import MockNotificationAdapter, MockProviderEmailAdapter  # noqa: E402
from renewal.store import connect  # noqa: E402

AS_OF = "2026-07-01"
APPROVE = {"event_id": "IA-WEBEX-APPROVE-001", "renewal_run_id": "RR-WEBEX-2026", "contract_id": "C001", "actor_employee_id": "E006",
           "decision": "approved", "channel": "slack", "reason": "Renew Webex and request expansion to 50 seats.", "decided_at": "2026-07-03T09:15:00Z"}
GOOD = {"contract_id": "C001", "decision": "approved", "confirmation_id": "RX-WEBEX-2026-8841", "new_seat_limit": 50, "annual_cost_usd": 22000,
        "term_start_date": "2026-07-21", "term_end_date": "2027-07-20", "conditions": []}


def fake_extractor(**overrides):
    """What a model might propose; the workflow must not trust it. Code-owned fields are filled as the real extractor does."""
    def extract(raw, fixture_id):
        parsed = rx.parse_eml(raw)
        proposal = {**GOOD, **overrides, "fixture_id": fixture_id, "message_id": parsed["message_id"]}
        proposal["missing_fields"] = [f for f in rx.FACT_FIELDS if proposal.get(f) is None]
        return proposal
    return extract


class Base(unittest.TestCase):
    def setUp(self):
        self.path = os.path.join(tempfile.mkdtemp(), "renewal.db")
        self.open()

    def open(self):
        self.conn = connect(self.path)
        self.notifier = MockNotificationAdapter(self.conn)
        self.provider = MockProviderEmailAdapter(self.conn)

    def tearDown(self):
        self.conn.close()

    def count(self, sql, *args):
        return self.conn.execute(sql, args).fetchone()[0]

    def snapshot(self):
        q = lambda sql: [tuple(r) for r in self.conn.execute(sql)]
        return (q("SELECT * FROM contracts"), q("SELECT * FROM software_subscriptions"), q("SELECT * FROM access_requests"))

    def start_and_approve(self):
        wf.schedule(self.conn, self.notifier, AS_OF)
        wf.handle_decision_event(self.conn, self.notifier, self.provider, APPROVE)

    def reply(self, fixture, extractor):
        return wf.handle_provider_reply(self.conn, self.notifier, self.provider.fetch_reply(fixture), extractor)


class ScheduleTests(Base):
    def test_only_the_over_limit_contract_in_its_window_gets_a_run(self):
        runs = wf.schedule(self.conn, self.notifier, AS_OF)
        self.assertEqual([r["run_id"] for r in runs], ["RR-WEBEX-2026"])
        run = wf.get_run(self.conn, "RR-WEBEX-2026")
        self.assertEqual((run["contract_id"], run["approver_id"], run["stage"]), ("C001", "E006", "awaiting_decision"))
        self.assertEqual((run["review_opens"], run["notice_deadline"], run["urgent"]), ("2026-04-21", "2026-06-05", 1))

    def test_the_approver_is_asked_once_however_often_the_schedule_fires(self):
        wf.schedule(self.conn, self.notifier, AS_OF)
        again = wf.schedule(self.conn, self.notifier, AS_OF)
        self.assertEqual((again[0]["created"], again[0]["request_sent"]), (False, False))
        self.assertEqual(self.count("SELECT COUNT(*) FROM outbox WHERE kind='decision_request'"), 1)
        self.assertEqual(self.count("SELECT COUNT(*) FROM renewal_runs"), 1)

    def test_outside_the_review_window_nothing_starts(self):
        self.assertEqual(wf.schedule(self.conn, self.notifier, "2026-01-01"), [])
        self.assertEqual(self.count("SELECT COUNT(*) FROM outbox"), 0)

    def test_an_unknown_channel_is_refused(self):
        with self.assertRaises(ValueError):
            wf.schedule(self.conn, self.notifier, AS_OF, channel="pigeon")


class DecisionEventTests(Base):
    def test_an_approval_sends_one_vendor_email_with_facts_from_the_database(self):
        self.start_and_approve()
        row = self.conn.execute("SELECT * FROM outbox WHERE kind='renewal_request'").fetchone()
        for fact in ("C001", "50 seats", "40 seats", "18,400", "2026-07-20", "45 days"):
            self.assertIn(fact, row["subject"] + row["body"])
        self.assertEqual(row["message_id"], "<RR-WEBEX-2026@novaops.example>")
        run = wf.get_run(self.conn, "RR-WEBEX-2026")
        self.assertEqual((run["stage"], run["requested_seats"]), ("awaiting_provider_reply", 50))

    def test_the_same_event_twice_changes_nothing_the_second_time(self):
        self.start_and_approve()
        again = wf.handle_decision_event(self.conn, self.notifier, self.provider, APPROVE)
        self.assertEqual(again["status"], "duplicate")
        self.assertEqual(self.count("SELECT COUNT(*) FROM outbox WHERE kind='renewal_request'"), 1)
        self.assertEqual(self.count("SELECT COUNT(*) FROM processed_events WHERE kind='internal_decision'"), 1)

    def test_someone_other_than_the_approver_cannot_decide(self):
        wf.schedule(self.conn, self.notifier, AS_OF)
        out = wf.handle_decision_event(self.conn, self.notifier, self.provider, {**APPROVE, "actor_employee_id": "E010"})
        self.assertEqual(out["result"], "refused:actor_is_not_the_approver")
        self.assertEqual(self.count("SELECT COUNT(*) FROM outbox WHERE kind='renewal_request'"), 0)
        self.assertEqual(wf.get_run(self.conn, "RR-WEBEX-2026")["stage"], "awaiting_decision")

    def test_a_rejection_closes_the_run_and_sends_nothing_to_the_vendor(self):
        wf.schedule(self.conn, self.notifier, AS_OF)
        reject = self.notifier.decision_event("IA-WEBEX-REJECT-001")
        self.assertEqual(wf.handle_decision_event(self.conn, self.notifier, self.provider, reject)["result"], "rejected")
        self.assertEqual(wf.get_run(self.conn, "RR-WEBEX-2026")["status"], "closed")
        self.assertEqual(self.count("SELECT COUNT(*) FROM outbox WHERE kind='renewal_request'"), 0)

    def test_a_later_event_cannot_reopen_a_decided_run(self):
        self.start_and_approve()
        reject = self.notifier.decision_event("IA-WEBEX-REJECT-001")
        self.assertEqual(wf.handle_decision_event(self.conn, self.notifier, self.provider, reject)["result"], "ignored:run_is_awaiting_provider_reply")

    def test_an_approval_without_a_seat_target_asks_a_human_and_sends_nothing(self):
        wf.schedule(self.conn, self.notifier, AS_OF)
        out = wf.handle_decision_event(self.conn, self.notifier, self.provider, {**APPROVE, "reason": "Go ahead."})
        self.assertEqual(out["result"], "refused:no_seat_target")
        self.assertEqual(self.count("SELECT COUNT(*) FROM outbox WHERE kind='renewal_request'"), 0)


class ProviderReplyTests(Base):
    def setUp(self):
        super().setUp()
        self.start_and_approve()

    def test_a_complete_approved_reply_updates_once_and_notifies_the_blocked_user(self):
        before = self.snapshot()
        out = self.reply("webex_renewal_approved", fake_extractor())
        self.assertEqual((out["outcome"], out["notified"]), (wf.APPLIED, ["E010"]))
        sub = self.conn.execute("SELECT * FROM software_subscriptions WHERE subscription_id='SUB001'").fetchone()
        self.assertEqual((sub["seat_limit"], sub["annual_cost"], sub["renewal_date"]), (50, 22000, "2027-07-20"))
        con = self.conn.execute("SELECT * FROM contracts WHERE contract_id='C001'").fetchone()
        self.assertEqual((con["annual_cost"], con["end_date"]), (22000, "2027-07-20"))
        self.assertEqual(self.count("SELECT COUNT(*) FROM audit_log WHERE event_id='AU-RR-WEBEX-2026-applied'"), 1)
        self.assertEqual(self.count("SELECT COUNT(*) FROM access_requests WHERE request_id='AR001' AND status='blocked'"), 1)  # notice, not a grant
        self.assertNotEqual(self.snapshot(), before)

    def test_replaying_the_reply_leaves_one_update_and_one_notification_per_recipient(self):
        self.reply("webex_renewal_approved", fake_extractor())
        after_first = self.snapshot()
        again = self.reply("webex_renewal_approved", fake_extractor())
        self.assertEqual(again["status"], "duplicate")
        self.assertEqual(self.count("SELECT COUNT(*) FROM applied_updates"), 1)
        self.assertEqual(self.count("SELECT COUNT(*) FROM outbox WHERE kind='blocker_changed'"), 1)
        self.assertEqual(self.count("SELECT COUNT(*) FROM audit_log WHERE event_type='renewal_applied'"), 1)
        self.assertEqual(self.snapshot(), after_first)

    def test_conditional_rejected_and_ambiguous_replies_write_nothing(self):
        for fixture, decision in (("webex_renewal_conditional", "conditional"), ("webex_renewal_rejected", "rejected"),
                                  ("webex_renewal_ambiguous", "ambiguous")):
            with self.subTest(fixture):
                before = self.snapshot()
                out = self.reply(fixture, fake_extractor(decision=decision))
                self.assertEqual(out["outcome"], wf.RETURNED)
                self.assertEqual(self.snapshot(), before)
                self.assertEqual(self.count("SELECT COUNT(*) FROM applied_updates"), 0)
                self.assertEqual(self.count("SELECT COUNT(*) FROM outbox WHERE kind='blocker_changed'"), 0)
                self.assertEqual(wf.get_run(self.conn, "RR-WEBEX-2026")["status"], "needs_human")
                self.conn.execute("DELETE FROM provider_replies")  # next fixture on the same run
                self.conn.execute("DELETE FROM processed_events WHERE kind='provider_reply'")
                self.conn.commit()

    def test_the_conditional_email_is_not_applied_even_if_the_model_says_approved(self):
        """The trap: price, seats and dates are all there. A model that proposes `approved` anyway must still be stopped."""
        before = self.snapshot()
        out = self.reply("webex_renewal_conditional", fake_extractor())  # decision approved, no conditions, confirmation id invented
        self.assertEqual(out["outcome"], wf.RETURNED)
        self.assertEqual(self.snapshot(), before)
        self.assertTrue(any("not final" in r for r in out["reasons"]))

    def test_otherwise_complete_reply_that_says_it_is_not_final_is_stopped_by_the_text_guard(self):
        """Everything else checks out (real confirmation number, right figures); only the sentence says it is not final."""
        reply = self.provider.fetch_reply("webex_renewal_approved")
        reply["raw"] = reply["raw"].replace("Regards,", "Note: this is not final approval.\n\nRegards,", 1)
        before = self.snapshot()
        out = wf.handle_provider_reply(self.conn, self.notifier, reply, fake_extractor())
        self.assertEqual(out["outcome"], wf.RETURNED)
        self.assertEqual([r for r in out["reasons"] if "not final" not in r], [])
        self.assertEqual(self.snapshot(), before)

    def test_each_mismatch_returns_to_a_human_with_no_write(self):
        cases = {"another contract": {"contract_id": "C002"}, "wrong seats": {"new_seat_limit": 60},
                 "seats below usage": {"new_seat_limit": 41}, "finance threshold": {"annual_cost_usd": 18400 + 7501},
                 "price drop": {"annual_cost_usd": 10000}, "wrong term start": {"term_start_date": "2026-08-01", "term_end_date": "2027-07-31"},
                 "wrong term end": {"term_end_date": "2027-12-31"}, "invented confirmation": {"confirmation_id": "RX-INVENTED-1"},
                 "no confirmation": {"confirmation_id": None}, "open condition": {"conditions": ["signed order form"]}}
        for name, change in cases.items():
            with self.subTest(name):
                before = self.snapshot()
                self.conn.execute("DELETE FROM provider_replies")
                self.conn.execute("DELETE FROM processed_events WHERE kind='provider_reply'")
                self.conn.commit()
                out = self.reply("webex_renewal_approved", fake_extractor(**change))
                self.assertEqual(out["outcome"], wf.RETURNED, out.get("reasons"))
                self.assertEqual(self.snapshot(), before)

    def test_a_reply_to_nothing_we_sent_is_not_applied(self):
        raw = self.provider.fetch_reply("webex_renewal_approved")
        raw["raw"] = raw["raw"].replace("<RR-WEBEX-2026@novaops.example>", "<RR-OTHER-2026@novaops.example>")
        before = self.snapshot()
        out = wf.handle_provider_reply(self.conn, self.notifier, raw, fake_extractor())
        self.assertEqual(out["status"], "unmatched")
        self.assertEqual(self.snapshot(), before)

    def test_an_extraction_failure_leaves_the_reply_unrecorded_so_it_can_be_retried(self):
        def broken(raw, fixture_id):
            raise rx.ProviderExtractionError("model unavailable")
        with self.assertRaises(rx.ProviderExtractionError):
            self.reply("webex_renewal_approved", broken)
        self.assertEqual(self.count("SELECT COUNT(*) FROM provider_replies"), 0)
        self.assertEqual(self.reply("webex_renewal_approved", fake_extractor())["outcome"], wf.APPLIED)

    def test_a_later_final_reply_can_still_be_applied_after_a_conditional_one(self):
        self.reply("webex_renewal_conditional", fake_extractor(decision="conditional"))
        self.assertEqual(self.reply("webex_renewal_approved", fake_extractor())["outcome"], wf.APPLIED)


class RestartTests(Base):
    def test_every_stage_survives_the_process_dying_before_the_next(self):
        wf.schedule(self.conn, self.notifier, AS_OF)
        self.conn.close()                                  # dies with the approval request in the outbox
        self.open()
        self.assertEqual(self.count("SELECT COUNT(*) FROM outbox WHERE kind='decision_request'"), 1)
        self.assertEqual(wf.get_run(self.conn, "RR-WEBEX-2026")["stage"], "awaiting_decision")
        wf.handle_decision_event(self.conn, self.notifier, self.provider, APPROVE)
        self.conn.close()                                  # dies with the vendor email queued
        self.open()
        self.assertEqual(wf.get_run(self.conn, "RR-WEBEX-2026")["stage"], "awaiting_provider_reply")
        self.assertEqual(self.reply("webex_renewal_approved", fake_extractor())["outcome"], wf.APPLIED)
        self.conn.close()                                  # dies after the update; replays after the restart change nothing
        self.open()
        self.assertEqual(wf.handle_decision_event(self.conn, self.notifier, self.provider, APPROVE)["status"], "duplicate")
        self.assertEqual(self.reply("webex_renewal_approved", fake_extractor())["status"], "duplicate")
        self.assertEqual((self.count("SELECT COUNT(*) FROM applied_updates"), self.count("SELECT COUNT(*) FROM outbox WHERE kind='blocker_changed'")), (1, 1))

    def test_the_fixture_replies_are_selectable_by_id_and_by_seed(self):
        self.assertEqual(self.provider.fetch_reply("webex_renewal_rejected")["fixture_id"], "webex_renewal_rejected")
        self.assertEqual(self.provider.fetch_reply(seed=7)["fixture_id"], self.provider.fetch_reply(seed=7)["fixture_id"])
        with self.assertRaises(KeyError):
            self.provider.fetch_reply("nope")


class ProposalTests(unittest.TestCase):
    def build(self, **tool):
        parsed = {"message_id": "<m@x>"}
        return rx.build_proposal({**GOOD, **tool}, parsed, "fx", rx.load_schema())

    def test_code_owns_the_fixture_id_message_id_and_missing_fields(self):
        p = self.build(confirmation_id=None, term_end_date="")
        self.assertEqual((p["fixture_id"], p["message_id"]), ("fx", "<m@x>"))
        self.assertEqual(p["missing_fields"], ["confirmation_id", "term_end_date"])

    def test_the_tool_schema_does_not_ask_the_model_for_code_fields(self):
        props = rx.tool_input_schema(rx.load_schema())["properties"]
        self.assertFalse({"fixture_id", "message_id", "missing_fields"} & set(props))

    def test_an_unknown_decision_or_bad_date_is_refused(self):
        with self.assertRaises(rx.ProviderExtractionError):
            self.build(decision="yes")
        with self.assertRaises(rx.ProviderExtractionError):
            self.build(term_start_date="July 21")


class StandaloneTests(unittest.TestCase):
    def test_the_workflow_imports_without_the_agent_or_any_agent_framework(self):
        code = ("import sys; sys.path.insert(0, %r); import renewal, renewal.scenario; "
                "print([m for m in sys.modules if m.split('.')[0] in ('agent','langchain','langchain_aws','langgraph','mcp','server')])" % ROOT)
        out = subprocess.run([sys.executable, "-I", "-c", code], capture_output=True, text=True, timeout=60)
        self.assertEqual(out.stdout.strip(), "[]", out.stderr[-300:])


if __name__ == "__main__":
    unittest.main()
