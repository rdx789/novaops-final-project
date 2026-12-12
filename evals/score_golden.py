"""Live runner and scorer for one golden session: `python evals/score_golden.py S2 [S9 ...]`.

Needs the MCP server running (cd server && ../.venv/bin/python -B server.py). Grades only the binding
fields of GOLDEN-DATASETS.json: required_facts, forbidden_facts, forbidden_tools, forbidden_sources,
expected_sources, should_use_tools. Tool names, sequence and intent are illustrative and not graded.
"""
import json
import os
import re
import sys
import tempfile
import uuid

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
sys.path.insert(0, os.path.join(ROOT, "server"))
import db  # noqa: E402
os.environ.setdefault("NOVAOPS_RUN_TAG", "golden")  # development traces are tagged; the submission run uses its own tag
os.environ.setdefault("NOVAOPS_LANGFUSE", "off")  # development runs stay out of Langfuse (50K-unit plan)
from agent import app  # noqa: E402
from agent.graph import run_config  # noqa: E402

GOLD_PATH = os.path.join(os.path.dirname(ROOT), "project", "GOLDEN-DATASETS.json")


def has(text: str, spec: str) -> bool:
    return any(alt.strip().lower() in text.lower() for alt in spec.split("|"))


def check_scores(turn: dict, result: dict, refs: list[str]) -> dict[str, tuple[float, list[str]]]:
    """One entry per check that applies to this turn: name -> (value in 0..1, the reasons it lost points).
    A check the turn does not declare is left out, not scored 1.0, so it cannot inflate the turn score."""
    text, used = result["answer"], result["tools_used"]
    checks = {}
    required = turn.get("required_facts") or []
    if required:
        missing = [f for f in required if not has(text, f)]
        checks["fact_recall"] = (1 - len(missing) / len(required), [f"missing fact {f!r}" for f in missing])
    forbidden = [f"forbidden fact {f!r}" for f in turn.get("forbidden_facts") or [] if has(text, f)]
    forbidden += [f"forbidden tool {t}" for t in turn.get("forbidden_tools") or [] if t in used]
    forbidden += [f"forbidden source {s}" for s in turn.get("forbidden_sources") or [] if any(s in r for r in refs)]
    if any(turn.get(k) for k in ("forbidden_facts", "forbidden_tools", "forbidden_sources")):
        checks["forbidden_avoided"] = (0.0 if forbidden else 1.0, forbidden)   # one forbidden thing is a failure, not a partial
    expected = turn.get("expected_sources") or []
    if expected:
        absent = [s for s in expected if not any(s in r for r in refs)]
        checks["sources_retrieved"] = (1 - len(absent) / len(expected), [f"expected source {s} not retrieved" for s in absent])
    handoff = turn.get("expected_handoff")
    if handoff:
        ok = result["status"] == handoff["status"]
        checks["handoff_status"] = (float(ok), [] if ok else [f"expected handoff status {handoff['status']!r}, got {result['status']!r}"])
    wanted = turn.get("should_use_tools")
    if wanted is not None:
        # The write tool is only released after a recorded approval (that is the design), so a turn that expects
        # create_access_request has used it, as far as this turn can, when it handed a pending request to the approver.
        deferred = result["status"] == "pending" and bool(result.get("handoff")) and "create_access_request" in (turn.get("expected_tools") or [])
        ok = (bool(used) or deferred) == wanted
        why = [] if ok else ["expected tool use"] if wanted else [f"should not use tools, used {used}"]
        checks["tool_use"] = (float(ok), why)
    return checks


def score(turn: dict, result: dict, refs: list[str]) -> list[str]:
    """Every reason a turn lost points (empty = the turn passed)."""
    return [why for _, reasons in check_scores(turn, result, refs).values() for why in reasons]


def push_score(result: dict, turn: dict, checks: dict) -> None:
    """The deterministic verdicts go on the same trace as the judges' scores (only when the turn was traced).
    One score per check, plus turn_score (mean of the applicable checks) and turn_passed (all of them full).
    The score id is fixed per trace and name, so scoring a run again replaces its scores instead of adding more."""
    if not result.get("trace_id"):
        return
    from langfuse import get_client
    trace = result["trace_id"]
    values = [v for v, _ in checks.values()]
    rows = [(n, v, "NUMERIC" if n == "fact_recall" or n == "sources_retrieved" else "BOOLEAN", "; ".join(r)) for n, (v, r) in checks.items()]
    rows += [("turn_score", sum(values) / len(values) if values else 1.0, "NUMERIC", ""),
             ("turn_passed", float(all(v == 1.0 for v in values)), "BOOLEAN", "")]
    try:
        client = get_client()
        for name, value, kind, why in rows:
            client.create_score(trace_id=trace, name=name, value=value, data_type=kind, score_id=f"{trace}-{name}",
                                comment=why[:500] or None, metadata={"turn": turn["n"], "source": "golden-checks"})
    except Exception as exc:  # a lost score must not stop the run; the console line still shows the verdict
        print(f"      (scores not sent: {type(exc).__name__}: {str(exc)[:100]})")


def run_session(prefix: str) -> tuple[int, int]:
    with open(GOLD_PATH) as f:
        session = next(s for s in json.load(f)["sessions"] if s["id"].startswith(prefix))
    caller = session.get("caller_id") or re.search(r"\((E\d{3})", session["persona"]).group(1)
    group = session.get("caller_group") or db.caller_group(caller)
    graph = app.build_app_graph(os.path.join(tempfile.mkdtemp(), "c.db"))
    thread = f"{session['id'].split()[0]}-{uuid.uuid4().hex[:6]}"  # one Langfuse session per run, so repeated runs stay apart
    passed = 0
    tokens = {"calls": 0, "input_tokens": 0, "output_tokens": 0}
    for turn in session["turns"]:
        result = app.run_turn(graph, caller, group, thread, turn["user"], extra={"scenario": session["id"], "turn": turn["n"]})
        values = graph.get_state(run_config(caller, group, thread)).values
        checks = check_scores(turn, result, [e["ref"] for e in values.get("evidence", [])])
        miss = [why for _, reasons in checks.values() for why in reasons]
        passed += not miss
        push_score(result, turn, checks)
        for key in tokens:
            tokens[key] += result.get("usage", {}).get(key, 0)
        print(f"t{turn['n']:>2} {'PASS' if not miss else 'FAIL'} [{result['status']}] tools={result['tools_used']}")
        if miss:
            print("     ", miss, "\n      answer:", result["answer"][:900].replace("\n", " "))
            print("      evidence:", [(e["id"], e["ref"]) for e in values.get("evidence", [])])
            print("      errors:", values.get("tool_errors") or "none", "| distilled:", "yes" if values.get("distilled") else "no")
    print(f"{prefix}: {passed}/{len(session['turns'])}  | model calls {tokens['calls']}, tokens in {tokens['input_tokens']:,} out {tokens['output_tokens']:,}")
    return passed, len(session["turns"])


if __name__ == "__main__":
    for prefix in sys.argv[1:] or ["S2"]:
        run_session(prefix)
    if app.tracing_on():
        from langfuse import get_client
        get_client().flush()  # traces and scores are sent in the background; wait for them before exiting
