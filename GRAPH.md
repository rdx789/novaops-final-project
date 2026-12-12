# Proposed graph — Maya (HR scope) and Webex (IT scope) on one agent

The graph as built (updated 2026-12-07), from `project/PROJECT-DESCRIPTION.md`, `GOLDEN-DATASETS.json`, what
maya-3 and the Lesson 11 Webex agent already do, and a review of the other build in
`Devops_Experts_final_progect/code` (called "the PyCharm build" below). Code: `agent/graph.py`.

## Rules the shape comes from

- One graph. The **classify step is the router** (no router above it). It picks an intent and a
  scope (`maya` or `webex`); the scope decides which tools are visible.
- Caller id, group and "is a manager" are **application inputs**, never model output.
  A caller is a manager when some employee's `manager_id` is their id (spec §12).
- Permission is a **retrieval filter** (audience) applied by the server's search tools in the index
  query before the top-k limit, never a refusal written after the fact. `forbidden_sources` is checked on what reached
  the model.
- Maya never writes and never pauses: she ends at a typed handoff (status `pending`). The Webex side
  releases a write only against a **recorded approval** (`interrupt()` plus a durable SQLite
  checkpointer), never against a model-inferred "go ahead".
- Every write is idempotent. Every run ends in exactly one `status`
  (`completed | blocked | pending | needs_human | failed`) and the answer text agrees with it.
- Evidence is cited: every finding carries evidence ids; uncited findings are dropped.
- A conversation thread belongs to one caller; another caller reusing the thread id is refused.

## Diagram

```mermaid
flowchart TD
    S([START]) --> CTX[context<br/>app-owned: caller, group, is_manager,<br/>thread_id, request_id, pinned clock]
    CTX -->|incoming typed handoff| ACC[accept_handoff<br/>validate HandoffIntent]
    CTX --> PLAN[plan = classify<br/>LLM + deterministic repair<br/>intent, scope, constraints, closed topics,<br/>requires_tools]
    PLAN -->|planner failed| COMPOSE
    PLAN -->|file_request| HAND[handoff<br/>resolve employee, derive idempotency key]
    PLAN --> SEL[select_tools<br/>loadout by caller group and closed topics<br/>none for recap or draft]
    SEL --> ANS[answer<br/>bounded tool loop, round 1 must look up<br/>guessed employee ids refused]
    ANS --> DIST[distill<br/>cited reply with E# markers<br/>scope pass on pasted threads]
    DIST --> FIN[finalize<br/>status, checklist with blockers]
    FIN --> COMPOSE
    HAND -->|Maya or HR/regular caller| COMPOSE
    HAND -->|IT caller, scope webex| DIAG
    ACC --> DIAG[diagnose<br/>seats, open ticket, open request<br/>facts only, reads fail independently]
    DIAG --> APPR{{approval gate<br/>interrupt + SqliteSaver<br/>status = pending}}
    APPR -->|recorded approval, after restart too| WRITE[write release<br/>create_access_request<br/>idempotent, audit_log]
    APPR -->|rejected| REJ[rejected]
    WRITE --> COMPOSE
    REJ --> COMPOSE
    COMPOSE[compose<br/>render citations, drop fabricated tags,<br/>drop closed-topic sentences, add missing dates]
    COMPOSE --> E([END<br/>trace: caller, scope, tool sequence, status, request id])
```

## Nodes

| Node | Owns | Reuse from |
|---|---|---|
| context | caller, group, `is_manager`, thread id, request id, clock pinned to 2026-07-01 | new (manager rule is new) |
| plan | intent, scope, constraints, memory; rules for recall, draft-only, closing, explicit source | maya-3 `plan_current_turn`, `policy.py` |
| (retrieval) | not a node: the server's `search_*` tools filter by `audience` in the index query before top-k (`manager_playbook` = managers only); the answer loop calls them | PyCharm `rag.search(is_manager)` |
| select tools | per-scope and per-group loadout; `WRITE_TOOLS` never in Maya's set; HR-only and inventory tools hidden from other groups | maya-3 `LOADOUTS`; PyCharm `scope` |
| answer + tools | choose catalogue statements or reads; bounded read rounds | maya-3 `answer_or_handoff`, `execute_reads` |
| distill | findings, conflicts and gaps, each with evidence ids; drop uncited items | PyCharm `DistilledEvidence` |
| finalize | typed result, status, citations; `access_granted: Literal[False]`; `approval` set by the graph from stored state | maya-3 `structured_response`; PyCharm `AccessDecision` |
| handoff / accept_handoff | one typed Maya → Webex intent, replay-safe; `app.consume_handoff` delivers it on thread `handoff:<key>` | maya-3 `ports.py`, `dispatch_webex` |
| diagnose | read seats, open ticket and open request for the system; report the 42-of-40 gap; reuse T001 / AR001 | Lesson 11 Webex agent (`list_employee_access_requests`, duplicate guard) |
| approval gate | pause and persist; resume on a recorded approval | new in this form (Lesson 9 `interrupt()`); PyCharm only stubs it |
| write release | the only function that can release a write; fail closed | maya-3 `write_gate.py`, rebuilt around approvals |
| compose | grounded wording, validation, fallback | maya-3 `compose.py` |
| checkpointer | `SqliteSaver` wrapped so a thread is bound to `(caller_id, group)` | PyCharm `CallerBoundCheckpointer` around `SqliteSaver` |

## Datasets and grading

The only dataset is `GOLDEN-DATASETS.json` (9 sessions, 20 single-turn cases, 5 retrieval
expectations, 4 rubrics). maya-3's `maya.json` and the Lesson 11 `webex.json` are not used.

- **Binding fields (strict):** `required_facts`, `forbidden_facts`, `forbidden_tools`,
  `forbidden_sources`, `expected_sources`, `should_use_tools`.
- **Illustrative fields (soft, mapped once in our scorer):** `expected_tools`, `optional_tools`,
  `sequence`, `arg_checks`, `expected_intent`, `expected_route`. A tool-name mismatch is not a
  failure. Do not loosen a binding field.
- maya-3 results on the golden file, for reference: S1 3/4, S2 11/12, S3 8/9, S9 2/5, 1/5, 1/5.
  The S1 t01 and S3 t07 failures were tool-name drift, the S2 t10 failure was the handoff format,
  S9 t01 and t05 were real. Fixes in maya-3 that exist only to satisfy `maya.json` tool names are
  not carried over.
- Webex has little to develop against (S8 and a few single-turn cases), so restart and
  idempotency evals matter more than the golden score.

## New work and where it stands (2026-12-07)

1. Audience filter in the index query, manager rule in `context` — **done** (S9 passes).
2. Own scorer for the binding fields — **done** (`evals/score_golden.py`).
3. Durable approval: `SqliteSaver`, an approvals row as the release condition, caller-bound thread ids, restart test — **done**.
4. Own evals under `evals/` — **done** except the wrong-renewal-run pairing (no renewal workflow exists).
5. Full corpus ingest (102 documents) — **not verified in this note**.
6. A tool that reports the W-I-02 gap — **done** (`list_team_software_access`).
7. Own-account Maya (S9) — **done**.
8. Terminal `status` on every result and a trace tag per run — **done** (Langfuse span metadata).

Live results: golden S2 12/12 and S9 5/5 on three consecutive runs; `evals/run_session_checks.py` clean on 5 runs.

## What not to copy from the PyCharm build

- The regex chain in `decide` (`answers.py`, about 1000 lines of request-specific answer
  builders). It is the same trap maya-3 fell into: fixes tied to individual test phrasings.
  Keep `compose` with validation instead.
- The straight-line wiring with no branches. It hides scope and tool order in the trace.
- The unfinished approval resume (`eval/run.py` expects `__interrupt__`, but the agent never
  calls `interrupt()`).

## Review of 2026-12-06 and what changed

- **Stale state:** `handoff`, `plan`, `scope` and `intent` now reset at the start of every run (a later
  turn on a thread used to inherit the last handoff).
- **Handoff builder is real:** the planner proposes employee, system and reason; code resolves the
  employee (a shared first name asks which one, "self" means the caller) and derives the idempotency key.
  A file request goes `plan -> handoff`; from there an IT caller continues to `diagnose -> gate`, anyone else ends (Maya proposes, never files).
- **Pending status:** `diagnose` sets `status = pending` before the gate, so a paused run reports it, with the seat gap and the reused records.
- **Idempotency:** approvals are recorded once per request key; a used approval returns the request it
  created; the write is safe to retry on transient network errors.
- **`AccessDecision`** now separates observed facts, actions taken, next steps and the blocking reason.
- **Planner:** extraction fields are required (optional ones were filled about 1 time in 3); a negated
  "do not file ... until I say go ahead" is no longer read as a go-ahead.
- **App entry points** (`agent/app.py`): `run_turn` refuses a new message on a paused thread;
  `resume_with_approval` records the approval on the server, then resumes. Both put caller, group,
  scope, status and request id on the Langfuse span.

## Open decisions (2026-12-07)

- Whether `compose` stays at its current size: it now also drops fabricated citations and closed-topic sentences.
- Langfuse trace check and `EVALUATION-INPUTS.yaml` have not been run.
