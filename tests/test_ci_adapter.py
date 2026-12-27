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


if __name__ == "__main__":
    unittest.main()
