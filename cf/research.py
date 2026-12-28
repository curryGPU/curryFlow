"""Parallel proposals, serial measurements and a final independent comparison."""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
import json
import math
import os
from pathlib import Path
import re
import signal
import statistics
import subprocess
import tempfile
import threading
import time

from .store import now


def configuration(payload):
    cfg = {}
    for key in ("accept_cmd", "measure_cmd", "holdout_cmd", "metric", "direction"):
        value = payload.get(key, "")
        if not isinstance(value, str):
            raise ValueError(f"{key} must be a string")
        cfg[key] = value.strip()
    cfg["direction"] = cfg["direction"] or "min"
    if cfg["direction"] not in {"min", "max"}:
        raise ValueError("direction must be min or max")
    for key in ("accept_cmd", "measure_cmd", "metric"):
        if not cfg[key]:
            raise ValueError(f"research requires {key}")
    for key, default in (("workers", 2), ("repeats", 3), ("max_rounds", 1), ("timeout_sec", 1200)):
        value = payload.get(key, default)
        if type(value) is not int or value < 1:
            raise ValueError(f"{key} must be a positive integer")
        cfg[key] = value
    cfg["limits"] = payload.get("limits", {})
    cfg["min_gain_pct"] = payload.get("min_gain_pct", 0)
    if not isinstance(cfg["limits"], dict) or cfg["metric"] in cfg["limits"]:
        raise ValueError("limits must map secondary cost metrics to maximum regression percentages")
    for value in [*cfg["limits"].values(), cfg["min_gain_pct"]]:
        if type(value) not in (int, float) or not math.isfinite(value) or value < 0:
            raise ValueError("thresholds must be finite nonnegative percentages")
    allowed = payload.get("allowed_paths", [])
    if not isinstance(allowed, list) or any(not isinstance(path, str) or not path.strip("/")
            or Path(path).is_absolute() or ".." in Path(path).parts for path in allowed):
        raise ValueError("allowed_paths must contain repository-relative file or directory names")
    cfg["allowed_paths"] = [str(Path(path)) for path in allowed]
    candidates = payload.get("candidates")
    if not isinstance(candidates, list) or not candidates:
        raise ValueError("provide at least one candidate")
    names = {"baseline"}
    cfg["candidates"] = []
    for item in candidates:
        keys = ("name", "agent", "hypothesis")
        if not isinstance(item, dict) or any(not isinstance(item.get(k), str) or not item[k].strip() for k in keys):
            raise ValueError("each candidate requires a name, agent and hypothesis")
        harness, _, model = item["agent"].strip().partition(":")
        if harness not in {"codex", "claude", "agy", "shell"} or (harness == "shell" and not model.strip()):
            raise ValueError(f"invalid agent for {item['name']}")
        name = item["name"]
        if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,63}", name) or name.lower() in names:
            raise ValueError(f"invalid or duplicate candidate: {name}")
        names.add(name.lower())
        cfg["candidates"].append({k: item[k].strip() for k in keys})
    return cfg


def git(path, *args):
    result = subprocess.run(["git", "-C", str(path), *args], capture_output=True, timeout=120)
    if result.returncode:
        raise RuntimeError(result.stderr.decode(errors="replace")[-1000:])
    return result.stdout


class Rejected(Exception):
    def __init__(self, verdict, reason):
        super().__init__(reason)
        self.verdict = verdict


class Research:
    def __init__(self, store, run, workspace, stop_event, agent_fn):
        self.store, self.run, self.ws = store, run, workspace
        self.rid, self.cfg = run["id"], run["config"]
        self.stop, self.agent = stop_event, agent_fn
        self.sha = run["source_ref"]
        self.metric = self.cfg["metric"]

    def check_stop(self):
        if self.stop.is_set():
            raise InterruptedError("research stopped")

    @contextmanager
    def checkout(self, patch):
        """Clone only the committed tree. No branch, worktree entry or reset in the user's repo."""
        self.check_stop()
        with tempfile.TemporaryDirectory(prefix="cf-research-") as d:
            root = Path(d)
            git(root, "clone", "--quiet", "--shared", "--no-checkout", "--", self.run["cwd"], ".")
            git(root, "remote", "remove", "origin")
            git(root, "checkout", "--quiet", "--detach", self.sha)
            if patch:
                git(root, "apply", "--index", str(patch))
            yield root

    def propose(self, item, path, base, prompt):
        from .agents import sanitize_git_worktree

        name = item["name"]
        out = path / name
        out.mkdir()
        with self.checkout(base) as root:
            before = git(root, "write-tree")
            text = (f"{prompt}\n本轮假设\n{item['hypothesis']}\n"
                    "请在当前副本实现一个候选，说明预期收益、适用条件和反例。不要提交或更改验收程序。")
            result = self.agent(item["agent"], text, cwd=str(root), out_dir=out,
                                timeout_sec=self.cfg["timeout_sec"], stop_event=self.stop)
            self.check_stop()
            if result["timed_out"]:
                raise Rejected("TIMEOUT", "agent timed out")
            if result["exit_code"]:
                raise Rejected("SKIPPED" if result["exit_code"] == 77 else "AGENT_FAILED",
                               result.get("error") or f"agent exit {result['exit_code']}")
            sanitize_git_worktree(str(root), out / "quarantine")
            git(root, "add", "-A")
            if git(root, "write-tree") == before:
                raise Rejected("UNCHANGED", "no changes from the round baseline")
            if self.cfg["allowed_paths"]:
                changes = git(root, "diff", "--cached", "--no-renames", "--name-only", "-z", self.sha)
                for filename in changes.split(b"\0")[:-1]:
                    rel = Path(os.fsdecode(filename))
                    if not any(rel.is_relative_to(base) for base in self.cfg["allowed_paths"]):
                        raise Rejected("OUT_OF_SCOPE", f"change outside allowed_paths: {rel}")
            patch = out / "candidate.patch"
            patch.write_bytes(git(root, "diff", "--cached", "--binary", "--no-ext-diff", self.sha))
            if not patch.stat().st_size:
                raise Rejected("UNCHANGED", "restores the original baseline")
            return patch

    def command(self, root, command, path, split):
        self.check_stop()
        env = {**os.environ, "CF_SPLIT": split}
        with path.open("wb") as log:
            with subprocess.Popen(["/bin/sh", "-c", command], cwd=root, env=env,
                                  stdin=subprocess.DEVNULL, stdout=log, stderr=subprocess.STDOUT,
                                  start_new_session=True) as p:
                deadline = time.monotonic() + self.cfg["timeout_sec"]
                while p.poll() is None:
                    if self.stop.wait(0.05) or time.monotonic() >= deadline:
                        try:
                            os.killpg(p.pid, signal.SIGKILL)
                        except ProcessLookupError:
                            pass
                        self.check_stop()
                        raise Rejected("TIMEOUT", f"{path.name} timed out")
        if p.returncode:
            verdict = "SKIPPED" if p.returncode == 77 else "FAILED"
            raise Rejected(verdict, f"{path.name} exit {p.returncode}")

    def measure(self, patch, out, split, samples):
        out.mkdir(exist_ok=True)
        keys = [self.metric, *self.cfg["limits"]]
        with self.checkout(patch) as root:
            tree = git(root, "write-tree")
            self.command(root, self.cfg["accept_cmd"], out / "accept.log", split)
            cmd = self.cfg["holdout_cmd" if split == "holdout" else "measure_cmd"]
            for i in range(self.cfg["repeats"]):
                log = out / f"sample-{i+1}.log"
                self.command(root, cmd, log, split)
                try:
                    row = json.loads(log.read_text().strip().splitlines()[-1])
                    for key in keys:
                        v = row[key]
                        if type(v) not in (int, float) or not math.isfinite(v) or v < 0:
                            raise ValueError(key)
                    samples.append({k: row[k] for k in keys})
                except (KeyError, IndexError, ValueError, TypeError, OverflowError) as exc:
                    raise Rejected("INVALID", f"{log.name} missing or invalid metric: {exc}") from exc
            if git(root, "write-tree") != tree or git(root, "diff", "--name-only"):
                raise Rejected("INVALID", "validation modified tracked inputs")
        medians = {k: statistics.median(r[k] for r in samples) for k in keys}
        if not all(math.isfinite(x) for x in medians.values()):
            raise Rejected("INVALID", "nonfinite median")
        return medians

    def evaluate(self, number, split, path, item, source, baseline=None):
        name = item["name"]
        location = path / name
        metrics = {"samples": []}
        artifacts = {"directory": str(location.relative_to(self.ws.dir))}
        reason = ""
        try:
            patch = source()
            if patch:
                artifacts["patch"] = str(patch.relative_to(self.ws.dir))
            values = self.measure(patch, location, split, metrics["samples"])
            metrics["median"] = values
            if baseline is None:
                if values[self.metric] <= 0:
                    raise Rejected("INVALID", "baseline primary metric must be positive")
                verdict = "BASELINE"
            else:
                gain = 100 * (values[self.metric] / baseline[self.metric] - 1)
                if not math.isfinite(gain):
                    raise Rejected("INVALID", "nonfinite gain")
                metrics["gain_pct"] = gain if self.cfg["direction"] == "max" else -gain
                for key, limit in self.cfg["limits"].items():
                    if values[key] > baseline[key] * (1 + limit / 100):
                        raise Rejected("LIMIT", f"{key} exceeds baseline + {limit}%")
                if metrics["gain_pct"] <= 0 or metrics["gain_pct"] + 1e-10 < self.cfg["min_gain_pct"]:
                    raise Rejected("NO_GAIN", "primary improvement below target")
                verdict = "ELIGIBLE"
        except Rejected as exc:
            verdict, reason = exc.verdict, str(exc)
        self.store.save_trial(self.rid, number, split, name=name, hypothesis=item["hypothesis"],
                              verdict=verdict, reason=reason, metrics=metrics, artifacts=artifacts)
        self.ws.append_log(f"{number} {split} {name} {verdict} {metrics.get('median', {})} {reason}")
        return verdict, metrics

    def finish(self, decision, status, **extra):
        self.check_stop()
        self.store.update_run(self.rid, status=status, merge_summary={
            "phase": "done", "decision": decision, "headline": decision, **extra})

    def baseline(self, number, split, path, patch=None):
        item = {"name": "baseline", "hypothesis": "reference"}
        verdict, metrics = self.evaluate(number, split, path, item, lambda: patch)
        if verdict != "BASELINE":
            self.finish("BASELINE_" + verdict, "skipped" if verdict == "SKIPPED" else "code_failed")
            return None
        return metrics["median"]

    def execute(self):
        # The CLI and the daemon may be separate processes sharing the same store.
        finished = threading.Event()

        def poll_cancel():
            while not finished.wait(0.25):
                run = self.store.get_run(self.rid)
                if not run or run["status"] == "cancelled":
                    self.stop.set()
                    return

        watcher = threading.Thread(target=poll_cancel, daemon=True)
        watcher.start()
        try:
            self.search()
        finally:
            finished.set()
            watcher.join()

    def search(self):
        cfg = self.cfg
        base, best = None, None
        valid = False
        for number in range(1, cfg["max_rounds"] + 1):
            path = self.ws.round_dir(number)
            self.store.update_run(self.rid, merge_summary={"phase": "baseline", "current_round": number})
            baseline = self.baseline(number, "dev", path, base)
            if not baseline:
                return
            previous = [dict(round=t["round_no"], name=t["name"], hypothesis=t["hypothesis"], verdict=t["verdict"],
                             reason=t["reason"], median=t["metrics"].get("median"))
                        for t in self.store.list_trials(self.rid) if t["split"] == "dev"]
            updates = "\n".join(self.ws.consume_pending_steers())
            scope = cfg["allowed_paths"] or ["."]
            prompt = (f"{self.ws.read_spec()}\n{updates}\n允许修改的路径 {scope}。\n第 {number} 轮，目标 {cfg['direction']} {self.metric}。"
                      f"次要指标最大退化百分比 {cfg['limits']}。\n已测事实\n{json.dumps(previous, ensure_ascii=False)}")
            self.store.update_run(self.rid, merge_summary={"phase": "propose"})
            self.store.upsert_round(self.rid, number, role="research", agent="parallel", status="running",
                                    metrics={"baseline": baseline}, started_at=now())
            with ThreadPoolExecutor(max_workers=cfg["workers"]) as pool:
                futures = [(item, pool.submit(self.propose, item, path, base, prompt))
                           for item in cfg["candidates"]]
            # All proposals are frozen before any benchmark starts.
            self.store.update_run(self.rid, merge_summary={"phase": "measure"})
            choices = []
            gain = 0.0
            for item, future in futures:
                self.check_stop()
                verdict, metrics = self.evaluate(number, "dev", path, item, future.result, baseline)
                if verdict in {"ELIGIBLE", "LIMIT", "NO_GAIN"}:
                    valid = True
                if verdict == "ELIGIBLE":
                    choices.append((metrics["gain_pct"], item, future.result()))
            # max preserves the configuration order for equal gains.
            if choices:
                gain, best, base = max(choices, key=lambda entry: entry[0])
            selected = best["name"] if choices else None
            self.store.upsert_round(self.rid, number, role="research", agent="parallel", status="done",
                                    verdict="SELECTED" if choices else "KEEP_BASELINE",
                                    summary=selected or "Keep round baseline",
                                    metrics={"selected": selected, "gain_pct": gain},
                                    artifacts={"patch": str(base.relative_to(self.ws.dir))} if base else {},
                                    ended_at=now())
        if not best:
            self.finish("KEEP_BASELINE" if valid else "NO_VALID_CANDIDATE", "passed" if valid else "unverified")
            return
        if not cfg["holdout_cmd"]:
            self.finish("HOLDOUT_REQUIRED", "unverified", finalist=best["name"])
            return
        self.store.update_run(self.rid, merge_summary={"phase": "holdout", "finalist": best["name"]})
        path = self.ws.dir / "holdout"
        path.mkdir()
        original = self.baseline(number, "holdout", path)
        if not original:
            return
        verdict, metrics = self.evaluate(number, "holdout", path, best, lambda: base, original)
        if verdict == "ELIGIBLE":
            self.finish("WINNER", "passed", winner=best["name"], gain_pct=metrics["gain_pct"], patch=str(base))
        elif verdict in {"LIMIT", "NO_GAIN"}:
            self.finish("HOLDOUT_REJECTED", "passed")
        else:
            self.finish("HOLDOUT_" + verdict, "skipped" if verdict == "SKIPPED" else "code_failed")
