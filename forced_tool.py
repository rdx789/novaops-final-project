"""One raw Bedrock `converse` call with a forced tool, shared by the standalone workflows (Vendor, Renewal).
No agent, no framework. Swap the provider here.

The model's reply is returned as the tool's input dict; callers validate it. The call has no side effects, so a
transport failure (throttling, timeout, dropped connection) or an empty reply with no tool call is repeated; auth,
validation and access errors fail at once."""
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


def _transient(exc: BaseException) -> bool:
    if isinstance(exc, ClientError):
        return exc.response.get("Error", {}).get("Code", "") in TRANSIENT_CODES
    return isinstance(exc, (BotoConnectionError, ReadTimeoutError, ConnectionClosedError))


def forced_tool_call(system: str, user_text: str, tool_name: str, description: str, input_schema: dict, max_tokens: int = 3000) -> dict:
    """Ask the model to answer only by calling `tool_name`; returns that call's input."""
    client = boto3.client("bedrock-runtime", region_name=_env("AWS_REGION"), config=_BOTO)
    request = {"modelId": _env("BEDROCK_MODEL_ID"),
               "system": [{"text": system}],
               "messages": [{"role": "user", "content": [{"text": user_text}]}],
               "toolConfig": {"tools": [{"toolSpec": {"name": tool_name, "description": description,
                                                      "inputSchema": {"json": input_schema}}}],
                              "toolChoice": {"tool": {"name": tool_name}}},
               "inferenceConfig": {"temperature": 0, "maxTokens": max_tokens}}
    last = f"the model returned no {tool_name} call"
    for attempt in range(1, ATTEMPTS + 1):
        try:
            reply = client.converse(**request)
            for block in reply["output"]["message"]["content"]:
                if "toolUse" in block and block["toolUse"]["name"] == tool_name:
                    return block["toolUse"]["input"]
            last = f"the model returned no {tool_name} call (stopReason {reply.get('stopReason')})"
        except Exception as exc:
            if not _transient(exc):
                raise ForcedToolError(f"Bedrock converse failed ({type(exc).__name__}: {str(exc)[:200]}). "
                                      "Check the AWS keys, region and BEDROCK_MODEL_ID in .env.") from exc
            last = f"{type(exc).__name__}: {str(exc)[:200]}"
        if attempt < ATTEMPTS:
            time.sleep(min(20, 2 * 2 ** attempt) * random.uniform(0.5, 1.0))
    raise ForcedToolError(f"Bedrock gave no usable reply after {ATTEMPTS} attempts ({last}). Check the service and try again.")
