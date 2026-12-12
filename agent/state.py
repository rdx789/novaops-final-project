from typing import Annotated, TypedDict

from langgraph.graph.message import add_messages


class AgentState(TypedDict, total=False):
    messages: Annotated[list, add_messages]
    # application-owned (set by `context`, never by the model)
    caller_id: str
    caller_group: str
    is_manager: bool
    request_id: str
    thread_id: str
    today: str
    # model-owned
    scope: str          # maya | webex
    intent: str         # answer | file_access_request
    constraints: list[str]  # user rules that keep binding on later turns
    plan: dict
    loadout: list[str]
    evidence: list[dict]        # numbered tool results this turn (E1, E2, ...)
    draft: str
    distilled: dict | None
    checklist: dict | None      # typed OnboardingChecklist when asked for
    tools_used: list[dict]      # tool sequence this turn, for the trace
    tool_errors: list[str]
    closed_topics: list[str]    # topics the user dropped; their tools are hidden
    incoming_handoff: dict | None  # input only: a typed handoff for the Webex side
    handoff: dict | None
    # approval and write
    approval: dict | None   # {approved, approver_id, key}
    released: dict | None   # the write result
    diagnosis: dict | None  # read-only facts gathered before asking for approval
    status: str
    decision: dict | None   # typed AccessDecision for a filing run
    answer: str
