import tempfile
import time
import unittest
from pathlib import Path

from cf.runtime import LocalRunner, RevisionResolver
from cf.store import Store


class ControlPlaneTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.store = Store(Path(self.tmp.name) / "control.db")
        self.runner = LocalRunner(self.store)

    def tearDown(self):
        self.runner.shutdown()
        self.store.close()
        self.tmp.cleanup()

    def test_run_lifecycle_and_event_order(self):
        cwd = str(Path.cwd())
        rid = self.store.create_run(kind="test", flow=None, task=None, source_ref="here", revision_set_id=None,
                                    cwd=cwd, command=["/bin/sh", "-c", "printf ok"], status="queued")
        self.runner.start(rid)
        for _ in range(100):
            run = self.store.get_run(rid)
            if run["status"] not in {"queued", "running"}:
                break
            time.sleep(0.01)
        self.assertEqual(self.store.get_run(rid)["status"], "passed")
        self.assertEqual(self.store.list_attempts(rid)[0]["status"], "passed")
        self.assertEqual(self.store.list_steps(rid)[0]["exit_code"], 0)
        events = self.store.events_after(0)
        self.assertEqual(events[0]["event_type"], "run_created")
        self.assertTrue(any(event["event_type"] == "process_finished" for event in events))

    def test_revision_resolver_records_dirty_state(self):
        rid, resolved = RevisionResolver(self.store).resolve("here", str(Path.cwd()))
        self.assertTrue(rid.startswith("rev-"))
        self.assertIn("head", resolved)
        self.assertIn("dirty", resolved)
        self.assertEqual(self.store.get_revision_set(rid)["source_ref"], "here")

    def test_idempotent_commands(self):
        rid = self.store.create_run(kind="test", flow=None, task=None, source_ref="here", revision_set_id=None,
                                    cwd=str(Path.cwd()), command=["true"], status="queued")
        a = self.store.submit_command("start", run_id=rid, payload={}, idempotency_key="same")
        b = self.store.submit_command("start", run_id=rid, payload={}, idempotency_key="same")
        self.assertEqual(a["id"], b["id"])
        self.assertEqual(self.store.get_command(a["id"])["status"], "pending")


if __name__ == "__main__":
    unittest.main()
