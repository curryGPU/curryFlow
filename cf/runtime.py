from __future__ import annotations

import os
import shlex
import shutil
import socket
import subprocess
import threading
import time
from pathlib import Path
from typing import Any

from .machines import is_local_host, remote_cd_expr, ssh_base
from .store import Store, now


class RevisionResolver:
    def __init__(self, store: Store):
        self.store = store

    def _git(self, cwd: str, *args: str, host: str | None = None) -> str | None:
        try:
            if host and not is_local_host(host):
                cmd = [*ssh_base(host), f"cd {remote_cd_expr(cwd)} && git " + " ".join(shlex.quote(a) for a in args)]
            else:
                cmd = ["git", "-C", cwd, *args]
            p = subprocess.run(cmd, capture_output=True, text=True, timeout=20)
        except (OSError, subprocess.TimeoutExpired):
            return None
        if p.returncode:
            return None
        return p.stdout.strip()

    def resolve(
        self,
        source_ref: str,
        cwd: str,
        base_revision_id: str | None = None,
        *,
        source_host: str | None = None,
    ) -> tuple[str, dict[str, Any]]:
        if source_ref.startswith("run:"):
            parent = self.store.get_run(source_ref[4:])
            if parent and parent.get("revision_set_id"):
                rev = self.store.get_revision_set(parent["revision_set_id"])
                if rev:
                    rid = self.store.create_revision_set(source_ref, rev.get("resolved") or {})
                    return rid, rev.get("resolved") or {}
        if source_ref.startswith("rev:"):
            rev = self.store.get_revision_set(source_ref[4:])
            if rev:
                rid = self.store.create_revision_set(source_ref, rev.get("resolved") or {})
                return rid, rev.get("resolved") or {}

        remote = bool(source_host and not is_local_host(source_host))
        head = self._git(cwd, "rev-parse", "HEAD", host=source_host)
        branch = self._git(cwd, "symbolic-ref", "--short", "-q", "HEAD", host=source_host)
        dirty = bool(self._git(cwd, "status", "--porcelain", host=source_host))
        repos: dict[str, Any] = {}
        if not head and not remote:
            root = Path(cwd)
            for child in sorted(root.iterdir()) if root.is_dir() else ():
                if not child.is_dir():
                    continue
                child_head = self._git(str(child), "rev-parse", "HEAD")
                if not child_head:
                    continue
                repos[child.name] = {
                    "path": str(child),
                    "head": child_head,
                    "branch": self._git(str(child), "symbolic-ref", "--short", "-q", "HEAD"),
                    "dirty": bool(self._git(str(child), "status", "--porcelain")),
                }
        if source_ref == "here":
            mode = "worktree" if dirty else "head"
        elif source_ref.startswith("release:"):
            tag = source_ref.split(":", 1)[1]
            resolved = self._git(cwd, "rev-parse", tag, host=source_host)
            head = resolved or head
            mode = "tag"
        else:
            target = "main" if source_ref == "latest-green" else source_ref
            resolved = self._git(cwd, "rev-parse", target, host=source_host)
            head = resolved or head
            mode = "ref"
        version_path = Path(__file__).parent.parent / "VERSION"
        producer_version = version_path.read_text().strip() if version_path.is_file() else "dev"
        resolved_info = {
            "schema_version": 1,
            "producer_version": producer_version,
            "source_host": source_host if remote else socket.gethostname(),
            "source_ref": source_ref,
            "source_mode": mode,
            "repos": repos,
            "cwd": cwd if remote else str(Path(cwd).resolve()),
            "branch": branch,
            "head": head,
            "dirty": dirty,
            "resolved_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        }
        rid = self.store.create_revision_set(source_ref, resolved_info)
        return rid, resolved_info


class LocalRunner:
    """Runs one local command or machine-pool flow job per run and persists lifecycle events."""

    def __init__(self, store: Store):
        self.store = store
        self._lock = threading.RLock()
        self._processes: dict[str, subprocess.Popen[str]] = {}
        self._threads: dict[str, threading.Thread] = {}
        self._remote_jobs: dict[str, tuple[str, str]] = {}
        self._log_cache: dict[str, tuple[float, str]] = {}

    def start(self, run_id: str) -> dict[str, Any]:
        run = self.store.get_run(run_id)
        if not run:
            raise KeyError(run_id)
        with self._lock:
            if run_id in self._processes and self._processes[run_id].poll() is None:
                return run
        if run.get("executor") == "flow":
            return self._start_flow(run)
        cfg = run.get("config") or {}
        source_host = str(cfg.get("source_host") or cfg.get("host") or "").strip()
        remote_src = bool(source_host and not is_local_host(source_host))
        attempt = self.store.create_attempt(run_id, requested={"executor": "local", "host": source_host or "local"}, machine=source_host or None)
        aid = attempt["id"]
        sid = self.store.create_step(
            run_id,
            attempt_id=aid,
            name="command",
            step_type="shell",
            argv=run["command"],
            display_cmd=shlex.join(run["command"]),
        )
        self.store.update_attempt(aid, status="running", started_at=now())
        self.store.update_step(sid, status="running", started_at=now())
        self.store.update_run(run_id, status="running", clear_error=True)
        log_dir = self.store.root / "runs" / run_id
        log_dir.mkdir(parents=True, exist_ok=True)
        log_path = log_dir / "stdout.log"
        command = run["command"]
        try:
            if remote_src:
                cmd_str = command[2] if len(command) == 3 and command[0] in {"/bin/sh", "sh"} and command[1] == "-lc" else shlex.join(command)
                ssh_cmd = [*ssh_base(source_host), f"cd {remote_cd_expr(run['cwd'])} && {cmd_str}"]
                proc = subprocess.Popen(ssh_cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, bufsize=1)
            else:
                proc = subprocess.Popen(command, cwd=run["cwd"], stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, bufsize=1)
        except OSError as exc:
            self.store.update_step(sid, status="infra_failed", ended_at=now(), exit_code=127, detail_json={"error": str(exc)})
            self.store.update_attempt(aid, status="infra_failed", ended_at=now(), reason=str(exc))
            self.store.update_run(run_id, status="infra_failed", error=str(exc))
            return self.store.get_run(run_id) or {}
        with self._lock:
            self._processes[run_id] = proc
        self.store.append_event("process_started", run_id=run_id, attempt_id=aid, step_id=sid, data={"pid": proc.pid, "log": str(log_path), "argv": command})
        thread = threading.Thread(target=self._watch, args=(run_id, aid, sid, proc, log_path), daemon=True)
        self._threads[run_id] = thread
        thread.start()
        return self.store.get_run(run_id) or {}

    def _flow_path(self) -> str:
        configured = os.environ.get("CF_FLOW_BIN")
        if configured:
            return configured
        candidates = [Path.home() / "curryflow/machines/flow", Path(__file__).parent.parent / "templates/pool/flow"]
        for candidate in candidates:
            if candidate.exists():
                return str(candidate)
        found = shutil.which("flow")
        if found:
            return found
        raise FileNotFoundError("CurryFlow flow executable not found")

    def _start_flow(self, run: dict[str, Any]) -> dict[str, Any]:
        cfg = run.get("config") or {}
        source_host = str(cfg.get("source_host") or cfg.get("host") or "").strip()
        remote_src = bool(source_host and not is_local_host(source_host))
        machine_req = str(cfg.get("machine") or "").strip()
        slot_req = str(cfg.get("slot") or "").strip()
        threads_req = cfg.get("threads")
        mem_req = str(cfg.get("mem") or "").strip()

        attempt = self.store.create_attempt(
            run["id"],
            requested={"executor": "flow", "project": run.get("project"), "source_host": source_host or "local", "machine": machine_req or "auto", "slot": slot_req or None},
            machine=machine_req or None,
            slot=slot_req or None,
        )
        aid = attempt["id"]
        step_id = self.store.create_step(
            run["id"],
            attempt_id=aid,
            name="flow.submit",
            step_type="flow_job",
            argv=run["command"],
            display_cmd=shlex.join(run["command"]),
            detail={"executor": "flow", "source_host": source_host or "local", "machine": machine_req or "auto", "slot": slot_req or None},
        )
        self.store.update_attempt(aid, status="running", started_at=now())
        self.store.update_step(step_id, status="running", started_at=now())
        self.store.update_run(run["id"], status="running", clear_error=True)
        try:
            flow_args = ["run", "--queue", "--no-wait", "--project", run.get("project") or Path(run["cwd"]).name]
            if machine_req:
                flow_args += ["--machine", machine_req]
            if slot_req:
                flow_args += ["--slot", slot_req]
            if threads_req:
                flow_args += ["--threads", str(threads_req)]
            if mem_req:
                flow_args += ["--mem", mem_req]
            revision = self.store.get_revision_set(run.get("revision_set_id")) if run.get("revision_set_id") else None
            resolved = (revision or {}).get("resolved") or {}
            if run.get("source_ref") == "here" or resolved.get("source_mode") == "worktree" or not resolved.get("head"):
                flow_args += ["--here"]
            else:
                flow_args += ["--commit", resolved["head"]]
            full_args = flow_args + ["--", *run["command"]]
            if remote_src:
                remote_cmd = f"cd {remote_cd_expr(run['cwd'])} && \"$HOME/curryflow/machines/flow\" " + " ".join(shlex.quote(x) for x in full_args)
                submit = subprocess.run([*ssh_base(source_host), remote_cmd], capture_output=True, text=True, timeout=120)
            else:
                flow = self._flow_path()
                submit = subprocess.run([flow, *full_args], cwd=run["cwd"], capture_output=True, text=True, timeout=120)
            output = (submit.stdout or "") + (submit.stderr or "")
            if submit.returncode != 0:
                raise RuntimeError(output.strip()[-500:] or f"flow submit exit {submit.returncode}")
            job = next((line.strip() for line in reversed(output.splitlines()) if ":" in line or line.strip().startswith("q:")), "")
            if not job:
                raise RuntimeError("flow submit returned no job id")
            if job.startswith("["):
                job = job.strip("[]")
            machine, _, remote_id = job.partition(":")
            if not remote_id:
                remote_id, machine = machine, "queue"
            self._remote_jobs[run["id"]] = (machine, remote_id)
            self.store.update_attempt(aid, machine=machine, reason=None)
            self.store.update_run(run["id"], merge_summary={"machine": machine, "slot": slot_req or None, "flow_job": job, "source_host": source_host or None})
            self.store.append_event("flow_submitted", run_id=run["id"], attempt_id=aid, step_id=step_id, data={"job": job, "source_host": source_host or "local", "output": output[-1000:]})
            if remote_src:
                proc = subprocess.Popen([*ssh_base(source_host), f'"$HOME/curryflow/machines/flow" wait {shlex.quote(job)}'], stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, bufsize=1)
            else:
                proc = subprocess.Popen([flow, "wait", job], cwd=run["cwd"], stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, bufsize=1)
            with self._lock:
                self._processes[run["id"]] = proc
            log_path = self.store.root / "runs" / run["id"] / "stdout.log"
            log_path.parent.mkdir(parents=True, exist_ok=True)
            thread = threading.Thread(target=self._watch, args=(run["id"], aid, step_id, proc, log_path), daemon=True)
            self._threads[run["id"]] = thread
            thread.start()
        except Exception as exc:
            self.store.update_step(step_id, status="infra_failed", ended_at=now(), exit_code=125, detail_json={"error": str(exc)})
            self.store.update_attempt(aid, status="infra_failed", ended_at=now(), reason=str(exc))
            self.store.update_run(run["id"], status="infra_failed", error=str(exc))
        return self.store.get_run(run["id"]) or run

    def _watch(self, run_id: str, attempt_id: str, step_id: str, proc: subprocess.Popen[str], log_path: Path) -> None:
        try:
            with log_path.open("w", encoding="utf-8") as log:
                if proc.stdout:
                    for line in proc.stdout:
                        log.write(line)
                        log.flush()
                    proc.stdout.close()
            code = proc.wait()
        except Exception as exc:
            code = 125
            self.store.append_event("runner_error", run_id=run_id, attempt_id=attempt_id, step_id=step_id, data={"error": repr(exc)})
        existing = self.store.get_run(run_id) or {}
        status = "cancelled" if existing.get("status") == "cancelled" else ("passed" if code == 0 else "code_failed")
        if code == 77 and existing.get("kind") == "ci-stage" and status != "cancelled":
            status = "skipped"
        self.store.update_step(step_id, status=status, ended_at=now(), exit_code=code, detail_json={"log": str(log_path), "exit_code": code})
        self.store.update_attempt(attempt_id, status=status, ended_at=now(), actual_json={"exit_code": code, "log": str(log_path)})
        if existing.get("status") != "cancelled":
            self.store.update_run(run_id, status=status, error=None if status in {"passed", "skipped"} else f"exit code {code}")
        self.store.append_event("process_finished", run_id=run_id, attempt_id=attempt_id, step_id=step_id, data={"status": status, "exit_code": code, "log": str(log_path)})
        with self._lock:
            self._processes.pop(run_id, None)
            self._threads.pop(run_id, None)
            self._remote_jobs.pop(run_id, None)

    def stop(self, run_id: str) -> dict[str, Any]:
        with self._lock:
            proc = self._processes.get(run_id)
        if proc and proc.poll() is None:
            proc.terminate()
            remote = self._remote_jobs.get(run_id)
            if remote:
                try:
                    flow = self._flow_path()
                    subprocess.run([flow, "cancel", f"{remote[0]}:{remote[1]}"], timeout=30, capture_output=True)
                except (OSError, subprocess.SubprocessError):
                    pass
            self.store.append_event("process_stop_requested", run_id=run_id, data={"pid": proc.pid, "remote": remote})
            return self.store.update_run(run_id, status="cancelled")
        run = self.store.get_run(run_id)
        if run and run.get("kind") == "flow-external":
            # Allow cancelling external flow jobs directly via flow cancel.
            src = str(run.get("source_ref") or "")
            if src.startswith("flow:"):
                try:
                    subprocess.run([self._flow_path(), "cancel", src[5:]], timeout=30, capture_output=True)
                except (OSError, subprocess.SubprocessError):
                    pass
            return self.store.update_run(run_id, status="cancelled")
        if run and run["status"] in {"queued", "running"}:
            return self.store.update_run(run_id, status="cancelled")
        return run or {}

    def retry(self, run_id: str) -> dict[str, Any]:
        run = self.store.get_run(run_id)
        if not run:
            raise KeyError(run_id)
        child = self.store.create_run(
            kind=run["kind"] if run["kind"] != "flow-external" else "flow-job",
            flow=run.get("flow"),
            task=run.get("task"),
            source_ref="here" if run["kind"] == "flow-external" else run["source_ref"],
            revision_set_id=run.get("revision_set_id"),
            cwd=run["cwd"],
            command=run["command"],
            budget=run.get("budget"),
            config=run.get("config"),
            parent_run_id=run_id,
            status="queued",
            executor=run.get("executor", "local"),
            project=run.get("project"),
        )
        self.store.append_event("run_retry_created", run_id=child, data={"parent_run_id": run_id})
        return self.start(child)

    def fetch_external_log(self, run: dict[str, Any], lines: int = 300) -> str | None:
        src = str(run.get("source_ref") or "")
        if not src.startswith("flow:"):
            return None
        cache_key = f"{src}:{lines}"
        now_ts = now()
        with self._lock:
            cached = self._log_cache.get(cache_key)
            if cached and now_ts - cached[0] < 3.0:
                return cached[1]
        try:
            p = subprocess.run([self._flow_path(), "log", src[5:], "-n", str(lines)], capture_output=True, text=True, timeout=20)
            if p.returncode == 0:
                with self._lock:
                    self._log_cache[cache_key] = (now(), p.stdout)
                return p.stdout
        except (OSError, subprocess.SubprocessError):
            pass
        return None

    def shutdown(self) -> None:
        with self._lock:
            ids = list(self._processes)
        for run_id in ids:
            self.stop(run_id)
