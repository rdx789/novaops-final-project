"""One raw Bedrock `converse` call with a forced tool, shared by the standalone workflows (Vendor, Renewal).
No agent, no framework. Swap the provider here.
MODEL_BACKEND=gateway sends the same forced-tool request to the LiteLLM gateway instead of Bedrock.

The model's reply is returned as the tool's input dict; callers validate it. The call has no side effects, so a
transport failure (throttling, timeout, dropped connection) or an empty reply with no tool call is repeated; auth,
validation and access errors fail at once."""
import json
import os
import random
import time

import boto3
from botocore.config import Config
from botocore.exceptions import ClientError, ConnectionClosedError, ConnectionError as BotoConnectionError, ReadTimeoutError
from dotenv import find_dotenv, load_dotenv

load_dotenv(find_dotenv())

# 3 attempts, 2-20 s jittered exponential waits: rides out a throttling burst without a long stall.
ATTEMPTS = 3
TRANSIENT_CODES = {"ThrottlingException", "ServiceUnavailableException", "InternalServerException", "ModelTimeoutException"}
# 10 s connect, 90 s read: a forced tool call that writes a short record is quick; a hung call should fail the attempt.
_BOTO = Config(connect_timeout=10, read_timeout=90, retries={"mode": "standard", "total_max_attempts": 1})


class ForcedToolError(RuntimeError):
    """The call failed; the message says what was called, why, and what to check."""


def _env(name: str) -> str:
    value = os.environ.get(name)
    if not value:
        raise ForcedToolError(f"Missing environment variable {name!r}; set it in final-project/.env.")
    return value


def _gateway() -> bool:
    """MODEL_BACKEND=gateway: call the LiteLLM gateway (OpenAI-style) so this process holds no AWS credentials."""
    return os.environ.get("MODEL_BACKEND", "bedrock").strip().lower() == "gateway"


def _transient(exc: BaseException) -> bool:
    if _gateway():
        from openai import APIConnectionError, APIStatusError  # APITimeoutError is an APIConnectionError
        if isinstance(exc, APIConnectionError):
            return True
        return isinstance(exc, APIStatusError) and (exc.status_code == 429 or exc.status_code >= 500)
    if isinstance(exc, ClientError):
        return exc.response.get("Error", {}).get("Code", "") in TRANSIENT_CODES
    return isinstance(exc, (BotoConnectionError, ReadTimeoutError, ConnectionClosedError))


def _bedrock_sender(system, user_text, tool_name, description, input_schema, max_tokens):
    client = boto3.client("bedrock-runtime", region_name=_env("AWS_REGION"), config=_BOTO)
    request = {"modelId": _env("BEDROCK_MODEL_ID"),
               "system": [{"text": system}],
               "messages": [{"role": "user", "content": [{"text": user_text}]}],
               "toolConfig": {"tools": [{"toolSpec": {"name": tool_name, "description": description,
                                                      "inputSchema": {"json": input_schema}}}],
                              "toolChoice": {"tool": {"name": tool_name}}},
               "inferenceConfig": {"temperature": 0, "maxTokens": max_tokens}}

    def send():
        reply = client.converse(**request)
        for block in reply["output"]["message"]["content"]:
            if "toolUse" in block and block["toolUse"]["name"] == tool_name:
                return block["toolUse"]["input"], None
        return None, reply.get("stopReason")
    return send


def _gateway_sender(system, user_text, tool_name, description, input_schema, max_tokens):
    from openai import OpenAI
    # max_retries=0: the gateway owns the retry budget and the loop below owns the rest; SDK retries would multiply them.
    client = OpenAI(base_url=f"{_env('LITELLM_BASE_URL').rstrip('/')}/v1", api_key=_env("LITELLM_MASTER_KEY"),
                    timeout=_BOTO.read_timeout, max_retries=0)
    request = {"model": _env("LITELLM_MODEL"), "temperature": 0, "max_tokens": max_tokens,
               "messages": [{"role": "system", "content": system}, {"role": "user", "content": user_text}],
               "tools": [{"type": "function", "function": {"name": tool_name, "description": description,
                                                           "parameters": input_schema}}],
               "tool_choice": {"type": "function", "function": {"name": tool_name}}}

    def send():
        choice = client.chat.completions.create(**request).choices[0]
        for call in choice.message.tool_calls or []:
            if call.function.name == tool_name:
                try:
                    return json.loads(call.function.arguments), None
                except ValueError:  # truncated or malformed arguments count as "no usable call": the loop retries
                    return None, f"{choice.finish_reason}, unparseable arguments"
        return None, choice.finish_reason
    return send


def forced_tool_call(system: str, user_text: str, tool_name: str, description: str, input_schema: dict, max_tokens: int = 3000) -> dict:
    """Ask the model to answer only by calling `tool_name`; returns that call's input."""
    send = _gateway_sender(system, user_text, tool_name, description, input_schema, max_tokens) if _gateway() \
        else _bedrock_sender(system, user_text, tool_name, description, input_schema, max_tokens)
    last = f"the model returned no {tool_name} call"
    for attempt in range(1, ATTEMPTS + 1):
        try:
            call, stop = send()
            if call is not None:
                return call
            last = f"the model returned no {tool_name} call (stopReason {stop})"
        except Exception as exc:
            if not _transient(exc):
                hint = ("Check the gateway is up and LITELLM_BASE_URL, LITELLM_MODEL and LITELLM_MASTER_KEY are right."
                        if _gateway() else "Check the AWS keys, region and BEDROCK_MODEL_ID in .env.")
                raise ForcedToolError(f"Model call failed ({type(exc).__name__}: {str(exc)[:200]}). {hint}") from exc
            last = f"{type(exc).__name__}: {str(exc)[:200]}"
        if attempt < ATTEMPTS:
            time.sleep(min(20, 2 * 2 ** attempt) * random.uniform(0.5, 1.0))
    raise ForcedToolError(f"The model gave no usable reply after {ATTEMPTS} attempts ({last}). Check the service and try again.")
