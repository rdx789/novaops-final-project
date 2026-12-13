"""Offline tests for the standalone vendor extractor: no network, the Bedrock call is stubbed."""
import json
import os
import subprocess
import sys
import unittest
from unittest import mock

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

from botocore.exceptions import ClientError  # noqa: E402
import forced_tool as ft  # noqa: E402
from vendor import extract as vx  # noqa: E402

FULL = {"vendor_name": "HelioDesk", "legal_name": "HelioDesk Technologies Ltd.", "primary_contact_name": "Ava Patel",
        "primary_contact_email": "ava.patel@heliodesk.example", "service_category": "Customer support QA SaaS",
        "internal_owner_department": "Customer Success", "annual_cost_usd": 28800, "contract_start_date": "2026-10-01",
        "contract_end_date": "2027-09-30", "renewal_type": "manual", "payment_terms": "Net 30 days from invoice",
        "data_sensitivity": "Confidential", "security_review_required": True, "website": "https://www.heliodesk.example",
        "contact_phone": "+44 20 7946 0281", "headquarters": "London, United Kingdom", "implementation_notes": "Two-week setup."}
OPTIONAL = ["website", "contact_phone", "headquarters", "implementation_notes"]


def raw(record=None, questions=None, source_type="formal_document", conflicts=None):
    return {"source_type": source_type, "record": {**FULL, **(record or {})}, "conflicts": conflicts or [],
            "follow_up_questions": questions or []}


def build(model_output, name="src"):
    return vx.build_result(model_output, name, vx.load_schema())


class MissingFieldTests(unittest.TestCase):
    def test_a_complete_record_has_no_gaps_and_no_questions(self):
        result = build(raw())
        self.assertEqual(result["missing_required_fields"], [])
        self.assertEqual(result["follow_up_questions"], [])
        self.assertEqual(result["source_id"], "src")

    def test_a_null_required_field_is_missing_and_gets_exactly_one_question(self):
        result = build(raw({"payment_terms": None}, [{"field": "payment_terms", "question": "What are the payment terms?"}]))
        self.assertEqual(result["missing_required_fields"], ["payment_terms"])
        self.assertEqual(result["follow_up_questions"], [{"field": "payment_terms", "question": "What are the payment terms?"}])

    def test_absent_optional_fields_create_no_follow_up_work(self):
        result = build(raw({f: None for f in OPTIONAL}))
        self.assertEqual(result["missing_required_fields"], [])
        self.assertEqual(result["follow_up_questions"], [])
        self.assertTrue(all(result["record"][f] is None for f in OPTIONAL))

    def test_two_missing_fields_are_listed_in_schema_order(self):
        result = build(raw({"security_review_required": None, "legal_name": None}))
        self.assertEqual(result["missing_required_fields"], ["legal_name", "security_review_required"])
        self.assertEqual([q["field"] for q in result["follow_up_questions"]], ["legal_name", "security_review_required"])

    def test_a_blank_string_counts_as_not_stated(self):
        result = build(raw({"legal_name": "   "}))
        self.assertEqual(result["missing_required_fields"], ["legal_name"])
        self.assertIsNone(result["record"]["legal_name"])

    def test_a_question_for_a_filled_or_optional_field_is_dropped(self):
        result = build(raw({"payment_terms": None}, [{"field": "legal_name", "question": "Legal name?"},
                                                      {"field": "payment_terms", "question": "Terms?"},
                                                      {"field": "payment_terms", "question": "Second ask?"},
                                                      {"field": "website", "question": "Website?"}]))
        self.assertEqual(result["follow_up_questions"], [{"field": "payment_terms", "question": "Terms?"}])

    def test_a_missing_field_the_model_forgot_to_ask_about_still_gets_a_question(self):
        result = build(raw({"legal_name": None}))
        self.assertEqual([q["field"] for q in result["follow_up_questions"]], ["legal_name"])
        self.assertTrue(result["follow_up_questions"][0]["question"])


class ValidationTests(unittest.TestCase):
    def test_the_result_validates_against_the_supplied_schema(self):
        from jsonschema import Draft202012Validator, FormatChecker
        schema = vx.load_schema()
        Draft202012Validator(schema, format_checker=FormatChecker()).validate(build(raw()))

    def test_required_fields_come_from_the_schema_marks(self):
        required = vx.required_fields(vx.load_schema())
        self.assertEqual(len(required), 13)
        self.assertNotIn("website", required)

    def test_a_badly_formatted_date_is_refused_not_returned(self):
        with self.assertRaisesRegex(vx.VendorExtractionError, "contract_start_date"):
            build(raw({"contract_start_date": "October 1, 2026"}))

    def test_a_cost_that_is_not_an_integer_is_refused(self):
        with self.assertRaisesRegex(vx.VendorExtractionError, "annual_cost_usd"):
            build(raw({"annual_cost_usd": "28,800"}))

    def test_an_unknown_enum_value_is_refused(self):
        with self.assertRaisesRegex(vx.VendorExtractionError, "renewal_type"):
            build(raw({"renewal_type": "yearly"}))

    def test_an_extra_key_in_the_record_is_refused(self):
        with self.assertRaises(vx.VendorExtractionError):
            build(raw({"logo": "purple lighthouse"}))

    def test_a_reply_without_a_record_is_refused(self):
        with self.assertRaises(vx.VendorExtractionError):
            build({"source_type": "email_chain"})

    def test_the_tool_schema_has_no_refs_and_no_internal_marks(self):
        text = json.dumps(vx.tool_input_schema(vx.load_schema()))
        self.assertNotIn("$ref", text)
        self.assertNotIn("x-crm-required", text)
        self.assertNotIn("missing_required_fields", text)  # computed by code, never asked of the model


class ExtractTests(unittest.TestCase):
    def test_extract_validates_what_the_model_returns(self):
        with mock.patch.object(vx, "converse_tool_call", return_value=raw({"payment_terms": None})):
            result = vx.extract_vendor("some document", "email")
        self.assertEqual(result["missing_required_fields"], ["payment_terms"])

    def test_an_empty_document_is_refused_before_any_model_call(self):
        with mock.patch.object(vx, "converse_tool_call") as call:
            with self.assertRaises(vx.VendorExtractionError):
                vx.extract_vendor("  \n", "x")
        call.assert_not_called()

    def test_tracing_off_returns_no_trace_id(self):
        with mock.patch.dict(os.environ, {"NOVAOPS_LANGFUSE": "off"}), \
                mock.patch.object(vx, "converse_tool_call", return_value=raw()):
            result, trace_id = vx.extract_vendor_traced("doc", "src")
        self.assertIsNone(trace_id)
        self.assertEqual(result["missing_required_fields"], [])


def _tool_reply(payload):
    return {"output": {"message": {"content": [{"toolUse": {"name": vx.TOOL_NAME, "input": payload}}]}}, "stopReason": "tool_use"}


def _error(code):
    return ClientError({"Error": {"Code": code, "Message": "x"}}, "Converse")


class ConverseCallTests(unittest.TestCase):
    def setUp(self):
        env = mock.patch.dict(os.environ, {"AWS_REGION": "us-east-1", "BEDROCK_MODEL_ID": "m"})
        env.start()
        self.addCleanup(env.stop)
        sleep = mock.patch.object(ft.time, "sleep")
        sleep.start()
        self.addCleanup(sleep.stop)

    def _call(self, side_effect):
        client = mock.Mock()
        client.converse.side_effect = side_effect
        with mock.patch.object(ft.boto3, "client", return_value=client):
            try:
                return vx.converse_tool_call("doc", vx.load_schema()), client
            except vx.VendorExtractionError as exc:
                return exc, client

    def test_the_call_forces_the_one_tool(self):
        _, client = self._call([_tool_reply({"ok": 1})])
        kwargs = client.converse.call_args.kwargs
        self.assertEqual(kwargs["toolConfig"]["toolChoice"], {"tool": {"name": vx.TOOL_NAME}})
        self.assertEqual(kwargs["inferenceConfig"]["temperature"], 0)

    def test_throttling_is_retried_then_succeeds(self):
        out, client = self._call([_error("ThrottlingException"), _tool_reply({"ok": 1})])
        self.assertEqual(out, {"ok": 1})
        self.assertEqual(client.converse.call_count, 2)

    def test_an_auth_error_fails_at_once_without_a_retry(self):
        out, client = self._call([_error("AccessDeniedException"), _tool_reply({"ok": 1})])
        self.assertIsInstance(out, vx.VendorExtractionError)
        self.assertIn(".env", str(out))
        self.assertEqual(client.converse.call_count, 1)

    def test_a_reply_with_no_tool_call_is_retried_and_then_reported(self):
        empty = {"output": {"message": {"content": []}}, "stopReason": "malformed_tool_use"}
        out, client = self._call([empty, empty, empty])
        self.assertIsInstance(out, vx.VendorExtractionError)
        self.assertIn("malformed_tool_use", str(out))
        self.assertEqual(client.converse.call_count, ft.ATTEMPTS)


class StandaloneTests(unittest.TestCase):
    def test_the_extractor_imports_without_the_agent_or_any_agent_framework(self):
        code = ("import sys; sys.path.insert(0, %r); import vendor; "
                "bad = [m for m in sys.modules if m.split('.')[0] in ('agent','langchain','langchain_aws','langgraph','mcp','server')]; "
                "print(bad)" % ROOT)
        out = subprocess.run([sys.executable, "-I", "-c", code], capture_output=True, text=True, timeout=60)
        self.assertEqual(out.stdout.strip(), "[]", out.stderr[-300:])


if __name__ == "__main__":
    unittest.main()
