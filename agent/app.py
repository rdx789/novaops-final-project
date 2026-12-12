"""Application entry points. A CLI or web chat must call these same functions, never a second path.

run_turn            - one user message on a thread; refuses to start while an approval is pending.
resume_with_approval - the approver's decision; records it on the server, then resumes the graph.
Both attach caller, group, scope, status and request id to the Langfuse trace.
"""

import asyncio
import os
import sqlite3
import threading
import uuid

from langchain_core.messages import HumanMessage
from langgraph.checkpoint.sqlite import SqliteSaver
from langgraph.types import Command

from agent import mcp_client
from agent.graph import access_decision, build_graph, pending_answer, run_config
from agent.usage import UsageMeter


def _read_tools(caller_id: str) -> list:
    """The model's tools as this caller: one listing per turn, on the caller's own connection."""
    return asyncio.run(mcp_client.load_tools(caller_id))


def build_app_graph(checkpoint_path: str, model=None):
    """The production graph: SQLite checkpoints (survive a restart), the real MCP write and lookups."""
    if model is None:
        from agent.models import get_model
        model = get_model()
    saver = SqliteSaver(sqlite3.connect(checkpoint_path, check_same_thread=False))
    return build_graph({"create_access_request": mcp_client.file_access_request},
                       lookup_manager=mcp_client.lookup_manager, lookup_employee=mcp_client.lookup_employee,
                       checkpointer=saver, model=model, read_tools=_read_tools,
                       call_tool=lambda caller, name, args: mcp_client.call(caller, name, args))

# Langfuse's default 5 s export timeout lost a span batch in a 21-turn run (1 of 21 traces missing); 30 s gives
# a slow batch room. An explicit LANGFUSE_TIMEOUT still wins.
os.environ.setdefault("LANGFUSE_TIMEOUT", "30")


def _blank(status: str, answer: str, **extra) -> dict:
    """Every result has the same keys, whatever path produced it."""
    return {"status": status, "answer": answer, "scope": "", "request_id": "", "pending_approval": None,
            "handoff": None, "decision": None, "checklist": None, "tools_used": [], **extra}


def _pending(graph, config) -> bool:
    return "approval_gate" in (graph.get_state(config).next or ())


def _result(graph, config) -> dict:
    values = graph.get_state(config).values
    paused = _pending(graph, config)
    answer, decision = values.get("answer", ""), values.get("decision")
    if paused and values.get("handoff") and not answer:  # compose has not run yet: describe the waiting request
        answer = pending_answer(values)
        decision = decision or access_decision(values)
    return {"status": values.get("status", ""), "answer": answer,
            "scope": values.get("scope", ""), "request_id": values.get("request_id", ""),
            "pending_approval": values.get("handoff") if paused else None,
            "handoff": values.get("handoff"), "decision": decision, "checklist": values.get("checklist"),
            "tools_used": [t["name"] for t in values.get("tools_used", [])]}


def tracing_on() -> bool:
    """Keys present and not switched off. NOVAOPS_LANGFUSE=off keeps development runs out of Langfuse: the free
    plan allows 50K units a month and every traced turn spends some, so only the submission run should reach it."""
    keys = os.environ.get("LANGFUSE_PUBLIC_KEY") and os.environ.get("LANGFUSE_SECRET_KEY")
    return bool(keys) and os.environ.get("NOVAOPS_LANGFUSE", "on").strip().lower() not in ("off", "0", "false", "no")


def run_tags() -> list[str]:
    """NOVAOPS_RUN_TAG labels every trace of a run (e.g. `submission`, `golden`), so one run can be found, and
    listed in SUBMISSION.md, among the others. Langfuse tags are short strings, so only the first one is kept."""
    tag = os.environ.get("NOVAOPS_RUN_TAG", "").strip()
    return [tag[:40]] if tag else []


MAX_TRACE_EVIDENCE = 12     # evidence rows put on the span; each row is already capped at MAX_TEXT chars
MAX_TRACE_TOOLS = 1000      # characters of tool_sequence; span metadata is stored whole, this only guards a runaway loop


def trace_payload(values: dict) -> dict:
    """What the judges read, on the span: the evidence the model saw and the rules still binding.
    Judges are mapped to `input`, `output`, `metadata.evidence` and `metadata.state` (Langfuse evaluators)."""
    evidence = [{"id": e.get("id"), "ref": e.get("ref"), "text": e.get("text", "")}
                for e in (values.get("evidence") or [])[:MAX_TRACE_EVIDENCE]]
    return {"evidence": evidence,
            "state": {"constraints": values.get("constraints") or [],
                      "closed_topics": values.get("closed_topics") or [], "scope": values.get("scope", "")}}


def routing_metadata(values: dict, result: dict, name: str) -> dict:
    """What the judge rules filter on, so each judge runs only where it can say something true.
    Faithfulness needs evidence to check claims against; the overstatement judge needs a write or a pending
    request to compare the answer with. Values are strings: Langfuse filters metadata as text.
    (`request_id` is a per-turn correlation id, not a filed request, so it is not used here: the filed request is `released`.)"""
    released = values.get("released") or {}
    wrote = name != "turn" or bool(result["handoff"] or released or result["status"] == "pending")
    return {"used_evidence": "true" if values.get("evidence") else "false", "write_context": "true" if wrote else "false",
            "trail": {"tools": result["tools_used"], "status": result["status"],
                      "filed_request_id": released.get("request_id") or "",
                      "waiting_for_approval": bool(result["pending_approval"]), "handoff": result["handoff"],
                      "decision": result["decision"]}}


_BUSY: set[str] = set()
_BUSY_LOCK = threading.Lock()


def _traced(config: dict, caller_id: str, group: str, thread: str, name: str, run, describe,
            request: str = "", state=None, extra: dict | None = None) -> dict:
    """Run inside one Langfuse span so the turn is one readable trace; skip quietly without keys or when switched off.
    `describe()` builds the result inside the span, so scope, status and request id land on it.
    `request` becomes the span input; `state()` returns the graph values for the evidence and standing rules;
    `extra` (e.g. eval scenario and turn) is added to the span metadata. The traced result carries `trace_id`, so a caller can score it.
    Two turns of one conversation never run at once: the second is refused, not interleaved with the first."""
    key = config["configurable"]["thread_id"]
    with _BUSY_LOCK:
        if key in _BUSY:
            return _blank("failed", "Another message on this conversation is still being processed. Send this one again once the reply arrives.")
        _BUSY.add(key)
    try:
        return _run_traced(config, caller_id, group, thread, name, run, describe, request, state, extra)
    finally:
        with _BUSY_LOCK:
            _BUSY.discard(key)


def _run_traced(config, caller_id, group, thread, name, run, describe, request, state, extra) -> dict:
    meter = UsageMeter()  # exact token counts for this turn, with tracing on or off
    if not tracing_on():
        run({**config, "callbacks": [meter]})
        result = describe()
        result["usage"] = meter.totals()
        return result
    from langfuse import get_client, propagate_attributes
    from langfuse.langchain import CallbackHandler
    with get_client().start_as_current_observation(name=name, as_type="span") as span:
        with propagate_attributes(user_id=caller_id, session_id=f"{caller_id}:{thread}", tags=[group, name, *run_tags()],
                                  metadata={"caller_group": group}):
            run({**config, "callbacks": [meter, CallbackHandler()]})
        result = describe()
        result["usage"] = meter.totals()
        try:
            values = state() if state else {}
            payload = {**trace_payload(values), **routing_metadata(values, result, name)}
        except Exception:  # a checkpoint that cannot be read must not lose the trace of the turn
            payload = {}
        span.update(input=request or None, output=result["answer"], metadata={
            "caller_group": group, "scope": result["scope"], "status": result["status"], "request_id": result["request_id"],
            "tool_sequence": ",".join(result["tools_used"])[:MAX_TRACE_TOOLS], "usage": result["usage"],
            **payload, **(extra or {})})
        result["trace_id"] = span.trace_id
    return result


def _root_cause(exc: BaseException) -> BaseException:
    """The MCP transport wraps network errors in ExceptionGroups; show the real one."""
    while isinstance(exc, BaseExceptionGroup) and exc.exceptions:
        exc = exc.exceptions[0]
    return exc


def _failure(graph, config, what: str, exc: BaseException) -> dict:
    """A truthful result instead of an exception. If the thread is still paused for approval the
    status is `pending` (nothing was lost, the approver can try again), otherwise `failed`."""
    exc = _root_cause(exc)
    try:
        paused = _pending(graph, config)
        values = graph.get_state(config).values
    except Exception:  # the checkpoint store itself is unreachable
        paused, values = False, {}
    return _blank("pending" if paused else "failed",
                  f"{what} ({type(exc).__name__}: {str(exc)[:200]}). "
                  + ("The request is still waiting for approval." if paused else "Nothing was changed."),
                  scope=values.get("scope", ""), request_id=values.get("request_id", ""),
                  pending_approval=values.get("handoff") if paused else None)


def _waiting(values) -> dict:
    return _blank("pending", "A request on this conversation is waiting for approval. Approve or reject it first.",
                  scope=values.get("scope", ""), request_id=values.get("request_id", ""), pending_approval=values.get("handoff"))


def _while_pending(graph, caller_id, group, thread, config, text, extra) -> dict:
    """A message on a thread paused for approval. Running it on that thread would orphan the pending request, so a
    read-only question is answered on a throwaway side thread that starts from a copy of the conversation (messages,
    standing rules, closed topics) and never touches the paused one. If the message turns out to want a filing, the side
    thread is dropped and the message is refused as before: one request waits for its decision at a time. The side thread
    has no approval of its own, so nothing it does can write."""
    values = graph.get_state(config).values
    side = run_config(caller_id, group, f"{thread}~read-{uuid.uuid4().hex[:8]}")
    seed = {k: values[k] for k in ("messages", "constraints", "closed_topics") if values.get(k)}
    graph.update_state(side, seed, as_node="__start__")
    result = _traced(side, caller_id, group, thread, "turn",
                     lambda cfg: graph.invoke({"messages": [HumanMessage(text)]}, cfg),
                     lambda: _result(graph, side), request=text, state=lambda: graph.get_state(side).values, extra=extra)
    if _pending(graph, side) or result.get("handoff"):
        return _waiting(values)
    return {**result, "pending_approval": values.get("handoff")}  # the original request is still waiting


def run_turn(graph, caller_id: str, group: str, thread: str, text: str, extra: dict | None = None) -> dict:
    """Never raises: an outage or a bad config comes back as status `failed` with the reason."""
    try:
        config = run_config(caller_id, group, thread)
    except ValueError as exc:  # unknown group: there is no thread to look at
        return _blank("failed", f"Bad caller: {exc}")
    try:
        if _pending(graph, config):
            return _while_pending(graph, caller_id, group, thread, config, text, extra)
        return _traced(config, caller_id, group, thread, "turn",
                       lambda cfg: graph.invoke({"messages": [HumanMessage(text)]}, cfg),
                       lambda: _result(graph, config), request=text, state=lambda: graph.get_state(config).values, extra=extra)
    except Exception as exc:
        return _failure(graph, config, "This request could not be completed", exc)


def resume_with_approval(graph, caller_id: str, group: str, thread: str, approver_id: str, approved: bool) -> dict:
    """The approver is a person with their own identity. Never raises. An approver the server does not
    accept, or a server outage while recording, leaves the thread paused and says so (`pending`).
    Calling this again after a crash is safe: the approval is recorded once per request, and a
    filed request comes back unchanged."""
    try:
        config = run_config(caller_id, group, thread)
    except ValueError as exc:
        return _blank("failed", f"Bad caller: {exc}")
    try:
        if not _pending(graph, config):
            return _blank("failed", "No request is waiting for approval on this conversation.")
        intent = graph.get_state(config).values["handoff"]
        recorded = mcp_client.record_approval(approver_id, intent, approved)
        decision = {"approved": approved, "approver_id": approver_id, "approval_id": recorded["approval_id"]}
        return _traced(config, caller_id, group, thread, "approval",
                       lambda cfg: graph.invoke(Command(resume=decision), cfg),
                       lambda: _result(graph, config), request=f"Approval decision: {'approved' if approved else 'rejected'}",
                       state=lambda: graph.get_state(config).values)
    except Exception as exc:
        return _failure(graph, config, "The approval could not be applied", exc)


def consume_handoff(graph, caller_id: str, group: str, handoff: dict) -> dict:
    """The Webex side takes a typed handoff from Maya. The thread is named after the handoff's
    idempotency key, so delivering the same handoff twice lands on the same paused thread."""
    thread = f"handoff:{handoff.get('idempotency_key', '')}"
    try:
        config = run_config(caller_id, group, thread)
        if graph.get_state(config).values:  # already delivered: report where it is, do not start again
            return _result(graph, config)
        return _traced(config, caller_id, group, thread, "handoff",
                       lambda cfg: graph.invoke({"incoming_handoff": handoff,
                                                 "messages": [HumanMessage("Access request handoff received.")]}, cfg),
                       lambda: _result(graph, config), request="Access request handoff received.",
                       state=lambda: graph.get_state(config).values)
    except Exception as exc:
        return _failure(graph, run_config(caller_id, group, thread), "The handoff could not be processed", exc)
