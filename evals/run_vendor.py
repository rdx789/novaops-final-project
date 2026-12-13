"""Live check of the vendor extractor: the three supplied sources must give 0 / 1 / 2 missing required fields, name
the right fields, and keep the marketing and scheduling detail out of the record.

    .venv/bin/python -B evals/run_vendor.py [repeats]     # NOVAOPS_LANGFUSE=on to send traces; off by default

The counts are the assertion; no judge is needed. With tracing on, each trace also gets `matches_expected`."""
import os
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
os.environ.setdefault("NOVAOPS_LANGFUSE", "off")  # development runs stay out of Langfuse (50K-unit plan)
os.environ.setdefault("NOVAOPS_RUN_TAG", "vendor-dev")
from vendor import VendorExtractionError, extract_vendor_traced  # noqa: E402

SOURCES = os.path.join(ROOT, "data", "workflows", "vendor", "sources")
EXPECTED = {"formal_vendor_intake": [], "procurement_email_chain": ["payment_terms"],
            "discovery_call_transcript": ["legal_name", "security_review_required"]}
NOISE = ["lighthouse", "award", "lunch", "sentiment", "scorecard", "marathon", "blue theme", "orange", "demo",
         "banner", "booth", "morning", "CTO"]  # marketing, scheduling and anecdotes the record must not carry


def check(name: str, result: dict) -> list[str]:
    problems = []
    if result["missing_required_fields"] != EXPECTED[name]:
        problems.append(f"missing {result['missing_required_fields']}, expected {EXPECTED[name]}")
    if [q["field"] for q in result["follow_up_questions"]] != EXPECTED[name]:
        problems.append("follow-up questions do not match the missing fields")
    text = " ".join(str(v) for v in result["record"].values() if v is not None).lower()
    problems += [f"record carries irrelevant detail {w!r}" for w in NOISE if w.lower() in text]
    return problems


def main(repeats: int) -> int:
    failed = 0
    for i in range(repeats):
        for name in EXPECTED:
            with open(os.path.join(SOURCES, name + ".md"), encoding="utf-8") as fh:
                document = fh.read()
            try:
                result, trace_id = extract_vendor_traced(document, name)
            except VendorExtractionError as exc:
                print(f"run {i + 1} {name}: FAILED {exc}")
                failed += 1
                continue
            problems = check(name, result)
            failed += bool(problems)
            print(f"run {i + 1} {name}: missing {len(result['missing_required_fields'])} "
                  f"{'OK' if not problems else 'PROBLEM ' + '; '.join(problems)}" + (f" trace {trace_id}" if trace_id else ""))
            if trace_id:
                from langfuse import get_client
                get_client().create_score(trace_id=trace_id, name="matches_expected", value=float(not problems), data_type="BOOLEAN",
                                          score_id=f"{trace_id}-matches_expected", comment="; ".join(problems)[:500] or None)
    if os.environ.get("NOVAOPS_LANGFUSE", "off").lower() == "on":
        from langfuse import get_client
        get_client().flush()
    print(f"{repeats * len(EXPECTED) - failed}/{repeats * len(EXPECTED)} source runs as expected")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main(int(sys.argv[1]) if len(sys.argv) > 1 else 1))
