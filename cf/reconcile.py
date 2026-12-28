from __future__ import annotations

import json
import os
import re
import subprocess
import threading
from pathlib import Path
from typing import Any

from .store import Store, now


def _cpu_count(spec: Any) -> int:
    if isinstance(spec, int):
        return spec
    if not spec:
        return 0
    total = 0
    for part in str(spec).split(","):
        part = part.strip()
        if not part:
            continue
        if "-" in part:
            a, _, b = part.partition("-")
            try:
                total += int(b) - int(a) + 1
            except ValueError:
                continue
        else:
            try:
                int(part)
                total += 1
            except ValueError:
                continue
    return total


def _mem_gib(spec: Any) -> float | None:
    if spec is None or spec == "":
        return None
    if isinstance(spec, (int, float)):
        return round(float(spec), 2)
    m = re.fullmatch(r"\s*([\d.]+)\s*([KMGT])i?B?\s*", str(spec), re.IGNORECASE)
    if not m:
        return None
    val = float(m.group(1))
    factor = {"K": 1 / (1024 * 1024), "M": 1 / 1024, "G": 1.0, "T": 1024.0}[m.group(2).upper()]
    return round(val * factor, 2)


_RETIRED_CI_RE = re.compile(r"(?:^|\s)OF_CI=yes\b|^#\s*ci\s+[^:]+:\s*(?:fetch|run)\b", re.MULTILINE)
_STAGE_RE = re.compile(r"ci/accept\s+--stages?[ =]([\w,-]+)")
_STAGE_SH_RE = re.compile(r"(?:\./)?ci/stage\.sh\s+([\w,:-]+)")
_PATCH_RE = re.compile(r"git\s+apply\b[^\n]*?([\w.-]+\.(?:diff|patch))")
_BANNER_RE = re.compile(r"""echo\s+['"]\s*=+\s*(.+?)\s*=*\s*['"]""")
_B64_CHUNK_RE = re.compile(r"[A-Za-z0-9+/]{100,}={0,2}")
_BOILERPLATE_PREFIXES = (
    "set ", "export ", "source ", ". ", "rm ", "mkdir ", "cd ", "cp ", "mv ", "ln ", "chmod ",
    "git checkout", "git clean", "git reset", "git fetch", "git status", "git rev-parse",
    "python3 tools/provision", "python tools/provision", "tools/provision",
)


class FlowReconciler:
    """Imports active and post-baseline jobs submitted through machines/flow."""

    def __init__(self, store: Store, interval: float = 15.0):
        self.store = store
        self.interval = interval
        self.stop_event = threading.Event()
        self.thread = threading.Thread(target=self._loop, name="cf-flow-reconcile", daemon=True)
        self._branch_cache: dict[tuple[str, str], tuple[float, str]] = {}

    def _project_repo_dirs(self, project: str) -> list[Path]:
        dirs: list[Path] = []
        if not project:
            return dirs
        cfg_path = Path(os.environ.get("CF_MACHINES_JSON") or (Path.home() / "curryflow/machines/machines.json"))
        if cfg_path.is_file():
            try:
                cfg = json.loads(cfg_path.read_text())
                pinfo = (cfg.get("projects") or {}).get(project)
                if isinstance(pinfo, dict):
                    home = pinfo.get("home")
                    if isinstance(home, str) and home.strip():
                        p = Path(home).expanduser()
                        if p not in dirs:
                            dirs.append(p)
                    elif isinstance(home, dict):
                        for val in home.values():
                            if isinstance(val, str) and val.strip():
                                p = Path(val).expanduser()
                                if p not in dirs:
                                    dirs.append(p)
            except (OSError, ValueError):
                pass
        for cand in (
            Path.home() / "code" / project,
            Path.home() / "code" / "curryGPU" / project,
            Path.home() / "orca" / "workspaces" / project,
        ):
            if cand not in dirs:
                dirs.append(cand)
        # Also inspect Orca child worktrees under ~/orca/workspaces/<project>/*
        orca_root = Path.home() / "orca" / "workspaces" / project
        if orca_root.is_dir():
            for child in sorted(orca_root.iterdir()):
                if child.is_dir() and (child / ".git").exists() and child not in dirs:
                    dirs.append(child)
        return [d for d in dirs if d.is_dir() and (d / ".git").exists()]

    def resolve_branch(self, project: str, commit: str | None) -> str:
        sha = str(commit or "").strip()
        if not project or not sha:
            return ""
        key = (project, sha)
        cached = self._branch_cache.get(key)
        if cached and now() - cached[0] < 60.0:
            return cached[1]
        found = ""
        for repo_dir in self._project_repo_dirs(project):
            try:
                # 1. Exact branch tip match (local first, then remote; skip symbolic */HEAD)
                p = subprocess.run(
                    ["git", "-C", str(repo_dir), "branch", "-a", "--points-at", sha, "--format=%(refname)"],
                    capture_output=True,
                    text=True,
                    timeout=3,
                )
                if p.returncode == 0 and p.stdout.strip():
                    local_refs: list[str] = []
                    remote_refs: list[str] = []
                    for line in p.stdout.splitlines():
                        ref = line.strip()
                        if not ref or ref.endswith("/HEAD"):
                            continue
                        if ref.startswith("refs/heads/"):
                            local_refs.append(ref[len("refs/heads/"):])
                        elif ref.startswith("refs/remotes/"):
                            parts = ref[len("refs/remotes/"):].split("/", 1)
                            if len(parts) == 2 and parts[1] != "HEAD":
                                remote_refs.append(parts[1])
                    non_main_local = [r for r in local_refs if r != "main"]
                    non_main_remote = [r for r in remote_refs if r != "main"]
                    if non_main_local:
                        found = non_main_local[0]
                    elif local_refs:
                        found = local_refs[0]
                    elif non_main_remote:
                        found = non_main_remote[0]
                    elif remote_refs:
                        found = remote_refs[0]
                    if found:
                        break
                # 2. Check current checked-out worktree HEAD / ancestor branch
                p2 = subprocess.run(
                    ["git", "-C", str(repo_dir), "name-rev", "--name-only", "--refs=refs/heads/*", sha],
                    capture_output=True,
                    text=True,
                    timeout=3,
                )
                if p2.returncode == 0:
                    cand = p2.stdout.strip()
                    if cand and cand != "undefined":
                        found = cand
                        break
            except (OSError, subprocess.SubprocessError):
                continue
        self._branch_cache[key] = (now(), found)
        return found

    def start(self) -> None:
        self.thread.start()

    def stop(self) -> None:
        self.stop_event.set()
        if self.thread.is_alive():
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
    def is_retired_ci_job(job: dict[str, Any]) -> bool:
        raw = str(job.get("cmd") or "")
        return bool(_RETIRED_CI_RE.search(raw))

    @staticmethod
    def clean_progress(last: str) -> str:
        s = str(last or "").strip()
        if not s:
            return ""
        # Strip noisy CPU affinity lists like "(0,64,1,65,2,66,...)"
        s = re.sub(r"\(\d+(?:,\d+){5,}\)", "", s)
        s = re.sub(r"^\[START\s+[\d:]+\]\s*", "", s)
        s = re.sub(r"\s{2,}", " ", s).strip()
        return s[:160]

    @staticmethod
    def clean_command(job: dict[str, Any]) -> str:
        title = str(job.get("title") or "").strip()
        if title:
            return title[:180]
        raw = str(job.get("cmd") or "").strip()
        last = FlowReconciler.clean_progress(str(job.get("last") or ""))
        if not raw:
            return last or "flow job"

        # Unwrap single- or multi-line `bash -lc '...'` / `sh -c '...'` wrappers (even if truncated).
        stripped = re.sub(r"^\s*(?:/bin/)?(?:ba|z)?sh\s+-[a-zA-Z]*c\s+['\"]?", "", raw)
        stripped = re.sub(r"['\"]\s*$", "", stripped)

        stages = _STAGE_RE.findall(stripped)
        if stages:
            uniq = list(dict.fromkeys(stages))
            return f"ci/accept --stage {','.join(uniq)}"

        patch_m = _PATCH_RE.search(stripped)
        patch_name = patch_m.group(1) if patch_m else ""
        stage_sh_m = _STAGE_SH_RE.search(stripped)
        stage_sh = stage_sh_m.group(1) if stage_sh_m else ""
        banner_m = _BANNER_RE.search(stripped)
        banner = banner_m.group(1).strip() if banner_m else ""

        if stage_sh:
            core = f"CI 阶段 · {stage_sh}"
            return f"{patch_name} · {core}" if patch_name else core
        if banner:
            return f"{patch_name} · {banner[:120]}" if (patch_name and patch_name not in banner) else banner[:140]

        meaningful: list[str] = []
        for line in stripped.splitlines():
            ln = line.strip()
            if not ln or ln in {"'", '"', "fi", "done", "esac"} or ln.startswith("#"):
                continue
            if re.match(r"^[A-Z_][A-Z0-9_]*=", ln):
                continue
            if any(ln.startswith(p) for p in _BOILERPLATE_PREFIXES):
                continue
            if _B64_CHUNK_RE.search(ln) or "[base64 " in ln or "base64 -d" in ln:
                continue
            if "--version" in ln or "make-cuda-home" in ln or ln.startswith("git apply"):
                continue
            meaningful.append(ln)

        if meaningful:
            head = meaningful[0][:140]
            return f"{patch_name} · {head}" if patch_name else head
        if patch_name and last:
            return f"{patch_name} · {last[:110]}"
        if patch_name:
            return f"应用补丁 {patch_name}"
        if last:
            return last
        return stripped.splitlines()[0][:160] if stripped else "flow job"

    def reconcile(self) -> int:
        snapshot = self.snapshot()
        if not snapshot:
            return 0
        since = float(self.store.get_meta("reconcile_since", 0) or 0)
        imported = 0
        for job in list(snapshot.get("running") or []):
            imported += self._upsert(job, running=True)
        for job in list(snapshot.get("done") or []):
            if self.is_retired_ci_job(job):
                continue
            job_ts = float(job.get("end") or job.get("start") or 0)
            if since > 0 and job_ts > 0 and job_ts < since:
                continue
            imported += self._upsert(job, running=False)
        return imported

    def _upsert(self, job: dict[str, Any], running: bool) -> int:
        rid = self._run_id(job)
        existing = self.store.get_run(rid)
        status = self._status(job, running)
        raw_cmd = str(job.get("cmd") or job.get("last") or "flow job")
        clean_cmd = self.clean_command(job)
        machine = str(job.get("machine") or "unknown")
        project = str(job.get("project") or "")
        source_ref = f"flow:{machine}:{job.get('id', 'unknown')}"
        threads = int(job.get("threads") or _cpu_count(job.get("cpus")) or 0)
        peak_raw = job.get("peak") if job.get("peak") is not None else job.get("mem_peak")
        peak_bytes = int(peak_raw) if isinstance(peak_raw, (int, float)) and peak_raw > 0 else 0
        peak_gib = round(peak_bytes / (1024 ** 3), 2) if peak_bytes > 0 else None
        mem_quota_gib = _mem_gib(job.get("mem"))
        branch = str(job.get("branch") or "").strip() or self.resolve_branch(project, job.get("commit"))
        title = str(job.get("title") or "").strip()
        detail = {
            "source": "flow",
            "machine": machine,
            "slot": job.get("slot"),
            "threads": threads,
            "cpus": job.get("cpus"),
            "mem": job.get("mem"),
            "mem_quota_gib": mem_quota_gib,
            "mem_peak": peak_bytes or None,
            "mem_peak_gib": peak_gib,
            "gpu": job.get("gpu") or "",
            "commit": job.get("commit"),
            "branch": branch,
            "title": title,
            "flow_id": job.get("id"),
            "reason": job.get("reason"),
            "note": job.get("note"),
            "last": job.get("last"),
            "started_at": job.get("start"),
            "ended_at": job.get("end"),
            "secs": job.get("secs"),
            "clean_cmd": clean_cmd,
            "raw_cmd": raw_cmd,
        }
        flow_start = job.get("start") or now()
        flow_end = job.get("end")
        flow_updated = flow_end or (now() if running else flow_start)
        summary = {
            "headline": clean_cmd,
            "title": title or None,
            "machine": machine,
            "slot": job.get("slot"),
            "threads": threads,
            "cpus": job.get("cpus"),
            "mem": job.get("mem"),
            "mem_quota_gib": mem_quota_gib,
            "mem_peak_bytes": peak_bytes or None,
            "mem_peak_gib": peak_gib,
            "gpu": job.get("gpu") or "",
            "secs": job.get("secs"),
            "last": job.get("last"),
            "commit": (str(job.get("commit") or "")[:9] or None),
            "branch": branch or None,
        }
        if existing is None:
            revision_id = self.store.create_revision_set(
                source_ref,
                {"source": "flow", "machine": machine, "slot": job.get("slot"), "commit": job.get("commit")},
            )
            self.store.create_run(
                kind="flow-external",
                flow="flow-job",
                task=clean_cmd,
                source_ref=source_ref,
                revision_set_id=revision_id,
                cwd=project or "/",
                command=[clean_cmd],
                summary=summary,
                status=status,
                executor="flow",
                project=project,
                run_id=rid,
            )
            self.store.set_run_times(rid, created_at=flow_start, updated_at=flow_updated, ended_at=flow_end)
            attempt = self.store.create_attempt(rid, requested={"executor": "flow", "machine": machine}, machine=machine, slot=job.get("slot"))
            self.store.update_attempt(
                attempt["id"],
                status=status,
                started_at=job.get("start") or now(),
                ended_at=job.get("end"),
                actual_json={"cpus": job.get("cpus"), "mem": job.get("mem"), "code": job.get("code"), "reason": job.get("reason")},
            )
            step = self.store.create_step(
                rid,
                attempt_id=attempt["id"],
                name="flow job",
                step_type="flow_job",
                argv=[raw_cmd],
                display_cmd=clean_cmd,
                detail=detail,
                status=status,
            )
            self.store.update_step(step, started_at=job.get("start") or now(), ended_at=job.get("end"), exit_code=job.get("code"), detail_json=detail)
            return 1

        self.store.set_run_times(rid, created_at=flow_start, updated_at=flow_updated, ended_at=flow_end)
        attempts = self.store.list_attempts(rid)
        if attempts:
            attempt = attempts[-1]
            actual = {"cpus": job.get("cpus"), "mem": job.get("mem"), "code": job.get("code"), "reason": job.get("reason")}
            if attempt.get("status") != status or attempt.get("actual") != actual or attempt.get("ended_at") != flow_end:
                self.store.update_attempt(attempt["id"], status=status, ended_at=flow_end, actual_json=actual, reason=job.get("reason"))
        steps = self.store.list_steps(rid)
        if steps:
            step = steps[-1]
            if step.get("status") != status or step.get("detail") != detail or step.get("ended_at") != flow_end:
                self.store.update_step(
                    step["id"],
                    status=status,
                    ended_at=flow_end,
                    exit_code=job.get("code"),
                    display_cmd=clean_cmd,
                    detail_json=detail,
                )
        if existing.get("status") != status or existing.get("summary") != summary:
            self.store.update_run(rid, status=status, error=job.get("note") or job.get("reason"), summary=summary)
            self.store.set_run_times(rid, created_at=flow_start, updated_at=flow_updated, ended_at=flow_end)
            return 1
        return 0

    def _loop(self) -> None:
        try:
            self.reconcile()
        except Exception:
            pass
        while not self.stop_event.wait(self.interval):
            try:
                self.reconcile()
            except Exception:
                continue
