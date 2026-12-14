"""MODEL_BACKEND=gateway, offline: the model seams talk to a fake OpenAI-style client, never to AWS."""
import os
import sys
import unittest
from types import SimpleNamespace as NS
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import openai  # noqa: E402
import httpx  # noqa: E402

import forced_tool  # noqa: E402
from agent import models  # noqa: E402

ENV = {"MODEL_BACKEND": "gateway", "LITELLM_BASE_URL": "http://gateway:4000", "LITELLM_MODEL": "novaops-approved",
       "LITELLM_MASTER_KEY": "sk-test", "AWS_ACCESS_KEY_ID": "", "AWS_SECRET_ACCESS_KEY": ""}
SCHEMA = {"type": "object", "properties": {"x": {"type": "string"}}}


def reply(arguments='{"x": "1"}', name="submit", finish="tool_calls"):
    call = NS(function=NS(name=name, arguments=arguments))
    return NS(choices=[NS(finish_reason=finish, message=NS(tool_calls=[call] if arguments is not None else None))])


class FakeOpenAI:
    """Stands in for openai.OpenAI; `script` is a list of replies or exceptions, consumed in order."""
    script: list = []
    seen: list = []

    def __init__(self, **kw):
        FakeOpenAI.seen.append(("init", kw))
        self.chat = NS(completions=NS(create=self.create))

    def create(self, **kw):
        FakeOpenAI.seen.append(("create", kw))
        item = FakeOpenAI.script.pop(0)
        if isinstance(item, Exception):
            raise item
        return item


def call():
    return forced_tool.forced_tool_call("sys", "text", "submit", "desc", SCHEMA)


class ForcedToolViaGateway(unittest.TestCase):
    def setUp(self):
        FakeOpenAI.script, FakeOpenAI.seen = [], []
        for p in (mock.patch.dict(os.environ, ENV), mock.patch("openai.OpenAI", FakeOpenAI),
                  mock.patch.object(forced_tool.time, "sleep"), mock.patch.object(forced_tool, "boto3") ):
            p.start()
            self.addCleanup(p.stop)

    def test_the_request_names_the_alias_forces_the_tool_and_never_touches_boto3(self):
        FakeOpenAI.script = [reply()]
        self.assertEqual(call(), {"x": "1"})
        init = FakeOpenAI.seen[0][1]
        self.assertEqual((init["base_url"], init["api_key"], init["max_retries"]), ("http://gateway:4000/v1", "sk-test", 0))
        sent = FakeOpenAI.seen[1][1]
        self.assertEqual(sent["model"], "novaops-approved")
        self.assertEqual(sent["tool_choice"], {"type": "function", "function": {"name": "submit"}})
        self.assertEqual(sent["temperature"], 0)
        forced_tool.boto3.client.assert_not_called()

    def test_an_empty_or_unparseable_reply_is_retried_then_fails_loudly(self):
        FakeOpenAI.script = [reply(arguments=None, finish="stop"), reply(arguments="{oops", finish="length"), reply()]
        self.assertEqual(call(), {"x": "1"})
        FakeOpenAI.script = [reply(arguments=None)] * 3
        with self.assertRaises(forced_tool.ForcedToolError) as ctx:
            call()
        self.assertIn("3 attempts", str(ctx.exception))

    def test_transient_gateway_errors_are_retried_permanent_ones_are_not(self):
        req = httpx.Request("POST", "http://gateway:4000/v1/chat/completions")
        busy = openai.APIStatusError("busy", response=httpx.Response(429, request=req), body=None)
        FakeOpenAI.script = [openai.APIConnectionError(request=req), busy, reply()]
        self.assertEqual(call(), {"x": "1"})
        denied = openai.APIStatusError("bad key", response=httpx.Response(401, request=req), body=None)
        FakeOpenAI.script = [denied, reply()]
        with self.assertRaises(forced_tool.ForcedToolError) as ctx:
            call()
        self.assertIn("LITELLM_MASTER_KEY", str(ctx.exception))
        self.assertEqual(len(FakeOpenAI.script), 1)  # the second reply was never consumed

    def test_missing_gateway_settings_fail_with_the_variable_name(self):
        with mock.patch.dict(os.environ, {"LITELLM_MASTER_KEY": ""}):
            with self.assertRaises(forced_tool.ForcedToolError) as ctx:
                call()
        self.assertIn("LITELLM_MASTER_KEY", str(ctx.exception))


class AgentModelViaGateway(unittest.TestCase):
    def test_get_model_returns_the_gateway_client_without_aws_settings(self):
        env = {**ENV}
        with mock.patch.dict(os.environ, env):
            for k in ("AWS_REGION", "BEDROCK_MODEL_ID"):
                os.environ.pop(k, None)
            model = models.get_model()
        self.assertEqual(type(model).__name__, "ChatOpenAI")
        self.assertEqual(model.model_name, "novaops-approved")
        self.assertEqual(model.max_retries, 0)

    def test_the_default_backend_is_still_bedrock(self):
        with mock.patch.dict(os.environ, {"MODEL_BACKEND": "bedrock", "AWS_REGION": "us-east-1", "BEDROCK_MODEL_ID": "m"}):
            self.assertEqual(type(models.get_model()).__name__, "ChatBedrockConverse")

    def test_a_connection_failure_to_the_gateway_is_transient(self):
        req = httpx.Request("POST", "http://gateway:4000")
        self.assertTrue(models.should_retry(openai.APIConnectionError(request=req)))
        self.assertFalse(models.should_retry(ValueError("x")))


if __name__ == "__main__":
    unittest.main()
