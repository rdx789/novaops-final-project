"""Durable storage for the renewal workflow: one SQLite file holding the NovaOps business tables (built once from the
shipped schema.sql + seed.sql) and the workflow's own tables. Every stage commits before it returns, so a process that
dies between stages loses nothing; the rows, not memory, say where a run is.

Business tables are the ones the spec names (contracts, software_subscriptions, access_requests, employees, approvals,
audit_log). The agent's MCP server keeps its own in-memory copy of the same seed, so this file is the renewal workflow's
copy of the world: it shares the schema, the seed and the documents with the agent, and nothing else."""
import os
import sqlite3

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DB_DIR = os.path.join(ROOT, "data", "database")
DEFAULT_PATH = os.environ.get("NOVAOPS_RENEWAL_DB") or os.path.join(ROOT, "data", ".renewal", "renewal.db")

WORKFLOW_TABLES = """
CREATE TABLE IF NOT EXISTS renewal_runs (
    run_id TEXT PRIMARY KEY, contract_id TEXT NOT NULL UNIQUE, subscription_id TEXT NOT NULL, as_of TEXT NOT NULL,
    stage TEXT NOT NULL, status TEXT NOT NULL, approver_id TEXT NOT NULL, channel TEXT NOT NULL,
    review_opens TEXT NOT NULL, notice_deadline TEXT NOT NULL, urgent INTEGER NOT NULL,
    requested_seats INTEGER, decision_event_id TEXT, provider_message_id TEXT, outcome TEXT, reason TEXT,
    created_at TEXT NOT NULL, updated_at TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS processed_events (
    event_id TEXT PRIMARY KEY, run_id TEXT, kind TEXT NOT NULL, result TEXT NOT NULL, processed_at TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS outbox (
    message_key TEXT PRIMARY KEY, run_id TEXT, port TEXT NOT NULL, channel TEXT NOT NULL, kind TEXT NOT NULL,
    recipient TEXT NOT NULL, subject TEXT NOT NULL, body TEXT NOT NULL, message_id TEXT,
    delivery_status TEXT NOT NULL, created_at TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS provider_replies (
    message_id TEXT PRIMARY KEY, run_id TEXT NOT NULL, fixture_id TEXT NOT NULL, raw TEXT NOT NULL,
    proposal TEXT NOT NULL, verdict TEXT NOT NULL, reasons TEXT NOT NULL, received_at TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS applied_updates (
    run_id TEXT PRIMARY KEY, contract_id TEXT NOT NULL, subscription_id TEXT NOT NULL, confirmation_id TEXT NOT NULL,
    old_seat_limit INTEGER NOT NULL, new_seat_limit INTEGER NOT NULL, old_annual_cost INTEGER NOT NULL,
    new_annual_cost INTEGER NOT NULL, new_end_date TEXT NOT NULL, audit_event_id TEXT NOT NULL, applied_at TEXT NOT NULL);
"""


def connect(path: str | None = None) -> sqlite3.Connection:
    """Open (and on first use build) the renewal database. ':memory:' gives a throwaway one for tests."""
    path = path or DEFAULT_PATH
    if path != ":memory:":
        os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
    conn = sqlite3.connect(path, timeout=30)  # 30 s: wait for a lock another process holds instead of failing at once
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    seeded = conn.execute("SELECT 1 FROM sqlite_master WHERE name = 'contracts'").fetchone()
    if not seeded:
        for name in ("schema.sql", "seed.sql"):
            with open(os.path.join(DB_DIR, name), encoding="utf-8") as fh:
                conn.executescript(fh.read())
    conn.executescript(WORKFLOW_TABLES)
    conn.commit()
    return conn
