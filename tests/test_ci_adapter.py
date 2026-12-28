import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from cf.ci import CIAdapter
from cf.store import Store


class CIAdapterTests(unittest.TestCase):
    def test_plan_reads_project_stage_list(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            (root / "ci").mkdir()
            accept = root / "ci/accept"
            accept.write_text("#!/bin/sh\nif [ \"$1\" = --list ] && [ \"$2\" = --json ]; then printf '[{\\\"name\\\":\\\"unit\\\",\\\"cmd\\\":\\\"ci/stage.sh unit\\\"}]'; else exit 0; fi\n")
            accept.chmod(0o755)
            store = Store(root / "control.db")
            try:
                stages = CIAdapter(store).plan(str(root))
                self.assertEqual(stages[0]["name"], "unit")
            finally:
                store.close()


class CICommandTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.repo = Path(self.tmp.name) / "repo"
        (self.repo / "ci").mkdir(parents=True)
        self.accept = self.repo / "ci/accept"
        self.accept.write_text("""#!/bin/sh
case "$1" in
  --list) echo '[{"name":"a"},{"name":"b"},{"name":"c"}]' ;;
  --plan) case "$2" in
    docs) echo ;;
    bad) echo 'a ghost' ;;
    *) printf 'a b,c\\n' ;;
  esac ;;
  --stage) case "$2" in a) exit 0;; b) exit 77;; c) exit 1;; esac ;;
esac
""")
        self.accept.chmod(0o755)

    def command(self, *args):
        return subprocess.run([sys.executable, "-B", str(Path(__file__).resolve().parents[1] / "bin/cf"),
                               "ci", "run", "--cwd", self.repo, "--project", "demo", "--executor", "local", *args],
                              text=True, capture_output=True, timeout=15,
                              env={**os.environ, "CF_HOME": self.tmp.name})

    def test_stage_results_reach_shell(self):
        for args, code, state, count in [
            (["--changed", "src"], 1, "code_failed", 3),
            (["--stage", "a"], 0, "passed", 1),
            (["--stage", "b"], 77, "skipped", 1),
            (["--changed", "docs"], 77, "skipped", 0),
            (["--stage", "c"], 1, "code_failed", 1),
        ]:
            with self.subTest(args=args):
                p = self.command(*args)
                self.assertEqual(p.returncode, code, p.stderr + p.stdout)
                data = json.loads(p.stdout)
                self.assertEqual(data["parent"]["status"], state)
                self.assertEqual(len(data["children"]), count)

    def test_unknown_plan_and_selection_rejected(self):
        for args in (["--changed", "bad"], ["--stage", "missing"], ["--stage", "a", "--stage", "missing"]):
            self.assertEqual(self.command(*args).returncode, 2)

    def test_legacy_comma_plan_and_plural_option(self):
        self.accept.write_text("""#!/bin/sh
case "$1" in
  --list) if [ "$2" = --json ]; then echo 'unrecognized arguments: --json' >&2; exit 2; fi
          printf 'a   description\\nb   other\\n' ;;
  --help) echo 'usage: --stages STAGES' ;;
  --plan) echo 'a,b' ;;
  --stages) exit 0 ;;
  *) exit 2 ;;
esac
""")
        p = self.command("--changed", "src")
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertEqual(len(json.loads(p.stdout)["children"]), 2)


if __name__ == "__main__":
    unittest.main()
