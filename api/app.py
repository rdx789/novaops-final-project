"""The HTTP adapter over the agent: validate, bound the concurrency and the wait, map outcomes to status codes.

    POST /turn               one message on one conversation (Maya or Webex: the agent picks the scope)
    POST /handoffs/deliver   Maya's typed handoff, delivered to the Webex side (IT staff only); it then waits for approval
    POST /approvals/resume   the approver's decision on a waiting request (arrives after the turn that proposed it)
    GET  /health             is this process alive? Cheap, no dependency, no model call.
    GET  /ready              can it serve right now? Asks MCP (and the gateway, if used) on EVERY call, so it can go red again.

Status codes say whether retrying is safe:
    200  completed, blocked, needs_human   a real answer (blocked is a correct answer, not an error)
    202  pending                           accepted; a human decision is still outstanding
    403  unknown caller, or not IT staff   will not change by retrying
    409  no request is waiting             a resume that does not match the conversation's state
    422  the body broke the contract       never reached the agent
    503  failed / no free slot / dependency down   retry later (Retry-After); a failed turn changed nothing
    504  the turn outran its time limit    it may still finish: check the conversation before resending
"""
import asyncio
import os
import uuid
from contextlib import asynccontextmanager

import httpx
from fastapi import FastAPI, Header, HTTPException, Response
from fastapi.responses import JSONResponse

from agent.app import _root_cause
from api.runtime import AgentRuntime, NotITStaff, NothingPending, UnknownCaller
from api.schemas import ApprovalRequest, Health, HandoffRequest, Ready, TurnRequest, TurnResponse

# Turns running at once in this process. More wait for a slot, up to the request timeout.
MAX_CONCURRENCY = int(os.environ.get("MAX_CONCURRENCY", "2"))
# One clock for the wait for a slot and another for the turn itself: a queue wait ends as 503 (nothing ran), a slow
# turn as 504 (it may still finish). 120 s covers the longest golden turn with room; a real hang should not hold a socket.
REQUEST_TIMEOUT = float(os.environ.get("REQUEST_TIMEOUT_SECONDS", "120"))
RETRY_AFTER = "5"
PROBE_TIMEOUT = 3.0

STATUS_CODE = {"completed": 200, "blocked": 200, "needs_human": 200, "pending": 202, "failed": 503}


def _mcp_health_url() -> str:
    url = os.environ.get("MCP_SERVER_URL", "http://127.0.0.1:9876/mcp")
    return url.removesuffix("/mcp") + "/health"


def _gateway_url() -> str | None:
    if os.environ.get("MODEL_BACKEND", "bedrock").strip().lower() != "gateway":
        return None
    return os.environ.get("LITELLM_BASE_URL", "").rstrip("/") + "/health/liveliness"


def _flush_traces() -> None:
    """Langfuse exports in batches; a container that stops without flushing loses the last ones."""
    from agent.app import tracing_on
    if tracing_on():
        from langfuse import get_client
        get_client().flush()


def create_app(runtime: AgentRuntime | None = None) -> FastAPI:
    runtime = runtime or AgentRuntime()
    slots = asyncio.Semaphore(MAX_CONCURRENCY)

    @asynccontextmanager
    async def lifespan(_app):
        yield
        await asyncio.to_thread(_flush_traces)

    api = FastAPI(title="NovaOps agent API", lifespan=lifespan)

    async def run_bounded(work, *args) -> dict:
        """Run blocking agent code in a thread, inside a slot, under the two clocks."""
        try:
            await asyncio.wait_for(slots.acquire(), REQUEST_TIMEOUT)
        except asyncio.TimeoutError:
            raise HTTPException(503, "No free slot before the timeout; nothing ran. Retry shortly.",
                                headers={"Retry-After": RETRY_AFTER})
        task = asyncio.ensure_future(asyncio.to_thread(work, *args))
        # The slot is freed when the thread really ends, not when we give up waiting: a timed-out turn still runs.
        task.add_done_callback(lambda _t: slots.release())
        try:
            return await asyncio.wait_for(asyncio.shield(task), REQUEST_TIMEOUT)
        except asyncio.TimeoutError:
            raise HTTPException(504, "The turn timed out and may still complete; check the conversation before resending.")
        except UnknownCaller:
            raise HTTPException(403, "Unknown caller.")
        except NotITStaff:
            raise HTTPException(403, "Only IT staff may deliver a handoff to the Webex workflow.")
        except NothingPending:
            raise HTTPException(409, "No request is waiting for approval on this conversation.")
        except Exception as exc:  # directory/MCP unreachable before the agent ran; the agent itself never raises
            exc = _root_cause(exc)  # the MCP transport wraps a network error in an ExceptionGroup
            raise HTTPException(503, f"A dependency failed ({type(exc).__name__}): {str(exc)[:200]}. Retry shortly.",
                                headers={"Retry-After": RETRY_AFTER})

    def respond(result: dict, request_id: str) -> JSONResponse:
        code = STATUS_CODE[result["status"]]
        headers = {"X-Request-Id": request_id}
        if code == 503:
            headers["Retry-After"] = RETRY_AFTER
        return JSONResponse(TurnResponse(**result).model_dump(), status_code=code, headers=headers)

    @api.get("/health", response_model=Health)
    async def health() -> Health:
        return Health(status="ok")

    @api.get("/ready", response_model=Ready)
    async def ready() -> Ready:
        async with httpx.AsyncClient(timeout=PROBE_TIMEOUT) as client:
            for name, url in (("MCP", _mcp_health_url()), ("gateway", _gateway_url())):
                if url is None:
                    continue
                try:
                    (await client.get(url)).raise_for_status()
                except httpx.HTTPError as exc:
                    raise HTTPException(503, f"{name} not ready ({type(exc).__name__} at {url}).")
        return Ready(status="ready", mcp="ok", gateway="ok" if _gateway_url() else "not used")

    @api.post("/turn", response_model=TurnResponse)
    async def turn(body: TurnRequest, response: Response, x_request_id: str | None = Header(default=None, max_length=64)):
        request_id = x_request_id or uuid.uuid4().hex
        result = await run_bounded(runtime.turn, body.caller_id, body.thread_id, body.message, request_id)
        return respond(result, request_id)

    @api.post("/handoffs/deliver", response_model=TurnResponse)
    async def deliver(body: HandoffRequest, x_request_id: str | None = Header(default=None, max_length=64)):
        request_id = x_request_id or uuid.uuid4().hex
        result = await run_bounded(runtime.deliver, body.caller_id, body.handoff.model_dump())
        return respond(result, request_id)

    @api.post("/approvals/resume", response_model=TurnResponse)
    async def resume(body: ApprovalRequest, x_request_id: str | None = Header(default=None, max_length=64)):
        request_id = x_request_id or uuid.uuid4().hex
        thread = body.thread_id or f"handoff:{body.handoff_key}"  # the thread consume_handoff names after the key
        result = await run_bounded(runtime.approve, body.caller_id, thread, body.approver_id, body.approved)
        return respond(result, request_id)

    return api


app = create_app()
