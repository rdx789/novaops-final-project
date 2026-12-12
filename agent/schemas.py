"""Typed results. Every run ends in exactly one Status, and the answer text agrees with it."""

from typing import Literal

from pydantic import BaseModel, Field

Status = Literal["completed", "blocked", "pending", "needs_human", "failed"]
Scope = Literal["maya", "webex"]
CALLER_GROUPS = ("UG_REGULAR", "UG_HR", "UG_IT")


class HandoffIntent(BaseModel):
    """The one typed Maya -> Webex message. The idempotency key makes a replay safe."""

    employee_id: str
    employee_name: str  # shown to the approver, so a shared first name cannot be mistaken
    system: str
    justification: str
    access_level: str = "standard_user"
    thread_id: str
    idempotency_key: str


class AccessDecision(BaseModel):
    employee_id: str | None
    software: str | None
    status: Status
    access_granted: Literal[False] = False  # this workflow never grants access
    approval: Literal["approved", "rejected", "not_requested"] = "not_requested"  # set from stored state
    observed_facts: list[str] = Field(default_factory=list)  # what tools returned
    actions_taken: list[str] = Field(default_factory=list)   # only what application code recorded
    blocking_reason: str | None = None
    seats_active: int | None = None
    seats_limit: int | None = None
    ticket_id: str | None = None
    access_request_id: str | None = None
    reason: str
    next_steps: list[str] = Field(default_factory=list)


class ChecklistItem(BaseModel):
    task: str
    status: str
    owner: str | None = None
    blocker: str | None = None  # a blocked item must say why
    sources: list[str] = Field(min_length=1)  # every item is cited


class OnboardingChecklist(BaseModel):
    employee_id: str
    status: Status
    items: list[ChecklistItem] = Field(default_factory=list)
    reason: str


class Blocker(BaseModel):
    task_id: str
    reason: str
    evidence_ids: list[str] = Field(default_factory=list)


class Distilled(BaseModel):
    """The final reply and what it rests on."""

    answer: str = Field(description="The reply to the user. Cite evidence as [E3] after each fact taken from it.")
    citations: list[str] = Field(default_factory=list, description="Evidence ids used, e.g. ['E1', 'E3'].")
    blockers: list[Blocker] = Field(default_factory=list, description="For each blocked onboarding task, why.")
    gaps: list[str] = Field(default_factory=list, description="Things asked for that the evidence does not contain.")
    key_facts: list[str] = Field(default_factory=list, description=(
        "Every date, number, threshold or effective date in the evidence that bears on the question, one short "
        "sentence each, with its [E#] marker, even if the answer already covers it."))


class Scoped(BaseModel):
    """A reply cut down to what belongs to the user."""

    answer: str = Field(description="The reply with every item that is not the user's own removed.")
