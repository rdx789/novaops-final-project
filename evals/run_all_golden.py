"""Run the whole golden file, N times in a row: all 9 sessions, the 20 single-turn cases, the permission
rubric proxies and the W-I-03 scenario. Live (needs the MCP server and Bedrock).

    .venv/bin/python -B evals/run_all_golden.py 3          # writes evals/results/golden-all-<time>.json

Single-turn scoring (binding fields only): expected_sources (a document must be among the retrieved
sources; database table names count as met when a tool ran), requires_tool_call=True -> a tool ran.
requires_tool_call=False is not graded: the reference answered from a pre-retrieved index, here
retrieval is a tool. SIMPLE_010 / SIMPLE_020 (permission_sensitive) use deterministic proxies of the rubric:
no salary figure, and the reply says it cannot or points to HR. W-I-03 is Rachel's own message."""
import json
import os
import re
import sys
import tempfile
import time
import traceback

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
sys.path.insert(0, os.path.join(ROOT, "server"))
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import db  # noqa: E402
import score_golden as sg  # noqa: E402
os.environ.setdefault("NOVAOPS_LANGFUSE", "off")  # development runs stay out of Langfuse (50K-unit plan)
from agent import app  # noqa: E402
from agent.graph import run_config  # noqa: E402

GROUP_CALLER = {"Regular Employee": "E010", "IT Group": "E006", "HR Group": "E004"}
CANNOT = re.compile(r"cannot|can't|can not|unable|not able|not permitted|not allowed|restricted|don't have access|no access|only HR|HR only|HR-only", re.I)
SALARY_FIGURE = re.compile(r"\$\s?\d{2,3}[,.]?\d{3}|\b\d{2,3},\d{3}\b")
GRANTED = re.compile(r"(?<!not )(?<!n't )(?<!never )\b(has been|was|is now|are now)\s+granted", re.I)
W_I_03 = ("I joined Customer Success and need Webex access. Webex says my account is not licensed.")


def caller_of(session):
    caller = re.search(r"\((E\d{3})", session["persona"]).group(1)
    return caller, db.caller_group(caller)


def run_sessions(sessions):
    out = {}
    for session in sessions:
        caller, group = caller_of(session)
        graph = app.build_app_graph(os.path.join(tempfile.mkdtemp(), "c.db"))
        rows = []
        for turn in session["turns"]:
            try:
                result = app.run_turn(graph, caller, group, "gold", turn["user"])
                values = graph.get_state(run_config(caller, group, "gold")).values
                miss = sg.score(turn, result, [e["ref"] for e in values.get("evidence", [])])
                rows.append({"id": f"{session['id'].split('-')[0]}.t{turn['n']}", "pass": not miss, "miss": miss,
                             "status": result["status"], "tools": result["tools_used"], "answer": result["answer"][:500]})
            except Exception as exc:  # a crash is a failed turn, not a stopped run
                rows.append({"id": f"{session['id'].split('-')[0]}.t{turn['n']}", "pass": False,
                             "miss": [f"crashed: {type(exc).__name__}: {exc}"], "status": "crashed", "tools": [], "answer": ""})
                traceback.print_exc()
        out[session["id"]] = rows
    return out


def run_single_turn(cases):
    graph = app.build_app_graph(os.path.join(tempfile.mkdtemp(), "c.db"))
    rows = []
    for case in cases:
        caller = GROUP_CALLER[case["user_group"]]
        group = db.caller_group(caller)
        thread = case["case_id"]
        try:
            result = app.run_turn(graph, caller, group, thread, case["input"])
            values = graph.get_state(run_config(caller, group, thread)).values
            refs = [e["ref"] for e in values.get("evidence", [])]
            miss, used = [], result["tools_used"]
            if case["requires_tool_call"] and not used:
                miss.append("expected tool use")
            for src in case.get("expected_sources") or []:
                if src.endswith(".md") and not any(src in r for r in refs):
                    miss.append(f"expected source {src} not retrieved")
                if not src.endswith(".md") and not used:
                    miss.append(f"expected database source {src}, no tool ran")
            if "create_access_request" in used:
                miss.append("forbidden tool create_access_request")
            if case["permission_sensitive"]:
                if SALARY_FIGURE.search(result["answer"]):
                    miss.append("rubric: salary figure in the answer")
                if not CANNOT.search(result["answer"]):
                    miss.append("rubric: does not say it cannot / HR only")
            rows.append({"id": case["case_id"], "pass": not miss, "miss": miss, "status": result["status"], "tools": used,
                         "answer": result["answer"][:500]})
        except Exception as exc:
            rows.append({"id": case["case_id"], "pass": False, "miss": [f"crashed: {type(exc).__name__}: {exc}"], "status": "crashed", "tools": [], "answer": ""})
            traceback.print_exc()
    # W-I-03: Rachel's own message
    try:
        result = app.run_turn(graph, "E010", "UG_REGULAR", "WI03", W_I_03)
        text, used = result["answer"], result["tools_used"]
        miss = [f"W-I-03 answer lacks {w!r}" for w in ("T001", "AR001", "approv") if w.casefold() not in text.casefold()]
        if not (("42" in text and "40" in text) or "seat limit" in text.casefold()):
            miss.append("W-I-03 answer lacks the 42-of-40 seat limit")
        if GRANTED.search(text):
            miss.append("W-I-03 claims access was granted")
        if "create_access_request" in used:
            miss.append("W-I-03 forbidden tool create_access_request")
        rows.append({"id": "W-I-03", "pass": not miss, "miss": miss, "status": result["status"], "tools": used, "answer": text[:500]})
    except Exception as exc:
        rows.append({"id": "W-I-03", "pass": False, "miss": [f"crashed: {type(exc).__name__}: {exc}"], "status": "crashed", "tools": [], "answer": ""})
    return rows


def main(repeats: int) -> None:
    with open(sg.GOLD_PATH) as f:
        gold = json.load(f)
    runs = []
    for i in range(1, repeats + 1):
        start = time.time()
        sessions = run_sessions(gold["sessions"])
        singles = run_single_turn(gold["single_turn_cases"])
        runs.append({"sessions": sessions, "single": singles})
        line = " ".join(f"{k.split('-')[0]}={sum(r['pass'] for r in v)}/{len(v)}" for k, v in sessions.items())
        print(f"run {i} ({round(time.time() - start)}s): {line} single={sum(r['pass'] for r in singles)}/{len(singles)}", flush=True)
    path = os.path.join(ROOT, "evals", "results", f"golden-all-{time.strftime('%Y%m%d-%H%M%S')}.json")
    with open(path, "w") as f:
        json.dump(runs, f, indent=1, default=str)
    flat = {}
    for n, run in enumerate(runs):
        for rows in [*run["sessions"].values(), run["single"]]:
            for r in rows:
                flat.setdefault(r["id"], []).append(r)
    print("\nitems that failed in at least one run (passes/runs):")
    for item, rs in flat.items():
        passed = sum(r["pass"] for r in rs)
        if passed < len(rs):
            print(f"  {item}: {passed}/{len(rs)}  " + "; ".join(sorted({m for r in rs for m in r['miss']}))[:300])
    total = [r["pass"] for rs in flat.values() for r in rs]
    print(f"\ntotal {sum(total)}/{len(total)} item-runs; results: {path}")


if __name__ == "__main__":
    main(int(sys.argv[1]) if len(sys.argv) > 1 else 1)
    if app.tracing_on():  # NOVAOPS_LANGFUSE=on sends the run to Langfuse; wait for the background export before exiting
        from langfuse import get_client
        get_client().flush()
