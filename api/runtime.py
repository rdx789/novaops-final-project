"""The agent half of the service: no HTTP in here. `api/app.py` adapts this to requests; a queue worker or a
script could call it the same way. Each method returns the agent's typed result or raises one of the errors below."""
import os
import threading

from agent import app as agent_app
from agent import mcp_client
from agent.graph import run_config

CHECKPOINT_PATH = os.environ.get("NOVAOPS_CHECKPOINTS", "checkpoints.sqlite")


class UnknownCaller(Exception):
    """The directory has no such employee; nothing was run."""


class NotITStaff(Exception):
    """Only IT staff run the Webex side, so only they may deliver a handoff."""


class NothingPending(Exception):
    """An approval arrived for a conversation that is not waiting for one."""


class AgentRuntime:
    def __init__(self, checkpoint_path: str = CHECKPOINT_PATH):
        self.checkpoint_path = checkpoint_path
        self._graph = None
        self._lock = threading.Lock()

    def graph(self):
        """Built on first use, once, behind a lock. Not at import: MCP may not be up yet when this process starts,
        and a process that dies on a dependency's slow start becomes a crash loop. (Building needs no MCP call:
        the tools are listed per turn.)"""
        with self._lock:
            if self._graph is None:
                self._graph = agent_app.build_app_graph(self.checkpoint_path)
            return self._graph

    @staticmethod
    def group_of(caller_id: str) -> str:
        try:
            return mcp_client.caller_group(caller_id)
        except mcp_client.ToolError as exc:
            if "Unknown caller" in str(exc):
                raise UnknownCaller(caller_id) from exc
            raise

    def turn(self, caller_id: str, thread_id: str, message: str, http_request_id: str = "") -> dict:
        group = self.group_of(caller_id)
        return agent_app.run_turn(self.graph(), caller_id, group, thread_id, message,
                                  extra={"http_request_id": http_request_id})

    def deliver(self, caller_id: str, handoff: dict) -> dict:
        """The Webex side takes Maya's handoff; the result waits for approval on thread `handoff:<key>`. Delivering the
        same handoff twice lands on the same paused thread."""
        group = self.group_of(caller_id)
        if group != "UG_IT":
            raise NotITStaff(caller_id)
        return agent_app.consume_handoff(self.graph(), caller_id, group, handoff)

    def approve(self, caller_id: str, thread_id: str, approver_id: str, approved: bool) -> dict:
        group = self.group_of(caller_id)
        graph = self.graph()
        if not agent_app._pending(graph, run_config(caller_id, group, thread_id)):  # same check resume itself makes
            raise NothingPending(thread_id)
        return agent_app.resume_with_approval(graph, caller_id, group, thread_id, approver_id, approved)
