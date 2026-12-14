"""The Renewal worker, offline: the scenario function is replaced, so no model call is made."""
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from renewal.workflow import APPLIED  # noqa: E402
from worker import renewal_worker as w  # noqa: E402


class WorkerTests(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        patches = [mock.patch.object(w, "DATA_DIR", Path(self.dir.name)),
                   mock.patch.object(w, "HEARTBEAT", Path(self.dir.name) / "heartbeat"),
                   mock.patch.dict(os.environ, {"RENEWAL_FIXTURES": "a, b"})]
        for p in patches:
            p.start()
            self.addCleanup(p.stop)
        self.addCleanup(self.dir.cleanup)

    def test_one_failing_fixture_does_not_stop_the_next(self):
        def run(fixture, db_path):
            if fixture == "a":
                raise RuntimeError("model down")
            return {"outcome": "applied", "replay_safe": True}
        out = w.tick(run)
        self.assertTrue(out["a"].startswith("failed: RuntimeError"))
        self.assertEqual(out["b"], "applied (replay_safe=True)")

    def test_each_fixture_gets_its_own_database_file_on_the_volume(self):
        paths = []
        w.tick(lambda fixture, db_path: paths.append(db_path) or {"outcome": "x", "replay_safe": True})
        self.assertEqual([os.path.basename(p) for p in paths], ["a.db", "b.db"])

    def test_health_follows_the_heartbeat(self):
        self.assertFalse(w.healthy())  # never ticked
        w.tick(lambda fixture, db_path: {"outcome": "x", "replay_safe": True})
        self.assertTrue(w.healthy())
        self.assertFalse(w.healthy(max_age=-1))  # an old heartbeat reads as unhealthy

    def test_a_second_tick_over_the_same_database_changes_nothing(self):
        """The real scenario with the model replaced by the renewal tests' fake extractor."""
        from renewal.scenario import run_scenario
        from tests.test_renewal import fake_extractor
        run = lambda fixture, db_path: run_scenario(fixture, db_path=db_path, extract=fake_extractor())
        with mock.patch.dict(os.environ, {"RENEWAL_FIXTURES": "webex_renewal_approved"}):
            first = w.tick(run)
            second = w.tick(run)
        self.assertEqual(first, second)
        self.assertEqual(first["webex_renewal_approved"], f"{APPLIED} (replay_safe=True)")


if __name__ == "__main__":
    unittest.main()
