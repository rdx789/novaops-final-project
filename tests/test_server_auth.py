import sys
import unittest
from pathlib import Path
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "server"))

import db  # noqa: E402
import server  # noqa: E402


def ctx(caller):
    headers = {"x-caller-id": caller} if caller is not None else {}
    return SimpleNamespace(request_context=SimpleNamespace(request=SimpleNamespace(headers=headers)))


REGULAR, HR, IT = "E001", "E004", "E006"


class AuthTests(unittest.TestCase):
    def test_group_lookup(self):
        self.assertEqual([db.caller_group(c) for c in (REGULAR, HR, IT, "E999", "")],
                         ["UG_REGULAR", "UG_HR", "UG_IT", None, None])

    def test_regular_reads_only_own_records(self):
        for tool in (server.list_onboarding_tasks, server.list_employee_tickets, server.list_employee_access_requests):
            self.assertIsInstance(tool(employee_id="E001", ctx=ctx(REGULAR)), list)
        for tool in (server.list_onboarding_tasks, server.list_employee_tickets, server.list_employee_access_requests):
            with self.assertRaises(PermissionError):
                tool(employee_id="E002", ctx=ctx(REGULAR))

    def test_hr_and_it_read_anyone(self):
        for caller in (HR, IT):
            for tool in (server.list_onboarding_tasks, server.list_employee_tickets, server.list_employee_access_requests):
                self.assertIsInstance(tool(employee_id="E002", ctx=ctx(caller)), list)

    def test_unknown_or_missing_caller_is_refused(self):
        for caller in ("E999", "", None):
            with self.assertRaises(PermissionError):
                server.list_onboarding_tasks(employee_id="E001", ctx=ctx(caller))
            with self.assertRaises(PermissionError):
                server.check_asset_inventory(ctx=ctx(caller))

    def test_asset_inventory_is_staff_only(self):
        with self.assertRaises(PermissionError):
            server.check_asset_inventory(ctx=ctx(REGULAR))
        self.assertIsInstance(server.check_asset_inventory(ctx=ctx(IT)), list)

    def test_hr_documents_are_hr_only(self):
        for caller in (REGULAR, IT, None):
            with self.assertRaises(PermissionError):
                server.search_hr_documents(query="offer letter", ctx=ctx(caller))

    def test_redundant_policy_tools_are_gone(self):
        self.assertFalse(hasattr(server, "list_policies") or hasattr(server, "get_policy"))

    def test_reset_route_not_registered_by_default(self):
        self.assertNotIn("/reset", [getattr(r, "path", None) for r in server.mcp._custom_starlette_routes])


if __name__ == "__main__":
    unittest.main()


class TeamAccessTests(unittest.TestCase):
    MANAGER = "E018"  # Yael Romano: Maya, Noam and Rachel report to her

    def test_it_says_seat_assignments_are_not_recorded_and_lists_only_recorded_facts(self):
        out = server.list_team_software_access(software="Webex", ctx=ctx(self.MANAGER))
        self.assertIs(out["seat_assignments_recorded"], False)
        self.assertIn("not recorded", out["note"])
        self.assertEqual((out["active_seats"], out["seat_limit"]), (42, 40))
        team = {m["full_name"]: m for m in out["team"]}
        self.assertEqual(set(team), {"Maya Cohen", "Noam Sharon", "Rachel Stein"})
        self.assertEqual(team["Rachel Stein"]["access_request"]["status"], "blocked")
        self.assertEqual(team["Maya Cohen"]["onboarding_task"]["status"], "blocked")
        self.assertFalse(team["Noam Sharon"]["entitled_by_role"])
        self.assertTrue(team["Maya Cohen"]["entitled_by_role"])
        self.assertNotIn("has_seat", team["Rachel Stein"])

    def test_a_manager_sees_only_their_own_reports(self):
        names = {m["full_name"] for m in server.list_team_software_access(software="Webex", ctx=ctx(HR))["team"]}
        self.assertTrue(names.isdisjoint({"Maya Cohen", "Noam Sharon", "Rachel Stein"}))

    def test_a_non_manager_is_refused(self):
        for caller in (REGULAR, "E999", ""):
            with self.assertRaises(PermissionError):
                server.list_team_software_access(software="Webex", ctx=ctx(caller))

    def test_an_unknown_system_is_an_error_not_an_empty_answer(self):
        with self.assertRaises(ValueError):
            server.list_team_software_access(software="NoSuchTool", ctx=ctx(self.MANAGER))
