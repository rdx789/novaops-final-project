"""Score the turns whose Langfuse judge never ran: `python evals/judge_fill.py --minutes 60`.

Langfuse's three judges (completeness, correctness, faithfulness) call Bedrock Nova on the same AWS account
as the agent. During a run Bedrock answers some of those calls with "Too many requests" and Langfuse does not
retry them; measured on a 12-turn session: 10 of 36 judge scores arrived. This script finds the `turn` spans that
miss a judge score and scores just those, with the evaluator's own prompt (read from Langfuse) and the same model,
through the project's one Bedrock seam (`agent.models`, which retries throttling with backoff). Scores go to the same
trace and span; they are API-source (not EVAL) and say so in their metadata. A failed call leaves the gap: no score is invented.

  python evals/judge_fill.py --minutes 60        # every turn span started in the last hour
  python evals/judge_fill.py --trace <trace id>  # one trace
"""
import argparse
import datetime as dt
import json
import os
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

from pydantic import BaseModel, Field  # noqa: E402

JUDGES = ("completeness", "correctness", "faithfulness", "overstatement")
SPANS = ["turn", "approval", "handoff"]


class JudgeScore(BaseModel):
    """The reason comes first: the model writes fields in order, and a score committed before the reasoning ran
    lenient in the homework project (correctness 0.90 against Langfuse's 0.73 on the same traces)."""
    reasoning: str = Field(description="At most two sentences.")
    score: float = Field(description="Value from 0.0 to 1.0.")


def _text(value) -> str:
    return value if isinstance(value, str) else json.dumps(value, ensure_ascii=False, default=str, separators=(",", ":"))


def variables_of(span) -> dict:
    """The evaluators' mapping: request=input, answer=output, tool_results=metadata.evidence, state=metadata.state,
    trail=metadata.trail (see evals/register_judges.py)."""
    md = span.metadata if isinstance(span.metadata, dict) else {}
    return {"request": span.input, "answer": span.output, "tool_results": md.get("evidence"), "state": md.get("state"),
            "trail": md.get("trail")}


def applicable_judges(span) -> list[str]:
    """The judges Langfuse would fire on this span: the same routing as the rules in register_judges.py.
    Spans from before the routing metadata existed are routed by their evidence list."""
    md = span.metadata if isinstance(span.metadata, dict) else {}
    used = md.get("used_evidence") or ("true" if md.get("evidence") else "false")
    judges = ["completeness", "correctness"] if span.name == "turn" else []
    if span.name == "turn" and used == "true":
        judges.append("faithfulness")
    if md.get("write_context") == "true":
        judges.append("overstatement")
    return judges


def render(prompt: list[dict], variables: dict) -> str:
    body = "\n\n".join(m["content"] for m in prompt)
    for name, value in variables.items():
        body = body.replace("{{" + name + "}}", _text(value))
    return body


def clamp(value: float) -> float:
    return round(min(1.0, max(0.0, float(value))), 1)    # judge scores are tenths in [0, 1]


def fill_trace(trace_id, span, missing, prompts, judge, push) -> dict:
    """Score one span's missing judges. Returns name -> 'filled' or the failure; one failure never stops the rest."""
    result, variables = {}, variables_of(span)
    for name in missing:
        if name not in prompts:
            continue
        try:
            verdict = judge(render(prompts[name], variables))
        except Exception as exc:  # a failed call must leave the gap, not abort the other turns
            result[name] = f"failed: {type(exc).__name__}: {str(exc)[:120]}"
            continue
        push(name=name, value=clamp(verdict.score), trace_id=trace_id, observation_id=span.id, data_type="NUMERIC",
             comment=verdict.reasoning[:500], score_id=f"gapfill-{trace_id}-{name}",   # same id on a re-run: overwrite, not duplicate
             metadata={"source": "local-gap-fill", "reason": "langfuse judge call throttled (HTTP 429)"})
        result[name] = "filled"
    return result


def main() -> int:
    ap = argparse.ArgumentParser(description=(__doc__ or "").split("\n\n")[0])
    ap.add_argument("--minutes", type=int, default=60, help="turn spans started within this many minutes")
    ap.add_argument("--trace", action="append", default=[], help="a trace id (repeatable); overrides --minutes")
    args = ap.parse_args()

    from langfuse import get_client
    from agent.models import get_model, structured

    lf = get_client()
    api = lf.api
    prompts = {e.name: [m.dict() if hasattr(m, "dict") else m for m in e.prompt]
               for e in api.evaluators.list().data if e.name in JUDGES}
    if not prompts:
        sys.exit("no judge evaluators in this Langfuse project; create completeness, correctness and faithfulness first")
    model = get_model()
    judge = lambda prompt: structured(model, JudgeScore, prompt)

    now = dt.datetime.now(dt.timezone.utc)

    def fetch(flt, minutes):
        return api.observations.get_many(filter=json.dumps(flt), fields="core,basic,io,metadata", expand_metadata="evidence,state,trail,used_evidence,write_context",
                                         limit=100, from_start_time=now - dt.timedelta(minutes=minutes), to_start_time=now).data

    if args.trace:
        spans = [o for t in args.trace for o in fetch([{"type": "string", "column": "traceId", "operator": "=", "value": t}], 60 * 24 * 7)]
    else:
        spans = fetch([{"type": "stringOptions", "column": "name", "operator": "any of", "value": SPANS}], args.minutes)
    filled = failed = 0
    for span in sorted(spans, key=lambda s: s.start_time):
        if span.name not in SPANS or not span.input:
            continue
        have = {s.name for s in api.scores_v3.get_many_v3(trace_id=span.trace_id, limit=100).data}
        missing = [j for j in applicable_judges(span) if j not in have]
        if not missing:
            continue
        outcome = fill_trace(span.trace_id, span, missing, prompts, judge, lf.create_score)
        filled += sum(v == "filled" for v in outcome.values())
        failed += sum(v != "filled" for v in outcome.values())
        print(f"{span.start_time:%H:%M:%S} {span.trace_id[:8]} {outcome}")
    lf.flush()
    print(f"filled {filled}, failed {failed}")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
