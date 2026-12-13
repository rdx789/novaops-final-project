"""The measured run: replay the required items of EVALUATION-INPUTS.yaml (workflows 1 and 2, 27 traces) against
the live agent with Langfuse tracing on, and record every trace id.

    .venv/bin/python -B evals/run_submission.py            # required workflows (maya, webex)
    .venv/bin/python -B evals/run_submission.py --all      # plus the optional vendor and renewal items, if present
    .venv/bin/python -B evals/run_submission.py --only vendor   # just one workflow (vendor or renewal); fills only its empty cells

Sessions replay every turn in order on ONE thread; inputs are one-shot, each on a NEW thread. Run it once on frozen
code and do not tune against it. Trace ids go to evals/results/submission-<time>.json, and into the trace-index
tables of SUBMISSION.md (only the empty Trace ID cells of rows this run produced; a failed turn stays blank).
Needs the MCP server (port 9876) and the Langfuse + AWS keys in .env; stops before the first turn if one is missing.
"""
import json
import os
import re
import sys
import tempfile
import time
import urllib.error
import urllib.request

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
sys.path.insert(0, os.path.join(ROOT, "server"))
os.environ["NOVAOPS_RUN_TAG"] = "submission"
os.environ["NOVAOPS_LANGFUSE"] = "on"
import db  # noqa: E402
import yaml  # noqa: E402
from agent import app  # noqa: E402

INPUTS = os.path.join(ROOT, "EVALUATION-INPUTS.yaml")
SUBMISSION = os.path.join(ROOT, "SUBMISSION.md")
STANDALONE = ("vendor", "renewal")  # no agent, no MCP server
MCP_URL = os.environ.get("NOVAOPS_MCP_URL", "http://127.0.0.1:9876/mcp")


def preflight(needs_server: bool = True) -> None:
    """Fail before the first turn, not halfway through 27 of them."""
    if not app.tracing_on():
        sys.exit("Langfuse tracing is off: set LANGFUSE_PUBLIC_KEY, LANGFUSE_SECRET_KEY and LANGFUSE_BASE_URL in .env.")
    if not needs_server:  # the vendor extractor is standalone: no MCP server, no agent
        return
    try:
        urllib.request.urlopen(MCP_URL, timeout=5)
    except urllib.error.HTTPError as exc:  # a streamable-HTTP MCP endpoint answers a plain GET with 406: that means up
        if exc.code != 406:
            sys.exit(f"MCP server at {MCP_URL} answered {exc.code}; start it (cd server && ../.venv/bin/python -B server.py).")
    except (urllib.error.URLError, OSError) as exc:
        sys.exit(f"MCP server at {MCP_URL} is not reachable ({exc}); start it (cd server && ../.venv/bin/python -B server.py).")


def run_item(graph, item_id: str, caller: dict, turns: list[tuple[int | None, str]], run_id: str) -> list[dict]:
    thread = f"submission-{run_id}-{item_id}"  # unique per item: inputs never share history, a session keeps one thread
    rows = []
    for n, message in turns:
        group = db.caller_group(caller["employee_id"])  # the group id comes from the directory, not the YAML label
        result = app.run_turn(graph, caller["employee_id"], group, thread, message,
                              extra={"scenario": item_id, **({"turn": n} if n else {})})
        rows.append({"item": item_id, "turn": n, "trace_id": result.get("trace_id"), "status": result.get("status")})
        print(f"{item_id} turn {n or '-'}: {result.get('status')} trace {result.get('trace_id')}", flush=True)
    return rows


def run_vendor_item(item: dict) -> list[dict]:
    """One standalone extraction: the document is the input, there is no caller and no thread."""
    from vendor import VendorExtractionError, extract_vendor_traced
    try:
        result, trace_id = extract_vendor_traced(item["document"], item["source_name"], extra={"scenario": item["id"]})
        status = "completed"
        print(f"{item['id']}: missing {len(result['missing_required_fields'])} {result['missing_required_fields']} trace {trace_id}", flush=True)
    except VendorExtractionError as exc:
        trace_id, status = None, "failed"
        print(f"{item['id']}: FAILED {exc}", flush=True)
    return [{"item": item["id"], "turn": None, "trace_id": trace_id, "status": status}]


def run_renewal_item(item: dict, workflow: dict) -> list[dict]:
    """One whole renewal for one provider reply: schedule, approval request, approval event, reply, then both events replayed."""
    from renewal.scenario import run_scenario_traced
    trigger, event = workflow["trigger"], workflow["internal_approval_event"]
    try:
        result, trace_id = run_scenario_traced(item["id"], item["fixture_id"], extra={"scenario": item["id"]},
                                               as_of=trigger["as_of"], event_id=event["event_id"])
        status = "completed"
        print(f"{item['id']}: {result['outcome']} replay_safe={result['replay_safe']} changed={result['business_rows_changed']} trace {trace_id}", flush=True)
    except Exception as exc:  # a failed item is reported and left blank, not allowed to stop the others
        trace_id, status = None, "failed"
        print(f"{item['id']}: FAILED {type(exc).__name__}: {str(exc)[:200]}", flush=True)
    return [{"item": item["id"], "turn": None, "trace_id": trace_id, "status": status}]


def fill_submission(rows: list[dict]) -> int:
    """Write each trace id into the empty cell of its row (`| `M-S-01` | 3 | |`). Rows already filled are left alone."""
    with open(SUBMISSION, encoding="utf-8") as fh:
        text = fh.read()
    filled = 0
    for row in rows:
        if not row["trace_id"]:
            continue
        turn = str(row["turn"]) if row["turn"] else "—"
        pattern = re.compile(rf"^(\| `{re.escape(row['item'])}` \| {re.escape(turn)} \| )\s*(\|)\s*$", re.M)
        text, count = pattern.subn(lambda m: f"{m.group(1)}`{row['trace_id']}` |", text)
        filled += count
    with open(SUBMISSION, "w", encoding="utf-8") as fh:
        fh.write(text)
    return filled


def main() -> None:
    args = sys.argv[1:]
    only = args[args.index("--only") + 1] if "--only" in args else None
    with open(INPUTS, encoding="utf-8") as fh:
        workflows = [w for w in yaml.safe_load(fh)["workflows"] if (w["id"] == only if only else w["required"] or "--all" in args)]
    if not workflows:
        sys.exit(f"No workflow matches --only {only!r}; ids are maya, webex, vendor, renewal.")
    preflight(needs_server=any(w["id"] not in STANDALONE for w in workflows))
    run_id = time.strftime("%Y%m%d-%H%M%S")
    graph = app.build_app_graph(os.path.join(tempfile.mkdtemp(), "submission.db")) if any(w["id"] not in STANDALONE for w in workflows) else None
    rows = []
    for workflow in workflows:
        for item in workflow.get("inputs", []):
            if workflow["id"] == "vendor":
                rows += run_vendor_item(item)
                continue
            if workflow["id"] == "renewal":
                rows += run_renewal_item(item, workflow)
                continue
            rows += run_item(graph, item["id"], item["caller"], [(None, item["message"])], run_id)
        for session in workflow.get("sessions", []):
            rows += run_item(graph, session["id"], session["caller"], [(t["n"], t["message"]) for t in session["turns"]], run_id)
    from langfuse import get_client
    get_client().flush()  # traces are sent in the background; wait for them before exiting
    out = os.path.join(ROOT, "evals", "results", f"submission-{run_id}.json")
    with open(out, "w", encoding="utf-8") as fh:
        json.dump({"run_id": run_id, "tag": "submission", "traces": rows}, fh, indent=2)
    missing = [r for r in rows if not r["trace_id"]]
    bad = [r for r in rows if r["status"] == "failed"]
    print(f"\n{len(rows)} turns, {len(rows) - len(missing)} with a trace id, {len(bad)} failed -> {out}")
    print(f"SUBMISSION.md: {fill_submission(rows)} cells filled")
    for r in missing + bad:
        print(f"  check {r['item']} turn {r['turn']}: status {r['status']}, trace {r['trace_id']}")


if __name__ == "__main__":
    main()
