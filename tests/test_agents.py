import json
import os
import subprocess
import tempfile
import time
import unittest
from pathlib import Path
from urllib.request import Request, urlopen

from cf.agents import AgentFlowRunner, parse_review_verdict, sanitize_git_worktree
from cf.server import ControlPlane, serve
from cf.store import Store


def _init_git_repo(root: Path) -> None:
    subprocess.run(["git", "init", "-q", "-b", "main", str(root)], check=True)
    subprocess.run(["git", "-C", str(root), "config", "user.email", "test@local"], check=True)
    subprocess.run(["git", "-C", str(root), "config", "user.name", "tester"], check=True)
    (root / "app.txt").write_text("v0\n", encoding="utf-8")
    subprocess.run(["git", "-C", str(root), "add", "-A"], check=True)
    subprocess.run(["git", "-C", str(root), "commit", "-q", "-m", "init"], check=True)


class AgentFlowTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.old_home = os.environ.get("CF_HOME")
        self.old_flow = os.environ.get("CF_FLOW_BIN")
        self.old_machines = os.environ.get("CF_MACHINES_JSON")
        self.old_status = os.environ.get("CF_STATUS_JSON")
        os.environ["CF_HOME"] = str(self.root / "cf_home")
        os.environ["CF_FLOW_BIN"] = str(self.root / "nonexistent_flow")
        os.environ["CF_MACHINES_JSON"] = str(self.root / "nonexistent_machines.json")
        os.environ["CF_STATUS_JSON"] = str(self.root / "nonexistent_status.json")
        self.store = Store(self.root / "cf_home/control.db")
        self.agents = AgentFlowRunner(self.store)

    def tearDown(self):
        self.agents.shutdown()
        self.store.close()
        for key, old in (
            ("CF_HOME", self.old_home),
            ("CF_FLOW_BIN", self.old_flow),
            ("CF_MACHINES_JSON", self.old_machines),
            ("CF_STATUS_JSON", self.old_status),
        ):
            if old is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = old
        self.tmp.cleanup()

    def test_sanitize_git_worktree_quarantines_stray_task_md(self):
        repo = self.root / "repo"
        repo.mkdir()
        _init_git_repo(repo)
        (repo / "TASK.md").write_text("stray task\n", encoding="utf-8")
        (repo / "real_code.py").write_text("x = 1\n", encoding="utf-8")
        removed = sanitize_git_worktree(str(repo), self.root / "quarantine")
        self.assertEqual(removed, ["TASK.md"])
        self.assertFalse((repo / "TASK.md").exists())
        self.assertTrue((repo / "real_code.py").exists())

    def test_relay_keeps_pass_and_reverts_fail_without_task_md_in_repo(self):
        repo = self.root / "relay_repo"
        repo.mkdir()
        _init_git_repo(repo)
        agent_pass = "shell:echo ok >> app.txt; echo stray > TASK.md; echo '做了什么：追加 ok'"
        agent_fail = "shell:echo bad >> app.txt; echo '做了什么：追加 bad'"
        run = self.agents.create_agent_run(
            {
                "kind": "relay",
                "name": "opt-test",
                "project": "demo",
                "cwd": str(repo),
                "agents": [agent_pass, agent_fail],
                "max_rounds": 2,
                "turn_minutes": 1,
                "accept_cmd": "! grep -q bad app.txt",
                "spec": "# TASK\n\n## 目标\n只允许追加 ok\n",
                "start": True,
            }
        )
        for _ in range(120):
            cur = self.store.get_run(run["id"])
            if cur and cur["status"] not in {"queued", "running"}:
                break
            time.sleep(0.05)
        cur = self.store.get_run(run["id"])
        self.assertEqual(cur["status"], "passed")
        rounds = self.store.list_rounds(run["id"])
        self.assertEqual(len(rounds), 2)
        self.assertEqual(rounds[0]["verdict"], "KEPT")
        self.assertEqual(rounds[1]["verdict"], "REVERTED")
        self.assertTrue(rounds[1]["archive_branch"])
        # Target repo must contain zero TASK.md files and must not contain 'bad'.
        self.assertFalse((repo / "TASK.md").exists())
        self.assertNotIn("bad", (repo / "app.txt").read_text(encoding="utf-8"))
        # Out-of-tree spec.md exists in CF_HOME/runs/<run-id>/spec.md.
        self.assertTrue(self.agents.workspace(run["id"]).spec_path.is_file())

    def test_rlcr_round_and_complete_verdict(self):
        repo = self.root / "rlcr_repo"
        repo.mkdir()
        _init_git_repo(repo)
        builder = "shell:echo feature >> app.txt; echo '做了什么：实现核心特性'"
        reviewer = "shell:printf 'AC 已覆盖 2/2 | 被忘掉的 0 | 不成立的推迟 0\\nMainline Progress Verdict: ADVANCED\\nCOMPLETE\\n'"
        run = self.agents.create_agent_run(
            {
                "kind": "rlcr",
                "name": "plan-test",
                "project": "demo",
                "cwd": str(repo),
                "builder": builder,
                "reviewer": reviewer,
                "max_rounds": 3,
                "turn_minutes": 1,
                "accept_cmd": "grep -q feature app.txt",
                "spec": "# Plan\n- AC-1: app.txt has feature\n- AC-2: clean repo\n",
                "start": True,
            }
        )
        for _ in range(120):
            cur = self.store.get_run(run["id"])
            if cur and cur["status"] not in {"queued", "running"}:
                break
            time.sleep(0.05)
        cur = self.store.get_run(run["id"])
        self.assertEqual(cur["status"], "passed")
        rounds = self.store.list_rounds(run["id"])
        self.assertEqual(len(rounds), 1)
        self.assertEqual(rounds[0]["verdict"], "COMPLETE")
        self.assertEqual(cur["summary"]["ac_done"], 2)
        self.assertEqual(cur["summary"]["ac_total"], 2)
        self.assertFalse((repo / "plan.md").exists())

    def test_parse_role_spec_routes_agy_through_orca(self):
        from cf.agents import _extract_orca_reply, parse_role_spec

        self.assertEqual(parse_role_spec("agy"), {"harness": "orca", "agent": "antigravity", "model": "", "effort": ""})
        self.assertEqual(
            parse_role_spec("agy:gemini-4-neon@high"),
            {"harness": "orca", "agent": "antigravity", "model": "gemini-4-neon", "effort": "high"},
        )
        self.assertEqual(
            parse_role_spec("orca:codex:gpt-6.3-astra@high"),
            {"harness": "orca", "agent": "codex", "model": "gpt-6.3-astra", "effort": "high"},
        )
        # Codex and Claude also route through Orca by default; explicit *-cli opts out.
        self.assertEqual(parse_role_spec("codex"), {"harness": "orca", "agent": "codex", "model": "", "effort": ""})
        self.assertEqual(parse_role_spec("claude"), {"harness": "orca", "agent": "claude", "model": "", "effort": ""})
        self.assertEqual(parse_role_spec("codex-cli"), {"harness": "codex-cli", "agent": "codex", "model": "", "effort": ""})

        reply = _extract_orca_reply(
            {
                "result": {
                    "entries": [
                        {"role": "user", "text": "old"},
                        {"role": "assistant", "text": "old reply"},
                        {"role": "user", "text": "new prompt"},
                        {"role": "assistant", "text": "做了什么：优化完成"},
                    ]
                }
            }
        )
        self.assertEqual(reply, "做了什么：优化完成")

    def test_parse_review_verdict(self):
        parsed = parse_review_verdict("AC 已覆盖 3/4 | 被忘掉的 0 | 不成立的推迟 0\nMainline Progress Verdict: STALLED\n")
        self.assertEqual(parsed["verdict"], "STALLED")
        self.assertEqual(parsed["ac_done"], 3)
        self.assertEqual(parsed["ac_total"], 4)

    def test_overview_and_spec_update_over_http(self):
        app = ControlPlane(store=self.store, start_reconciler=False)
        server, url = serve("127.0.0.1", 0, app=app)
        import threading
        t = threading.Thread(target=server.serve_forever, daemon=True)
        t.start()
        try:
            base, _, query = url.partition("/?")
            with urlopen(f"{base}/api/v1/overview?{query}", timeout=3) as resp:
                ov = json.loads(resp.read())
            self.assertIn("machines", ov)
            self.assertIn("agents", ov)
            req = Request(
                f"{base}/api/v1/runs?{query}",
                data=json.dumps({"kind": "relay", "name": "api-test", "cwd": str(self.root), "external_only": True, "spec": "# old"}).encode(),
                headers={"Content-Type": "application/json", "X-CF-Service-Key": app.key},
                method="POST",
            )
            with urlopen(req, timeout=3) as resp:
                created = json.loads(resp.read())
            self.assertEqual(created["kind"], "relay")
            self.assertIn("# old", created["spec"])
        finally:
            server.shutdown()
            server.server_close()
            app.shutdown()


    def test_machine_inventory_merges_beat_telemetry(self):
        from cf.machines import MachineInventory

        mfile = self.root / "machines.json"
        sfile = self.root / "status.json"
        mfile.write_text(
            json.dumps(
                {
                    "machines": {
                        "node1": {
                            "runtime": "docker",
                            "auto": True,
                            "pool": {"cpus": "0-15", "mem": "64GiB", "gpus": [0]},
                            "slots": {"s0": {"threads": 8, "mem": "32GiB"}},
                        }
                    }
                }
            ),
            encoding="utf-8",
        )
        gib = 1024 ** 3
        sfile.write_text(
            json.dumps(
                {
                    "at": "2026-12-27T22:58:00+0800",
                    "machines": [
                        {
                            "name": "node1",
                            "beat": {
                                "threads": 32,
                                "busy": 6.5,
                                "load": 7.25,
                                "mem": {"total": 128 * gib, "avail": 80 * gib},
                                "gpus": [{"index": 0, "name": "NVIDIA GeForce RTX 4090", "util": 42, "mem_used": 10 * gib, "mem_total": 24 * gib}],
                                "disks": [{"mount": "/", "total": 500 * gib, "free": 100 * gib}],
                                "alerts": [],
                            },
                        }
                    ],
                }
            ),
            encoding="utf-8",
        )
        os.environ["CF_MACHINES_JSON"] = str(mfile)
        os.environ["CF_STATUS_JSON"] = str(sfile)
        summary = MachineInventory().summary()
        self.assertTrue(summary["telemetry_available"])
        node = summary["machines"][0]
        self.assertEqual(node["host_cpus"], 32)
        self.assertEqual(node["host_busy_cpus"], 6.5)
        self.assertEqual(node["host_mem_used_gib"], 48.0)
        self.assertEqual(node["host_mem_total_gib"], 128.0)
        self.assertEqual(node["gpu_stats"][0]["name"], "RTX 4090")
        self.assertEqual(node["gpu_stats"][0]["util"], 42)
        self.assertEqual(node["disks"][0]["used_pct"], 80.0)

    def test_remote_agent_host_and_decoupled_acceptance_machine(self):
        from cf.machines import is_local_host, remote_cd_expr

        self.assertTrue(is_local_host(""))
        self.assertTrue(is_local_host("local"))
        self.assertFalse(is_local_host("remote-agent-box"))
        self.assertEqual(remote_cd_expr("~/code/proj"), '"$HOME"/code/proj')

        store = Store(Path(self.tmp.name) / "remote.db")
        try:
            runner = AgentFlowRunner(store)
            run = runner.create_agent_run(
                {
                    "kind": "relay",
                    "name": "cross-machine-relay",
                    "project": "toolkit",
                    "host": "remote-agent-box",
                    "cwd": "~/code/curryGPU/toolkit",
                    "agents": "codex,orca:antigravity:gemini-4-neon@high",
                    "accept_cmd": "./ci/accept --stage fast",
                    "accept_executor": "flow",
                    "accept_machine": "compute-box",
                    "accept_slot": "s0",
                    "accept_threads": 16,
                    "accept_mem": "32GiB",
                    "start": False,
                }
            )
            # Remote cwd must NOT be resolved against daemon's local filesystem.
            self.assertEqual(run["cwd"], "~/code/curryGPU/toolkit")
            self.assertEqual(run["config"]["host"], "remote-agent-box")
            self.assertEqual(run["config"]["accept_machine"], "compute-box")
            self.assertEqual(run["config"]["accept_slot"], "s0")
            self.assertEqual(run["config"]["accept_threads"], 16)
            self.assertEqual(run["config"]["accept_mem"], "32GiB")
            self.assertEqual(run["summary"]["host"], "remote-agent-box")
            self.assertEqual(run["summary"]["accept_machine"], "compute-box")
        finally:
            store.close()


if __name__ == "__main__":
    unittest.main()
