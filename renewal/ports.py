"""The two replaceable integration ports, and their mock implementations (the required ones).

`NotificationAdapter` sends the approver's decision request and the user notifications. `ProviderEmailAdapter` sends the
vendor email and fetches a reply. A real Slack, WhatsApp or mail adapter implements the same methods; tests inject the
mocks, which write every outgoing message to the outbox table and read replies from the supplied fixtures.

`send` takes a `key` that is the message's idempotency key: sending the same key again stores nothing and returns False,
so a replayed stage cannot notify anyone twice."""
import email
import json
import os
import random
import sqlite3
from datetime import datetime, timezone
from typing import Protocol

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
FIXTURES = os.path.join(ROOT, "data", "workflows", "renewal")
CHANNELS = ("slack", "email", "whatsapp")


class NotificationAdapter(Protocol):
    def send(self, key: str, run_id: str, channel: str, kind: str, recipient: str, subject: str, body: str) -> bool: ...
    def decision_event(self, event_id: str) -> dict: ...


class ProviderEmailAdapter(Protocol):
    def send(self, key: str, run_id: str, kind: str, recipient: str, subject: str, body: str, message_id: str) -> bool: ...
    def fetch_reply(self, fixture_id: str | None = None, seed: int | None = None) -> dict: ...


def _now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _store(conn: sqlite3.Connection, port: str, key: str, run_id: str, channel: str, kind: str, recipient: str,
           subject: str, body: str, message_id: str | None) -> bool:
    """Insert into the outbox unless the key is there; True when this call is the one that stored it. The caller commits."""
    cur = conn.execute("INSERT OR IGNORE INTO outbox (message_key, run_id, port, channel, kind, recipient, subject, body, message_id, "
                       "delivery_status, created_at) VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                       (key, run_id, port, channel, kind, recipient, subject, body, message_id, "delivered", _now()))
    return cur.rowcount == 1


class MockNotificationAdapter:
    """Internal messages go to the outbox; decisions are read from internal_approval_events.jsonl by event id."""

    def __init__(self, conn: sqlite3.Connection, events_path: str | None = None):
        self.conn = conn
        self.events_path = events_path or os.path.join(FIXTURES, "internal_approval_events.jsonl")

    def send(self, key, run_id, channel, kind, recipient, subject, body) -> bool:
        if channel not in CHANNELS:
            raise ValueError(f"Unknown notification channel {channel!r}; use one of {CHANNELS}.")
        return _store(self.conn, "notification", key, run_id, channel, kind, recipient, subject, body, None)

    def decision_event(self, event_id: str) -> dict:
        with open(self.events_path, encoding="utf-8") as fh:
            for line in fh:
                if line.strip() and json.loads(line)["event_id"] == event_id:
                    return json.loads(line)
        raise KeyError(f"No internal approval event {event_id!r} in {self.events_path}.")


class MockProviderEmailAdapter:
    """Outgoing vendor email goes to the outbox; the reply is one of the four supplied .eml fixtures."""

    def __init__(self, conn: sqlite3.Connection, fixtures_dir: str | None = None):
        self.conn = conn
        self.dir = fixtures_dir or FIXTURES

    def send(self, key, run_id, kind, recipient, subject, body, message_id) -> bool:
        return _store(self.conn, "provider_email", key, run_id, "email", kind, recipient, subject, body, message_id)

    def fetch_reply(self, fixture_id: str | None = None, seed: int | None = None) -> dict:
        """By fixture id when given, else a demo pick weighted by the manifest (a seed makes the pick repeatable)."""
        with open(os.path.join(self.dir, "provider_reply_manifest.json"), encoding="utf-8") as fh:
            manifest = json.load(fh)
        if fixture_id is None:
            fixture_id = random.Random(seed).choices([m["fixture_id"] for m in manifest], [m["demo_weight"] for m in manifest])[0]
        entry = next((m for m in manifest if m["fixture_id"] == fixture_id), None)
        if entry is None:
            raise KeyError(f"No provider reply fixture {fixture_id!r}; known: {[m['fixture_id'] for m in manifest]}.")
        with open(os.path.join(self.dir, entry["path"]), encoding="utf-8") as fh:
            raw = fh.read()
        return {"fixture_id": fixture_id, "raw": raw, "message_id": email.message_from_string(raw)["Message-ID"]}
