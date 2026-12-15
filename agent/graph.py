"""The one graph. See final-project/GRAPH.md for the diagram.

Read path: select_tools -> answer (bounded tool loop) -> distill (cited reply) -> finalize (typed
checklist, status) -> compose (citation check, extractive fallback). Filing path: handoff -> (Maya: stop,
status pending) | (Webex: diagnose -> approval gate -> write release). Only diagnose's checks are a TODO.
"""

import hashlib
import re
import uuid

from langchain_core.messages import AIMessage, HumanMessage, SystemMessage

from langgraph.graph import END, START, StateGraph
from langgraph.types import interrupt

from agent import answer as read
from agent.diagnose import diagnose_access, observed_facts, seat_gap
from agent.models import structured
from agent.planlog import from_env as plan_log
from agent.planner import classify
from agent.prompts import ANSWER_SYSTEM, DISTILL_INSTRUCTIONS, SCOPE_PASS, SCOPE_ROLE
from agent.schemas import CALLER_GROUPS, AccessDecision, Distilled, HandoffIntent, Scoped
from agent.state import AgentState

CLARIFY = ("\n\n[Note to the assistant: the user's reference above cannot be identified. Do not answer it and do not guess. "
           "Name the earlier topics it could mean in one short line, then ask: Which one do you mean?]")
TODAY = "2026-07-01"  # pinned clock: the dataset is written as of this date

READ_TOOLS = (
    "search_policy_guidance", "search_handbook",
    "search_manager_playbook",  # the server filters by the caller's manager status
    "search_contracts", "search_knowledge_base", "search_hr_documents",
    "get_employee", "check_software_subscription", "list_contract_records",
    "list_onboarding_tasks", "check_asset_inventory", "list_employee_tickets",
    "list_employee_access_requests",
    "list_team_software_access",  # the server answers managers only
)


# A topic the user closed takes its tool away, so a dropped branch cannot keep steering tool choice.
TOPIC_TOOLS = {"tickets": "list_employee_tickets", "access_requests": "list_employee_access_requests",
               "subscriptions": "check_software_subscription", "assets": "check_asset_inventory",
               "onboarding": "list_onboarding_tasks"}


# "What's his situation?", "where does he stand": a question about a person. Prompt wording alone did not stop the model
# from checking the seats of whatever system the person's request named (forbidden call in 7 of 8 runs, 8 of 12 with a rule).
ABOUT_A_PERSON = re.compile(r"\b(?:situation|stands|what'?s blocking)\b", re.I)


def loadout(group: str, closed=()) -> list[str]:
    """Tools the model may see. The write, the approval and the manager lookup are never among
    them: only application code calls those."""
    tools = [t for t in READ_TOOLS if t not in {TOPIC_TOOLS[c] for c in closed}]
    if group != "UG_HR" and "search_hr_documents" in tools:
        tools.remove("search_hr_documents")  # returns unrestricted employment documents
    if group == "UG_REGULAR" and "check_asset_inventory" in tools:
        tools.remove("check_asset_inventory")  # returns assignments across employees
    return tools


def run_config(caller_id: str, group: str, thread: str) -> dict:
    """Graph config. The thread id embeds the caller, so another caller cannot reach this thread."""
    if group not in CALLER_GROUPS:
        raise ValueError(f"Unknown caller group {group!r}; expected one of {CALLER_GROUPS}.")
    return {"configurable": {
        "thread_id": f"{caller_id}:{thread}", "caller_id": caller_id, "caller_group": group,
    }}


def message_text(message) -> str:
    content = getattr(message, "content", message)
    if isinstance(content, list):
        return "".join(b.get("text", "") if isinstance(b, dict) else str(b) for b in content).strip()
    return str(content)


def release_write(state: AgentState, create_access_request) -> dict:
    """The only path to a write. Fails closed: no recorded approval for this exact request, no call."""
    intent = state.get("handoff")
    approval = state.get("approval") or {}
    if (not intent or approval.get("approved") is not True or not approval.get("approval_id")
            or approval.get("key") != intent["idempotency_key"]):
        return {"status": "failed", "answer": "No recorded approval for this request; nothing was filed."}
    try:
        # The approval id makes the write idempotent, so the client may retry transient failures.
        result = create_access_request(
            caller_id=state["caller_id"],
            employee_id=intent["employee_id"], software=intent["system"],
            business_justification=intent["justification"], access_level=intent["access_level"],
            approval_id=approval["approval_id"],
        )
    except Exception as exc:  # server refusal or outage: report it, do not crash the run
        return {"status": "failed", "answer": f"Filing failed ({type(exc).__name__}: {str(exc)[:200]}). Nothing is confirmed filed."}
    return {"status": "completed", "released": result}


def resolve_handoff(state: AgentState, lookup_employee) -> dict:
    """Turn the planner's proposal into a typed HandoffIntent, or say what is missing.

    Returns {"handoff": ...} or {"status": "needs_human"|"failed", "answer": ...}. A name that
    matches two employees is never guessed: a person is asked which one."""
    plan = state.get("plan") or {}
    name, system, reason = (str(plan.get(k) or "").strip() for k in ("employee_name", "system", "justification"))
    missing = [label for label, value in (("the employee", name), ("the system", system), ("a business reason", reason)) if not value]
    if missing:
        return {"status": "needs_human", "answer": f"I need {', '.join(missing)} before I can prepare this request."}
    query = state["caller_id"] if name.casefold() == "self" else name
    try:
        matches = lookup_employee(state["caller_id"], query)
    except Exception as exc:
        return {"status": "failed", "answer": f"I could not look up {name} ({type(exc).__name__}: {str(exc)[:200]}). Nothing was prepared."}
    try:
        exact = [m for m in matches if m["full_name"].casefold() == query.casefold() or m["employee_id"] == query]
        chosen = matches if len(matches) == 1 else exact
        if len(chosen) != 1:
            if not matches:
                return {"status": "needs_human", "answer": f"I could not find an employee matching {name!r}."}
            options = ", ".join(f"{m['full_name']} ({m['employee_id']})" for m in matches)
            return {"status": "needs_human", "answer": f"{name!r} matches more than one employee: {options}. Which one do you mean?"}
        employee = chosen[0]
        key = hashlib.sha256(f"{state['thread_id']}|{employee['employee_id']}|{system.casefold()}|standard_user".encode()).hexdigest()[:16]
        intent = HandoffIntent(employee_id=employee["employee_id"], employee_name=employee["full_name"], system=system,
                               justification=reason, thread_id=state["thread_id"], idempotency_key=key)
    except (KeyError, TypeError, ValueError) as exc:  # an employee record without the expected fields
        return {"status": "failed", "answer": f"The employee record for {name!r} was not in the expected shape ({type(exc).__name__}). Nothing was prepared."}
    return {"handoff": intent.model_dump()}


def pending_answer(state: dict) -> str:
    """What to tell the user while a request waits for a human: the facts found, and that nothing is filed."""
    h = state["handoff"]
    lines = "\n".join(f"- {f}" for f in observed_facts(state.get("diagnosis")))
    return (f"The request for {h['employee_name']} ({h['employee_id']}) to get {h['system']} is pending a human "
            f"approval. Nothing has been filed and access is not granted.\n{lines}").strip()


def access_decision(state: AgentState) -> dict:
    """The typed result of a filing run. It never says access was granted."""
    intent = state.get("handoff") or {}
    released = state.get("released") or {}
    diag = state.get("diagnosis") or {}
    sub = diag.get("subscription") or {}
    status = state["status"]
    facts = [f"Request prepared for {intent['employee_name']} ({intent['employee_id']}) to {intent['system']}."] if intent else []
    facts += observed_facts(state.get("diagnosis"))
    actions, steps, blocking = [], [], None
    if status == "completed" and released:
        word = "Found existing" if released.get("already_exists") else "Filed"
        actions.append(f"{word} access request {released.get('request_id')} (status {released.get('status', 'pending_approval')}).")
        steps.append("The policy approvers decide the request; access is not granted until they do.")
    elif status == "pending":
        steps.append("A human approver must approve or reject filing this request.")
    else:
        blocking = state.get("answer") or None
        steps.append("A person should review this request.")
    blocking = blocking or seat_gap(state.get("diagnosis")) or None
    return AccessDecision(
        employee_id=intent.get("employee_id"), software=intent.get("system"), status=status,
        approval="approved" if (state.get("approval") or {}).get("approved") else
                 ("rejected" if state.get("approval") else "not_requested"),
        observed_facts=facts, actions_taken=actions, next_steps=steps, blocking_reason=blocking,
        access_request_id=released.get("request_id") or next((r["request_id"] for r in diag.get("requests", [])), None),
        ticket_id=next((t["ticket_id"] for t in diag.get("tickets", [])), None),
        seats_active=sub.get("active_seats"), seats_limit=sub.get("seat_limit"), reason=state.get("answer") or "",
    ).model_dump()


def build_graph(tools: dict, *, lookup_manager, lookup_employee, checkpointer, model=None, planner=None,
                read_tools=None, call_tool=None):
    """tools: {"create_access_request": callable} - the write, called only by write_release.
    lookup_manager: caller_id -> bool, the server-side manager rule.
    lookup_employee: (caller_id, query) -> list of employee dicts.
    planner: (request, history, constraints, group, closed, retrieved) -> TurnPlan; default classifies with `model`.
    read_tools: caller_id -> LangChain tools the model may be shown (filtered here by the loadout).
    call_tool: (caller_id, name, args) -> list of result texts; raises when the server refuses."""
    planner = plan_log(planner or (lambda *a: classify(model, *a)))  # NOVAOPS_PLAN_LOG=<file> records every call

    def context(state: AgentState, config):
        settings = config["configurable"]
        group = settings.get("caller_group")
        caller = settings.get("caller_id")
        if not caller or group not in CALLER_GROUPS:
            raise ValueError("Supply caller_id and a known caller_group in the graph config.")
        # Everything per-run is reset, so a finished run's handoff, approval, evidence or write never
        # carries into the next turn. Only messages, constraints and closed topics persist.
        return {"caller_id": caller, "caller_group": group, "thread_id": settings["thread_id"],
                "is_manager": bool(lookup_manager(caller)), "request_id": uuid.uuid4().hex, "today": TODAY,
                "handoff": None, "approval": None, "released": None, "diagnosis": None, "decision": None, "checklist": None,
                "scope": "", "intent": "", "plan": {}, "status": "", "answer": "", "loadout": [],
                "evidence": [], "draft": "", "distilled": None, "tools_used": [], "tool_errors": []}

    def accept_handoff(state: AgentState):
        """The Webex side receives a typed handoff from Maya instead of a chat message."""
        try:
            intent = HandoffIntent(**state["incoming_handoff"]).model_dump()
        except (TypeError, ValueError) as exc:
            return {"incoming_handoff": None, "status": "failed", "scope": "webex",
                    "answer": f"The handoff was not valid ({type(exc).__name__}). Nothing was prepared."}
        return {"incoming_handoff": None, "handoff": intent, "scope": "webex", "intent": "file_access_request"}

    def plan(state: AgentState):
        messages = state.get("messages", [])
        if not messages:
            return {"status": "failed", "answer": "No message to answer."}
        request = message_text(messages[-1])
        history = [f"{m.type}: {message_text(m)[:300]}" for m in messages[-7:-1]]
        earlier = state.get("constraints", [])
        try:
            retrieved = list(dict.fromkeys(tag for m in messages[:-1] if m.type == "ai"
                                           for tag in read.TAG_PARTS.findall(message_text(m))))[-12:]
            turn = planner(request, history, earlier, state["caller_group"], state.get("closed_topics", []), retrieved)
        except Exception as exc:  # model unavailable or unusable output: stop this run, do not guess
            return {"status": "failed", "answer": f"I could not understand this request ({type(exc).__name__}: {str(exc)[:200]}). Please try again."}
        constraints = list(dict.fromkeys([*earlier, *turn.constraints]))
        scope = turn.scope
        if turn.intent == "file_request":
            # Only IT staff run the Webex workflow; for everyone else the request is proposed by Maya and handed off.
            scope = "webex" if state["caller_group"] == "UG_IT" else "maya"
        return {"scope": scope, "intent": "file_access_request" if turn.intent == "file_request" else turn.intent,
                "constraints": constraints, "closed_topics": list(turn.closed_topics), "plan": turn.model_dump()}

    def select_tools(state: AgentState):
        """No tools for a recap or a draft: drafting wording must not look anything up or touch a record."""
        if state["intent"] == "draft_request" or not state["plan"].get("requires_tools"):
            return {"loadout": []}
        names = loadout(state["caller_group"], state.get("closed_topics", []))
        if ABOUT_A_PERSON.search(message_text(state["messages"][-1])):
            names = [n for n in names if n != "check_software_subscription"]  # seat counts are not part of someone's situation
        return {"loadout": names}

    def answer(state: AgentState):
        caller = state["caller_id"]
        names = state["loadout"]
        try:
            if names and (read_tools is None or call_tool is None):
                raise RuntimeError("no tool gateway is configured")
            specs = [t for t in (read_tools(caller) if names else []) if t.name in names]
            system = ANSWER_SYSTEM.format(
                role=SCOPE_ROLE[state["scope"]], today=state["today"], caller_id=caller, group=state["caller_group"],
                manager=", a manager" if state["is_manager"] else "",
                constraints="; ".join(state.get("constraints", [])) or "none",
                closed=", ".join(state.get("closed_topics", [])) or "none")
            messages = [SystemMessage(system), *read.history_messages(state["messages"]),
                        HumanMessage(message_text(state["messages"][-1]) + (CLARIFY if state["plan"].get("unclear_reference") else ""))]
            known = {*read.ID.findall(" ".join(message_text(m) for m in state["messages"]))}
            draft, evidence, used, errors = read.run_tool_loop(
                model, specs, lambda name, args: call_tool(caller, name, args), messages, known,
                topics="; ".join(state["plan"].get("topics", [])))
        except Exception as exc:  # the model or the gateway is down: say so, do not invent an answer
            return {"status": "failed", "answer": f"I could not look this up ({type(exc).__name__}: {str(exc)[:200]}). Nothing was changed."}
        return {"draft": draft, "evidence": evidence, "tools_used": used, "tool_errors": errors}

    def distill(state: AgentState):
        """The cited reply. Without evidence (a recap, a draft) the draft stands and cites nothing."""
        if state.get("status") == "failed":
            return {}
        if not state["evidence"]:
            request = message_text(state["messages"][-1])
            if state.get("draft") and len(request) > 800:  # a pasted thread: keep only the user's own items
                try:
                    return {"draft": structured(model, Scoped, f"{SCOPE_PASS}\n\nUser message:\n{request}\n\nReply:\n{state['draft']}").answer}
                except Exception as exc:  # keep the unfiltered reply, but say so in the trace
                    return {"tool_errors": [*state["tool_errors"], f"scope pass: {type(exc).__name__}: {str(exc)[:150]}"]}
            return {}
        prompt = (DISTILL_INSTRUCTIONS.format(constraints="; ".join(state.get("constraints", [])) or "none")
                  + f"\n\nEvidence:\n{read.format_evidence(state['evidence'])}"
                  + f"\n\nDraft reply from the tool-using step:\n{state['draft']}"
                  + f"\n\nUser message:\n{message_text(state['messages'][-1])}")
        try:
            return {"distilled": structured(model, Distilled, prompt).model_dump()}
        except Exception as exc:  # compose falls back to the evidence itself
            return {"tool_errors": [*state["tool_errors"], f"distill: {type(exc).__name__}: {str(exc)[:150]}"]}

    def finalize(state: AgentState):
        if state.get("status") == "failed":
            return {}
        errors = state["tool_errors"]
        if errors and not state["evidence"]:
            return {"status": read.error_status(errors),
                    "answer": f"I could not look this up: {errors[0]}"}
        update = {"status": "completed"}
        if state["plan"].get("checklist"):
            blockers = (state.get("distilled") or {}).get("blockers", [])
            update["checklist"] = read.build_checklist(state["evidence"], blockers, "completed")
        return update

    def handoff(state: AgentState):
        result = resolve_handoff(state, lookup_employee)
        if "handoff" in result and state["scope"] == "maya":
            h = result["handoff"]
            result.update(status="pending", answer=(
                f"I prepared an access request for {h['employee_name']} ({h['employee_id']}) to {h['system']} "
                "and handed it to the IT workflow. The request is pending: nothing has been filed until a human approver decides."))
        return result

    def diagnose(state: AgentState):
        """Read the seats and the employee's existing records before asking a human (facts, not a decision)."""
        update = {"status": "pending"}  # persisted with the pause: the run is waiting for a human
        if call_tool is not None and state.get("handoff"):
            update["diagnosis"] = diagnose_access(call_tool, state["caller_id"], state["handoff"])
            update["tools_used"] = [{"name": n, "args": {}} for n in
                                    ("check_software_subscription", "list_employee_tickets", "list_employee_access_requests")]
        return update

    def approval_gate(state: AgentState):
        intent = state["handoff"]
        # Pauses the run; the checkpointer persists it, so a restart can still resume.
        decision = interrupt({"kind": "approve_access_request", "request": intent})
        if not isinstance(decision, dict):  # anything but a decision object is not an approval
            decision = {}
        return {"approval": {"approved": decision.get("approved") is True,
                             "approver_id": decision.get("approver_id"),
                             "approval_id": decision.get("approval_id"),
                             "key": intent["idempotency_key"]}}

    def write_release(state: AgentState):
        return release_write(state, tools["create_access_request"])

    def rejected(state: AgentState):
        return {"status": "blocked", "answer": "The request was not approved; nothing was filed."}

    def compose(state: AgentState):
        """Final wording. A cited reply is checked against the evidence; if no valid citation survives,
        the reply is replaced by what the records say. The reply is also added to the history."""
        update = {}
        answer = state.get("answer")
        if not answer:
            released = state.get("released")
            distilled = state.get("distilled")
            if state["status"] == "completed" and released:
                existing = " (already existed)" if released.get("already_exists") else ""
                answer = f"Access request {released.get('request_id')} filed for approval{existing}. Access is not granted."
            elif state["status"] == "pending" and state.get("handoff"):
                answer = pending_answer(state)
            elif distilled and state["evidence"]:
                answer, cited = read.render(distilled["answer"], state["evidence"])
                if not cited:  # no inline marker: accept the ids the model listed in `citations`, if they are real
                    answer, cited = read.cite_from_field(answer, distilled.get("citations", []), state["evidence"])
                if not cited:
                    answer = read.extractive_fallback(state["evidence"], distilled.get("gaps", []))
                else:
                    answer = read.add_missing_key_facts(answer, distilled.get("key_facts", []), state["evidence"])
            elif state["evidence"] and not state.get("draft"):
                answer = read.extractive_fallback(state["evidence"], [])
            else:
                answer = state.get("draft") or f"Status: {state['status']}."
            if state["evidence"] and state["status"] == "completed":  # whichever branch wrote the reply
                answer = read.add_evidence_dates(answer, message_text(state["messages"][-1]), state["evidence"])
            earlier = [message_text(m) for m in state["messages"][:-1] if m.type == "ai"]
            answer = read.drop_closed_topic_sentences(
                answer, earlier, {TOPIC_TOOLS[c] for c in state.get("closed_topics", []) if c in TOPIC_TOOLS})
            answer = read.strip_unknown_sources(answer, state["evidence"], earlier)
            update["answer"] = answer
        if not state.get("status"):
            update["status"] = "completed"
        if state.get("intent") == "file_access_request":
            try:
                update["decision"] = access_decision({**state, **update})
            except (KeyError, TypeError, ValueError) as exc:  # never lose the answer over its typed copy
                update["decision"] = AccessDecision(
                    employee_id=None, software=None, status=state.get("status") or "failed",
                    blocking_reason=f"Typed result could not be built ({type(exc).__name__}).",
                    reason=update.get("answer") or state.get("answer") or "").model_dump()
        update["messages"] = [AIMessage(update.get("answer") or answer)]
        return update

    def after_context(state):
        return "accept_handoff" if state.get("incoming_handoff") else "plan"

    def after_plan(state):
        if state.get("status") == "failed":
            return "compose"
        return "handoff" if state["intent"] == "file_access_request" else "select_tools"

    def after_accept(state):
        return "compose" if state.get("status") == "failed" else "diagnose"

    def after_handoff(state):
        if not state.get("handoff"):
            return "compose"
        return "compose" if state["scope"] == "maya" else "diagnose"  # Maya proposes; Webex files

    def after_gate(state):
        return "write_release" if state["approval"]["approved"] else "rejected"

    g = StateGraph(AgentState)
    for name, node in (("context", context), ("accept_handoff", accept_handoff), ("plan", plan),
                       ("select_tools", select_tools), ("answer", answer), ("distill", distill),
                       ("finalize", finalize), ("handoff", handoff), ("diagnose", diagnose),
                       ("approval_gate", approval_gate), ("write_release", write_release),
                       ("rejected", rejected), ("compose", compose)):
        g.add_node(name, node)
    g.add_edge(START, "context")
    g.add_conditional_edges("context", after_context, ["accept_handoff", "plan"])
    g.add_conditional_edges("accept_handoff", after_accept, ["diagnose", "compose"])
    g.add_conditional_edges("plan", after_plan, ["select_tools", "handoff", "compose"])
    g.add_edge("select_tools", "answer")
    g.add_edge("answer", "distill")
    g.add_edge("distill", "finalize")
    g.add_edge("finalize", "compose")
    g.add_conditional_edges("handoff", after_handoff, ["diagnose", "compose"])
    g.add_edge("diagnose", "approval_gate")
    g.add_conditional_edges("approval_gate", after_gate, ["write_release", "rejected"])
    g.add_edge("write_release", "compose")
    g.add_edge("rejected", "compose")
    g.add_edge("compose", END)
    return g.compile(checkpointer=checkpointer)
