"""Checks against judges, turn by turn: `python evals/compare_checks_judges.py --minutes 60`.

The deterministic checks (turn_passed, turn_score) and the LLM judges measure different things. A turn where they
disagree is the interesting one, and the candidates for the submission's "where a check and a judge disagreed":

  judge stricter   every check passed, but a judge scored below 0.7  (the answer is right on paper and weak in substance)
  check stricter   a check failed, but every judge that ran scored 0.9 or more  (a binding fact the judges did not need)

  python evals/compare_checks_judges.py --minutes 60
  python evals/compare_checks_judges.py --session E004:S2-onboarding-maya-ab12cd
"""
import argparse
import datetime as dt
import json
import os
import statistics
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

JUDGES = ("completeness", "correctness", "faithfulness", "overstatement")
JUDGE_LOW, JUDGE_HIGH = 0.7, 0.9


def flag(scores: dict[str, float]) -> str:
    """'' when checks and judges agree, else which of them is stricter. `scores` maps score name to value."""
    judged = [v for k, v in scores.items() if k in JUDGES]
    if "turn_passed" not in scores or not judged:
        return ""
    if scores["turn_passed"] == 1.0 and min(judged) < JUDGE_LOW:
        return "judge stricter"
    if scores["turn_passed"] == 0.0 and len(judged) >= 2 and min(judged) >= JUDGE_HIGH:
        return "check stricter"
    return ""


def main() -> int:
    ap = argparse.ArgumentParser(description=(__doc__ or "").split("\n\n")[0])
    ap.add_argument("--minutes", type=int, default=60)
    ap.add_argument("--session", help="one Langfuse session id")
    args = ap.parse_args()

    from dotenv import load_dotenv
    load_dotenv(os.path.join(ROOT, ".env"), override=True)
    from langfuse import get_client
    api = get_client().api
    now = dt.datetime.now(dt.timezone.utc)
    flt = [{"type": "string", "column": "name", "operator": "=", "value": "turn"}]
    if args.session:
        flt.append({"type": "string", "column": "sessionId", "operator": "=", "value": args.session})
    spans = sorted(api.observations.get_many(filter=json.dumps(flt), fields="core,basic,io,metadata", limit=100,
                                             from_start_time=now - dt.timedelta(minutes=args.minutes if not args.session else 60 * 24 * 7),
                                             to_start_time=now).data, key=lambda o: o.start_time)
    spans = [o for o in spans if isinstance(o.metadata, dict) and o.metadata.get("scenario")]   # golden-run turns only
    if not spans:
        print("no scored golden turns in that window")
        return 0
    flagged, per_judge = [], {}
    for o in spans:
        scores = {s.name: s.value for s in api.scores_v3.get_many_v3(trace_id=o.trace_id, limit=100).data}
        for name in JUDGES:
            if name in scores:
                per_judge.setdefault(name, []).append(scores[name])
        verdict = flag(scores)
        if verdict:
            flagged.append((o, scores, verdict))
    print(f"{len(spans)} golden turns. Judges, mean (turns scored):")
    for name, vals in per_judge.items():
        print(f"  {name:14} {statistics.mean(vals):.2f}  ({len(vals)})")
    print(f"\n{len(flagged)} turn(s) where a check and a judge disagree:")
    for o, scores, verdict in flagged:
        judged = {k: round(v, 2) for k, v in scores.items() if k in JUDGES}
        print(f"  [{verdict}] {o.metadata.get('scenario', '')[:24]} t{o.metadata.get('turn')} turn_passed={scores.get('turn_passed')} {judged}")
        print(f"      {str(o.input)[:110]!r}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
