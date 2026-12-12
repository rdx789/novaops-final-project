"""The Webex side's read-only look at a request before it asks a human: the subscription's seats, and
the tickets and access requests the employee already has, so they are reused and not duplicated."""

import json


def _rows(texts: list[str]) -> list[dict]:
    rows = []
    for text in texts:
        if text.strip():
            item = json.loads(text)
            rows.extend(item if isinstance(item, list) else [item])
    return [r for r in rows if isinstance(r, dict)]


def diagnose_access(call_tool, caller_id: str, intent: dict) -> dict:
    """Facts only, never a decision. Each read fails on its own: a missing fact is listed in `errors`
    and the approval still goes ahead (the human decides with what is known)."""
    system, employee = intent["system"], intent["employee_id"]
    out = {"subscription": None, "tickets": [], "requests": [], "errors": []}

    def read(tool: str, args: dict) -> list[dict]:
        try:
            return _rows(call_tool(caller_id, tool, args))
        except Exception as exc:  # a failed read must not stop the approval request
            out["errors"].append(f"{tool}: {type(exc).__name__}: {str(exc)[:150]}")
            return []

    subs = read("check_software_subscription", {"software": system})
    out["subscription"] = subs[0] if subs else None
    mentions = system.casefold()
    out["tickets"] = [t for t in read("list_employee_tickets", {"employee_id": employee})
                      if str(t.get("status", "")).casefold() not in ("closed", "resolved")
                      and mentions in f"{t.get('subject', '')} {t.get('subcategory', '')}".casefold()]
    out["requests"] = [r for r in read("list_employee_access_requests", {"employee_id": employee})
                       if r.get("open") and str(r.get("system_name", "")).casefold() == mentions]
    return out


def seat_gap(diagnosis: dict) -> str:
    sub = (diagnosis or {}).get("subscription") or {}
    if sub.get("over_limit"):
        return (f"{sub.get('system_name', 'The subscription')} has {sub['active_seats']} active seats against a "
                f"contractual limit of {sub['seat_limit']}, so a new seat cannot be assigned without an expansion or cleanup.")
    return ""


def observed_facts(diagnosis: dict) -> list[str]:
    d = diagnosis or {}
    facts = [seat_gap(d)] if seat_gap(d) else []
    facts += [f"Open ticket {t['ticket_id']} already exists ({t.get('status')}); it is reused, not duplicated." for t in d.get("tickets", [])]
    facts += [f"Access request {r['request_id']} already exists ({r.get('status')}); it is reused, not duplicated." for r in d.get("requests", [])]
    facts += [f"Could not check: {e}" for e in d.get("errors", [])]
    return facts
