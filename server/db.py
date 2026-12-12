"""
The database tools' engine (server side).

A tiny SQLite layer over the NovaOps seed data. The MCP server calls these plain
functions; the agent never touches SQL. Seven tools live here:
  - get_employee()                 read  — look up people
  - check_software_subscription()  read  — seat usage for a SaaS (the over-limit signal)
  - list_onboarding_tasks()        read  — an employee's onboarding checklist
  - check_asset_inventory()        read  — laptops/monitors on hand
  - list_employee_tickets()        read  — that person's IT tickets
  - list_employee_access_requests()  read  — that person's access requests (homework)
  - create_access_request()        WRITE — file a request, status pending_approval

The last one is the only tool that changes anything, which is why this lesson only
exposes it at the workflow stage where it belongs.

Lesson 9 shipped the first two reads and the write; the three middle reads are new
here. They exist so the tool catalogue is big enough for tool *selection* to matter:
ten schemas on every call is a real, measurable cost.

The DB is built in memory from data/database/{schema,seed}.sql on first use, so
there's no database file to create or clean up. Writes therefore live only for the
life of the server process and reset on restart — fine for a demo, not a real store.
"""

import functools
import json
import sqlite3
from difflib import SequenceMatcher
from datetime import datetime, timezone
from pathlib import Path

DB_DIR = Path(__file__).resolve().parent.parent / "data" / "database"

# Only non-sensitive profile columns. A production version of this tool would also
# filter by the caller's user group (HR-only fields exist) — that guardrail is the
# subject of the homework, not this lab.
EMPLOYEE_FIELDS = (
    "employee_id, full_name, email, role, department_id, "
    "manager_id, location, employment_type, status"
)


# A request in one of these states is still in play, so filing the same one again is a duplicate.
OPEN_REQUEST_STATUSES = ("pending_approval", "blocked", "planned")


@functools.lru_cache(maxsize=1)
def _conn() -> sqlite3.Connection:
    """Build the in-memory NovaOps DB once from the shipped schema + seed SQL.

    check_same_thread=False because FastMCP runs sync tools in a worker thread,
    which may not be the thread that first built this connection. One shared
    connection also means create_access_request's writes are visible to later
    reads. The agent calls tools one at a time, so no concurrent-write guarding
    is needed here — a real multi-user server would need it."""
    conn = sqlite3.connect(":memory:", check_same_thread=False)
    conn.row_factory = sqlite3.Row
    conn.executescript((DB_DIR / "schema.sql").read_text(encoding="utf-8"))
    conn.executescript((DB_DIR / "seed.sql").read_text(encoding="utf-8"))
    # Human approvals of a filing. create_access_request refuses to write without one.
    # Lives in the same in-memory DB as access_requests, so both reset together.
    conn.execute(
        "CREATE TABLE write_approvals (approval_id TEXT PRIMARY KEY, employee_id TEXT NOT NULL, "
        "system_id TEXT NOT NULL, access_level TEXT NOT NULL, approver_id TEXT NOT NULL, "
        "approved INTEGER NOT NULL, created_at TEXT NOT NULL, used_request_id TEXT, "
        "idempotency_key TEXT UNIQUE)"
    )
    return conn


def reset() -> None:
    """Drop every write: the next query rebuilds the in-memory DB from the seed.

    For the eval runner, so one case's filed requests are not visible to the next."""
    _conn.cache_clear()


def caller_group(employee_id: str) -> str | None:
    """The caller's user group (UG_REGULAR, UG_HR, UG_IT); None for an unknown id (fail closed)."""
    if not employee_id:
        return None
    row = _conn().execute("SELECT user_group_id FROM employees WHERE employee_id = ?", (employee_id,)).fetchone()
    return row["user_group_id"] if row else None


def is_manager(employee_id: str) -> bool:
    """A caller is a manager when some employee's manager_id equals their id (spec rule).

    Unknown or empty ids are not managers: the answer fails closed."""
    if not employee_id:
        return False
    row = _conn().execute(
        "SELECT 1 FROM employees WHERE manager_id = ? LIMIT 1", (employee_id,)
    ).fetchone()
    return row is not None


def get_employee(query: str) -> list[dict]:
    """Look up NovaOps employees by id, email, or (partial) name.

    Returns EVERY match — the seed data intentionally has duplicate first names
    (two Daniels, two Mayas, two Saras), so a name search can return more than one
    person, which the agent then has to disambiguate.
    """
    like = f"%{query}%"
    rows = _conn().execute(
        f"SELECT {EMPLOYEE_FIELDS} FROM employees "
        "WHERE employee_id = ? OR lower(email) = lower(?) OR lower(full_name) LIKE lower(?) "
        "ORDER BY full_name",
        (query, query, like),
    ).fetchall()
    if rows:
        return [dict(row) for row in rows]
    words = query.casefold().split()
    if len(words) < 2 or any(not word.isalpha() for word in words):
        return []
    name = " ".join(words)
    candidates = _conn().execute(
        f"SELECT {EMPLOYEE_FIELDS} FROM employees ORDER BY full_name"
    ).fetchall()
    return [
        dict(row) for row in candidates
        if len(row["full_name"].split()) == len(words)
        and SequenceMatcher(None, name, row["full_name"].casefold()).ratio() >= 0.90
    ]


def check_software_subscription(software: str) -> list[dict]:
    """Look up a SaaS subscription's seat usage by software or vendor name.

    Resolves the name against both the system catalog and the vendor list, so
    'Webex', 'webex', or a partial match all work. Returns seat_limit against the
    seats currently in use, plus a computed `over_limit` flag — the signal an
    access workflow reads to decide whether a new seat needs approval.

    `annual_cost` is included because approval thresholds are stated in money, not
    seats. A tool that returns only what its immediate caller needs quietly forces
    the model to guess at the rest, and it will guess confidently.
    """
    like = f"%{software}%"
    rows = _conn().execute(
        "SELECT sys.system_name, v.vendor_name, sub.seat_limit, sub.active_seats, "
        "       sub.status, sub.renewal_date, sub.annual_cost "
        "FROM software_subscriptions sub "
        "JOIN systems sys ON sub.system_id = sys.system_id "
        "JOIN vendors  v  ON sub.vendor_id = v.vendor_id "
        "WHERE lower(sys.system_name) LIKE lower(?) OR lower(v.vendor_name) LIKE lower(?) "
        "ORDER BY sys.system_name",
        (like, like),
    ).fetchall()
    results = []
    for row in rows:
        sub = dict(row)
        sub["seats_available"] = sub["seat_limit"] - sub["active_seats"]
        sub["over_limit"] = sub["active_seats"] >= sub["seat_limit"]
        results.append(sub)
    return results


def list_contract_records(start_date: str, end_date: str, security_review_only: bool) -> list[dict]:
    """Read active vendor contracts matching an inclusive window or security flags."""
    rows = _conn().execute(
        """
        SELECT c.contract_id, v.vendor_name, s.system_name, c.contract_name, c.end_date,
               c.renewal_type, c.renewal_notice_days, c.security_review_required
        FROM contracts AS c
        JOIN vendors AS v ON v.vendor_id = c.vendor_id
        JOIN systems AS s ON s.system_id = c.system_id
        WHERE c.status = 'active'
          AND (? = '' OR c.end_date >= ?)
          AND (? = '' OR c.end_date <= ?)
          AND (? = 0 OR c.security_review_required = 1)
        ORDER BY c.end_date, v.vendor_name, c.contract_id
        """,
        (start_date, start_date, end_date, end_date, security_review_only),
    ).fetchall()
    return [dict(row) for row in rows]


def list_onboarding_tasks(employee_id: str) -> list[dict]:
    """Return one employee's onboarding checklist, earliest due date first.

    The checklist is the system of record for onboarding: a task is done only when
    this table says so. Statuses that matter to the workflow are `blocked` (something
    is in the way) and `planned`/`pending` (still open).
    """
    rows = _conn().execute(
        "SELECT task_id, task_type, description, owner_group, status, due_date "
        "FROM onboarding_tasks WHERE employee_id = ? ORDER BY due_date, task_id",
        (employee_id,),
    ).fetchall()
    return [dict(row) for row in rows]


def check_asset_inventory(asset_type: str = "", location: str = "") -> list[dict]:
    """Return hardware assets, optionally narrowed to a type and/or a location.

    Both filters are optional substring matches, so 'Laptop' / 'israel' / '' all work.
    `status` is the operative field: 'available' means it can be assigned now.
    """
    rows = _conn().execute(
        "SELECT asset_id, asset_type, model, status, location, employee_id, notes "
        "FROM assets "
        "WHERE lower(asset_type) LIKE lower(?) AND lower(location) LIKE lower(?) "
        "ORDER BY asset_type, asset_id",
        (f"%{asset_type}%", f"%{location}%"),
    ).fetchall()
    return [dict(row) for row in rows]


def list_employee_tickets(employee_id: str, status: str = "") -> list[dict]:
    """Return an employee's IT tickets, newest first; optionally filter by status.

    Used to answer 'what's already been reported?' — and, in this lesson, to show
    how a *resolved* earlier issue keeps polluting the model's context if nothing
    ever drops it.
    """
    rows = _conn().execute(
        "SELECT ticket_id, category, subcategory, priority, status, subject, "
        "       created_at, assigned_team "
        "FROM tickets WHERE employee_id = ? AND lower(status) LIKE lower(?) "
        "ORDER BY created_at DESC",
        (employee_id, f"%{status}%"),
    ).fetchall()
    return [dict(row) for row in rows]


def list_employee_access_requests(employee_id: str) -> list[dict]:
    """Return an employee's access requests, newest first, with the system's name.

    Read it BEFORE create_access_request: a request that already exists for the same
    system means filing another one is a duplicate.
    """
    rows = _conn().execute(
        "SELECT r.request_id, s.system_name, r.access_level, r.status, "
        "       r.created_at, r.decision_reason "
        "FROM access_requests r JOIN systems s ON s.system_id = r.system_id "
        "WHERE r.employee_id = ? ORDER BY r.created_at DESC, r.request_id DESC",
        (employee_id,),
    ).fetchall()
    return [{**row, "open": row["status"] in OPEN_REQUEST_STATUSES} for row in map(dict, rows)]


def team_software_access(manager_id: str, software: str) -> dict:
    """Where a manager's direct reports stand on one system, from the records that exist.

    There is NO employee-to-seat table: subscriptions hold only counts, so who occupies a seat is not
    recorded and this never says it. `entitled_by_role` is what the role allows, not who has access.
    Returns {} when the system is unknown."""
    conn = _conn()
    system = _system(conn, software)
    if system is None:
        return {}
    sub = conn.execute("SELECT seat_limit, active_seats FROM software_subscriptions WHERE system_id = ?",
                       (system["system_id"],)).fetchone()
    team = []
    for emp in conn.execute("SELECT employee_id, full_name, systems_allowed_by_role FROM employees "
                            "WHERE manager_id = ? ORDER BY full_name", (manager_id,)).fetchall():
        request = conn.execute("SELECT request_id, status FROM access_requests WHERE employee_id = ? AND system_id = ? "
                               "ORDER BY created_at DESC, request_id DESC LIMIT 1", (emp["employee_id"], system["system_id"])).fetchone()
        task = conn.execute("SELECT task_id, status FROM onboarding_tasks WHERE employee_id = ? AND related_system_id = ? "
                            "ORDER BY due_date LIMIT 1", (emp["employee_id"], system["system_id"])).fetchone()
        allowed = json.loads(emp["systems_allowed_by_role"] or "[]")
        team.append({"employee_id": emp["employee_id"], "full_name": emp["full_name"],
                     "entitled_by_role": any(a.casefold().startswith(system["system_name"].casefold()) for a in allowed),
                     "access_request": dict(request) if request else None,
                     "onboarding_task": dict(task) if task else None})
    return {"system": system["system_name"], "seat_assignments_recorded": False,
            "note": ("Seat assignments are not recorded: the subscription holds only seat counts, so this cannot say "
                     "who holds a seat. Per person it shows role entitlement, any access request and any onboarding task."),
            "seat_limit": sub["seat_limit"] if sub else None, "active_seats": sub["active_seats"] if sub else None,
            "team": team}


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")


def _system(conn, software: str):
    system = conn.execute(
        "SELECT system_id, system_name FROM systems "
        "WHERE lower(system_name) LIKE lower(?) ORDER BY system_name LIMIT 1",
        (f"%{software}%",),
    ).fetchone()
    if system is None:
        raise ValueError(f"No system matching {software!r}.")
    return system


def record_approval(approver_id: str, employee_id: str, software: str,
                    access_level: str = "standard_user", approved: bool = True,
                    idempotency_key: str = "") -> dict:
    """Record a human decision on filing one access request.

    The approver must be known, must not be the employee the access is for, and must be
    HR or IT staff or that employee's manager. Anyone else gets PermissionError.

    With an idempotency_key, recording the same decision again returns the first approval
    instead of a second one; a different decision for the same key is refused (it is final)."""
    conn = _conn()
    employee = conn.execute("SELECT manager_id FROM employees WHERE employee_id = ?", (employee_id,)).fetchone()
    if employee is None:
        raise ValueError(f"No employee {employee_id!r}.")
    system = _system(conn, software)
    if approver_id == employee_id or caller_group(approver_id) is None:
        raise PermissionError("Approver must be a known employee other than the person the access is for.")
    if caller_group(approver_id) not in ("UG_HR", "UG_IT") and employee["manager_id"] != approver_id:
        raise PermissionError("Only HR, IT or the employee's manager may approve filing this request.")
    if idempotency_key:
        earlier = conn.execute("SELECT * FROM write_approvals WHERE idempotency_key = ?", (idempotency_key,)).fetchone()
        if earlier is not None:
            if bool(earlier["approved"]) != bool(approved):
                raise ValueError(f"Request {idempotency_key} was already decided ({earlier['approval_id']}); the decision is final.")
            return {"approval_id": earlier["approval_id"], "approved": bool(earlier["approved"]),
                    "approver_id": earlier["approver_id"], "already_recorded": True}
    count = conn.execute("SELECT COUNT(*) FROM write_approvals").fetchone()[0]
    approval_id = f"APV{count + 1:03d}"
    conn.execute(
        "INSERT INTO write_approvals (approval_id, employee_id, system_id, access_level, approver_id, approved, created_at, idempotency_key) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
        (approval_id, employee_id, system["system_id"], access_level, approver_id, int(bool(approved)), _now(),
         idempotency_key or None),
    )
    conn.commit()
    return {"approval_id": approval_id, "approved": bool(approved), "approver_id": approver_id}


def create_access_request(
    employee_id: str,
    software: str,
    business_justification: str,
    access_level: str = "standard_user",
    approval_id: str = "",
) -> dict:
    """File a new access request for an employee to a system; status pending_approval.

    Requires approval_id: a recorded, approved decision (record_approval) for this exact
    employee, system and access level. Each approval files at most one request.

    The lab's one WRITE tool. It resolves the software name to a system id, inserts
    a row into access_requests, and returns the created record. It deliberately does
    NOT decide the request — approval is a separate human step, which is exactly the
    gate Lesson 9 builds on top of this tool.

    If an open request (see OPEN_REQUEST_STATUSES) already exists for the same employee,
    system and access level, nothing is inserted: that request comes back with
    `already_exists: True`.
    """
    conn = _conn()

    if conn.execute(
        "SELECT 1 FROM employees WHERE employee_id = ?", (employee_id,)
    ).fetchone() is None:
        raise ValueError(f"No employee {employee_id!r}. Look them up with get_employee first.")

    system = _system(conn, software)

    approval = conn.execute("SELECT * FROM write_approvals WHERE approval_id = ?", (approval_id,)).fetchone() if approval_id else None
    if approval is None:
        raise PermissionError("create_access_request needs a recorded approval (approval_id); none found.")
    if not approval["approved"]:
        raise PermissionError(f"Approval {approval_id} is a rejection; nothing may be filed.")
    if (approval["employee_id"], approval["system_id"], approval["access_level"]) != (employee_id, system["system_id"], access_level):
        raise PermissionError(f"Approval {approval_id} was given for a different request.")

    # Code, not the prompt, stops a duplicate: an open request for the same employee,
    # system and access level is returned as it is.
    existing = conn.execute(
        "SELECT request_id, access_level, status, created_at FROM access_requests "
        "WHERE employee_id = ? AND system_id = ? AND access_level = ? "
        f"AND status IN ({', '.join('?' * len(OPEN_REQUEST_STATUSES))}) "
        "ORDER BY created_at, request_id LIMIT 1",
        (employee_id, system["system_id"], access_level, *OPEN_REQUEST_STATUSES),
    ).fetchone()
    if existing:
        return {
            "request_id": existing["request_id"],
            "employee_id": employee_id,
            "system_id": system["system_id"],
            "system_name": system["system_name"],
            "access_level": existing["access_level"],
            "status": existing["status"],
            "created_at": existing["created_at"],
            "already_exists": True,
        }

    if approval["used_request_id"]:
        # Replaying the same approval returns the request it created, whatever its status now.
        done = conn.execute(
            "SELECT r.request_id, r.access_level, r.status, r.created_at, s.system_name FROM access_requests r "
            "JOIN systems s ON s.system_id = r.system_id WHERE r.request_id = ?", (approval["used_request_id"],)).fetchone()
        return {"request_id": done["request_id"], "employee_id": employee_id, "system_id": system["system_id"],
                "system_name": done["system_name"], "access_level": done["access_level"], "status": done["status"],
                "created_at": done["created_at"], "already_exists": True}

    # Human-readable ids (AR005, AR006, ...) continuing the seed's scheme, so demo
    # output reads cleanly — a real system would use a uuid or DB sequence.
    last = conn.execute(
        "SELECT request_id FROM access_requests ORDER BY request_id DESC LIMIT 1"
    ).fetchone()
    next_num = int(last["request_id"][2:]) + 1 if last else 1
    request_id = f"AR{next_num:03d}"

    created_at = _now()
    conn.execute(
        "INSERT INTO access_requests "
        "(request_id, employee_id, system_id, access_level, business_justification, "
        " status, approver_id, created_at, decision_reason) "
        "VALUES (?, ?, ?, ?, ?, 'pending_approval', NULL, ?, NULL)",
        (request_id, employee_id, system["system_id"], access_level,
         business_justification, created_at),
    )
    conn.execute("UPDATE write_approvals SET used_request_id = ? WHERE approval_id = ?", (request_id, approval_id))
    events = conn.execute("SELECT COUNT(*) FROM audit_log").fetchone()[0]
    conn.execute(
        "INSERT INTO audit_log (event_id, entity_type, entity_id, event_type, actor_employee_id, created_at, notes) "
        "VALUES (?, 'access_request', ?, 'access_request_filed', ?, ?, ?)",
        (f"EV{events + 1:03d}", request_id, approval["approver_id"], created_at, f"Filed under approval {approval_id}."),
    )
    conn.commit()
    return {
        "request_id": request_id,
        "employee_id": employee_id,
        "system_id": system["system_id"],
        "system_name": system["system_name"],
        "access_level": access_level,
        "status": "pending_approval",
        "created_at": created_at,
    }
