# Renewal workflow: contract renewal

A scheduler finds over-seat contracts and asks the approver. On approval a vendor email is queued. When the provider replies, one model call proposes a decision and code validates it. Only a clean, final, matching reply changes the database.

**Kind:** standalone, asynchronous process. A schedule starts a run, then inbound events move it forward.

`schedule()`, `handle_decision_event()` and `handle_provider_reply()` in `renewal/workflow.py` are separate entry points. Each stage is committed on its own, events are idempotent by id, and the run survives a process restart between stages. It does not use the agent or the graph.

Limit: nothing runs it on its own. No cron job calls `schedule()`, no listener receives the approver's decision or the provider's email, and the email and notification adapters are mocks that read fixture files. `renewal/scenario.py` plays the schedule and the events in order to test it.

```mermaid
flowchart TD
    A["Schedule<br/>over-seat contracts in the 90-day window"]:::code
    B["Approval request<br/>run row + request, one commit"]:::code
    C["Decision event<br/>approver only, once per event id"]:::code
    R["Rejected<br/>run closed, no email"]:::io
    D["Vendor email queued<br/>outbox, keyed by message"]:::code
    E["Extract proposal<br/>forced tool call on the reply"]:::model
    F["Validate proposal<br/>final, matching, within limits"]:::code
    G["Applied<br/>contract update, audit, notify once"]:::ok
    H["Returned to human<br/>no business change"]:::warn

    A --> B --> C
    C -->|rejected| R
    C -->|approved| D --> E --> F
    F -->|all checks pass| G
    F -->|any check fails| H

    classDef model fill:#EEEDFE,stroke:#534AB7,color:#3C3489
    classDef code fill:#E1F5EE,stroke:#0F6E56,color:#085041
    classDef io fill:#F1EFE8,stroke:#5F5E5A,color:#444441
    classDef ok fill:#EAF3DE,stroke:#3B6D11,color:#27500A
    classDef warn fill:#FAEEDA,stroke:#854F0B,color:#633806
```

Purple is the model. Teal is deterministic code. The model never writes anything.

## Stages

Every stage is its own committed transaction, so a process can die between stages and resume.

| Stage | Where | What happens |
| ----- | ----- | ------------ |
| Schedule | `renewal/workflow.py` `schedule` | Candidates are active contracts inside the 90-day review window with `active_seats > seat_limit`. Run id `RR-WEBEX-2026`. The approver is the department's `default_manager_id`. The run is urgent when the notice deadline is within 45 days or already past. The run row and the decision request are committed together. |
| Decision event | `handle_decision_event` | Recorded once per `event_id`. Only the run's approver can decide. The requested seat count is parsed from the reason. Approval queues the vendor email (Message-ID `<RR-WEBEX-2026@novaops.example>`, facts from the database and the contract document). Rejection closes the run. |
| Extract proposal | `renewal/extract.py` | A forced tool call, `submit_renewal_decision`, through `forced_tool.py`. The code owns `fixture_id`, `message_id` and `missing_fields`. The result is checked against `provider_renewal_decision.schema.json`. A failure raises `ProviderExtractionError`, leaves the reply unrecorded, and can be retried. |
| Validate proposal | `validate_proposal` | See the checks below. |
| Apply | `handle_provider_reply` | Updates the contract and subscription, writes the audit event `AU-<run>-applied`, and notifies each blocked employee once (key `blocker-changed:<run>:<employee>`). The notice is not a grant: the access request stays `blocked`. |

## Validation checks

The reply is applied only when all of these hold. Any failure goes to a human with no business change.

- Decision is approved, with no conditions and no missing fields.
- The body does not match the `NOT_FINAL` text guard ("not final", "conditional", "subject to", "signature still required" and similar), whatever the model proposed.
- The fixture header, the contract id and the confirmation number (it must appear in the body) all match.
- Seats equal the requested number and are not below active seats.
- Price is not below the current price, and the increase is at most USD 7,500 (the Finance threshold from `internal_memos/saas_renewal_freeze_q3.md`).
- The new term starts the day after the current end and ends one year later.

A non-applied reply sets the run status to `needs_human` and queues an escalation. The run keeps its stage `awaiting_provider_reply`, so a later final reply can still be applied.

## Replay safety

| Event | Guarded by |
| ----- | ---------- |
| Schedule | run id, audit key `AU-<run>-started` |
| Decision | `processed_events` by `event_id` |
| Provider reply | Message-ID, matched to the run through In-Reply-To |
| Messages | `outbox` insert-or-ignore on `message_key` |

`renewal/scenario.py` `run_scenario` closes and reopens the SQLite file between stages and replays every event twice.

## Outcomes on the supplied replies

| Reply | Outcome |
| ----- | ------- |
| Approved | `approved_provider_reply_applied_and_blocked_users_notified` |
| Conditional | `provider_reply_returned_to_human_no_change` |
| Ambiguous | `provider_reply_returned_to_human_no_change` |

## Tracing

`run_scenario_traced` wraps a run in a `renewal_run` span (user `renewal-scheduler`, session `renewal:<item>`). It posts three scores: `outcome_as_expected`, `replay_safe` and `no_write_unless_applied`.

## Tests

`tests/test_renewal.py` (25 tests, real SQLite, no network).
