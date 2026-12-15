"""The read path's logic, free of LangGraph: the bounded tool loop, evidence, citations, the checklist."""

import json
import re

from langchain_core.messages import AIMessage, HumanMessage, SystemMessage, ToolMessage

from agent.models import bedrock_retry
from agent.schemas import ChecklistItem, OnboardingChecklist

# Document searches that answer the same kind of question from different collections. When the model
# searches one of them, the others run too with the same query: one miss in a single collection must not
# hide the vendor agreement, policy or KB article that holds the answer.
DOC_SEARCHES = ("search_policy_guidance", "search_knowledge_base", "search_contracts", "search_hr_documents")
# A record lookup (a person, their tasks, the contract list) pulls in the documents that explain it.
RECORD_SEARCHES = {
    "get_employee": ("search_policy_guidance", "search_knowledge_base", "search_contracts", "search_hr_documents"),
    "list_onboarding_tasks": ("search_policy_guidance", "search_knowledge_base", "search_contracts", "search_hr_documents"),
    "list_contract_records": ("search_policy_guidance", "search_contracts"),
}
MAX_ROUNDS = 6        # model <-> tool rounds in one turn; a confused model must not loop forever
MAX_ROWS = 8          # evidence rows kept per tool call
MAX_TEXT = 1200       # characters kept per evidence row
MAX_HISTORY = 16      # earlier messages shown to the model
ID_KEYS = ("task_id", "ticket_id", "request_id", "asset_id", "contract_id", "employee_id", "system_name")
PERMISSION_HINTS = ("not available to this caller", "may only be used for your own")


def history_messages(messages: list) -> list:
    """Earlier turns as plain messages, trimmed so a long session stays bounded."""
    kept = []
    for m in messages[-MAX_HISTORY - 1:-1]:
        text = m.content if isinstance(m.content, str) else str(m.content)
        kept.append((HumanMessage if m.type == "human" else AIMessage)(text[:1500]))
    return kept


def _evidence_rows(tool: str, args: dict, texts: list[str], first_id: int) -> list[dict]:
    rows = []
    for text in texts[:MAX_ROWS]:
        try:
            data = json.loads(text)
        except ValueError:
            data = {"text": text}
        items = data if isinstance(data, list) else [data]
        for item in items:
            if not isinstance(item, dict):
                item = {"value": item}
            ref = item.get("source") or next((f"{tool}:{item[k]}" for k in ID_KEYS if k in item), tool)
            body = {k: v for k, v in item.items() if k not in ("score", "chunk_id", "audience", "collection")}
            rows.append({"id": f"E{first_id + len(rows)}", "tool": tool, "args": args, "ref": ref,
                         "text": json.dumps(body, ensure_ascii=False, sort_keys=True)[:MAX_TEXT]})
    return rows[:MAX_ROWS]


def format_evidence(evidence: list[dict]) -> str:
    return "\n".join(f"[{e['id']}] ({e['ref']}) {e['text']}" for e in evidence) or "(no evidence)"


def run_tool_loop(model, specs: list, call_tool, messages: list, known_ids: set[str] | None = None, topics: str = ""):
    """Let the model call its tools until it answers. Returns (draft, evidence, tools_used, errors).

    A tool failure goes back to the model as an ERROR result so it can say so; it is also recorded.
    A repeated identical call is answered from the first result instead of calling again.
    An employee_id the model made up (not from the user, the conversation, or a get_employee result)
    is refused with a hint, so a guessed id can never produce a confident 'no records' answer."""
    # Round 1 must look something up whenever tools are offered: left free, the model answered from the
    # conversation (stale data) or from memory. Later rounds are free so it can stop.
    first = bedrock_retry((model.bind_tools(specs, tool_choice="any") if specs else model).invoke)
    bound = bedrock_retry((model.bind_tools(specs) if specs else model).invoke)
    last = bedrock_retry(model.invoke)  # the closing round is a model call like the others: throttling must not fail the turn
    evidence, used, errors, seen = [], [], [], {}
    known = None if known_ids is None else set(known_ids)
    question = next((m.content for m in reversed(messages) if getattr(m, "type", "") == "human" and isinstance(m.content, str)), "")
    if len(question) > 300:
        question = topics  # a pasted thread makes a useless search query: use the planner's short topics
    forced = True  # round 1, and the round after a refused guess, must call a tool
    for round_no in range(MAX_ROUNDS):
        # The last round has no tools: a model still searching must answer from what it has, not run out of rounds.
        final = round_no == MAX_ROUNDS - 1
        reply = (last if final else (first if forced else bound))(messages)
        forced = False
        calls = getattr(reply, "tool_calls", None) or []
        if not calls:
            text = reply.content if isinstance(reply.content, str) else "".join(
                b.get("text", "") if isinstance(b, dict) else str(b) for b in reply.content)
            return text.strip(), evidence, used, errors
        messages.append(reply)
        for call in calls:
            key = (call["name"], json.dumps(call["args"], sort_keys=True))
            if key in seen:
                messages.append(ToolMessage(seen[key], tool_call_id=call["id"]))
                continue
            guess = str(call["args"].get("employee_id", "")).strip()
            if known is not None and guess and guess not in known:
                messages.append(ToolMessage(
                    f"ERROR: employee id {guess} is not known. Call get_employee first: with the person's name, or with your own id for the caller's own records.",
                    tool_call_id=call["id"]))
                forced = True
                continue
            used.append({"name": call["name"], "args": call["args"]})
            try:
                texts = call_tool(call["name"], call["args"])
                rows = _evidence_rows(call["name"], call["args"], texts, len(evidence) + 1)
                evidence.extend(rows)
                if known is not None and call["name"] == "get_employee":
                    known.update(ID.findall(" ".join(texts)))
                result = format_evidence(rows) if rows else "No results."
            except Exception as exc:  # the server refused or was unreachable: tell the model, keep going
                errors.append(f"{call['name']}: {str(exc)[:200]}")
                result = f"ERROR: {str(exc)[:200]}"
            seen[key] = result
            messages.append(ToolMessage(result, tool_call_id=call["id"]))
        extra = _sibling_searches(specs, call_tool, calls, evidence, used, errors, seen, question)
        if extra:
            messages.append(HumanMessage("Related searches run for you with the same query:\n" + extra))
        systems = _system_searches(specs, call_tool, evidence, used, errors, seen)
        if systems:
            messages.append(HumanMessage("Access steps for the systems the person's summary lists:\n" + systems))
    errors.append(f"stopped after {MAX_ROUNDS} tool rounds without a final answer")
    return "", evidence, used, errors


def _sibling_searches(specs, call_tool, calls, evidence, used, errors, seen, question="") -> str:
    """Run the document searches the model did not call. The query is the model's own search query, or the
    user's question when it only looked up records. Returns their numbered evidence as text ('' when there is
    nothing to add). A refused or failing sibling is recorded, not fatal."""
    queries = [c["args"].get("query", "") for c in calls if c["name"] in DOC_SEARCHES and c["args"].get("query")]
    if queries:
        wanted, query = DOC_SEARCHES, queries[0]
    else:
        wanted = tuple(dict.fromkeys(n for c in calls for n in RECORD_SEARCHES.get(c["name"], ())))
        query = question
    if not wanted or not query:
        return ""
    offered = {getattr(sp, "name", None) or sp.get("name") for sp in specs}
    done = {c["name"] for c in calls} | {u["name"] for u in used}  # each search runs once per turn
    parts = []
    for name in wanted:
        if name in done or name not in offered:
            continue
        args = {"query": query}
        used.append({"name": name, "args": args})
        try:
            rows = _evidence_rows(name, args, call_tool(name, args), len(evidence) + 1)
        except Exception as exc:  # e.g. the caller's group may not use this search
            errors.append(f"{name}: {str(exc)[:200]}")
            continue
        evidence.extend(rows)
        seen[(name, json.dumps(args, sort_keys=True))] = format_evidence(rows) if rows else "No results."
        if rows:
            parts.append(format_evidence(rows))
    return "\n".join(parts)


REQUIRED_SYSTEMS = re.compile(r"Required systems:\s*([^\n\\]+)", re.I)
MAX_SYSTEM_SEARCHES = 6


def _system_searches(specs, call_tool, evidence, used, errors, seen) -> str:
    """A new hire's summary lists the systems they need ("Required systems: Okta, Salesforce"). The model asked for a
    starter checklist reads that line but did not search for those systems' access steps (SIMPLE_019, 4 of 4 runs, even
    with a prompt rule), so each listed system gets one knowledge-base search, once per turn."""
    if "search_knowledge_base" not in {getattr(sp, "name", None) or sp.get("name") for sp in specs}:
        return ""
    wanted = []
    for row in evidence:
        for line in REQUIRED_SYSTEMS.findall(row["text"]):
            wanted += [n.strip(" .") for n in line.split(",") if n.strip(" .")]
    parts = []
    for system in list(dict.fromkeys(wanted))[:MAX_SYSTEM_SEARCHES]:
        args = {"query": f"{system} access request"}
        key = ("search_knowledge_base", json.dumps(args, sort_keys=True))
        if key in seen:
            continue
        used.append({"name": "search_knowledge_base", "args": args})
        try:
            rows = _evidence_rows("search_knowledge_base", args, call_tool("search_knowledge_base", args), len(evidence) + 1)
        except Exception as exc:  # one failed search must not stop the others or the answer
            errors.append(f"search_knowledge_base: {str(exc)[:200]}")
            continue
        evidence.extend(rows)
        seen[key] = format_evidence(rows) if rows else "No results."
        if rows:
            parts.append(format_evidence(rows))
    return "\n".join(parts)


ID = re.compile(r"\bE\d{3}\b")
MARKER = re.compile(r"\s*\[(E\d+)\]")


def render(answer: str, evidence: list[dict]) -> tuple[str, list[str]]:
    """Replace [E3] markers with the source they stand for. Markers that name no evidence are
    dropped. Returns (text, ids actually cited)."""
    refs = {e["id"]: e["ref"] for e in evidence}
    cited = []

    def swap(match):
        eid = match.group(1)
        if eid not in refs:
            return ""
        cited.append(eid)
        return f" [{refs[eid]}]"

    return MARKER.sub(swap, answer).strip(), list(dict.fromkeys(cited))


def cite_from_field(text: str, citations: list[str], evidence: list[dict]) -> tuple[str, list[str]]:
    """The model sometimes lists its sources in `citations` but writes no [E#] marker in the text. Those ids still
    point at real evidence, so attach them at the end instead of discarding a correct reply. Unknown ids are ignored."""
    refs = {e["id"]: e["ref"] for e in evidence}
    ids = list(dict.fromkeys(i for i in citations if i in refs))
    return (text + "".join(f" [{refs[i]}]" for i in ids)).strip(), ids


SOURCE_TAG = re.compile(r"\s*\[([A-Za-z0-9_./:#=,&-]{3,})\]")


def strip_unknown_sources(text: str, evidence: list[dict], earlier: list[str]) -> str:
    """Remove [source] tags the model wrote itself. Only sources from this turn's evidence, or ones an
    earlier reply already carried, are real; anything else is a fabricated citation."""
    real = {e["ref"] for e in evidence}
    for reply in earlier:
        real.update(m.group(1) for m in SOURCE_TAG.finditer(reply))
    return SOURCE_TAG.sub(lambda m: m.group(0) if m.group(1) in real else "", text).strip()


_FACT_TOKENS = re.compile(r"[A-Z][a-z]+ \d{1,2}\b|\d[\d,.]*\d|\d")


def add_missing_key_facts(answer: str, key_facts: list[str], evidence: list[dict]) -> str:
    """Append a key fact the reply left out (a date, number or threshold from the evidence). A fact is
    'covered' when every date/number in it already appears in the reply."""
    extra = []
    for fact in key_facts:
        text, cited = render(fact, evidence)
        tokens = _FACT_TOKENS.findall(MARKER.sub("", fact))
        if cited and tokens and not all(t in answer for t in tokens):
            extra.append(f"- {text}")
    return answer + ("\n\nAlso from the sources:\n" + "\n".join(extra) if extra else "")


_MONTHS = "January|February|March|April|May|June|July|August|September|October|November|December"
_DATE = re.compile(rf"\b(?:{_MONTHS}) \d{{1,2}}\b|\b\d{{4}}-\d{{2}}-\d{{2}}\b|\b\d+ (?:months?|weeks?|days?)\b")
_SENTENCE_END = re.compile(r"(?<=[.!?]) +")


def _stems(text: str) -> set[str]:
    return {w[:5] for w in re.findall(r"[a-z]{5,}", text.lower())}


def add_evidence_dates(answer: str, question: str, evidence: list[dict], limit: int = 2) -> str:
    """Append the evidence sentences that carry a date or duration the reply left out, when they sit next
    to words from the question (the sentence that asks 'how do promotions work' and the one that says
    'effective April 1' are neighbours). Does not rely on the model remembering to list them."""
    wanted, extra = _stems(question), []
    for row in evidence:
        sentences = _SENTENCE_END.split(row["text"].replace('\\"', '"'))
        for i, sentence in enumerate(sentences):
            dates = _DATE.findall(sentence)
            near = " ".join(sentences[max(0, i - 1):i + 1])
            if dates and wanted & _stems(near) and not all(d in answer for d in dates):
                extra.append(f"- {sentence.strip(' \"{}')} [{row['ref']}]")
    extra = list(dict.fromkeys(extra))[:limit]
    return answer + ("\n\nAlso from the sources:\n" + "\n".join(extra) if extra else "")


def drop_closed_topic_sentences(text: str, earlier: list[str], closed_tools: set[str]) -> str:
    """A closed topic stays out of later replies. Any sentence that carries a record id the topic's tool
    produced earlier (T001 from a list_employee_tickets citation) is removed, so a recap cannot revive it."""
    ids = {tag.split(":", 1)[1] for reply in earlier for tag in TAG_PARTS.findall(reply)
           if ":" in tag and tag.split(":", 1)[0] in closed_tools}
    if not ids:
        return text
    kept = []
    for line in text.split("\n"):
        kept.append(" ".join(sent for sent in _SENTENCE_END.split(line) if not any(i in sent for i in ids)))
    return "\n".join(kept).strip()


TAG_PARTS = re.compile(r"\[([A-Za-z0-9_./:#=,&-]{3,})\]")


def _readable(text: str, limit: int = 400) -> str:
    """One evidence row as plain words: a document's body without markdown marks, a record as 'field: value'."""
    try:
        data = json.loads(text)
    except ValueError:
        return text[:limit]
    if not isinstance(data, dict):
        return text[:limit]
    if isinstance(data.get("text"), str):
        body = re.sub(r"[#*`|]+", " ", data["text"])
        return re.sub(r"\s+", " ", body).strip()[:limit]
    return ", ".join(f"{k}: {v}" for k, v in data.items() if v not in (None, ""))[:limit]


def extractive_fallback(evidence: list[dict], gaps: list[str]) -> str:
    """When the model's reply cannot be trusted, say only what the evidence says."""
    lines = [f"- {_readable(e['text'])} [{e['ref']}]" for e in evidence[:5]]
    text = "I could not produce a reliable summary, so here is what the records say:\n" + "\n".join(lines)
    return text + ("\nNot found: " + "; ".join(gaps) if gaps else "")


def error_status(errors: list[str]) -> str:
    """Refusals for this caller are `blocked`; anything else (outage, loop limit) is `failed`."""
    return "blocked" if errors and all(any(h in e for h in PERMISSION_HINTS) for e in errors) else "failed"


def build_checklist(evidence: list[dict], blockers: list[dict], status: str) -> dict | None:
    """The typed onboarding checklist, built from onboarding-task rows, never from model prose.
    Each item cites its task row; a blocked item carries the reason found, or says none was found."""
    reasons = {b["task_id"]: b for b in blockers}
    items, employee = [], None
    for e in evidence:
        if e["tool"] != "list_onboarding_tasks":
            continue
        employee = employee or e["args"].get("employee_id")
        row = json.loads(e["text"]) if e["text"].startswith("{") and e["text"].endswith("}") else None
        if not row or "task_id" not in row:
            continue
        blocker = None
        if row.get("status") == "blocked":
            found = reasons.get(row["task_id"])
            blocker = found["reason"] if found else "Marked blocked; no reason is recorded in the task or related records."
        items.append(ChecklistItem(task=row.get("description", row["task_id"]), status=row.get("status", "unknown"),
                                   owner=row.get("owner_group"), blocker=blocker, sources=[e["ref"]]))
    if not items or not employee:
        return None
    return OnboardingChecklist(employee_id=employee, status=status, items=items,
                               reason=f"{sum(i.status == 'blocked' for i in items)} blocked of {len(items)} tasks.").model_dump()
