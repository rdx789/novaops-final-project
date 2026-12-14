"""The HTTP boundary, offline: a fake runtime stands in for the agent, so these tests spend no tokens and need no MCP."""
import asyncio
import os
import sys
import threading
import time
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import httpx  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

from api import app as api_app  # noqa: E402
from api.runtime import NotITStaff, NothingPending, UnknownCaller  # noqa: E402

GOOD = {"caller_id": "E001", "thread_id": "t-1", "message": "How many Webex seats are free?"}


def result(status="completed", **kw):
    return {"status": status, "answer": "ok", "scope": "webex", "request_id": "", "pending_approval": None, "handoff": None,
            "decision": None, "checklist": None, "tools_used": [], **kw}


class FakeRuntime:
    def __init__(self, reply=None, error=None, delay=0.0):
        self.reply, self.error, self.delay, self.calls, self.running, self.peak = reply or result(), error, delay, [], 0, 0
        self._lock = threading.Lock()

    def _go(self, *args):
        self.calls.append(args)
        with self._lock:
            self.running += 1
            self.peak = max(self.peak, self.running)
        try:
            time.sleep(self.delay)
            if self.error:
                raise self.error
            return self.reply
        finally:
            with self._lock:
                self.running -= 1

    def turn(self, *args):
        return self._go(*args)

    def approve(self, *args):
        return self._go(*args)

    def deliver(self, *args):
        return self._go(*args)


def client(runtime):
    return TestClient(api_app.create_app(runtime))


class RejectedBeforeTheAgent(unittest.TestCase):
    def test_bad_bodies_are_422_and_never_reach_the_runtime(self):
        bad = [{**GOOD, "message": ""}, {**GOOD, "message": "   "}, {**GOOD, "message": "x" * 4001},
               {**GOOD, "thread_id": "has:colon"}, {**GOOD, "thread_id": "a~read-1"}, {**GOOD, "thread_id": "t" * 65},
               {**GOOD, "caller_id": "E001; DROP"}, {**GOOD, "caller_id": ""}, {**GOOD, "extra": 1},
               {"caller_id": "E001", "message": "no thread"}, {**GOOD, "message": 5}]
        runtime = FakeRuntime()
        c = client(runtime)
        for body in bad:
            self.assertEqual(c.post("/turn", json=body).status_code, 422, body)
        self.assertEqual(c.post("/turn", content="not json", headers={"content-type": "application/json"}).status_code, 422)
        self.assertEqual(runtime.calls, [])

    def test_resume_is_validated_too(self):
        runtime = FakeRuntime()
        c = client(runtime)
        for body in ({"caller_id": "E001", "thread_id": "t", "approver_id": "E006"},
                     {"caller_id": "E001", "thread_id": "t", "approver_id": "E006", "approved": "maybe"},
                     {"caller_id": "E001", "thread_id": "t", "approver_id": "", "approved": True}):
            self.assertEqual(c.post("/approvals/resume", json=body).status_code, 422, body)
        self.assertEqual(runtime.calls, [])


HANDOFF = {"employee_id": "E001", "employee_name": "Maya Cohen", "system": "Webex", "justification": "customer calls",
           "access_level": "standard_user", "thread_id": "t-1", "idempotency_key": "0123456789abcdef"}
APPROVE = {"caller_id": "E006", "approver_id": "E004", "approved": True}


class HandoffsAndApprovals(unittest.TestCase):
    def test_a_resume_names_its_target_exactly_one_way(self):
        c = client(FakeRuntime())
        for target in ({}, {"thread_id": "t", "handoff_key": "0123456789abcdef"}, {"handoff_key": "XYZ"}, {"handoff_key": "../../etc"}):
            self.assertEqual(c.post("/approvals/resume", json={**APPROVE, **target}).status_code, 422, target)

    def test_a_handoff_key_addresses_the_thread_the_handoff_was_delivered_on(self):
        runtime = FakeRuntime()
        r = client(runtime).post("/approvals/resume", json={**APPROVE, "handoff_key": "0123456789abcdef"})
        self.assertEqual(r.status_code, 200)
        self.assertEqual(runtime.calls[-1][:2], ("E006", "handoff:0123456789abcdef"))

    def test_delivery_is_validated_and_only_it_staff_may_deliver(self):
        runtime = FakeRuntime()
        c = client(runtime)
        for bad in ({**HANDOFF, "idempotency_key": "short"}, {**HANDOFF, "justification": "x" * 501}, {**HANDOFF, "extra": 1},
                    {k: v for k, v in HANDOFF.items() if k != "system"}):
            self.assertEqual(c.post("/handoffs/deliver", json={"caller_id": "E006", "handoff": bad}).status_code, 422, bad)
        self.assertEqual(runtime.calls, [])
        self.assertEqual(client(FakeRuntime(error=NotITStaff("E001"))).post(
            "/handoffs/deliver", json={"caller_id": "E001", "handoff": HANDOFF}).status_code, 403)
        ok = client(FakeRuntime(reply=result("pending", pending_approval=HANDOFF))).post(
            "/handoffs/deliver", json={"caller_id": "E006", "handoff": HANDOFF})
        self.assertEqual((ok.status_code, ok.json()["pending_approval"]["idempotency_key"]), (202, "0123456789abcdef"))


class RuntimeTests(unittest.TestCase):
    """api/runtime.py itself, with the MCP lookup and the agent replaced."""
    def setUp(self):
        from api import runtime as rt
        self.rt = rt
        self.agent = mock.patch.object(rt, "agent_app").start()
        self.addCleanup(mock.patch.stopall)
        self.runtime = rt.AgentRuntime("unused.sqlite")
        self.runtime._graph = object()  # never built: the agent is replaced

    def test_the_group_comes_from_the_directory_and_an_unknown_caller_is_refused(self):
        with mock.patch.object(self.rt.mcp_client, "caller_group", return_value="UG_HR"):
            self.runtime.turn("E004", "t", "hi", "rid")
        self.assertEqual(self.agent.run_turn.call_args.args[1:4], ("E004", "UG_HR", "t"))
        err = self.rt.mcp_client.ToolError("Unknown caller.")
        with mock.patch.object(self.rt.mcp_client, "caller_group", side_effect=err), self.assertRaises(UnknownCaller):
            self.runtime.turn("E999", "t", "hi", "rid")
        self.agent.run_turn.assert_called_once()  # the refused caller never reached the agent

    def test_only_it_staff_deliver_a_handoff(self):
        for group, ok in (("UG_IT", True), ("UG_HR", False), ("UG_REGULAR", False)):
            with mock.patch.object(self.rt.mcp_client, "caller_group", return_value=group):
                if ok:
                    self.runtime.deliver("E006", HANDOFF)
                else:
                    with self.assertRaises(NotITStaff):
                        self.runtime.deliver("E001", HANDOFF)
        self.agent.consume_handoff.assert_called_once()

    def test_approving_with_nothing_waiting_never_calls_resume(self):
        self.agent._pending.return_value = False
        with mock.patch.object(self.rt.mcp_client, "caller_group", return_value="UG_IT"), self.assertRaises(NothingPending):
            self.runtime.approve("E006", "t", "E004", True)
        self.agent.resume_with_approval.assert_not_called()


class StatusMapping(unittest.TestCase):
    def test_each_terminal_state_has_an_honest_code(self):
        for status, code in (("completed", 200), ("blocked", 200), ("needs_human", 200), ("pending", 202), ("failed", 503)):
            r = client(FakeRuntime(reply=result(status))).post("/turn", json=GOOD)
            self.assertEqual(r.status_code, code, status)
            self.assertEqual(r.json()["status"], status)
            self.assertEqual("Retry-After" in r.headers, code == 503)

    def test_request_id_is_echoed_or_generated_and_reaches_the_runtime(self):
        runtime = FakeRuntime()
        c = client(runtime)
        self.assertEqual(c.post("/turn", json=GOOD, headers={"X-Request-Id": "abc"}).headers["x-request-id"], "abc")
        self.assertEqual(runtime.calls[-1][-1], "abc")
        self.assertTrue(c.post("/turn", json=GOOD).headers["x-request-id"])

    def test_unknown_caller_is_403_nothing_pending_is_409(self):
        self.assertEqual(client(FakeRuntime(error=UnknownCaller("E999"))).post("/turn", json=GOOD).status_code, 403)
        body = {"caller_id": "E001", "thread_id": "t", "approver_id": "E006", "approved": True}
        self.assertEqual(client(FakeRuntime(error=NothingPending("t"))).post("/approvals/resume", json=body).status_code, 409)

    def test_a_dependency_outage_before_the_agent_is_503_with_retry_after(self):
        r = client(FakeRuntime(error=ConnectionError("mcp down"))).post("/turn", json=GOOD)
        self.assertEqual((r.status_code, r.headers.get("retry-after")), (503, "5"))


class Limits(unittest.TestCase):
    def test_concurrency_is_capped_and_extra_work_waits(self):
        runtime = FakeRuntime(delay=0.2)

        async def burst():
            transport = httpx.ASGITransport(app=api_app.create_app(runtime))
            async with httpx.AsyncClient(transport=transport, base_url="http://t") as c:
                return await asyncio.gather(*[c.post("/turn", json=GOOD) for _ in range(6)])
        with mock.patch.object(api_app, "MAX_CONCURRENCY", 2):
            replies = asyncio.run(burst())
        self.assertEqual({r.status_code for r in replies}, {200})  # waited, not refused
        self.assertEqual(runtime.peak, 2)

    def test_a_slow_turn_is_504_and_keeps_its_slot_until_it_ends(self):
        runtime = FakeRuntime(delay=0.4)
        with mock.patch.object(api_app, "REQUEST_TIMEOUT", 0.1), mock.patch.object(api_app, "MAX_CONCURRENCY", 1):
            async def go():
                transport = httpx.ASGITransport(app=api_app.create_app(runtime))
                async with httpx.AsyncClient(transport=transport, base_url="http://t") as c:
                    first = await c.post("/turn", json=GOOD)
                    second = await c.post("/turn", json=GOOD)  # the slow turn still holds the only slot
                    return first.status_code, second.status_code
            self.assertEqual(asyncio.run(go()), (504, 503))


class Probes(unittest.TestCase):
    def test_health_needs_nothing(self):
        r = client(FakeRuntime()).get("/health")
        self.assertEqual((r.status_code, r.json()), (200, {"status": "ok"}))

    def test_ready_is_rechecked_every_call_and_can_go_red_again(self):
        c = client(FakeRuntime())
        seen = []

        class Fake(httpx.AsyncClient):
            async def get(self, url, **kw):
                seen.append(url)
                if state["up"]:
                    return httpx.Response(200, request=httpx.Request("GET", url))
                raise httpx.ConnectError("down")
        state = {"up": True}
        with mock.patch.object(api_app.httpx, "AsyncClient", Fake):
            self.assertEqual(c.get("/ready").status_code, 200)
            state["up"] = False
            self.assertEqual(c.get("/ready").status_code, 503)
            state["up"] = True
            self.assertEqual(c.get("/ready").status_code, 200)
        self.assertEqual(len(seen), 3)
        self.assertTrue(all(u.endswith("/health") for u in seen))

    def test_ready_also_asks_the_gateway_when_it_is_the_backend(self):
        urls = []

        class Fake(httpx.AsyncClient):
            async def get(self, url, **kw):
                urls.append(url)
                return httpx.Response(200, request=httpx.Request("GET", url))
        env = {"MODEL_BACKEND": "gateway", "LITELLM_BASE_URL": "http://gateway:4000"}
        with mock.patch.dict(os.environ, env), mock.patch.object(api_app.httpx, "AsyncClient", Fake):
            r = client(FakeRuntime()).get("/ready")
        self.assertEqual(r.json()["gateway"], "ok")
        self.assertIn("http://gateway:4000/health/liveliness", urls)


if __name__ == "__main__":
    unittest.main()
