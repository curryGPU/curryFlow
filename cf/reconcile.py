from __future__ import annotations

import json
import os
import subprocess
import threading
import time
from pathlib import Path
from typing import Any

from .store import Store, now


class FlowReconciler:
    """Imports jobs submitted directly through the existing machines/flow CLI."""

    def __init__(self, store: Store, interval: float = 15.0):
        self.store = store
        self.interval = interval
        self.stop_event = threading.Event()
        self.thread = threading.Thread(target=self._loop, name="cf-flow-reconcile", daemon=True)

    def start(self) -> None:
        self.thread.start()

    def stop(self) -> None:
        self.stop_event.set()
        self.thread.join(timeout=2)

    def _flow_path(self) -> str:
        return os.environ.get("CF_FLOW_BIN") or str(Path.home() / "curryflow/machines/flow")

    def snapshot(self) -> dict[str, Any] | None:
        flow = self._flow_path()
        if not Path(flow).is_file():
            return None
        try:
            p = subprocess.run([flow, "ls", "--json"], capture_output=True, text=True, timeout=45)
        except (OSError, subprocess.SubprocessError):
            return None
        if p.returncode:
            return None
        try:
            return json.loads(p.stdout)
        except ValueError:
            return None

    def _run_id(self, job: dict[str, Any]) -> str:
        machine = str(job.get("machine") or "unknown")
        ident = str(job.get("id") or "unknown")
        return "FLOW-" + machine + "-" + ident

    def _status(self, job: dict[str, Any], running: bool) -> str:
        if running:
            return "running"
        reason = str(job.get("reason") or "")
        code = job.get("code")
        if reason in {"cancelled", "superseded"} or code == 143:
            return "cancelled"
        if reason in {"lost", "timeout", "evicted", "error"} or code in {124, 125, 137, 255}:
            return "infra_failed"
        return "passed" if code == 0 else "code_failed"

    @staticmethod
    def _ci_labels(job: dict[str, Any]) -> tuple[str | None, str | None]:
        """Extract the human-facing CI phase and job from flow's shell summary."""
        command = str(job.get("cmd") or "")
        phase = job.get("phase")
        name = job.get("job")
        if not phase or not name:
            import re
            match = re.search(r"PHASE=([^\s]+)\s+JOB=([^\s]+)", command)
            if match:
                phase = phase or match.group(1)
                name = name or match.group(2)
        if not name:
            import re
            match = re.search(r"#\s*ci\s+([^:]+):", command)
            if match:
                name = match.group(1).strip()
        return (str(phase) if phase else None, str(name) if name else None)

    def _summary_command(self, job: dict[str, Any], machine: str) -> str:
        phase, name = self._ci_labels(job)
        if name:
            return f"ci {name}" + (f" · {phase}" if phase else "")
        command = str(job.get("cmd") or job.get("last") or "flow job")
        return command.splitlines()[0][:240]

    def reconcile(self) -> int:
        snapshot = self.snapshot()
        if not snapshot:
            return 0
        imported = 0
        running_ids = set()
        for job in list(snapshot.get("running") or []):
            imported += self._upsert(job, running=True)
            running_ids.add(self._run_id(job))
        for job in list(snapshot.get("done") or []):
            imported += self._upsert(job, running=False)
        return imported

    def _upsert(self, job: dict[str, Any], running: bool) -> int:
        rid = self._run_id(job)
        existing = self.store.get_run(rid)
        status = self._status(job, running)
        command = [str(job.get("cmd") or job.get("last") or "flow job")]
        machine = str(job.get("machine") or "unknown")
        project = str(job.get("project") or "")
        phase, job_name = self._ci_labels(job)
        summary_command = self._summary_command(job, machine)
        source_ref = f"flow:{machine}:{job.get('id', 'unknown')}"
        detail = {
            "source": "flow ls --json",
            "machine": machine,
            "slot": job.get("slot"),
            "cpus": job.get("cpus"),
            "mem": job.get("mem"),
            "commit": job.get("commit"),
            "flow_id": job.get("id"),
            "reason": job.get("reason"),
            "note": job.get("note"),
            "last": job.get("last"),
            "log": job.get("log"),
            "started_at": job.get("start"),
            "ended_at": job.get("end"),
            "secs": job.get("secs"),
            "phase": phase,
            "job": job_name,
            "raw_cmd": job.get("cmd"),
            "summary": summary_command,
        }
        flow_start = job.get("start") or now()
        flow_end = job.get("end")
        flow_updated = flow_end or (now() if running else flow_start)
        if existing is None:
            revision_id = self.store.create_revision_set(source_ref, {"source": "flow", **detail})
            self.store.create_run(kind="flow-external", flow="flow", task=project or "external flow job",
                                  source_ref=source_ref, revision_set_id=revision_id, cwd="/", command=[summary_command],
                                  status=status, executor="flow", project=project, run_id=rid)
            self.store.set_run_times(rid, created_at=flow_start, updated_at=flow_updated, ended_at=flow_end)
            attempt = self.store.create_attempt(rid, requested={"executor": "flow", "machine": machine}, machine=machine, slot=job.get("slot"))
            self.store.update_attempt(attempt["id"], status=status, started_at=job.get("start") or now(), ended_at=job.get("end"),
                                      actual_json={"cpus": job.get("cpus"), "mem": job.get("mem"), "code": job.get("code"), "reason": job.get("reason")})
            step = self.store.create_step(rid, attempt_id=attempt["id"], name="flow job", step_type="flow_job",
                                          argv=command, display_cmd=summary_command, detail=detail, status=status)
            self.store.update_step(step, started_at=job.get("start") or now(), ended_at=job.get("end"), exit_code=job.get("code"), detail_json=detail)
            return 1
        self.store.set_run_times(rid, created_at=flow_start, updated_at=flow_updated, ended_at=flow_end)
        attempts = self.store.list_attempts(rid)
        if attempts:
            attempt = attempts[-1]
            actual = {"cpus": job.get("cpus"), "mem": job.get("mem"), "code": job.get("code"), "reason": job.get("reason")}
            if attempt.get("status") != status or attempt.get("actual") != actual or attempt.get("ended_at") != flow_end:
                self.store.update_attempt(attempt["id"], status=status, ended_at=flow_end,
                                          actual_json=actual, reason=job.get("reason"))
        steps = self.store.list_steps(rid)
        if steps:
            step = steps[-1]
            if step.get("status") != status or step.get("detail") != detail or step.get("ended_at") != flow_end:
                self.store.update_step(step["id"], status=status, ended_at=flow_end,
                                       exit_code=job.get("code"), detail_json=detail)
        if existing.get("status") != status:
            self.store.update_run(rid, status=status, error=job.get("note") or job.get("reason"))
            return 1
        return 0

    def _loop(self) -> None:
        while not self.stop_event.wait(self.interval):
            try:
                self.reconcile()
            except Exception:
                continue
