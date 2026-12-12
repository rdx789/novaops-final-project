# evals

Run from the project root. Offline checks need no network; live ones need the MCP server and Bedrock.

| File | Needs | What it proves |
|---|---|---|
| `test_checks.py` | nothing | The three per-turn checks fail on bad transcripts, not only pass on good ones. |
| `test_idempotency_and_restart.py` | nothing (real SQL, real graph, stubbed planner) | Nothing is written before an approval; a rejection writes nothing; replaying a request on a new thread creates no second row and one audit event; a pending approval survives the process dying (new graph, same checkpoint file) and then files exactly once. |
| `run_session_checks.py` | server + Bedrock | Replays golden S2: the turn-1 freeze is held and shapes turn 9; the date and place reach the turn-12 summary; Rachel's ticket branch, closed on turn 5, is never queried again and is absent from the summary; every lookup cites what it retrieved and nothing else. |
| `score_golden.py S2 S9 ...` | server + Bedrock | The binding fields of `GOLDEN-DATASETS.json`, one score per check (`fact_recall`, `forbidden_avoided`, `sources_retrieved`, `handoff_status`, `tool_use`), then `turn_score` (mean of the checks that apply) and `turn_passed`. With tracing on they are pushed to the turn's Langfuse trace under fixed ids, so re-scoring replaces them. Prints model calls and exact tokens per session. |
| `register_judges.py [--enable]` | Langfuse keys | Creates the four judges (prompts in `judge_prompts/`) and their rules. Each fires only where it can say something true: faithfulness on turns that retrieved evidence, overstatement on turns that proposed or filed a write. |
| `judge_fill.py --minutes 60` | Langfuse keys + Bedrock | Scores the spans whose Langfuse judge was throttled by Bedrock, only for the judges that apply to that span (same routing as the rules), with the evaluator's own prompt and model; API-source scores, never invented. |
| `compare_checks_judges.py --minutes 60` | Langfuse keys | Per-judge means and the turns where a check and a judge disagree (judge stricter, check stricter): the candidates for the write-up. |
```bash
.venv/bin/python -B -m unittest discover -s evals -q          # offline
cd server && ../.venv/bin/python -B server.py                 # then, in another shell:
.venv/bin/python -B evals/run_session_checks.py
.venv/bin/python -B evals/score_golden.py S2 S9
```

Langfuse tracing: development runs set `NOVAOPS_LANGFUSE=off` (the eval scripts and `tests/test_wiring.py` do it for you) so they do not spend the free plan's 50K units. Set `NOVAOPS_LANGFUSE=on` for the submission run.

Plan log and tokens: `NOVAOPS_PLAN_LOG=plans.jsonl` records every planner call (exact input and output) for replaying a planner change. Every turn result carries `usage` (model calls and input/output tokens from the provider), with tracing on or off.

Not covered: the wrong-renewal-run pairing check. The project has no renewal workflow (optional Workflow 4), so there is nothing to pair a provider reply against.
