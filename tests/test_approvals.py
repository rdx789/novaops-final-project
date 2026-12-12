import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "server"))

import db  # noqa: E402

EMP, IT, HR, OTHER = "E001", "E006", "E004", "E002"


def approve(approver=IT, employee=EMP, software="Webex", level="standard_user", approved=True):
    return db.record_approval(approver, employee, software, level, approved)["approval_id"]


def file(approval_id, employee=EMP, software="Webex", level="standard_user"):
    return db.create_access_request(employee, software, "Customer calls", level, approval_id)


class ApprovalTests(unittest.TestCase):
    def setUp(self):
        db.reset()

    def test_no_approval_no_write(self):
        count = lambda: db._conn().execute("SELECT COUNT(*) FROM access_requests").fetchone()[0]
        before = count()
        for bad in ("", "APV999"):
            with self.assertRaises(PermissionError):
                file(bad)
            with self.assertRaises(PermissionError):  # even for a request that already exists
                db.create_access_request("E001", "Salesforce", "x", "customer_success_user", bad)
        self.assertEqual(count(), before)

    def test_approved_request_files_and_is_audited(self):
        result = file(approve())
        self.assertEqual(result["status"], "pending_approval")
        event = db._conn().execute("SELECT * FROM audit_log WHERE entity_id = ?", (result["request_id"],)).fetchone()
        self.assertEqual((event["event_type"], event["actor_employee_id"]), ("access_request_filed", IT))

    def test_rejection_cannot_file(self):
        with self.assertRaises(PermissionError):
            file(approve(approved=False))

    def test_approval_is_tied_to_one_request(self):
        apv = approve()
        for kwargs in ({"employee": "E002"}, {"software": "Slack"}, {"level": "admin"}):
            with self.assertRaises(PermissionError):
                file(apv, **kwargs)

    def test_approval_files_only_one_request(self):
        count = lambda: db._conn().execute("SELECT COUNT(*) FROM access_requests").fetchone()[0]
        apv = approve()
        first = file(apv)
        before = count()
        self.assertTrue(file(apv)["already_exists"])  # a replay returns the same request
        self.assertEqual(count(), before)
        db._conn().execute("UPDATE access_requests SET status = 'completed' WHERE request_id = ?", (first["request_id"],))
        again = file(apv)  # even once closed, the used approval returns its request and files nothing new
        self.assertEqual((again["request_id"], again["already_exists"], count()), (first["request_id"], True, before))

    def test_replay_with_new_approval_returns_existing_request(self):
        first = file(approve())
        again = file(approve())
        self.assertTrue(again["already_exists"])
        self.assertEqual(again["request_id"], first["request_id"])

    def test_approver_authority(self):
        self.assertTrue(approve(HR))
        for approver in (EMP, "E999", OTHER):  # self, unknown, a colleague who is not HR/IT/manager
            with self.assertRaises(PermissionError):
                approve(approver)

    def test_employees_manager_may_approve(self):
        manager = db._conn().execute("SELECT manager_id FROM employees WHERE employee_id='E001'").fetchone()[0]
        if manager and db.caller_group(manager) == "UG_REGULAR":
            self.assertTrue(approve(manager))


if __name__ == "__main__":
    unittest.main()


class KeyTests(unittest.TestCase):
    def setUp(self):
        db.reset()

    def test_same_key_returns_the_same_approval(self):
        a = db.record_approval(IT, EMP, "Webex", "standard_user", True, "k1")
        b = db.record_approval(IT, EMP, "Webex", "standard_user", True, "k1")
        self.assertEqual(a["approval_id"], b["approval_id"])
        self.assertTrue(b["already_recorded"])

    def test_decision_for_a_key_is_final(self):
        db.record_approval(IT, EMP, "Webex", "standard_user", False, "k2")
        with self.assertRaises(ValueError):
            db.record_approval(IT, EMP, "Webex", "standard_user", True, "k2")
