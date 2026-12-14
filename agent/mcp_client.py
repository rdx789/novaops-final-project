"""Sync helpers for the application's own calls to the MCP server.

One connection per call, and the X-Caller-Id header carries the identity the server
trusts (the model never supplies it). These helpers are for application code: the
manager lookup, employee resolution, approval recording and the write. The model's
read tools come from `load_tools` filtered by the graph's loadout.

Sync wrappers run `asyncio.run`, so call them from a plain thread: graph nodes under
`invoke` or `ainvoke`, scripts, tests. Not from inside a running event loop.
"""

import asyncio
import json
import os
from datetime import timedelta

import httpx
from langchain_mcp_adapters.client import MultiServerMCPClient
from mcp import ClientSession
from mcp.client.streamable_http import streamablehttp_client
from tenacity import retry, retry_if_exception, stop_after_attempt, wait_exponential_jitter

MCP_SERVER_URL = os.environ.get("MCP_SERVER_URL", "http://127.0.0.1:9876/mcp")
# A hung server must fail the run, not stall it.
TIMEOUT = timedelta(seconds=30)

TRANSIENT = (httpx.TransportError, httpx.TimeoutException, ConnectionError, TimeoutError, OSError)


class ToolError(RuntimeError):
    """The server ran the tool and refused or failed it. Never retried: it would fail again."""


def _transient(exc: BaseException) -> bool:
    """Network-level failure, possibly wrapped in an ExceptionGroup by the MCP transport."""
    if isinstance(exc, BaseExceptionGroup):
        return any(_transient(inner) for inner in exc.exceptions)
    return isinstance(exc, TRANSIENT)


# Every call here is safe to repeat: reads, approval recording (idempotent by key) and the
# write (single-use approval returns the same request). So transient failures get three
# attempts with jittered backoff; ToolError and other refusals fail at once.
_retry_transient = retry(retry=retry_if_exception(_transient), stop=stop_after_attempt(3),
                         wait=wait_exponential_jitter(initial=0.5, max=4), reraise=True)


async def load_tools(caller_id: str) -> list:
    client = MultiServerMCPClient({"novaops": {
        "url": MCP_SERVER_URL,
        "transport": "streamable_http",
        "headers": {"X-Caller-Id": caller_id},
        "timeout": TIMEOUT,
    }})
    return await client.get_tools()


async def _call(caller_id: str, tool_name: str, arguments: dict) -> list[str]:
    """One tool call on a direct MCP session (no need to build every LangChain tool first).
    The server's own isError flag decides failure, not the wording of the text."""
    async with streamablehttp_client(MCP_SERVER_URL, headers={"X-Caller-Id": caller_id}, timeout=TIMEOUT) as (read, write, _):
        async with ClientSession(read, write) as session:
            await session.initialize()
            result = await session.call_tool(tool_name, arguments)
    texts = [block.text for block in result.content if getattr(block, "type", "") == "text"]
    if result.isError:
        message = texts[0] if texts else "no detail"
        if "Unknown tool" in message:
            message = f"The MCP server has no {tool_name} tool; restart server/server.py from this project."
        raise ToolError(message.removeprefix(f"Error executing tool {tool_name}:").strip())
    return texts


@_retry_transient
def _run(caller_id: str, tool_name: str, arguments: dict) -> list[str]:
    try:
        return asyncio.run(_call(caller_id, tool_name, arguments))
    except ToolError:
        raise
    except Exception as exc:
        if _transient(exc):
            raise
        raise RuntimeError(f"Calling {tool_name} on {MCP_SERVER_URL} failed ({type(exc).__name__}: {str(exc)[:200]}). "
                           "Check that server/server.py is running.") from exc


def _items(texts: list[str]) -> list[dict]:
    return [json.loads(text) for text in texts if text.strip()]


def caller_group(caller_id: str) -> str:
    """The caller's user group from the directory (server side), never from a request body. An unknown caller
    raises ToolError("Unknown caller.")."""
    return _run(caller_id, "caller_group", {})[0].strip()


def lookup_manager(caller_id: str) -> bool:
    """The server-side manager rule. A failure stops the run; it never guesses 'not a manager'."""
    return _run(caller_id, "caller_is_manager", {})[0].strip().lower() == "true"


def lookup_employee(caller_id: str, query: str) -> list[dict]:
    """get_employee as the caller. Returns every match, so a shared first name shows up as 2+."""
    return _items(_run(caller_id, "get_employee", {"query": query}))


def record_approval(approver_id: str, intent: dict, approved: bool = True) -> dict:
    """The approval handler's call, on the approver's own connection. Keyed on the handoff's
    idempotency key, so recording twice (a retry after a crash) returns the first approval."""
    return _items(_run(approver_id, "record_approval", {
        "employee_id": intent["employee_id"], "software": intent["system"],
        "access_level": intent["access_level"], "approved": approved,
        "idempotency_key": intent["idempotency_key"]}))[0]


def file_access_request(caller_id: str, **arguments) -> dict:
    """The one write. `approval_id` makes it idempotent, which is what makes the retry safe."""
    return _items(_run(caller_id, "create_access_request", arguments))[0]


def call(caller_id: str, tool_name: str, arguments: dict) -> list[str]:
    """Any read tool as the caller. Used by the graph's tool loop; returns the result texts and
    raises ToolError when the server refuses."""
    return _run(caller_id, tool_name, arguments)
