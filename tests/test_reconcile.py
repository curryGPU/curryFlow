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

    def test_clean_command_unwraps_multiline_bash_title_and_base64(self):
        # 1. Explicit --title takes top priority.
        self.assertEqual(
            FlowReconciler.clean_command({"title": "148-SM v8 复现 issue11/12", "cmd": "bash -c '\nset -euo pipefail\n...'"}),
            "148-SM v8 复现 issue11/12",
        )
        # 2. Multi-line bash -c with patch + ci/stage.sh never returns "bash -c '".
        cmd_stage = (
            "bash -c '\nset -euo pipefail\n"
            'git apply "$REPRO_DIR/patch_all_v9.diff"\n'
            'echo "=== [1/2] Running timing-record ==="\n'
            "./ci/stage.sh timing-record\n'"
        )
        res_stage = FlowReconciler.clean_command({"cmd": cmd_stage})
        self.assertIn("patch_all_v9.diff", res_stage)
        self.assertIn("timing-record", res_stage)
        self.assertFalse(res_stage.startswith("bash"))

        # 3. Base64-heavy inline patch falls back to cleaned progress line.
        b64 = "A" * 200
        cmd_b64 = f"bash -lc '\nset -euo pipefail\ngit checkout -- .\necho \"{b64}\"\n'"
        res_b64 = FlowReconciler.clean_command(
            {"cmd": cmd_b64, "last": "[START 13:44:30] 5995w 148-SM (0,64,1,65,2,66,3,67): repro_issue11_12_hmma"}
        )
        self.assertIn("repro_issue11_12_hmma", res_b64)
        self.assertNotIn("0,64,1,65", res_b64)
        self.assertFalse(res_b64.startswith("bash"))


if __name__ == "__main__":
    unittest.main()
