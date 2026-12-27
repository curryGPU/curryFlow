import json
import os
import stat
import tempfile
import unittest
from pathlib import Path

from cf.reconcile import FlowReconciler
from cf.store import Store


class ReconcileTests(unittest.TestCase):
    def test_imports_external_flow_job(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            flow = root / "flow"
            flow.write_text("#!/bin/sh\nprintf '%s' '{\"running\":[],\"done\":[{\"id\":\"abc\",\"machine\":\"aimax\",\"project\":\"curryFlow\",\"code\":0,\"reason\":\"exit\",\"cmd\":\"ci/accept --stage syntax\"}]}'\n")
            flow.chmod(stat.S_IRWXU)
            store = Store(root / "control.db")
            old = os.environ.get("CF_FLOW_BIN")
            os.environ["CF_FLOW_BIN"] = str(flow)
            try:
                reconciler = FlowReconciler(store)
                self.assertEqual(reconciler.reconcile(), 1)
                run = store.get_run("FLOW-aimax-abc")
                self.assertEqual(run["status"], "passed")
                self.assertEqual(store.list_steps(run["id"])[0]["display_cmd"], "ci/accept --stage syntax")
            finally:
                if old is None: os.environ.pop("CF_FLOW_BIN", None)
                else: os.environ["CF_FLOW_BIN"] = old
                store.close()


if __name__ == "__main__":
    unittest.main()
