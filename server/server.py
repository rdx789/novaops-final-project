"""Serve NovaOps document retrieval and operational tools over MCP.

Search uses a shared FAISS index for policy guidance, IT articles, HR documents, the handbook, and contracts.
Data tools check the caller (X-Caller-Id header, group from the employees table); an unknown caller is refused.

SQLite starts from the shipped seed and keeps writes for the current run.
The access request tool files requests for human approval and reuses open
requests for the same employee, system, and access level.

Run python server.py to serve at http://127.0.0.1:9876/mcp.
Pass --eval-reset-tool to enable POST /reset and the reset_database MCP tool (eval only).
Pass --force to rebuild the saved FAISS index.
"""

import argparse
import os
from datetime import date

from mcp.server.fastmcp import Context, FastMCP
from mcp.server.fastmcp.server import Settings as _FastMCPSettings
from starlette.requests import Request
from starlette.responses import PlainTextResponse

import db
import rag

# FastMCP's settings model annotates `lifespan` with a forward reference to FastMCP
# itself, which pydantic-settings 2.15+ warns about on every construction. Resolving
# the reference once — which is exactly what the warning asks for — silences it without
# suppressing anything. Harmless to call on older versions.
_FastMCPSettings.model_rebuild()

# Loopback by default; a container sets MCP_HOST=0.0.0.0 because a process bound to 127.0.0.1 inside a
# container cannot be reached from another container.
MCP_HOST = os.environ.get("MCP_HOST", "127.0.0.1")
MCP_PORT = int(os.environ.get("MCP_PORT", "9876"))
mcp = FastMCP("novaops-assistant", host=MCP_HOST, port=MCP_PORT)


@mcp.custom_route("/health", methods=["GET"])
async def health(request: Request) -> PlainTextResponse:
    """Liveness for a platform probe: this process answers HTTP. No database or model call."""
    return PlainTextResponse("ok")


@mcp.tool()
def search_policy_guidance(query: str) -> list[dict]:
    """Find relevant company policies and internal memos, including overrides.

    Searches both collections with separate result limits. Returns full policy
    and memo text with source paths. Check memo dates and scope when guidance
    differs. For current seat usage, use check_software_subscription.

    Args:
        query: The policy question, including the system or topic when known.
    """
    return rag.search("policy_guidance", query)


@mcp.tool()
def list_contract_records(start_date: str = "", end_date: str = "", security_review_only: bool = False) -> dict:
    """Read active contract records for an inclusive end-date window or a security review.

    Use YYYY-MM-DD for both dates when filtering by expiration. Set
    security_review_only to return records flagged for a security review.
    At least one of these filters is required.
    """
    if start_date or end_date:
        if not (start_date and end_date):
            raise ValueError("Provide both start_date and end_date.")
        start = date.fromisoformat(start_date)
        end = date.fromisoformat(end_date)
        if start > end:
            raise ValueError("start_date must be on or before end_date.")
        start_date, end_date = start.isoformat(), end.isoformat()
    elif not security_review_only:
        raise ValueError("Provide a date window or request the security-review records.")
    return {
        "start_date": start_date,
        "end_date": end_date,
        "security_review_only": security_review_only,
        "contracts": db.list_contract_records(start_date, end_date, security_review_only),
    }


def _caller_id(ctx: Context) -> str:
    """The trusted caller id from the X-Caller-Id header; empty if absent (fail closed).

    The application sets the header on its MCP connection; the model cannot."""
    try:
        return ctx.request_context.request.headers.get("x-caller-id", "").strip()
    except AttributeError:
        return ""


def _caller_is_manager(ctx: Context) -> bool:
    return db.is_manager(_caller_id(ctx))


def _require_group(ctx: Context, tool: str, *groups: str) -> None:
    group = db.caller_group(_caller_id(ctx))
    if group not in groups:
        raise PermissionError(f"{tool} is not available to this caller (needs {' or '.join(groups)}).")


def _require_own_or_staff(ctx: Context, tool: str, employee_id: str) -> None:
    """Regular employees may read only their own records; HR and IT may read anyone's."""
    caller = _caller_id(ctx)
    if db.caller_group(caller) in ("UG_HR", "UG_IT") or (caller and caller == employee_id.strip()):
        return
    raise PermissionError(f"{tool} may only be used for your own employee id unless you are in HR or IT.")


@mcp.tool()
def caller_group(ctx: Context) -> str:
    """Application use only, not for the model: the user group of the connected caller.

    Takes no arguments. The answer comes from the X-Caller-Id header and the employees table, so an
    API in front of the agent learns a caller's group from the directory, not from the request body.
    An unknown caller is refused (fail closed)."""
    group = db.caller_group(_caller_id(ctx))
    if group is None:
        raise PermissionError("Unknown caller.")
    return group


@mcp.tool()
def caller_is_manager(ctx: Context) -> bool:
    """Application use only, not for the model: whether the connected caller manages anyone.

    Takes no arguments. The answer comes from the X-Caller-Id header of this connection.
    """
    return _caller_is_manager(ctx)


@mcp.tool()
def search_manager_playbook(query: str, ctx: Context) -> list[dict]:
    """Find manager guidance: promotion, performance reviews, 1:1s, hiring, difficult conversations.

    Only managers get results; for everyone else the playbook is not searchable and
    the result is empty. Use search_handbook for guidance every employee may read.
    """
    return rag.search("manager_playbook", query, is_manager=_caller_is_manager(ctx))


@mcp.tool()
def search_handbook(query: str) -> list[dict]:
    """Find employee handbook passages about benefits, careers, or company practices.

    Returns matching passages with their source references.
    """
    return rag.search("handbook", query)


@mcp.tool()
def search_contracts(query: str) -> list[dict]:
    """Find vendor agreements and their terms, including seat limits and renewals.

    Include the vendor or product name when known. For current seat usage, use
    check_software_subscription.
    """
    return rag.search("contracts", query)


@mcp.tool()
def search_knowledge_base(query: str) -> list[dict]:
    """Search the NovaOps IT knowledge base for articles relevant to a question.

    Use this for how-to and troubleshooting questions — password reset, VPN access,
    MFA, laptop provisioning, and the like. Returns the most relevant articles.

    Args:
        query: A natural-language description of the problem or question.
    """
    return rag.search("it_kb", query)


@mcp.tool()
def search_hr_documents(query: str, ctx: Context) -> list[dict]:
    """Search employment documents and internal memos (offer letters, addenda, memos).

    Use this for what was agreed or announced about a specific person or spending
    rule — an offer letter's required systems and equipment, a remote-work addendum,
    or a memo that changed an approval threshold.

    Args:
        query: A natural-language description of what you need to find.
    """
    _require_group(ctx, "search_hr_documents", "UG_HR")
    return rag.search("hr_docs", query, is_hr=True)


@mcp.tool()
def get_employee(query: str) -> list[dict]:
    """Look up NovaOps employees by employee id, email, or (partial) name.

    Args:
        query: An employee id (e.g. 'E001'), an email, or a name to match.
    """
    return db.get_employee(query)


@mcp.tool()
def check_software_subscription(software: str) -> list[dict]:
    """Check a SaaS subscription's seat usage — is it at or over its seat limit?

    Use this when someone can't get access to a tool (e.g. 'Webex says I'm not
    licensed') to see whether seats are available or the subscription is full.
    Also returns the annual cost and renewal date.

    Args:
        software: The software or vendor name, e.g. 'Webex' or 'Salesforce'.
    """
    return db.check_software_subscription(software)


@mcp.tool()
def list_onboarding_tasks(employee_id: str, ctx: Context) -> list[dict]:
    """List an employee's onboarding checklist tasks and their statuses.

    The checklist is the system of record for onboarding — use it to answer
    "what's left?" and to see which tasks are blocked.

    Args:
        employee_id: The employee id, e.g. 'E001'.
    """
    _require_own_or_staff(ctx, "list_onboarding_tasks", employee_id)
    return db.list_onboarding_tasks(employee_id)


@mcp.tool()
def check_asset_inventory(ctx: Context, asset_type: str = "", location: str = "") -> list[dict]:
    """Check hardware inventory — what equipment is on hand and where.

    Use this for equipment questions (laptops, monitors, docks). Both arguments are
    optional filters; omit them to list everything.

    Args:
        asset_type: e.g. 'Laptop' or 'Monitor'. Omit for all types.
        location: e.g. 'Israel'. Omit for all locations.
    """
    _require_group(ctx, "check_asset_inventory", "UG_HR", "UG_IT")
    return db.check_asset_inventory(asset_type, location)


@mcp.tool()
def list_employee_tickets(ctx: Context, employee_id: str, status: str = "") -> list[dict]:
    """List the IT tickets raised by or for one employee.

    Use this to see what has already been reported before opening anything new.

    Args:
        employee_id: The employee id, e.g. 'E010'.
        status: Optional status filter, e.g. 'open'. Omit for all statuses.
    """
    _require_own_or_staff(ctx, "list_employee_tickets", employee_id)
    return db.list_employee_tickets(employee_id, status)


@mcp.tool()
def list_employee_access_requests(employee_id: str, ctx: Context) -> list[dict]:
    """List an employee's access requests, newest first, with open status.

    Use this to find an existing request before filing one for the same system
    and access level.

    Args:
        employee_id: The employee ID returned by get_employee.
    """
    _require_own_or_staff(ctx, "list_employee_access_requests", employee_id)
    return db.list_employee_access_requests(employee_id)


@mcp.tool()
def list_team_software_access(software: str, ctx: Context) -> dict:
    """For a manager: where each of their direct reports stands on one system (e.g. 'Which of my team has Webex?').

    Seat assignments are NOT recorded anywhere, so this reports that gap plainly and then what is
    recorded per person: whether the role is entitled, any access request, any onboarding task.
    Entitled by role is not the same as having access. Managers only; reports are the caller's own.

    Args:
        software: The system name, e.g. 'Webex'.
    """
    if not _caller_is_manager(ctx):
        raise PermissionError("list_team_software_access is only available to managers.")
    result = db.team_software_access(_caller_id(ctx), software)
    if not result:
        raise ValueError(f"No system named {software!r}.")
    return result


@mcp.tool()
def record_approval(employee_id: str, software: str, ctx: Context,
                    access_level: str = "standard_user", approved: bool = True,
                    idempotency_key: str = "") -> dict:
    """Application use only, not for the model: record a human's decision to file an access request.

    The approver is the connection's X-Caller-Id, never an argument. Returns an approval_id
    that create_access_request requires.
    """
    return db.record_approval(_caller_id(ctx), employee_id, software, access_level, approved, idempotency_key)


@mcp.tool()
def create_access_request(
    employee_id: str,
    software: str,
    business_justification: str,
    approval_id: str,
    access_level: str = "standard_user",
) -> dict:
    """Application use only, not for the model: file an access request (status: pending_approval).

    Requires the approval_id from record_approval for this exact employee, system and level.
    An open request for the same employee, system, and access level is returned with
    already_exists set to true.

    Args:
        employee_id: The employee id the access is for, e.g. 'E001'.
        software: The software or system to request, e.g. 'Webex'.
        business_justification: A short reason for the request.
        approval_id: The recorded approval to file under.
        access_level: The requested permission level. Defaults to standard_user.
    """
    return db.create_access_request(employee_id, software, business_justification, access_level, approval_id)


async def reset_db(request: Request) -> PlainTextResponse:
    """Reset SQLite between evaluation cases through the local HTTP server."""
    db.reset()
    return PlainTextResponse("reset")


def reset_database() -> str:
    """Reset SQLite to its seed state for the next evaluation case."""
    db.reset()
    return "Database reset. The next database call will load the seed data."


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Serve the NovaOps MCP tools.")
    parser.add_argument(
        "--eval-reset-tool",
        action="store_true",
        help="Also expose reset_database as an MCP tool for evaluation.",
    )
    parser.add_argument("--force", action="store_true", help="Rebuild the saved FAISS index.")
    args = parser.parse_args()
    if args.eval_reset_tool:
        mcp.tool()(reset_database)
        mcp.custom_route("/reset", methods=["POST"])(reset_db)

    print("Loading shared retrieval index...")
    for collection, count in rag.warm_index(force=args.force).items():
        print(f"  {collection}: {count} source files")
    print(f"NovaOps MCP server → http://{MCP_HOST}:{MCP_PORT}/mcp  (Ctrl-C to stop)")
    mcp.run(transport="streamable-http")
