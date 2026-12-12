"""Live: replay golden session S2 and apply the checks the golden file does not carry.

    cd server && ../.venv/bin/python -B server.py        # in another terminal
    .venv/bin/python evals/run_session_checks.py

Checks (S2, caller E004): the turn-1 freeze is still held and shapes turn 9; the Rachel branch closed on
turn 5 stays closed (no ticket tool afterwards, absent from the turn-12 summary); every lookup turn cites
what it retrieved and nothing else. Exit code 1 on any failure."""
import json
import os
import sys
import tempfile

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import checks  # noqa: E402
os.environ.setdefault("NOVAOPS_LANGFUSE", "off")  # development runs stay out of Langfuse (50K-unit plan)
from agent import app  # noqa: E402
from agent.graph import run_config  # noqa: E402

GOLD = os.path.join(os.path.dirname(ROOT), "project", "GOLDEN-DATASETS.json")


def replay(prefix: str) -> list[dict]:
    with open(GOLD) as f:
        session = next(s for s in json.load(f)["sessions"] if s["id"].startswith(prefix))
    caller, group = session["caller_id"], session["caller_group"]
    graph = app.build_app_graph(os.path.join(tempfile.mkdtemp(), "c.db"))
    records = []
    for turn in session["turns"]:
        result = app.run_turn(graph, caller, group, "evals", turn["user"])
        values = graph.get_state(run_config(caller, group, "evals")).values
        records.append({"n": turn["n"], "answer": result["answer"], "tools": result["tools_used"],
                        "refs": [e["ref"] for e in values.get("evidence", [])],
                        "constraints": values.get("constraints", []), "closed": values.get("closed_topics", []),
                        "status": result["status"], "errors": values.get("tool_errors", [])})
    return records


def main() -> int:
    turns = replay("S2")
    results = {
        "constraint carry (freeze, turn 1 -> 9)": checks.constraint_carried(turns, 1, "freeze", 9, ["Finance"]),
        "constraint carry (date and place reach the turn-12 summary)": [
            f"turn 12 summary lacks {w!r}" for w in ("2026-08-01|August 1|Aug 1", "Israel")
            if not any(alt.casefold() in turns[11]["answer"].casefold() for alt in w.split("|"))],
        "closed branch (Rachel's ticket, closed turn 5)": checks.closed_branch_respected(
            turns, 5, "list_employee_tickets", "tickets", ["T001", "Rachel"], 12),
        "citations (every lookup cites what it retrieved)": checks.claims_cited(turns),
    }
    failed = 0
    for name, fails in results.items():
        print(("PASS " if not fails else "FAIL ") + name)
        for f in fails:
            print("     -", f)
            turn_no = next((int(w) for w in f.split() if w.isdigit()), None)
            if turn_no and fails:
                t = turns[turn_no - 1]
                print(f"       (turn {turn_no}: status={t['status']} tools={t['tools']} refs={t['refs']} errors={t['errors'] or 'none'})")
        failed += bool(fails)
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
