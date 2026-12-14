"""The HTTP contract. Every request is checked against these models before any workflow code runs, so a bad
body costs no model call. Ids are limited to a safe alphabet: they become part of a checkpoint thread key and a
Langfuse session id, and the characters left out (`:` and `~`) are the ones the agent uses to name its own side
threads and handoff threads, so a caller cannot address those."""
from typing import Annotated, Any, Literal

from pydantic import BaseModel, ConfigDict, Field, StringConstraints, field_validator, model_validator

Id = Annotated[str, StringConstraints(pattern=r"^[A-Za-z0-9_-]+$", min_length=1, max_length=32)]
ThreadId = Annotated[str, StringConstraints(pattern=r"^[A-Za-z0-9_-]+$", min_length=1, max_length=64)]

MAX_MESSAGE_CHARS = 4000


class Strict(BaseModel):
    model_config = ConfigDict(extra="forbid")  # an unknown field is a client mistake, not something to ignore


class TurnRequest(Strict):
    caller_id: Id
    thread_id: ThreadId
    message: str = Field(max_length=MAX_MESSAGE_CHARS)

    @field_validator("message")
    @classmethod
    def not_blank(cls, value: str) -> str:
        if not value.strip():
            raise ValueError("message must not be blank")
        return value


class Handoff(Strict):
    """The typed Maya -> Webex intent, exactly as a turn returned it in `handoff`, with bounded text."""
    employee_id: Id
    employee_name: str = Field(min_length=1, max_length=120)
    system: str = Field(min_length=1, max_length=80)
    justification: str = Field(min_length=1, max_length=500)
    access_level: str = Field(default="standard_user", max_length=40)
    thread_id: str = Field(max_length=100)   # the requester's thread; informational here
    idempotency_key: Annotated[str, StringConstraints(pattern=r"^[0-9a-f]{16}$")]


class HandoffRequest(Strict):
    caller_id: Id          # the IT staff member running the Webex side; only UG_IT may deliver a handoff
    handoff: Handoff


class ApprovalRequest(Strict):
    """Name the waiting request by `thread_id` (it paused on a conversation) or by `handoff_key` (it was delivered as a
    handoff). Exactly one."""
    caller_id: Id          # whose conversation holds the waiting request
    thread_id: ThreadId | None = None
    handoff_key: Annotated[str, StringConstraints(pattern=r"^[0-9a-f]{16}$")] | None = None
    approver_id: Id        # the person deciding; the MCP server decides whether they may
    approved: bool

    @model_validator(mode="after")
    def one_target(self):
        if (self.thread_id is None) == (self.handoff_key is None):
            raise ValueError("give exactly one of thread_id and handoff_key")
        return self


class TurnResponse(BaseModel):
    """The agent's typed result. `status` says where the workflow got to; what happened to the business request
    is in `decision` / `handoff`, and `answer` always agrees with `status`."""
    status: Literal["completed", "blocked", "pending", "needs_human", "failed"]
    answer: str
    scope: str = ""
    request_id: str = ""
    pending_approval: dict[str, Any] | None = None
    handoff: dict[str, Any] | None = None
    decision: dict[str, Any] | None = None
    checklist: dict[str, Any] | None = None
    tools_used: list[str] = Field(default_factory=list)
    trace_id: str | None = None
    usage: dict[str, Any] | None = None


class Health(BaseModel):
    status: Literal["ok"]


class Ready(BaseModel):
    status: Literal["ready"]
    mcp: Literal["ok"]
    gateway: Literal["ok", "not used"]
