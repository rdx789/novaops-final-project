import json
import unittest

from agent.diagnose import diagnose_access, observed_facts, seat_gap

INTENT = {"employee_id": "E010", "system": "Webex"}
SUB = {"system_name": "Webex", "seat_limit": 40, "active_seats": 42, "over_limit": True}
TICKET = {"ticket_id": "T001", "status": "open", "subject": "Webex says account is not licensed", "subcategory": "Webex license"}
REQUEST = {"request_id": "AR001", "system_name": "Webex", "status": "blocked", "open": True}


def tools(**overrides):
    data = {"check_software_subscription": [SUB], "list_employee_tickets": [TICKET],
            "list_employee_access_requests": [REQUEST], **overrides}

    def call(caller, name, args):
        value = data[name]
        if isinstance(value, Exception):
            raise value
        return [json.dumps(row) for row in value]
    return call


class DiagnoseTests(unittest.TestCase):
    def test_finds_the_seat_gap_and_the_records_to_reuse(self):
        d = diagnose_access(tools(), "E006", INTENT)
        self.assertIn("42 active seats against a contractual limit of 40", seat_gap(d))
        facts = " ".join(observed_facts(d))
        self.assertIn("T001", facts)
        self.assertIn("AR001", facts)

    def test_closed_tickets_and_other_systems_are_not_reused(self):
        d = diagnose_access(tools(
            list_employee_tickets=[{**TICKET, "status": "closed"}, {"ticket_id": "T9", "status": "open", "subject": "VPN down"}],
            list_employee_access_requests=[{**REQUEST, "system_name": "Okta"}, {**REQUEST, "open": False}]), "E006", INTENT)
        self.assertEqual((d["tickets"], d["requests"]), ([], []))

    def test_a_failed_read_is_reported_and_the_others_still_run(self):
        d = diagnose_access(tools(list_employee_tickets=ConnectionError("down")), "E006", INTENT)
        self.assertEqual(d["tickets"], [])
        self.assertEqual(d["requests"][0]["request_id"], "AR001")
        self.assertIn("list_employee_tickets", d["errors"][0])
        self.assertIn("Could not check", " ".join(observed_facts(d)))

    def test_under_the_limit_reports_no_gap(self):
        d = diagnose_access(tools(check_software_subscription=[{**SUB, "active_seats": 30, "over_limit": False}]), "E006", INTENT)
        self.assertEqual(seat_gap(d), "")
