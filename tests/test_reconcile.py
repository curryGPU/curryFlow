import os
import stat
import tempfile
import unittest
from pathlib import Path

from cf.reconcile import FlowReconciler
from cf.store import Store


class ReconcileTests(unittest.TestCase):
    def test_imports_clean_flow_job_and_skips_retired_ci_and_old_baseline(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            flow = root / "flow"
            payload = (
                '{"running":[],'
                '"done":['
                '{"id":"old-ci","machine":"111","project":"toolkit","code":0,"reason":"exit","start":2000,'
                '"cmd":"set -- full\\n# ci full: fetch\\nPHASE=fetch JOB=full OF_CI=yes"},'
                '{"id":"pre-baseline","machine":"aimax","project":"curryFlow","code":0,"reason":"exit","start":500,'
                '"cmd":"ci/accept --stage syntax"},'
                '{"id":"fresh-job","machine":"aimax","project":"curryFlow","code":0,"reason":"exit","start":1500,'
                '"cmd":"ci/accept --stage syntax"}'
                ']}'
            )
            flow.write_text(f"#!/bin/sh\nprintf '%s' '{payload}'\n")
            flow.chmod(stat.S_IRWXU)
            store = Store(root / "control.db")
            store.set_meta("reconcile_since", 1000)
            old = os.environ.get("CF_FLOW_BIN")
            os.environ["CF_FLOW_BIN"] = str(flow)
            try:
                reconciler = FlowReconciler(store)
                self.assertEqual(reconciler.reconcile(), 1)
                self.assertIsNone(store.get_run("FLOW-111-old-ci"))
                self.assertIsNone(store.get_run("FLOW-aimax-pre-baseline"))
                run = store.get_run("FLOW-aimax-fresh-job")
                self.assertIsNotNone(run)
                self.assertEqual(run["status"], "passed")
                self.assertEqual(store.list_steps(run["id"])[0]["display_cmd"], "ci/accept --stage syntax")
            finally:
                if old is None:
                    os.environ.pop("CF_FLOW_BIN", None)
                else:
                    os.environ["CF_FLOW_BIN"] = old
                store.close()


if __name__ == "__main__":
    unittest.main()
