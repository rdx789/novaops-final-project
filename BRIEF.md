# NovaOps final project: where to find everything

**Start here:** [`SUBMISSION.md`](SUBMISSION.md). It has the repository details, the Langfuse project, the scope table, the
durable-behaviour evidence and the trace index.

| What | Where |
| ---- | ----- |
| Repository (public) | https://github.com/rdx789/novaops-final-project, branch `main` |
| Code that produced the graded traces | commit `cbaf48e`; the later commits are listed in section 1 of `SUBMISSION.md` |
| Claim-to-code map | [`README.md`](README.md): each claim, the file that implements it, and the test that checks it |
| Langfuse | `cloud.langfuse.com` (EU), organisation `novaops-final-project`, project `novaops-final-project`. The instructor has the Member role. |
| Trace index | `SUBMISSION.md`, section 5: 33 ids (27 required plus Vendor and Renewal) |
| Scope built | Maya, Webex, Vendor (optional), Renewal (optional), Lesson 14 packaging (optional), Lesson 12 (optional) |
| Lesson 12 (by hand, Path B) | https://github.com/rdx789/AI-Folder/tree/master/12-Eval-Loop-Engineering. Read `HOMEWORK.md` first. Its runs are in the Langfuse project `novaops-12`, in the same organisation. |
| Lesson 14 traces | `SUBMISSION.md`, section 4, last row: a traced Compose run covering turns, handoff delivery, and an approval resumed after an API restart |

## What to read first for each claim

- **Write gate, approval and idempotency:** `SUBMISSION.md` section 4 lists the tests and traces. The M-S-01 turn 10 and
  W-S-01 turn 4 traces end `pending` on purpose, with nothing written.
- **Offline checks:** `python -m unittest discover -s tests -q` and `-s evals -q` need no network and no keys.
  At the last run, 267 tests passed in `tests/`.

## Known limits

More in section 6 of `SUBMISSION.md` and in the README's "Known limits".

- **Bedrock-dependent claims:** the Vendor and Renewal results and the Docker behaviour were not re-run when this brief was
  written. They rest on the trace ids and tests listed.
- **Fallback answers:** some read-only replies show "I could not produce a reliable summary" (1 of 27 in the graded run).
  That happens when the model cites nothing, and the agent then shows only what the records say.
- **Lesson 14:** it runs on one machine with Compose and is not deployed to a cloud. The API has no authentication, and the
  MCP database is in memory.
