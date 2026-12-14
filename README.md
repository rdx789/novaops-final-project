# NovaOps final project

One agent for two scopes, Maya (HR and onboarding) and Webex (IT operations), plus two standalone workflows, Vendor and Renewal.
Every file name below is a link: it opens the file. [SUBMISSION.md](SUBMISSION.md) has the Langfuse trace ids and the scope table.

| Workflow | Kind | Entry point | Diagram |
| -------- | ---- | ----------- | ------- |
| Maya, HR and onboarding | agent, one graph | [`run_turn`](agent/app.py) | [GRAPH.md](GRAPH.md) |
| Webex, IT operations | agent, same graph, with an approval gate | [`run_turn`](agent/app.py), [`resume_with_approval`](agent/app.py) | [GRAPH.md](GRAPH.md) |
| Vendor, CRM extraction | standalone, synchronous function | [`extract_vendor`](vendor/extract.py) | [vendor-diagram.md](vendor-diagram.md) |
| Renewal, contract renewal | standalone, asynchronous (schedule, then events) | [`schedule`, `handle_decision_event`, `handle_provider_reply`](renewal/workflow.py) | [renewal-diagram.md](renewal-diagram.md) |

## Where each claim is implemented

Each row says what is claimed, the file that does it, and the test that checks it. Tests run offline unless marked.

### The agent (Maya and Webex)

| Claim | Implemented in | Checked by |
| ----- | -------------- | ---------- |
| One graph; the plan step is the router and picks intent and scope | [agent/graph.py](agent/graph.py), [agent/planner.py](agent/planner.py) | [tests/test_planner.py](tests/test_planner.py), [tests/test_wiring.py](tests/test_wiring.py) |
| Caller id and group are application inputs. The thread id embeds the caller, so another caller cannot reach it | [`run_config` in agent/graph.py](agent/graph.py), [agent/app.py](agent/app.py) | [tests/test_gate.py](tests/test_gate.py) (two callers get different thread ids) |
| The server re-checks the caller on every tool; HR-only and staff-only tools refuse other groups | [server/server.py](server/server.py) (`_require_group`, `_require_own_or_staff`) | [tests/test_server_auth.py](tests/test_server_auth.py) |
| Permission is a retrieval filter: documents carry an `audience`, applied in the index query before top-k | [server/rag.py](server/rag.py) (`search`) | [tests/test_rag_audience.py](tests/test_rag_audience.py) |
| Maya never writes; she ends at a typed handoff with status `pending` | [agent/graph.py](agent/graph.py) (`loadout`, `resolve_handoff`) | [tests/test_gate.py](tests/test_gate.py) |
| The write gate: a write is released only against a recorded approval for that exact request, otherwise it fails closed | [`release_write` in agent/graph.py](agent/graph.py), [server/db.py](server/db.py) (`create_access_request`) | [tests/test_gate.py](tests/test_gate.py), [tests/test_approvals.py](tests/test_approvals.py) |
| A pending approval survives the process dying and resumes from a SQLite checkpoint | [agent/app.py](agent/app.py) (`build_app_graph`), [agent/graph.py](agent/graph.py) (`interrupt`) | [evals/test_idempotency_and_restart.py](evals/test_idempotency_and_restart.py) |
| Replaying a request creates no second row | [server/db.py](server/db.py) (`write_approvals.idempotency_key`, `create_access_request`) | [evals/test_idempotency_and_restart.py](evals/test_idempotency_and_restart.py), [tests/test_approvals.py](tests/test_approvals.py) |
| Answers cite evidence; fabricated source tags are dropped | [agent/answer.py](agent/answer.py) (`render`, `strip_unknown_sources`) | [tests/test_read_path.py](tests/test_read_path.py) |
| Every run ends in exactly one status: `completed`, `blocked`, `pending`, `needs_human` or `failed` | [agent/app.py](agent/app.py), [agent/answer.py](agent/answer.py) (`error_status`) | [tests/test_gate.py](tests/test_gate.py), [tests/test_wiring.py](tests/test_wiring.py) |
| Transient failures are retried, auth and validation errors are not | [agent/mcp_client.py](agent/mcp_client.py), [agent/models.py](agent/models.py), [server/rag.py](server/rag.py) | [tests/test_retry.py](tests/test_retry.py), [tests/test_embed_retry.py](tests/test_embed_retry.py) |
| Limits on one turn: oversized tool results, the token meter, the plan log | [agent/usage.py](agent/usage.py), [agent/planlog.py](agent/planlog.py) | [tests/test_boundaries.py](tests/test_boundaries.py) |
| Langfuse tracing with caller, scope, status and request id; an off switch | [agent/app.py](agent/app.py) (`tracing_on`, `_traced`) | [tests/test_tracing.py](tests/test_tracing.py) |

### Vendor (standalone, synchronous)

| Claim | Implemented in | Checked by |
| ----- | -------------- | ---------- |
| A document goes in, a validated record with follow-up questions comes out in the same call | [vendor/extract.py](vendor/extract.py) (`extract_vendor`) | [tests/test_vendor.py](tests/test_vendor.py) |
| The tool schema comes from the shared JSON schema; required fields come from its `x-crm-required` marks | [vendor/extract.py](vendor/extract.py), [the schema](data/workflows/vendor/schemas/vendor_extraction_result.schema.json) | [tests/test_vendor.py](tests/test_vendor.py) |
| The model proposes, code decides: missing fields are computed from nulls, one question per gap, then schema validation | [vendor/extract.py](vendor/extract.py) (`build_result`) | [tests/test_vendor.py](tests/test_vendor.py) |
| One forced tool call, temperature 0, 3 attempts on transient errors only | [forced_tool.py](forced_tool.py) | [tests/test_vendor.py](tests/test_vendor.py) |
| Live: 0, 1 and 2 missing fields on the three supplied sources | [evals/run_vendor.py](evals/run_vendor.py) (needs Bedrock) | the trace ids in [SUBMISSION.md](SUBMISSION.md) |

### Renewal (standalone, asynchronous)

| Claim | Implemented in | Checked by |
| ----- | -------------- | ---------- |
| A schedule finds over-seat contracts in the 90-day window and asks the approver once | [renewal/workflow.py](renewal/workflow.py) (`schedule`) | [tests/test_renewal.py](tests/test_renewal.py) |
| Only the approver can decide; each event id is handled once | [renewal/workflow.py](renewal/workflow.py) (`handle_decision_event`), [renewal/store.py](renewal/store.py) (`processed_events`) | [tests/test_renewal.py](tests/test_renewal.py) |
| The model only proposes a decision from the provider's email; code validates it | [renewal/extract.py](renewal/extract.py), [renewal/workflow.py](renewal/workflow.py) (`validate_proposal`) | [tests/test_renewal.py](tests/test_renewal.py) |
| Only a final, matching reply within the Finance threshold changes the database. Conditional, rejected and ambiguous replies change nothing | [renewal/workflow.py](renewal/workflow.py) (`handle_provider_reply`, `NOT_FINAL`) | [tests/test_renewal.py](tests/test_renewal.py) |
| Replaying any event leaves one update and one notification per recipient. Stages survive a process restart | [renewal/store.py](renewal/store.py), [renewal/ports.py](renewal/ports.py), [renewal/scenario.py](renewal/scenario.py) | [tests/test_renewal.py](tests/test_renewal.py) |
| Email and notification go through ports, here mocks that read fixture files | [renewal/ports.py](renewal/ports.py) | [tests/test_renewal.py](tests/test_renewal.py) |

### Packaging (Lesson 14: API, worker, containers)

| Claim | Implemented in | Checked by |
| ----- | -------------- | ---------- |
| Thin HTTP entry points; malformed, blank, oversized or wrongly-scoped input is refused (422) before any agent code runs | [api/schemas.py](api/schemas.py), [api/app.py](api/app.py) | [tests/test_api.py](tests/test_api.py) |
| Each terminal status maps to an honest HTTP code: `blocked` and `needs_human` are answers (200), `pending` is 202, `failed` is 503 with `Retry-After`, a slow turn is 504 | [api/app.py](api/app.py) (`STATUS_CODE`, module docstring) | [tests/test_api.py](tests/test_api.py) |
| The agent code does not depend on HTTP: the API adapts a runtime that scripts can call directly | [api/runtime.py](api/runtime.py) | [tests/test_api.py](tests/test_api.py) (`RuntimeTests`) |
| The caller's group comes from the directory over MCP, never from the request body | [server/server.py](server/server.py) (`caller_group`), [api/runtime.py](api/runtime.py) | [tests/test_api.py](tests/test_api.py) |
| Bounded concurrency (work waits for a slot) and two clocks: a wait for a slot ends as 503, a slow turn as 504 and keeps its slot until it really ends | [api/app.py](api/app.py) (`run_bounded`) | [tests/test_api.py](tests/test_api.py) (`Limits`) |
| `/health` is cheap and dependency-free; `/ready` asks MCP (and the gateway) on every call, so it can go red again. Neither spends a token | [api/app.py](api/app.py) | [tests/test_api.py](tests/test_api.py) (`Probes`) |
| The approval decision has its own entry point, and a handoff is delivered by IT staff only | [api/app.py](api/app.py) (`/approvals/resume`, `/handoffs/deliver`), [api/runtime.py](api/runtime.py) | [tests/test_api.py](tests/test_api.py) |
| Renewal runs as a separate worker entry point (event plane, not request plane), one database file per fixture on a volume, health by heartbeat | [worker/renewal_worker.py](worker/renewal_worker.py) | [tests/test_worker.py](tests/test_worker.py) |
| Model calls can go through one LiteLLM gateway: `MODEL_BACKEND=gateway` in the agent seam and the forced-tool call | [agent/models.py](agent/models.py) (`get_model`), [forced_tool.py](forced_tool.py) | [tests/test_gateway.py](tests/test_gateway.py) |
| The gateway has one approved alias and no wildcard route | [docker/gateway-config.yaml](docker/gateway-config.yaml) | [tests/test_containers.py](tests/test_containers.py) |
| Only the gateway and MCP are given AWS variables; the API and worker get none. MCP keeps embedding access (retrieval embeds each query) | [compose.yaml](compose.yaml) | [tests/test_containers.py](tests/test_containers.py) |
| Four images from one Dockerfile, non-root, tagged with the commit, requirements split per image, the API image has no corpus | [Dockerfile](Dockerfile), [docker/](docker/), [.dockerignore](.dockerignore) | [tests/test_containers.py](tests/test_containers.py) |

### Evaluation and observability

| Claim | Implemented in | Checked by |
| ----- | -------------- | ---------- |
| The golden set is scored per turn, with scores attached to the Langfuse trace | [evals/score_golden.py](evals/score_golden.py), [evals/run_all_golden.py](evals/run_all_golden.py), [GOLDEN-DATASETS.json](GOLDEN-DATASETS.json) | [evals/test_score_golden.py](evals/test_score_golden.py), [evals/test_checks.py](evals/test_checks.py) |
| Four Langfuse judges (completeness, correctness, faithfulness, overstatement) and a gap-filler for throttled ones | [evals/register_judges.py](evals/register_judges.py), [evals/judge_fill.py](evals/judge_fill.py), [evals/judge_prompts/](evals/judge_prompts/) | [evals/test_judge_fill.py](evals/test_judge_fill.py) |
| The submission run executes `EVALUATION-INPUTS.yaml` once and records the trace ids | [evals/run_submission.py](evals/run_submission.py), [EVALUATION-INPUTS.yaml](EVALUATION-INPUTS.yaml) | [SUBMISSION.md](SUBMISSION.md) |

More on the eval scripts: [evals/README.md](evals/README.md).

## Run it without any UI

The core logic is plain functions. Nothing here needs a web page or a chat window.

Setup (developed and tested with Python 3.14):

```bash
python -m venv .venv
.venv/bin/pip install -r requirements.txt
cp .env.example .env     # then fill in your own AWS and Langfuse keys; .env is not tracked
```

Offline tests (no network, no keys):

```bash
.venv/bin/python -B -m unittest discover -s tests -q
.venv/bin/python -B -m unittest discover -s evals -q
```

Vendor, a function call (needs Bedrock):

```python
from vendor import extract_vendor

record = extract_vendor(open("data/workflows/vendor/sources/procurement_email_chain.md").read(), "procurement_email_chain")
print(record["missing_required_fields"], record["follow_up_questions"])
```

Renewal, the whole scenario in one call (needs Bedrock for the extractor). Fixture ids are `webex_renewal_approved`, `webex_renewal_conditional`, `webex_renewal_rejected` and `webex_renewal_ambiguous`:

```python
from renewal.scenario import run_scenario

result = run_scenario("webex_renewal_approved")
print(result["replay_safe"], result["stages"]["reply"])
```

The agent, in two terminals (needs Bedrock; the server holds an in-memory database that resets on restart):

```bash
cd server && ../.venv/bin/python -B server.py          # MCP server on http://127.0.0.1:9876/mcp
```

```python
from agent import app
from server import db   # run from the project root with server/ on sys.path

graph = app.build_app_graph("checkpoints.sqlite")
caller = "E004"
print(app.run_turn(graph, caller, db.caller_group(caller), "thread-1", "What is the VPN setup process?"))
```

The same entry points are used by [evals/run_submission.py](evals/run_submission.py), which can be run by item:
`.venv/bin/python -B evals/run_submission.py --only vendor` (or `renewal`, `maya`, `webex`).

### As containers (Lesson 14)

Needs Docker with Compose v2 and the AWS keys and `LITELLM_MASTER_KEY` (any long random string) in `.env`.
```bash
export GIT_SHA=$(git rev-parse --short HEAD)           # the images are tagged with the commit they were built from
docker compose up --build -d                           # mcp, gateway, api, worker
curl -s localhost:8000/ready                           # {"status":"ready","mcp":"ok","gateway":"ok"}
curl -s localhost:8000/turn -H 'content-type: application/json' \
  -d '{"caller_id":"E004","thread_id":"t1","message":"What is the VPN setup process?"}'
docker compose exec api env | grep -c AWS_             # 0: the API container holds no AWS variables, and still answers
docker compose down                                    # add -v to also delete the volumes (checkpoints, renewal databases, index cache)
```
The interactive API page is at `http://localhost:8000/docs`. A handoff from Maya is delivered with `POST /handoffs/deliver`
(IT staff only) and decided with `POST /approvals/resume` (`handoff_key` names the waiting request).
Langfuse tracing is off in the containers unless you set `NOVAOPS_LANGFUSE=on` with the Langfuse keys.

### On Windows (PowerShell)

These are the same steps with Windows paths and PowerShell syntax. **I developed and tested on macOS only; this section is untested.**
The only differences are the venv path (`.venv\Scripts\python`) and shell syntax. Git Bash can also run every command above unchanged.

```powershell
python -m venv .venv
.venv\Scripts\pip install -r requirements.txt
Copy-Item .env.example .env                              # then fill in your own AWS and Langfuse keys
.venv\Scripts\python -B -m unittest discover -s tests -q   # offline tests: no network, no keys
.venv\Scripts\python -B -m unittest discover -s evals -q

cd server; ..\.venv\Scripts\python -B server.py           # MCP server on http://127.0.0.1:9876/mcp
```

Containers (Docker Desktop with Linux containers; put `LITELLM_MASTER_KEY=` and any long random value in `.env`):

```powershell
$env:GIT_SHA = (git rev-parse --short HEAD)
docker compose up --build -d
Invoke-RestMethod http://localhost:8000/ready
Invoke-RestMethod http://localhost:8000/turn -Method Post -ContentType 'application/json' `
  -Body '{"caller_id":"E004","thread_id":"t1","message":"What is the VPN setup process?"}'
docker compose exec api env | Select-String '^AWS_'      # prints nothing: the API container holds no AWS variables
docker compose down
```

If a dependency has no wheel for your Python version, install a Python version it supports (the project was run on 3.14).

## Repository map

| Path | Contents |
| ---- | -------- |
| [agent/](agent/) | The LangGraph agent: planner, graph, answer loop, MCP client, tracing |
| [server/](server/) | The MCP server: tools, SQLite database, retrieval index |
| [vendor/](vendor/) | Vendor extraction |
| [renewal/](renewal/) | Renewal workflow: store, ports, extractor, stages, scenario |
| [api/](api/) | The HTTP API: contract, status mapping, probes, and the runtime it adapts |
| [worker/](worker/) | The Renewal worker |
| [Dockerfile](Dockerfile), [compose.yaml](compose.yaml), [docker/](docker/) | Images (mcp, api, worker, gateway), the stack, per-image requirements, gateway config |
| [forced_tool.py](forced_tool.py) | Shared forced-tool call used by Vendor and Renewal (Bedrock, or the gateway) |
| [data/](data/) | The supplied seed database, documents, and workflow fixtures |
| [tests/](tests/) | Offline unit tests |
| [evals/](evals/) | Eval scripts, judges, and their tests; run results are in [evals/results/](evals/results/) |
| [CLAUDE.md](CLAUDE.md) | Build conventions: Bedrock Converse in one function, config from `.env` |

## Known limits

- Renewal runs on its own file-backed SQLite copy of the seed. The agent's MCP server keeps its database in memory.
- Nothing schedules Renewal or receives its events. The scenario runner plays them in order, and the email and notification adapters are mocks.
- The Langfuse judges score Maya and Webex turns only. Vendor and Renewal traces carry deterministic scores.
- Containers: the MCP server keeps AWS embedding access, so "no application container holds model credentials" holds for the API and worker, not for MCP.
- The caller id in a request is taken as given: the API has no authentication. A deployment would put it behind an identity layer that sets it.
- The MCP server's business database is in memory (writes are lost when it restarts). Agent checkpoints and the Renewal databases are on volumes.
- The Renewal worker is a demonstration: a timer, fixture events and mock adapters. Nothing deploys to a cloud; the stack runs on one machine with Compose.
- A turn that times out (504) may still finish; the conversation should be checked before it is resent.

More in section 6 of [SUBMISSION.md](SUBMISSION.md).
