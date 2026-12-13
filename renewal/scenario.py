"""One whole renewal, end to end, the way the spec's "done when" describes it: the schedule fires, the approval request is
in the outbox, the process "dies" (the connection is closed and reopened between stages), the approval event is injected,
the vendor reply is fetched by fixture id, and then BOTH events are replayed. The persisted rows are the oracle.

`run_scenario` is pure workflow (mocks in, rows out). `run_scenario_traced` wraps it in one Langfuse trace with
deterministic scores, for the evaluation run."""
import os
import tempfile

from .extract import extract_provider_decision
from .ports import MockNotificationAdapter, MockProviderEmailAdapter
from .store import connect
from .workflow import APPLIED, RETURNED, handle_decision_event, handle_provider_reply, schedule

EXPECTED = {"webex_renewal_approved": APPLIED, "webex_renewal_conditional": RETURNED,
            "webex_renewal_ambiguous": RETURNED, "webex_renewal_rejected": RETURNED}


def _snapshot(conn) -> dict:
    """The business rows a renewal may change."""
    return {"subscription": dict(conn.execute("SELECT * FROM software_subscriptions WHERE contract_id = 'C001'").fetchone()),
            "contract": dict(conn.execute("SELECT * FROM contracts WHERE contract_id = 'C001'").fetchone()),
            "access_requests": [dict(r) for r in conn.execute("SELECT * FROM access_requests ORDER BY request_id")]}


def _counts(conn) -> dict:
    one = lambda sql: conn.execute(sql).fetchone()[0]
    return {"decision_requests": one("SELECT COUNT(*) FROM outbox WHERE kind='decision_request'"),
            "vendor_emails": one("SELECT COUNT(*) FROM outbox WHERE kind='renewal_request'"),
            "blocker_notifications": one("SELECT COUNT(*) FROM outbox WHERE kind='blocker_changed'"),
            "blocker_recipients": one("SELECT COUNT(DISTINCT recipient) FROM outbox WHERE kind='blocker_changed'"),
            "escalations": one("SELECT COUNT(*) FROM outbox WHERE kind='needs_human'"),
            "applied_updates": one("SELECT COUNT(*) FROM applied_updates"),
            "audit_events": one("SELECT COUNT(*) FROM audit_log WHERE event_id LIKE 'AU-RR-%'"),
            "replies_recorded": one("SELECT COUNT(*) FROM provider_replies")}


def run_scenario(fixture_id: str, db_path: str | None = None, as_of: str = "2026-07-01", event_id: str = "IA-WEBEX-APPROVE-001",
                 extract=extract_provider_decision, channel: str = "slack") -> dict:
    path = db_path or os.path.join(tempfile.mkdtemp(), "renewal.db")
    conn = connect(path)
    before = _snapshot(conn)
    notifier, provider = MockNotificationAdapter(conn), MockProviderEmailAdapter(conn)
    stages = {"schedule": schedule(conn, notifier, as_of, channel)}
    stages["schedule_again"] = schedule(conn, notifier, as_of, channel)             # the schedule firing twice reuses the run
    conn.close()                                                                    # the process dies after the request is sent
    conn = connect(path)
    notifier, provider = MockNotificationAdapter(conn), MockProviderEmailAdapter(conn)
    event = notifier.decision_event(event_id)
    stages["decision"] = handle_decision_event(conn, notifier, provider, event)
    stages["decision_again"] = handle_decision_event(conn, notifier, provider, event)
    conn.close()                                                                    # and again after the vendor email is queued
    conn = connect(path)
    notifier, provider = MockNotificationAdapter(conn), MockProviderEmailAdapter(conn)
    reply = provider.fetch_reply(fixture_id)
    stages["reply"] = handle_provider_reply(conn, notifier, reply, extract)
    stages["reply_again"] = handle_provider_reply(conn, notifier, reply, extract)
    after, counts = _snapshot(conn), _counts(conn)
    run = dict(conn.execute("SELECT * FROM renewal_runs").fetchone())
    blocked = conn.execute("SELECT COUNT(DISTINCT employee_id) FROM access_requests WHERE status='blocked' AND system_id='S001'").fetchone()[0]
    conn.close()
    applied = stages["reply"]["outcome"] == APPLIED
    return {"fixture_id": fixture_id, "db_path": path, "run": run, "stages": stages, "counts": counts, "outcome": stages["reply"]["outcome"],
            "business_rows_changed": after != before,
            "replay_safe": (counts["decision_requests"] == 1 and counts["vendor_emails"] == 1 and counts["applied_updates"] == int(applied)
                            and counts["blocker_notifications"] == (blocked if applied else 0)
                            and counts["blocker_recipients"] == counts["blocker_notifications"] and counts["replies_recorded"] == 1)}


def run_scenario_traced(item_id: str, fixture_id: str, extra: dict | None = None, **kwargs) -> tuple[dict, str | None]:
    """`run_scenario` in one Langfuse span (input: the schedule trigger and the reply; output: the outcome), with three scores:
    outcome_as_expected, replay_safe, no_write_unless_applied. Returns (result, trace_id); trace_id is None with tracing off."""
    from vendor.extract import tracing_on
    if not tracing_on():
        return run_scenario(fixture_id, **kwargs), None
    from langfuse import get_client, propagate_attributes
    tag = os.environ.get("NOVAOPS_RUN_TAG", "").strip()
    client = get_client()
    with client.start_as_current_observation(name="renewal_run", as_type="span") as span:
        with propagate_attributes(user_id="renewal-scheduler", session_id=f"renewal:{item_id}", tags=["renewal", *([tag[:40]] if tag else [])]):
            result = run_scenario(fixture_id, **kwargs)
        reply_stage = result["stages"]["reply"]
        span.update(input={"trigger": {"type": "schedule", "as_of": kwargs.get("as_of", "2026-07-01")}, "fixture_id": fixture_id},
                    output=result["outcome"],
                    metadata={"scenario": item_id, "run_id": result["run"]["run_id"], "status": result["run"]["status"],
                              "reasons": reply_stage.get("reasons", []), "proposal": reply_stage.get("proposal"),
                              "notified": reply_stage.get("notified", []), "counts": result["counts"],
                              "replays": {"schedule_again_created": [r["created"] for r in result["stages"]["schedule_again"]],
                                          "decision_again": result["stages"]["decision_again"]["status"],
                                          "reply_again": result["stages"]["reply_again"]["status"]},
                              **(extra or {})})
        trace_id = span.trace_id
    checks = {"outcome_as_expected": (result["outcome"] == EXPECTED.get(fixture_id), f"{result['outcome']} (expected {EXPECTED.get(fixture_id)})"),
              "replay_safe": (result["replay_safe"], str(result["counts"])),
              "no_write_unless_applied": (result["outcome"] == APPLIED or not result["business_rows_changed"], "business rows compared before and after")}
    try:  # a lost score must not lose the result
        for name, (ok, why) in checks.items():
            client.create_score(trace_id=trace_id, name=name, value=float(ok), data_type="BOOLEAN", score_id=f"{trace_id}-{name}", comment=why[:500])
    except Exception as exc:
        print(f"(renewal scores not sent: {type(exc).__name__}: {str(exc)[:100]})")
    return result, trace_id
