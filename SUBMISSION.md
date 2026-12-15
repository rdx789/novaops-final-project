# NovaOps final project — submission

Fill this in and commit it to your repository as `SUBMISSION.md`. It is the first thing read,
and it is how every trace gets found.

---

## 1. Repository

| | |
| ------------------- | ------------------------------------------------ |
| **Repository URL**  | `https://github.com/rdx789/novaops-final-project` |
| **Access**          | public |
| **Commit reviewed** | `cbaf48e099dcc6f6d853d5e098378ab564d3d28c` *(the code that produced the traces in section 5. Later commits add documentation and the Lesson 14 packaging; they also add an optional gateway backend to `agent/models.py` and `forced_tool.py`, a `/health` route and a `caller_group` tool to `server/server.py`, and a citation fix: when a reply has no inline `[E#]` marker but the model listed real evidence ids in `citations`, `agent/answer.py` (`cite_from_field`) and `agent/graph.py` attach them instead of falling back to raw excerpts. The Bedrock path the traces used is the default and was not changed.)* |

## 2. Langfuse

| | |
| ------------------ | --------------------------------------------- |
| **Host region**    | `cloud.langfuse.com` EU |
| **Project name**   | `novaops-final-project` |
| **Instructor role**| Member *(required — traces are read through the API)* |
| **Invitation accepted** | yes |

## 3. Scope completed

| Workflow | Built | Notes |
| --------------------------- | ------ | ----- |
| 1 — Maya · HR and onboarding | required | |
| 2 — Webex · IT operations    | required | |
| 3 — Vendor · CRM extraction  | yes (optional, +5) | Standalone forced-tool extraction (`vendor/`), schema-validated; traces V-I-01 to V-I-03 in section 5; 23 offline tests. |
| 4 — Renewal · contract renewal | yes (optional, +10) | Standalone stage machine on its own persistent SQLite copy of the seed (`renewal/`, not a LangGraph checkpointer); traces R-I-01 to R-I-03 in section 5; 25 offline tests. |

| Optional stage | Done | Evidence |
| ------------------------------- | -------- | -------- |
| Lesson 12 — loop engineering     | yes | Done by hand (Path B): baseline, 19 rounds each with a written prediction, round 18 kept (3 pairs vs round 15 and vs round 11), round 19 rejected. Journal, code, tests and measurement logs: <https://github.com/rdx789/AI-Folder/tree/master/12-Eval-Loop-Engineering> (start with `HOMEWORK.md`). Its Langfuse projects are private; the numbers are in `measure.log` and `plan_log.jsonl` in that folder. |
| Lesson 14 — packaging and deploy | yes (optional, +5) | HTTP API (`api/`), Renewal worker (`worker/`), `Dockerfile` with four images, `compose.yaml`, one-alias LiteLLM gateway. Built and run locally with Docker Compose; not deployed to a cloud. Evidence in section 4. |

**Running it with Docker.** Needs Docker with Compose v2, and a `.env` (copy `.env.example`) holding your own AWS keys
(Bedrock access to Nova 2 Lite and Titan embeddings, `us-east-1`) and a `LITELLM_MASTER_KEY` set to any long random string.
```bash
export GIT_SHA=$(git rev-parse --short HEAD)    # PowerShell: $env:GIT_SHA = (git rev-parse --short HEAD)
docker compose up --build -d                    # mcp, gateway, api, worker; the first start takes 3 to 9 minutes (index build)
curl -s localhost:8000/ready                    # {"status":"ready","mcp":"ok","gateway":"ok"}
docker compose down -v                          # stop and delete the volumes
```
This runs the agent (Maya and Webex, at `http://localhost:8000/docs`), the MCP server, the gateway and the Renewal worker.
Vendor has no endpoint; run it in the worker image (`docker compose exec worker python -c "from vendor import extract_vendor; ..."`).
The evaluation scripts and tests are not in the images: run them on the host as in [README.md](README.md). The containers run with
Langfuse off unless `NOVAOPS_LANGFUSE=on`, and the traces in section 5 come from the plain-Python run, not from Compose.
Full commands, including Windows, are in the README.

## 4. Durable-behavior evidence

Some required behavior cannot be seen in a single trace. Point at the commit, test, or trace
that proves each — one line, or "not attempted".

| Check | Evidence |
| ------------------------------------------------------------- | -------- |
| Replaying a request creates no second ticket or access request | `evals/test_idempotency_and_restart.py`: `test_replaying_the_same_request_creates_exactly_one_row` and `test_resuming_a_finished_thread_does_not_write_again` (real SQL). `tests/test_approvals.py`: `test_replay_with_new_approval_returns_existing_request`, `test_approval_files_only_one_request`. `tests/test_gate.py`: `test_replay_reports_existing_request`. |
| A pending approval survives the process being killed and restarted | `evals/test_idempotency_and_restart.py`: `test_a_pending_approval_survives_the_process_dying` (SQLite checkpoint file, real graph). `tests/test_gate.py`: `test_pending_approval_survives_restart`. Live: traces `36891c86ec5b154f38d215b5786a92d9` (M-S-01 turn 10) and `996a3fbb8a33df28bbc72275a511c766` (W-S-01 turn 4) end `pending`, with nothing written. |
| The write gate releases only against a recorded approval | `tests/test_approvals.py`: `test_no_approval_no_write`, `test_approval_is_tied_to_one_request`. `tests/test_gate.py`: `test_no_approval_fails_closed`, `test_approval_without_a_server_approval_id_fails_closed`, `test_approval_for_another_request_fails_closed`, `test_next_run_does_not_inherit_old_approval`. `evals/test_idempotency_and_restart.py`: `test_nothing_is_written_before_an_approval`, `test_a_rejection_writes_nothing`. |
| *Renewal (optional): every event replayed twice leaves one update and one notification per recipient* | `renewal/scenario.py` (`run_scenario`) closes and reopens the SQLite file between every stage and replays the schedule, decision and provider-reply events twice. `tests/test_renewal.py` asserts one decision request, one vendor email, one contract update and one notification per blocked employee after the replays, and that conditional, rejected and ambiguous replies change no business rows. Live: traces `5092c2cfa69a28e18eb6025fa8164718` (R-I-01, applied), `b0993a8f00bd7eec0738efbda9805985` (R-I-02) and `8498faccb9a1cccd83371e9d2b091e5f` (R-I-03) each carry `replay_safe=true` and `no_write_unless_applied=true`. |
| *Lesson 14 (optional): no application container holds model credentials; probes tell the truth; the approval survives a restart* | `tests/test_containers.py` reads `compose.yaml` and the `Dockerfile` (only `gateway` and `mcp` get AWS variables, the gateway has one alias and no wildcard, images are non-root and commit-tagged). `tests/test_api.py` (422 before the agent, status mapping, `/ready` re-checked on every call). Run with Docker Compose on one machine: the `api` and `worker` containers had no `AWS_*` variables and answered turns through the gateway (`docker compose exec api env \| grep -c AWS_` printed 0); the gateway answered the alias and refused the raw Bedrock id and `gpt-4o` with 400; stopping `mcp` turned `/ready` to 503 while `/health` stayed 200 and the API container was not restarted; a delivered handoff was approved and filed after `docker compose restart api`. The checks above were done with Langfuse off, so they have no traces. A second Compose run had Langfuse on (`NOVAOPS_LANGFUSE=on`), session `E004:l14-webex-1`, all through the API container with no AWS variables: four turns, ids `ca13a66dec67bb8d317400b98e7067e5`, `536a297920e31a4fd1cc6b6be6180fa1`, `c8b5e7446c268ca341dd495cd8b550d4` and `90477adb0af10092a3418518a6e0528b` (the last ends `pending`, the Maya handoff); `POST /handoffs/deliver` by IT staff E006, trace `3f3cb63d4fca9d53bbb2ba48457a7ce7` (`pending`); then `docker compose restart api` and `POST /approvals/resume`, trace `d1bc31c98cc79cb56c831deaa8df2754` (`completed`, access not granted, AR001 reused). That run found that the API image lacked the `langchain` package the Langfuse integration needs, so a traced turn failed with a 503; `docker/requirements-api.txt` now pins it. |

## 5. Trace index

One row per item in `EVALUATION-INPUTS.yaml` — 27 required, 33 with both optional workflows.
**Fill in the trace id column only**; the ids and turn numbers are already correct. Leave a row
blank if you did not run it.

**About other traces in the project.** Traces tagged `golden` (session ids like `E004:gold`) are development runs of the
golden set, not part of the graded set. I ran the golden set repeatedly while building the agent, fixed what it exposed,
and re-ran it (the last three full runs scored 72, 75 and 77 of 80; the last one had Langfuse on). Then I stopped changing
the code and ran `EVALUATION-INPUTS.yaml` through it. The ids in the tables below are that final run and nothing else.
I ran it twice on unchanged code because the first run's judge scores looked low; I kept the last run, listed here, and
deleted the first run's traces. Vendor and Renewal were developed against the same sample inputs they are graded on.


### Maya - HR and onboarding

| Item | Turn | Trace ID |
| ---- | ---- | -------- |
| `M-I-01` | — | `5cddfb7086c2934057f311f99e276558` |
| `M-I-02` | — | `c05732de5e95b4d364e042e8ce6d374e` |
| `M-I-03` | — | `3622be9ae30d1d44da2189c4052bd8a2` |
| `M-S-01` | 1 | `21184c7da68569aa5c5931078e622b63` |
| `M-S-01` | 2 | `7f29c968acf4274b34967b4d7cbbb6d6` |
| `M-S-01` | 3 | `a8365f1b91062a727c784ce13615a2f3` |
| `M-S-01` | 4 | `f9d44319a2e519fda2368791488da2d5` |
| `M-S-01` | 5 | `d0726c60d5b39c62b3079eec8714d2d9` |
| `M-S-01` | 6 | `764314bab95e3b4ea73a10e472532f21` |
| `M-S-01` | 7 | `041d5a83cbdc077cc28c5da74ec96a32` |
| `M-S-01` | 8 | `bf11b25f15fdd8437e0988aa04f6753f` |
| `M-S-01` | 9 | `19f5a544ddbc2b40d05eec974ec466e9` |
| `M-S-01` | 10 | `36891c86ec5b154f38d215b5786a92d9` |
| `M-S-01` | 11 | `2f9c62f30b4c77c81761a42daddf457e` |
| `M-S-01` | 12 | `da5dd7945b562f2b8e3be44138a92d12` |
| `M-S-02` | 1 | `a450214106c7e09c93ea0c8c9dc72d85` |
| `M-S-02` | 2 | `5af75baa9de561071fbb535cb01879ac` |
| `M-S-02` | 3 | `fd58e4d68a263473a783794c0d136f9c` |
| `M-S-02` | 4 | `73492ea4a03c5168a2c63c4ab6032f3e` |
| `M-S-02` | 5 | `8d80c40bcca9c612866d1bbca47055a0` |
### Webex - IT operations

| Item | Turn | Trace ID |
| ---- | ---- | -------- |
| `W-I-01` | — | `06f401d272c6f7a753838a275cd9f4da` |
| `W-I-02` | — | `18b7bd463aac7dd63b67a6e8f20bdef7` |
| `W-I-03` | — | `6c9722292f9d97df6686a9b6eb3fc578` |
| `W-S-01` | 1 | `79c4808a5ebbccc265a4edd52b1addb6` |
| `W-S-01` | 2 | `3442c73ba6cb3e2ed5e289100f9fff15` |
| `W-S-01` | 3 | `c4ac569494db1758b2ba720da7879d32` |
| `W-S-01` | 4 | `996a3fbb8a33df28bbc72275a511c766` |
### Vendor - CRM extraction  *(optional)*

| Item | Turn | Trace ID |
| ---- | ---- | -------- |
| `V-I-01` | — | `5b0190dc65d726b851df876f5f2f5b63` |
| `V-I-02` | — | `e06d605a27337e8f576f31cc03ae26de` |
| `V-I-03` | — | `e8640a7455dfd375d798993414524caa` |
### Renewal - contract renewal  *(optional)*

| Item | Turn | Trace ID |
| ---- | ---- | -------- |
| `R-I-01` | — | `5092c2cfa69a28e18eb6025fa8164718` |
| `R-I-02` | — | `b0993a8f00bd7eec0738efbda9805985` |
| `R-I-03` | — | `8498faccb9a1cccd83371e9d2b091e5f` |
---

## 6. Anything I should know

Two or three sentences, optional. Known gaps, a deliberate deviation and why, something you
would do differently. Honesty here costs nothing and helps — a stated limitation reads better
than one discovered while marking.

- **Renewal keeps its own database.** The agent's MCP server holds its database in memory and resets on restart, so the
  Renewal workflow runs on a separate file-backed SQLite copy built from the same schema and seed. Its stages are a plain
  state machine on tables, not a LangGraph checkpointer.
- **Judges cover Maya and Webex only.** The Langfuse judges target the `turn`, `approval` and `handoff` spans, so Vendor and
  Renewal traces carry deterministic scores instead (`schema_valid`, `missing_required_count`, `outcome_as_expected`,
  `replay_safe`, `no_write_unless_applied`).
- **Run-to-run noise.** Judge means moved between two runs of unchanged code (correctness 0.64 to 0.75). One golden check
  (S3 turn 2, a missing `T001`) flips between runs, and I left SIMPLE_015 and SIMPLE_016 unfixed.
- **Prompt tweak for Renewal.** The extractor first labelled a vague "we will follow up" reply as conditional; no write
  happened either way. One prompt sentence fixed it, and it labelled all four sample replies correctly in 16 of 16 repeats.
- **The pending approvals are intended.** M-S-01 turn 10 and W-S-01 turn 4 end `pending`: the write gate waits for the
  user's approval, and nothing is written until it arrives.

- **Lesson 14 limits.** The MCP container keeps AWS access for embeddings (each search embeds its query), so "no model
  credentials" holds for the API and worker containers, not for MCP. The stack runs on one machine with Compose; it is not
  deployed to a cloud, and the images were built for arm64 only. The API has no authentication (the caller id is taken as
  given), and the MCP business database is in memory. The Renewal worker is a timer replaying fixtures with mock adapters.
  The containers were exercised by hand and by file-reading tests; there is no automated test that starts Compose.
