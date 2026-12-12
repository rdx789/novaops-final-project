import sys
import unittest
from pathlib import Path
from unittest import mock

from botocore.exceptions import ClientError
from tenacity import wait_none

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "server"))

import rag  # noqa: E402


def error(code):
    return ClientError({"Error": {"Code": code, "Message": "x"}}, "InvokeModel")


class Body:
    def read(self):
        return b'{"embedding": [0.1, 0.2]}'


class EmbedRetryTests(unittest.TestCase):
    def embed(self, failures):
        calls = {"n": 0}

        def invoke_model(**kwargs):
            calls["n"] += 1
            if calls["n"] <= len(failures):
                raise failures[calls["n"] - 1]
            return {"body": Body()}

        patcher = mock.patch.object(rag, "_bedrock", mock.Mock(invoke_model=invoke_model))
        patcher.start()
        self.addCleanup(patcher.stop)  # the fake stays active while the test calls the function
        return rag.embed_text.retry_with(wait=wait_none()), calls

    def test_recovers_from_throttling(self):
        embed, calls = self.embed([error("ThrottlingException")] * 2)
        self.assertEqual(embed("hello"), [0.1, 0.2])
        self.assertEqual(calls["n"], 3)

    def test_gives_up_after_six_attempts(self):
        embed, calls = self.embed([error("ThrottlingException")] * 9)
        with self.assertRaises(ClientError):
            embed("hello")
        self.assertEqual(calls["n"], 6)

    def test_access_error_fails_at_once(self):
        embed, calls = self.embed([error("AccessDeniedException")])
        with self.assertRaises(ClientError):
            embed("hello")
        self.assertEqual(calls["n"], 1)

    def test_client_makes_exactly_one_botocore_call_and_has_timeouts(self):
        config = rag._bedrock.meta.config
        self.assertEqual((config.retries["total_max_attempts"], config.read_timeout), (1, 30))


if __name__ == "__main__":
    unittest.main()
