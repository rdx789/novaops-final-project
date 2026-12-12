import unittest
from unittest import mock

from botocore.exceptions import ClientError, ConnectionClosedError, ConnectTimeoutError, ReadTimeoutError
from tenacity import wait_none

from agent.models import bedrock_retry, should_retry
from agent.planner import TurnPlan, classify


def client_error(code):
    return ClientError({"Error": {"Code": code, "Message": "x"}}, "Converse")


class ShouldRetryTests(unittest.TestCase):
    def test_transient_codes_retry(self):
        for code in ("ThrottlingException", "ServiceUnavailableException", "InternalServerException", "ModelTimeoutException"):
            self.assertTrue(should_retry(client_error(code)), code)

    def test_timeouts_and_dropped_connections_retry(self):
        self.assertTrue(should_retry(ReadTimeoutError(endpoint_url="u")))
        self.assertTrue(should_retry(ConnectTimeoutError(endpoint_url="u")))
        self.assertTrue(should_retry(ConnectionClosedError(endpoint_url="u")))

    def test_auth_validation_and_ordinary_errors_do_not(self):
        for code in ("AccessDeniedException", "ValidationException", "ExpiredTokenException"):
            self.assertFalse(should_retry(client_error(code)), code)
        self.assertFalse(should_retry(ValueError("bad")))


class RetryTests(unittest.TestCase):
    def flaky(self, failures):
        calls = {"n": 0}

        def fn():
            calls["n"] += 1
            if calls["n"] <= len(failures):
                raise failures[calls["n"] - 1]
            return "ok"

        return fn, calls

    def test_recovers_after_throttling(self):
        fn, calls = self.flaky([client_error("ThrottlingException")] * 2)
        self.assertEqual(bedrock_retry(fn).retry_with(wait=wait_none())(), "ok")
        self.assertEqual(calls["n"], 3)

    def test_gives_up_after_six_attempts_and_reraises(self):
        fn, calls = self.flaky([client_error("ThrottlingException")] * 10)
        with self.assertRaises(ClientError):
            bedrock_retry(fn).retry_with(wait=wait_none())()
        self.assertEqual(calls["n"], 6)

    def test_access_error_fails_at_once(self):
        fn, calls = self.flaky([client_error("AccessDeniedException")])
        with self.assertRaises(ClientError):
            bedrock_retry(fn).retry_with(wait=wait_none())()
        self.assertEqual(calls["n"], 1)


class ClientConfigTests(unittest.TestCase):
    def test_model_client_makes_exactly_one_botocore_call(self):
        from agent.models import _BOTO
        self.assertEqual((_BOTO.retries["total_max_attempts"], _BOTO.read_timeout, _BOTO.connect_timeout), (1, 60, 10))


class PlannerUsesItTests(unittest.TestCase):
    def test_classify_retries_throttling_then_returns_the_plan(self):
        good = TurnPlan(scope="maya", intent="answer", requires_tools=True, checklist=False, employee_name="", system="", justification="")
        calls = {"n": 0}

        class Model:
            def with_structured_output(self, schema):
                return self

            def invoke(self, prompt):
                calls["n"] += 1
                if calls["n"] == 1:
                    raise client_error("ThrottlingException")
                return good

        with mock.patch("tenacity.nap.time.sleep"):  # no real waiting in the test
            self.assertEqual(classify(Model(), "hi", [], [], "UG_IT").intent, "answer")
        self.assertEqual(calls["n"], 2)


if __name__ == "__main__":
    unittest.main()
