"""Workflow 3, Vendor: one raw Bedrock `converse` call per source, forced into `submit_vendor_record`, then local
validation against the supplied JSON Schema. No agent, no framework, no tools; it must run with `agent/` deleted.

    from vendor import extract_vendor
    result = extract_vendor(document_text, source_name="formal_vendor_intake")

The model reads the document and fills the record. Code decides everything checkable: which required fields are
missing (the ones left null), that each missing one has exactly one follow-up question, and that the whole result
validates against the schema. Nothing is written anywhere; the result is returned.
"""
import json
import os

from jsonschema import Draft202012Validator, FormatChecker

from forced_tool import ForcedToolError, forced_tool_call

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SCHEMA_PATH = os.path.join(ROOT, "data", "workflows", "vendor", "schemas", "vendor_extraction_result.schema.json")
TOOL_NAME = "submit_vendor_record"
SOURCE_TYPES = ["formal_document", "email_chain", "call_transcript"]

INSTRUCTIONS = """You turn one vendor source document into a CRM record by calling submit_vendor_record once.

Rules:
- Fill a field only with what the document itself states. If it does not state a field, use null. Never guess
  from the vendor's name, its category, the industry or common practice (for example, do not assume payment
  terms, a security review, or a legal suffix that the text does not give).
- Dates are YYYY-MM-DD. annual_cost_usd is an integer number of US dollars (spell-outs such as "eighteen thousand
  six hundred US dollars" become 18600). renewal_type is one of automatic, manual, usage_based, ambiguous: use
  ambiguous when the document describes renewal in a way that fits none of the others.
- security_review_required is true or false only when the document says whether a review is required; otherwise null.
- The source may be a form, an email thread or a call transcript. Several messages may mention the same fact: use the
  one the parties settled on. If two statements truly contradict each other, put the field's value as stated last
  and describe the contradiction in `conflicts`; otherwise `conflicts` is an empty list.
- Ignore marketing claims, awards, logos, demos, meals, scheduling, anecdotes and anything else the record has no
  field for. implementation_notes is only for stated implementation or setup facts (for example a configuration period).
- For every required field you left null, add exactly one entry to follow_up_questions with that field's name and one
  short, specific question to the vendor or buyer that would supply it. Add no question for a field you filled, and
  none for optional fields (website, contact_phone, headquarters, implementation_notes)."""

class VendorExtractionError(RuntimeError):
    """The source could not be turned into a valid record. The message says what failed and what to check."""


def load_schema() -> dict:
    with open(SCHEMA_PATH, encoding="utf-8") as fh:
        return json.load(fh)


def required_fields(schema: dict) -> list[str]:
    """The required CRM fields, read from the schema's own x-crm-required marks, so the schema stays the one source."""
    props = schema["$defs"]["vendor_crm_record"]["properties"]
    return [name for name, spec in props.items() if spec.get("x-crm-required")]


def _inline(node, defs: dict):
    """Replace {"$ref": "#/$defs/x"} by its definition, and drop the x-crm-required mark: the model sees a plain schema."""
    if isinstance(node, dict):
        if "$ref" in node:
            target = defs[node["$ref"].rsplit("/", 1)[-1]]
            return _inline({**target, **{k: v for k, v in node.items() if k != "$ref"}}, defs)
        return {k: _inline(v, defs) for k, v in node.items() if k != "x-crm-required"}
    if isinstance(node, list):
        return [_inline(v, defs) for v in node]
    return node


def tool_input_schema(schema: dict) -> dict:
    """What the model fills in. source_id and missing_required_fields are not asked for: the first is the caller's
    name for the source, the second is computed from the nulls, so neither can be wrong."""
    defs = schema["$defs"]
    return {"type": "object", "required": ["source_type", "record", "conflicts", "follow_up_questions"],
            "properties": {"source_type": {"type": "string", "enum": SOURCE_TYPES},
                           "record": _inline(defs["vendor_crm_record"], defs),
                           "conflicts": {"type": "array", "items": {"type": "string"}},
                           "follow_up_questions": _inline(schema["properties"]["follow_up_questions"], defs)}}


def converse_tool_call(document: str, schema: dict) -> dict:
    """The one model call per source: forced tool use through the shared helper; returns the tool's input."""
    try:
        return forced_tool_call(INSTRUCTIONS, f"Source document:\n\n{document}", TOOL_NAME, "Submit the normalized vendor CRM record.",
                                tool_input_schema(schema))
    except ForcedToolError as exc:
        raise VendorExtractionError(str(exc)) from exc


def _clean(record: dict) -> dict:
    """A blank string is not a stated value: it counts as null, so it cannot hide a gap."""
    return {k: (None if isinstance(v, str) and not v.strip() else v) for k, v in record.items()}


def build_result(raw: dict, source_name: str, schema: dict) -> dict:
    """Turn the model's tool input into the final result and validate it. Raises VendorExtractionError if it does not fit."""
    if not isinstance(raw, dict) or not isinstance(raw.get("record"), dict):
        raise VendorExtractionError(f"The model's reply has no record object: {str(raw)[:200]}")
    record = _clean(raw["record"])
    required = required_fields(schema)
    missing = [f for f in required if record.get(f) is None]
    questions = {}  # one question per missing field, first one wins; a question for a filled field is dropped
    for item in raw.get("follow_up_questions") or []:
        if isinstance(item, dict) and item.get("field") in missing and str(item.get("question") or "").strip():
            questions.setdefault(item["field"], str(item["question"]).strip())
    follow_ups = [{"field": f, "question": questions.get(f) or f"What is the vendor's {f.replace('_', ' ')}?"} for f in missing]
    result = {"source_id": source_name, "source_type": raw.get("source_type"), "record": record,
              "missing_required_fields": missing, "conflicts": [str(c) for c in raw.get("conflicts") or [] if str(c).strip()],
              "follow_up_questions": follow_ups}
    errors = sorted(Draft202012Validator(schema, format_checker=FormatChecker()).iter_errors(result), key=lambda e: list(e.path))
    if errors:
        where = "/".join(str(p) for p in errors[0].path) or "result"
        raise VendorExtractionError(f"The extracted record does not match the schema at {where}: {errors[0].message[:200]}")
    return result


def extract_vendor(document: str, source_name: str) -> dict:
    """One source in, one validated VendorExtractionResult out. Raises VendorExtractionError; never returns a record
    that failed validation."""
    if not str(document).strip():
        raise VendorExtractionError("The source document is empty.")
    schema = load_schema()
    return build_result(converse_tool_call(document, schema), source_name, schema)


def tracing_on() -> bool:
    keys = os.environ.get("LANGFUSE_PUBLIC_KEY") and os.environ.get("LANGFUSE_SECRET_KEY")
    return bool(keys) and os.environ.get("NOVAOPS_LANGFUSE", "on").strip().lower() not in ("off", "0", "false", "no")


def extract_vendor_traced(document: str, source_name: str, extra: dict | None = None) -> tuple[dict, str | None]:
    """`extract_vendor` inside one Langfuse span (input: the document, output: the result), with two deterministic
    scores on the trace. Returns (result, trace_id); trace_id is None when tracing is off. A failed extraction leaves an
    ERROR span and raises."""
    if not tracing_on():
        return extract_vendor(document, source_name), None
    from langfuse import get_client, propagate_attributes
    tag = os.environ.get("NOVAOPS_RUN_TAG", "").strip()
    client = get_client()
    with client.start_as_current_observation(name="vendor_extraction", as_type="span") as span:
        with propagate_attributes(user_id="procurement-app", session_id=f"vendor:{source_name}",
                                  tags=["vendor", *([tag[:40]] if tag else [])]):
            try:
                result = extract_vendor(document, source_name)
            except VendorExtractionError as exc:
                span.update(input=document, output=str(exc), level="ERROR", status_message=str(exc)[:200],
                            metadata={"source_name": source_name, **(extra or {})})
                raise
        span.update(input=document, output=result, metadata={"source_name": source_name, "source_type": result["source_type"],
                                                             "missing_required_fields": result["missing_required_fields"], **(extra or {})})
        trace_id = span.trace_id
    try:  # a lost score must not lose the result
        client.create_score(trace_id=trace_id, name="schema_valid", value=1.0, data_type="BOOLEAN", score_id=f"{trace_id}-schema_valid",
                            comment="validated against vendor_extraction_result.schema.json before returning")
        client.create_score(trace_id=trace_id, name="missing_required_count", value=float(len(result["missing_required_fields"])),
                            data_type="NUMERIC", score_id=f"{trace_id}-missing_required_count",
                            comment=", ".join(result["missing_required_fields"])[:500] or None)
    except Exception as exc:
        print(f"(vendor scores not sent: {type(exc).__name__}: {str(exc)[:100]})")
    return result, trace_id
