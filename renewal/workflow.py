"""Workflow 4, Renewal: a schedule starts it, it stops for a human, an inbound event restarts it, and every stage is
committed before it returns, so the process can die between stages.

    schedule(conn, notifier, as_of)                 -> finds contracts in their review window, one run each, asks the approver
    handle_decision_event(conn, notifier, provider, event)
                                                    -> records the decision once; on approval sends the vendor email
    handle_provider_reply(conn, notifier, reply, extract)
                                                    -> extracts a PROPOSAL, validates it in code, applies it only if complete

Nothing here chats and nothing here calls an agent. The two ports (notification, provider email) are injected: tests and
the eval pass the mocks. Everything in the outbound email comes from the database and the contract document, never the model.
Applied or not, a replayed event changes nothing: events and replies are keyed by id, messages by an idempotency key."""
import json
import os
import re
import sqlite3
from datetime import date, datetime, timedelta, timezone

from .ports import CHANNELS

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
REVIEW_DAYS = 90                 # contract_renewal_policy.md: review renewals 90 days before the end date
URGENT_DAYS = 45                 # ... and flag urgent when the notice deadline is within 45 days (or already past)
FINANCE_THRESHOLD = 7500         # internal_memos/saas_renewal_freeze_q3.md: Finance approves expansions above USD 7,500 annualized
PROVIDER_CONTACT = "nina.alvarez@webex-vendor.example"  # the account manager named on every supplied provider reply
APPLIED = "approved_provider_reply_applied_and_blocked_users_notified"
RETURNED = "provider_reply_returned_to_human_no_change"
# Text that says the offer is not final. A defence in depth behind the extraction: a reply carrying it is never applied,
# whatever decision the model proposed.
NOT_FINAL = re.compile(r"\bnot (?:final|yet (?:approved|confirmed|renewed))|\bconditional\b|\bsubject to\b|signature still required|"
                       r"do not treat|still (?:required|pending)|\buntil both\b", re.I)


def _now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _d(value: str) -> date:
    return date.fromisoformat(value)


def _one_year_term(start: date) -> date:
    """Last day of a one-year term that begins on `start`."""
    try:
        return start.replace(year=start.year + 1) - timedelta(days=1)
    except ValueError:  # a term starting on 29 February
        return start.replace(year=start.year + 1, day=28)


def _audit(conn, key: str, entity_id: str, event_type: str, actor: str | None, notes: str) -> None:
    conn.execute("INSERT OR IGNORE INTO audit_log (event_id, entity_type, entity_id, event_type, actor_employee_id, created_at, notes) "
                 "VALUES (?,?,?,?,?,?,?)", (key, "subscription", entity_id, event_type, actor, _now(), notes))


def get_run(conn, run_id: str):
    return conn.execute("SELECT * FROM renewal_runs WHERE run_id = ?", (run_id,)).fetchone()


def _contract_facts(conn, contract_id: str):
    return conn.execute(
        "SELECT c.contract_id, c.end_date, c.annual_cost, c.renewal_notice_days, c.owner_department_id, c.document_path, c.system_id, "
        "s.subscription_id, s.seat_limit, s.active_seats, sy.system_name, d.default_manager_id, d.name AS department "
        "FROM contracts c JOIN software_subscriptions s ON s.contract_id = c.contract_id JOIN systems sy ON sy.system_id = c.system_id "
        "JOIN departments d ON d.department_id = c.owner_department_id WHERE c.contract_id = ?", (contract_id,)).fetchone()


def find_candidates(conn, as_of: str) -> list[sqlite3.Row]:
    """Active contracts inside their review window whose subscription is over its seat limit (the blocker)."""
    today = _d(as_of)
    rows = conn.execute(
        "SELECT c.contract_id, c.end_date FROM contracts c JOIN software_subscriptions s ON s.contract_id = c.contract_id "
        "WHERE c.status = 'active' AND s.active_seats > s.seat_limit ORDER BY c.end_date").fetchall()
    return [r for r in rows if _d(r["end_date"]) - timedelta(days=REVIEW_DAYS) <= today <= _d(r["end_date"])]


def _contract_term_line(conn, document_path: str, key: str) -> str:
    """One `key: value` line from the contract document (for example termination_terms)."""
    try:
        with open(os.path.join(ROOT, "data", document_path), encoding="utf-8") as fh:
            for line in fh:
                if line.startswith(key + ":"):
                    return line.split(":", 1)[1].strip()
    except OSError:
        pass
    return ""


def schedule(conn, notifier, as_of: str, channel: str = "slack") -> list[dict]:
    """The scheduled trigger: a plain function a test or a cron job can call. One run per contract (created or reused);
    the approver is asked once, however many times the schedule fires."""
    if channel not in CHANNELS:
        raise ValueError(f"Unknown notification channel {channel!r}; use one of {CHANNELS}.")
    out = []
    for cand in find_candidates(conn, as_of):
        f = _contract_facts(conn, cand["contract_id"])
        end = _d(f["end_date"])
        run_id = f"RR-{re.sub(r'[^A-Z0-9]+', '-', f['system_name'].upper()).strip('-')}-{end.year}"
        deadline = end - timedelta(days=f["renewal_notice_days"])
        urgent = int((deadline - _d(as_of)).days <= URGENT_DAYS)
        blocked = conn.execute("SELECT COUNT(DISTINCT employee_id) FROM access_requests WHERE system_id = ? AND status = 'blocked'",
                               (f["system_id"],)).fetchone()[0]
        with conn:
            created = conn.execute(
                "INSERT OR IGNORE INTO renewal_runs (run_id, contract_id, subscription_id, as_of, stage, status, approver_id, channel, "
                "review_opens, notice_deadline, urgent, created_at, updated_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (run_id, f["contract_id"], f["subscription_id"], as_of, "awaiting_decision", "waiting", f["default_manager_id"], channel,
                 str(end - timedelta(days=REVIEW_DAYS)), str(deadline), urgent, _now(), _now())).rowcount == 1
            run = get_run(conn, run_id)
            # Sent inside the same transaction as the run row, and keyed: a run row without its request cannot persist, and a
            # second firing of the schedule finds the key and sends nothing.
            body = (f"Renewal decision needed for {f['system_name']} ({f['contract_id']}, owner {f['department']}).\n"
                    f"- Contract ends {f['end_date']}; notice deadline {deadline} ({f['renewal_notice_days']} days' notice)"
                    f"{' - ALREADY PASSED' if deadline < _d(as_of) else ''}.{' URGENT.' if urgent else ''}\n"
                    f"- Seats: limit {f['seat_limit']}, active {f['active_seats']}. Annual cost USD {f['annual_cost']:,}.\n"
                    f"- {blocked} employee(s) have a Webex request blocked by the seat limit.\n"
                    f"- Expansions above USD {FINANCE_THRESHOLD:,} annualized also need Finance.\n"
                    f"Reply with an approve or reject decision for run {run_id}.")
            sent = notifier.send(f"decision-request:{run_id}", run_id, run["channel"], "decision_request", run["approver_id"],
                                 f"Decision needed: {f['system_name']} renewal {run_id}", body)
            if created:
                _audit(conn, f"AU-{run_id}-started", f["subscription_id"], "renewal_run_started", None,
                       f"Run {run_id} opened as of {as_of}; urgent={bool(urgent)}.")
        out.append({"run_id": run_id, "created": created, "request_sent": sent, "urgent": bool(urgent), "approver_id": run["approver_id"]})
    return out


def _provider_email(conn, run, requested_seats: int) -> tuple[str, str, str]:
    """Subject, body and Message-ID of the outbound email. Every figure is read from the database or the contract document."""
    f = _contract_facts(conn, run["contract_id"])
    terms = _contract_term_line(conn, f["document_path"], "termination_terms")
    message_id = f"<{run['run_id']}@novaops.example>"
    body = (f"Hello,\n\nNovaOps would like to renew {f['system_name']} contract {f['contract_id']} and expand it to {requested_seats} seats.\n\n"
            f"Current terms: {f['seat_limit']} seats, USD {f['annual_cost']:,} per year, ending {f['end_date']}. "
            f"The contract requires {f['renewal_notice_days']} days' notice before the end date"
            f"{f' ({terms})' if terms else ''}.\n\n"
            f"Please reply with your final confirmation, including your confirmation number, the new seat limit, the annual price "
            f"and the term dates. If anything is conditional, please say so.\n\nNovaOps Procurement\nReference: {run['run_id']}")
    return f"{f['system_name']} renewal {f['contract_id']}: expansion to {requested_seats} seats ({run['run_id']})", body, message_id


def handle_decision_event(conn, notifier, provider, event: dict) -> dict:
    """The internal decision. Recorded once per event_id; only the run's approver may decide; an approval sends the vendor email."""
    event_id = event["event_id"]
    seen = conn.execute("SELECT result FROM processed_events WHERE event_id = ?", (event_id,)).fetchone()
    if seen:
        return {"status": "duplicate", "result": seen["result"]}
    run = get_run(conn, event.get("renewal_run_id") or "")

    def record(result: str, run_id=None) -> dict:
        conn.execute("INSERT INTO processed_events (event_id, run_id, kind, result, processed_at) VALUES (?,?,?,?,?)",
                     (event_id, run_id, "internal_decision", result, _now()))
        return {"status": "processed", "result": result}

    with conn:
        if run is None or run["contract_id"] != event.get("contract_id"):
            return record("ignored:no_matching_run")
        if run["stage"] != "awaiting_decision":
            return record(f"ignored:run_is_{run['stage']}", run["run_id"])
        if event.get("actor_employee_id") != run["approver_id"]:
            notifier.send(f"event-refused:{event_id}", run["run_id"], run["channel"], "needs_human", run["approver_id"],
                          f"Decision refused for {run['run_id']}", f"Event {event_id} was sent by {event.get('actor_employee_id')}, "
                          f"who is not the approver ({run['approver_id']}). Nothing was changed.")
            return record("refused:actor_is_not_the_approver", run["run_id"])
        if event.get("decision") == "rejected":
            conn.execute("UPDATE renewal_runs SET stage='closed', status='closed', outcome='rejected_internally', reason=?, decision_event_id=?, "
                         "updated_at=? WHERE run_id=?", (event.get("reason"), event_id, _now(), run["run_id"]))
            _audit(conn, f"AU-{run['run_id']}-rejected", run["subscription_id"], "renewal_rejected_internally", event["actor_employee_id"],
                   f"Rejected by {event['actor_employee_id']}: {event.get('reason')}")
            return record("rejected", run["run_id"])
        if event.get("decision") != "approved":
            return record("refused:unknown_decision", run["run_id"])
        seats = re.search(r"(\d+)\s+seats", event.get("reason") or "")
        if not seats:  # the seat target is the approver's to state; without it nothing can be asked of the vendor
            conn.execute("UPDATE renewal_runs SET status='needs_human', reason=?, updated_at=? WHERE run_id=?",
                         ("approval does not state a seat target", _now(), run["run_id"]))
            notifier.send(f"event-refused:{event_id}", run["run_id"], run["channel"], "needs_human", run["approver_id"],
                          f"Seat target missing for {run['run_id']}", "The approval does not say how many seats to request. No email was sent.")
            return record("refused:no_seat_target", run["run_id"])
        subject, body, message_id = _provider_email(conn, run, int(seats.group(1)))
        provider.send(f"vendor-email:{run['run_id']}", run["run_id"], "renewal_request", PROVIDER_CONTACT, subject, body, message_id)
        conn.execute("UPDATE renewal_runs SET stage='awaiting_provider_reply', status='waiting', requested_seats=?, decision_event_id=?, "
                     "provider_message_id=?, updated_at=? WHERE run_id=?", (int(seats.group(1)), event_id, message_id, _now(), run["run_id"]))
        _audit(conn, f"AU-{run['run_id']}-approved", run["subscription_id"], "renewal_approved_internally", event["actor_employee_id"],
               f"Approved by {event['actor_employee_id']}: expansion to {seats.group(1)} seats. Vendor email {message_id} queued.")
        return record("approved", run["run_id"])


def validate_proposal(conn, run, proposal: dict, parsed: dict, fixture_id: str) -> list[str]:
    """Deterministic gate on an untrusted proposal. An empty list means the reply may be applied; any reason means a human decides."""
    f = _contract_facts(conn, run["contract_id"])
    why = []
    if proposal["decision"] != "approved":
        why.append(f"the reply is {proposal['decision']}, not an approval")
    if proposal["conditions"]:
        why.append("the reply carries open conditions: " + "; ".join(proposal["conditions"]))
    if proposal["missing_fields"]:
        why.append("the reply does not state " + ", ".join(proposal["missing_fields"]))
    if NOT_FINAL.search(parsed["body"]):
        why.append("the reply text says the offer is not final")
    if parsed["fixture_id"] and parsed["fixture_id"] != fixture_id:
        why.append("the fixture header does not match the fetched reply")
    if proposal["contract_id"] and proposal["contract_id"] != run["contract_id"]:
        why.append(f"the reply is about {proposal['contract_id']}, not {run['contract_id']}")
    if proposal["confirmation_id"] and proposal["confirmation_id"] not in parsed["body"]:
        why.append("the confirmation number does not appear in the email")
    if proposal["new_seat_limit"] is not None and proposal["new_seat_limit"] != run["requested_seats"]:
        why.append(f"the seat limit {proposal['new_seat_limit']} is not the {run['requested_seats']} requested")
    if proposal["new_seat_limit"] is not None and proposal["new_seat_limit"] < f["active_seats"]:
        why.append(f"the seat limit {proposal['new_seat_limit']} is below the {f['active_seats']} seats in use")
    cost = proposal["annual_cost_usd"]
    if cost is not None and cost < f["annual_cost"]:
        why.append(f"the price USD {cost:,} is below the current USD {f['annual_cost']:,}")
    if cost is not None and cost - f["annual_cost"] > FINANCE_THRESHOLD:
        why.append(f"the increase USD {cost - f['annual_cost']:,} is above the USD {FINANCE_THRESHOLD:,} Finance threshold")
    start, end = proposal["term_start_date"], proposal["term_end_date"]
    if start and start != str(_d(f["end_date"]) + timedelta(days=1)):
        why.append(f"the term starts {start}, not the day after the current term ends")
    if start and end and end != str(_one_year_term(_d(start))):
        why.append(f"the term ends {end}, not one year after it starts")
    return why


def handle_provider_reply(conn, notifier, reply: dict, extract) -> dict:
    """One vendor reply (`reply` has fixture_id and raw text). `extract(raw, fixture_id)` returns the proposal. The reply is
    recorded once per Message-ID; only a complete, approved reply for the pending run changes the database."""
    from .extract import parse_eml
    parsed = parse_eml(reply["raw"])
    message_id = parsed["message_id"] or ""
    seen = conn.execute("SELECT verdict FROM provider_replies WHERE message_id = ?", (message_id,)).fetchone()
    if seen:
        return {"status": "duplicate", "outcome": APPLIED if seen["verdict"] == "applied" else RETURNED}
    run_id = (parsed["in_reply_to"] or "").strip("<>").split("@")[0]
    run = get_run(conn, run_id)
    if run is None or run["stage"] != "awaiting_provider_reply":
        return {"status": "unmatched", "outcome": RETURNED, "reasons": ["the reply does not match a run waiting for the provider"]}
    proposal = extract(reply["raw"], reply["fixture_id"])  # may raise: the reply is then not recorded and can be retried
    reasons = validate_proposal(conn, run, proposal, parsed, reply["fixture_id"])
    f = _contract_facts(conn, run["contract_id"])
    with conn:
        conn.execute("INSERT INTO provider_replies (message_id, run_id, fixture_id, raw, proposal, verdict, reasons, received_at) "
                     "VALUES (?,?,?,?,?,?,?,?)", (message_id, run_id, reply["fixture_id"], reply["raw"], json.dumps(proposal),
                                                  "returned_to_human" if reasons else "applied", json.dumps(reasons), _now()))
        conn.execute("INSERT INTO processed_events (event_id, run_id, kind, result, processed_at) VALUES (?,?,?,?,?)",
                     (message_id, run_id, "provider_reply", "returned_to_human" if reasons else "applied", _now()))
        if reasons:
            conn.execute("UPDATE renewal_runs SET status='needs_human', outcome=?, reason=?, updated_at=? WHERE run_id=?",
                         (RETURNED, "; ".join(reasons)[:500], _now(), run_id))
            notifier.send(f"escalation:{run_id}:{message_id}", run_id, run["channel"], "needs_human", run["approver_id"],
                          f"Provider reply needs a human: {run_id}",
                          "The vendor's reply was not applied. Nothing in the database changed.\n- " + "\n- ".join(reasons))
            _audit(conn, f"AU-{run_id}-reply-{fixture_slug(reply['fixture_id'])}", run["subscription_id"], "provider_reply_returned_to_human",
                   None, f"Reply {reply['fixture_id']} not applied: " + "; ".join(reasons)[:400])
            return {"status": "processed", "outcome": RETURNED, "reasons": reasons, "proposal": proposal, "notified": []}
        conn.execute("UPDATE contracts SET end_date=?, annual_cost=? WHERE contract_id=?",
                     (proposal["term_end_date"], proposal["annual_cost_usd"], run["contract_id"]))
        conn.execute("UPDATE software_subscriptions SET seat_limit=?, annual_cost=?, renewal_date=? WHERE subscription_id=?",
                     (proposal["new_seat_limit"], proposal["annual_cost_usd"], proposal["term_end_date"], run["subscription_id"]))
        audit_id = f"AU-{run_id}-applied"
        conn.execute("INSERT INTO applied_updates (run_id, contract_id, subscription_id, confirmation_id, old_seat_limit, new_seat_limit, "
                     "old_annual_cost, new_annual_cost, new_end_date, audit_event_id, applied_at) VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                     (run_id, run["contract_id"], run["subscription_id"], proposal["confirmation_id"], f["seat_limit"],
                      proposal["new_seat_limit"], f["annual_cost"], proposal["annual_cost_usd"], proposal["term_end_date"], audit_id, _now()))
        _audit(conn, audit_id, run["subscription_id"], "renewal_applied", run["approver_id"],
               f"Provider confirmation {proposal['confirmation_id']}: seats {f['seat_limit']}->{proposal['new_seat_limit']}, cost USD "
               f"{f['annual_cost']:,}->{proposal['annual_cost_usd']:,}, term ends {proposal['term_end_date']}.")
        conn.execute("UPDATE renewal_runs SET stage='done', status='applied', outcome=?, reason=NULL, provider_message_id=?, updated_at=? "
                     "WHERE run_id=?", (APPLIED, message_id, _now(), run_id))
        notified = []
        for row in conn.execute("SELECT employee_id, GROUP_CONCAT(request_id) AS requests FROM access_requests "
                                "WHERE system_id = ? AND status = 'blocked' GROUP BY employee_id", (f["system_id"],)).fetchall():
            sent = notifier.send(f"blocker-changed:{run_id}:{row['employee_id']}", run_id, run["channel"], "blocker_changed", row["employee_id"],
                                 f"{f['system_name']} seat limit changed",
                                 f"The seat limit that blocked your {f['system_name']} request ({row['requests']}) changed: the contract now "
                                 f"allows {proposal['new_seat_limit']} seats. This is a notification only, not a grant of access; your request "
                                 "continues through its normal approval.")
            if sent:
                notified.append(row["employee_id"])
    return {"status": "processed", "outcome": APPLIED, "reasons": [], "proposal": proposal, "notified": notified}


def fixture_slug(fixture_id: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", fixture_id.lower()).strip("-")[-40:]
