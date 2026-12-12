"""The plan node's brain: classify the turn (intent, scope, constraints), then apply
deterministic repairs. The LLM proposes; the repairs below can only make the plan safer."""

import re
from typing import Literal

from pydantic import BaseModel, Field

from agent.models import structured
from agent.schemas import Scope

Intent = Literal["answer", "draft_request", "file_request"]
ClosedTopic = Literal["tickets", "access_requests", "subscriptions", "assets", "onboarding"]

INSTRUCTIONS = """You classify one turn of a NovaOps employee chat. Two assistants share this chat:
- maya: HR scope - onboarding checklists, policies, handbook, benefits, career, who manages whom.
- webex: IT scope - software access, licences and seats, Webex, IT tickets, access requests.
Pick the scope that fits the user's CURRENT request.

intent:
- answer: the user wants information, a status, or a summary.
- draft_request: the user wants the text of an access request written, but not filed.
- file_request: the user explicitly asks to file or submit an access request now.
file_request is only for ACCESS requests to a software system; a request to open an IT ticket is intent answer.
Drafting wording is NOT permission to file. When unsure between draft_request and file_request, choose draft_request.

constraints: rules the user has stated that must keep applying to later turns
(e.g. "don't file anything yet", "only look at IT policies", "the Q3 SaaS freeze applies to anything this
costs us": a freeze, budget or cost limit the user says applies counts too). Copy standing ones from
EARLIER constraints that still hold; add new ones; drop one only if the user withdrew it.
employee_name and system: as the user wrote them, or "" when the turn names none. Always fill all three
extraction fields (employee_name, system, justification) when the message gives them.
Use the employee_name "self" when the request is for the caller themselves ("for me", "my access").
For a follow-up like "file it", take the person and system from the recent conversation.
justification: the business reason the user gave for the access.
topics: the facts that must be looked up to answer (short phrases).
requires_tools: does answering need a NEW lookup? The prompt lists what earlier replies already retrieved.
TRUE when the question is about a subject nothing retrieved so far covers (a new person, system, policy,
threshold or document), or it asks for the CURRENT state ("right now", "still open", "latest", "is one ready").
FALSE when the question can be answered by reasoning over what is already in the conversation: choosing among
or comparing things already looked up ("which of those need Finance?", "who owns that policy?", "does that
need sign-off?" right after the policy was quoted), recalling what the USER said, summarizing or wrapping up,
drafting wording, thanks/ok, or a reference too vague to resolve ("that other thing") - then ask which.
Two kinds of source behave differently. RECORDS (tasks, tickets, seats, laptops, requests): a question about
whether something is ready, scheduled, open or available is TRUE even if an earlier reply listed it (state
changes); only comparing or choosing among items already listed is FALSE. DOCUMENT TEXT (policy, handbook, KB
article): once quoted in an earlier reply, follow-ups about that same text (who owns it, does it need
sign-off, which date applies) are FALSE.
If the user brings a specific new detail or circumstance that no earlier reply addressed (a new device, a changed
situation) TRUE. Asking to confirm, or whether something will happen by a date, is a state question: TRUE.
Exception that overrides all of the above: if the message points at something you cannot identify ("that other
thing I mentioned", "the one from before" with several candidates), answer FALSE: there is nothing to look up
until the user says which.
Examples: nothing retrieved yet, "how do I get promoted here?" -> true. Replies cited an equipment policy,
"does IT have to approve that?" -> false. Replies cited three subscriptions, "which of those need Finance?"
-> false. Replies cited a checklist, "what's still open on it right now?" -> true. Replies cited seat counts,
"does adding a seat need Finance?" -> true (the approval threshold was never retrieved).
checklist: true when the user asks for the onboarding checklist, tasks or what is still open for a person.
unclear_reference: true only in that last case (\"that other thing I mentioned\" with several candidates); otherwise false.
closed_topics: topics the user has told you to drop ("that one's covered", "IT has it, drop it"):
tickets, access_requests, subscriptions, assets, onboarding. Carry forward EARLIER closed topics unless the
user comes back to one; add newly closed ones."""


class TurnPlan(BaseModel):
    # The three extraction fields have no default: an optional field is often skipped by the
    # model, so each must be filled, with "" meaning the message does not give it.
    scope: Scope
    intent: Intent
    requires_tools: bool = Field(description="True unless the user only asks to recall what they said, summarize, draft or thank.")
    employee_name: str = Field(description='Person the request is for as written, "self" for the caller, or "".')
    system: str = Field(description='Software or system the user names (e.g. Webex), or "".')
    justification: str = Field(description='Business reason the user gave, or "".')
    checklist: bool = Field(description="True when the user asks for an onboarding checklist or open tasks.")
    constraints: list[str] = Field(default_factory=list)
    closed_topics: list[ClosedTopic] = Field(default_factory=list)
    topics: list[str] = Field(default_factory=list)
    unclear_reference: bool = Field(default=False, description="True when the message points at something that cannot be identified from the conversation (several earlier topics could fit).")


FILE_VERB = re.compile(r"\b(file|submit|go ahead|send it|open (?:a |the )?(?:request|ticket))\b", re.I)
# "OK, I'm saying so: file it" lifts a standing "don't file until I say so"; the planner sometimes keeps that rule and the
# turn was then downgraded to a draft (S4 turn 8, 2 of 3 runs).
GO_AHEAD = re.compile(r"\b(go ahead|please file|file it|submit it|do it now|(?:i'?m|i am) saying so|you (?:can|may) file)\b", re.I)
NO_FILING = re.compile(r"\b(do not|don't|dont|never|not|without)\b[^.!?]*\b(file|submit|send)\b|\bonly draft\b", re.I)


def _affirmative(request: str, pattern) -> bool:
    """Whether the pattern appears in a sentence that does not itself forbid filing
    ("do not file until I say go ahead" must not count as a go-ahead)."""
    return any(pattern.search(part) and not NO_FILING.search(part) for part in re.split(r"(?<=[.!?])\s+|\n", request))


# A yes/no question about whether a RECORD (ticket, request, task, seat, laptop) is open, waiting or approved. Records
# change, so such a question needs a fresh look even when an earlier reply listed the record. The model skipped the
# lookup on this phrasing in 4 of 5 live runs and no prompt wording fixed it without breaking recap turns (replay:
# targets 3/9 -> 9/9 but guards 137 -> 127 of 144), so it is a plain check on the user's own words.
_RECORD = r"(?:tickets?|requests?|tasks?|seats?|licen[sc]es?|laptops?|assets?|subscriptions?)"
_STATE = r"(?:waiting|pending|open|already|still|approved|status|ready|available)"
RECORD_STATUS = re.compile(rf"^(?:does|do|did|is|are|was|has|have|any)\b.*\b{_RECORD}\b.*\b{_STATE}\b"
                           rf"|^(?:does|do|did|is|are|has|have)\b.*\b{_STATE}\b.*\b{_RECORD}\b", re.I | re.S)


# "What does her offer letter say she needs?": the conversation holds only an earlier reply's paraphrase of a document, not its
# text, so asking what a document says is a new lookup even if the document was retrieved before (S2 turn 2, 3 of 3 runs).
DOCUMENT_SAYS = re.compile(r"^(?:what|which)\b.*\b(?:letter|offer|policy|memo|contract|form|handbook|document|agreement|summary|article)\b"
                           r".*\b(?:say|says|state|states|require|requires|list|lists|mention|mentions)\b", re.I | re.S)


# "Of those three, which need Finance?": choosing among items an earlier reply already gave needs no new lookup, even when the
# message carries an aside (a broken coffee machine) that makes the planner reach for tools. A status word ("still open") means
# the current state of a record is wanted, so that is left to the lookup side.
CHOOSE_AMONG = re.compile(r"\b(?:of|among|between|out of) (?:those|these|them|the above)\b"
                          r"|\bwhich (?:one|ones) of (?:those|these|them)\b"
                          r"|\b(?:of|among) (?:those|these|the) (?:two|three|four|five|\d+) "
                          r"(?:things|ones|items|options|issues|systems|requests|tools)\b", re.I)


def _safe_filing(plan: TurnPlan, request: str) -> TurnPlan:
    """Never let a draft, a negated filing, or a standing 'don't file' turn into a filing."""
    if plan.intent != "file_request":
        return plan
    draft = plan.model_copy(update={"intent": "draft_request"})
    if not _affirmative(request, FILE_VERB):
        return draft
    if any(NO_FILING.search(c) for c in plan.constraints) and not _affirmative(request, GO_AHEAD):
        return draft
    return plan


def repair(plan: TurnPlan, request: str) -> TurnPlan:
    """The deterministic repairs. Filing only ever gets safer (see _safe_filing). A record-status question or a "what does the document say" question always gets
    a lookup (unless the reference is unclear); choosing among items already retrieved never does."""
    plan = _safe_filing(plan, request)
    if (plan.intent == "answer" and not plan.requires_tools and not plan.unclear_reference
            and (RECORD_STATUS.search(request.strip()) or DOCUMENT_SAYS.search(request.strip()))):
        return plan.model_copy(update={"requires_tools": True})
    if (plan.intent == "answer" and plan.requires_tools and not plan.unclear_reference
            and CHOOSE_AMONG.search(request) and not re.search(_STATE, request, re.I)):
        return plan.model_copy(update={"requires_tools": False})
    return plan


def classify(model, request: str, history: list[str], constraints: list[str], group: str, closed=(), retrieved=()) -> TurnPlan:
    """Classify one turn with the shared structured call, then apply the deterministic repairs."""
    prompt = (f"{INSTRUCTIONS}\n\nCaller group: {group}\nEarlier constraints: {constraints or 'none'}\n"
              f"Earlier closed topics: {list(closed) or 'none'}\n"
              f"Already retrieved earlier in this conversation (sources cited in earlier replies): {list(retrieved) or 'nothing'}\n"
              f"Recent conversation:\n{chr(10).join(history) or '(none)'}\n\nCurrent user message:\n{request}")
    return repair(structured(model, TurnPlan, prompt), request)
