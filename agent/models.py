"""The one provider seam (Bedrock)."""

import os
from pathlib import Path

from botocore.config import Config
from botocore.exceptions import ClientError, ConnectionClosedError, ConnectionError as BotoConnectionError, ReadTimeoutError
from dotenv import load_dotenv
from langchain_aws import ChatBedrockConverse
from tenacity import retry, retry_if_exception, stop_after_attempt, wait_exponential

load_dotenv(Path(__file__).resolve().parent.parent / ".env")



def _require_env(name: str) -> str:
    value = os.environ.get(name)
    if not value:
        raise RuntimeError(f"Missing required environment variable {name!r}; set it in final-project/.env.")
    return value

# total_max_attempts=1: botocore makes exactly one call per attempt (its max_attempts would count retries,
# so 1 would mean two calls). Tenacity (below) owns every retry, so the worst case is 6 calls, not 12.
# 60 s read timeout: a planner answer is short, a hung call should fail the attempt, not stall the run.
_BOTO = Config(connect_timeout=10, read_timeout=60, retries={"mode": "standard", "total_max_attempts": 1})

TRANSIENT_CODES = {"ThrottlingException", "ServiceUnavailableException", "InternalServerException", "ModelTimeoutException"}


def should_retry(exc: BaseException) -> bool:
    """Throttling and server-side errors, plus timeouts and dropped connections. Never auth,
    validation or access errors: those would fail the same way again."""
    if isinstance(exc, ClientError):
        return exc.response.get("Error", {}).get("Code", "") in TRANSIENT_CODES
    try:  # gateway backend: the request never reached the gateway, so nobody has retried yet
        from openai import APIConnectionError
        if isinstance(exc, APIConnectionError):  # APITimeoutError is a subclass
            return True
    except ImportError:
        pass
    return isinstance(exc, (BotoConnectionError, ReadTimeoutError, ConnectionClosedError))


# Up to 6 attempts with 4-45 s exponential waits (worst case about 100 s of waiting): rides out a
# throttling burst. A model call has no side effects, so repeating it is safe.
bedrock_retry = retry(retry=retry_if_exception(should_retry), stop=stop_after_attempt(6),
                      wait=wait_exponential(multiplier=4, min=4, max=45), reraise=True)


def get_model(**kwargs):
    """Read the settings at call time, so a missing one fails with a clear message, not at import.

    MODEL_BACKEND=gateway sends every call to the LiteLLM gateway instead, so this process needs no AWS
    model credentials: only the gateway holds them. max_retries=0 because the gateway owns the retry
    budget (num_retries in gateway-config.yaml); SDK retries on top would multiply it."""
    if os.environ.get("MODEL_BACKEND", "bedrock").strip().lower() == "gateway":
        from langchain_openai import ChatOpenAI  # imported here so a Bedrock-only install does not need it
        base = _require_env("LITELLM_BASE_URL").rstrip("/")
        return ChatOpenAI(model=_require_env("LITELLM_MODEL"), base_url=f"{base}/v1",
                          api_key=_require_env("LITELLM_MASTER_KEY"), temperature=0, max_retries=0,
                          timeout=90, **kwargs)
    return ChatBedrockConverse(model=_require_env("BEDROCK_MODEL_ID"), region_name=_require_env("AWS_REGION"),
                               temperature=0, config=_BOTO, **kwargs)


def structured(model, schema, prompt, attempts: int = 3):
    """One structured-output call, tried again if the model returns nothing usable (Bedrock sometimes
    ends a long structured reply with stopReason malformed_tool_use and no content: about 1 call in 4).
    Throttling, server errors and timeouts are retried by `bedrock_retry`."""
    invoke = bedrock_retry(model.with_structured_output(schema).invoke)
    last = None
    for _ in range(attempts):
        try:
            result = invoke(prompt)
        except ValueError as exc:  # malformed structured output (pydantic errors are ValueErrors)
            last = exc
            continue
        if isinstance(result, schema):
            return result
        last = ValueError("model returned no structured result")
    raise ValueError(f"Structured call failed after {attempts} attempts: {last}")
