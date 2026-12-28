import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest


CLI = str(Path(__file__).resolve().parents[1] / "bin/cf")


def proposal(name, command):
    return {"name": name, "hypothesis": f"try {name}", "agent": "shell:" + command}


class ResearchTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.env = {**os.environ, "CF_HOME": str(self.root / "state"), "PYTHONDONTWRITEBYTECODE": "1"}
        self.repo = self.root / "project"
        self.repo.mkdir()
        self.git("init", "-q")
        self.src = self.repo / "data"
        self.src.write_text("100 100\n")
        self.git("add", "data")
        self.git("-c", "user.name=Local", "-c", "user.email=local@example.com", "commit", "-q", "-m", "base")
        self.cfg = dict(name="demo", spec="Use fewer cycles", metric="cycles", direction="min",
                        limits={"p95": 5}, repeats=2, workers=2, min_gain_pct=2,
                        accept_cmd="! grep -q invalid data", measure_cmd="""awk '{print "{\\"cycles\\":" $1 ",\\"p95\\":" $2 "}"}' data""")
        self.cfg["holdout_cmd"] = self.cfg["measure_cmd"] + " # separate control"

    def git(self, *args):
        return subprocess.run(["git", *args], cwd=self.repo, capture_output=True, text=True, check=True).stdout.strip()

    def run_cf(self, *args):
        return subprocess.run([sys.executable, "-B", CLI, *args], env=self.env, capture_output=True, text=True, timeout=40)

    def research(self, candidates, rc=0, **opts):
        config = self.root / "config.json"
        config.write_text(json.dumps({**self.cfg, "candidates": candidates, **opts}))
        p = self.run_cf("research", "start", "--config", str(config), "--cwd", str(self.repo))
        self.assertEqual(p.returncode, rc, p.stderr+p.stdout)
        run = json.loads(p.stdout)
        detail = self.run_cf("inspect", run["id"])
        self.assertEqual(detail.returncode, 0, detail.stderr)
        return json.loads(detail.stdout)

    def test_parallel_same_base_feedback_and_reproducible_patch(self):
        # Each agent must see the other's marker before either can finish its first turn.
        def agent(name, other, score):
            return proposal(name, f"""touch '{self.root}/{name}'
for i in 1 2 3 4 5 6 7 8 9 10; do test -f '{self.root}/{other}' && break; sleep 0.1; done
test -f '{self.root}/{other}' || exit 19
if grep -q '^100 ' data; then echo {score} 100 > data
elif grep -q '^80 ' data && grep -q 'LIMIT' "$CF_PROMPT_FILE"; then echo 70 100 > data
else exit 23; fi""")
        (self.repo / "local").write_text("untracked")
        head = self.git("rev-parse", "HEAD")
        run = self.research([agent("A", "B", "80"), agent("B", "A", "90"),
                             proposal("tail", "echo 10 140 > data")], max_rounds=2)
        self.assertEqual(run["summary"]["decision"], "WINNER")
        self.assertEqual(run["summary"]["winner"], "A")
        self.assertEqual(len(run["rounds"]), 2)
        self.assertEqual(self.git("rev-parse", "HEAD"), head)
        self.assertEqual(self.src.read_text(), "100 100\n")
        self.assertEqual(self.git("status", "--porcelain"), "?? local")
        self.assertEqual(len(self.git("worktree", "list").splitlines()), 1)
        self.assertEqual(run["rounds"][1]["metrics"]["baseline"]["cycles"], 80)
        self.assertTrue(any(t["verdict"] == "LIMIT" and t["hypothesis"] == "try tail" for t in run["trials"]))
        self.assertEqual([t["name"] for t in run["trials"] if t["split"] == "holdout"], ["baseline", "A"])
        self.git("apply", run["summary"]["patch"])
        self.assertEqual(self.src.read_text(), "70 100\n")

    def test_invalid_candidates_never_win(self):
        run = self.research([proposal("wrong", "echo invalid > data"), proposal("skip", "exit 77"),
                             proposal("broken", "exit 5"), proposal("same", "true"),
                             proposal("nan", "echo NaN 10 > data"), proposal("slow", "echo 120 100 > data"),
                             proposal("outside", "echo changed > judge")], allowed_paths=["data"])
        self.assertEqual(run["summary"]["decision"], "KEEP_BASELINE")
        by_name = {t["name"]: t for t in run["trials"]}
        for key in ("wrong", "broken", "nan", "skip"):
            self.assertTrue(by_name[key]["reason"])
        self.assertEqual(by_name["outside"]["verdict"], "OUT_OF_SCOPE")
        self.assertEqual(by_name["skip"]["verdict"], "SKIPPED")
        self.assertEqual(by_name["same"]["verdict"], "UNCHANGED")
        self.assertEqual(by_name["slow"]["verdict"], "NO_GAIN")
        self.assertFalse(run["summary"].get("patch"))

    def test_holdout_rejects_overfit(self):
        run = self.research([proposal("overfit", "echo 60 100 > data")],
                            holdout_cmd="""echo '{"cycles":100,"p95":100}'""")
        self.assertEqual(run["summary"]["decision"], "HOLDOUT_REJECTED")
        self.assertFalse(run["summary"].get("patch"))

    def test_no_measurement_no_winner(self):
        candidates = [proposal("trial", "echo 50 100 > data")]
        skipped = self.research(candidates, rc=77, accept_cmd="exit 77")
        self.assertEqual(skipped["status"], "skipped")
        bad = self.research(candidates, rc=1, measure_cmd="echo '{}'")
        self.assertNotEqual(bad["status"], "passed")
        unverified = self.research(candidates, rc=1, holdout_cmd="")
        self.assertEqual(unverified["status"], "unverified")

    def test_maximize_and_winner_is_frozen(self):
        run = self.research([proposal("more", "echo 120 100 > data")], direction="max")
        self.assertEqual(run["summary"]["winner"], "more")
        self.assertAlmostEqual(run["summary"]["gain_pct"], 20)

    def test_api_detail_and_reset(self):
        from unittest.mock import patch
        from cf.server import ControlPlane
        with patch.dict(os.environ, self.env):
            app = ControlPlane(start_reconciler=False)
            try:
                run = app.create_run({**self.cfg, "kind": "research", "cwd": str(self.repo),
                                      "candidates": [proposal("improve", "echo 70 100 > data")]})
                result = app.detail(app.agents.wait(run["id"]), include_files=True)
                self.assertEqual(result["summary"]["winner"], "improve")
                self.assertEqual(len(result["trials"]), 4)
                self.assertTrue(any(f.endswith("candidate.patch") for f in result["files"]))
                app.store.reset_history()
                self.assertEqual(app.store.list_trials(run["id"]), [])
            finally:
                app.shutdown()

    def test_relay_missing_and_skipped_acceptance(self):
        from unittest.mock import patch
        from cf.agents import AgentFlowRunner
        from cf.store import Store
        with patch.dict(os.environ, self.env):
            store = Store()
            self.addCleanup(store.close)
            agents = AgentFlowRunner(store)
            for cmd, expected in (("", "UNVERIFIED"), ("exit 77", "SKIPPED")):
                run = agents.create_agent_run(dict(kind="relay", cwd=str(self.repo), name="test",
                                                    agents=["shell:echo work >> data"], accept_cmd=cmd,
                                                    max_rounds=1))
                result = agents.wait(run["id"])
                self.assertEqual(result["status"], "unverified")
                self.assertEqual(result["summary"]["kept_count"], 0)
                self.assertEqual(store.list_rounds(run["id"])[0]["verdict"], expected)

    def test_cancel_long_running_measurement(self):
        import time
        from unittest.mock import patch
        from cf.agents import AgentFlowRunner
        from cf.store import Store
        with patch.dict(os.environ, self.env):
            store = Store()
            self.addCleanup(store.close)
            runner = AgentFlowRunner(store)
            self.addCleanup(runner.shutdown)
            run = runner.create_agent_run({**self.cfg, "kind": "research", "cwd": str(self.repo),
                                           "measure_cmd": "sleep 9", "candidates": [proposal("x", "true")]})
            time.sleep(0.35)
            before = time.monotonic()
            store.update_run(run["id"], status="cancelled")
            self.assertEqual(runner.wait(run["id"])["status"], "cancelled")
            self.assertLess(time.monotonic() - before, 4)
