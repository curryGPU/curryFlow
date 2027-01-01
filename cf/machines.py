from __future__ import annotations

import datetime
import json
import os
import re
import shlex
import socket
import subprocess
import threading
import time
from pathlib import Path
from typing import Any

from .reconcile import FlowReconciler


def ssh_base(host: str) -> list[str]:
    return ["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=15", host]


def remote_cd_expr(cwd: str) -> str:
    raw = str(cwd or ".").strip() or "."
    if raw == "~":
        return '"$HOME"'
    if raw.startswith("~/"):
        return '"$HOME"/' + shlex.quote(raw[2:])
    return shlex.quote(raw)


def is_local_host(host: str | None, local_machine: str | None = None) -> bool:
    h = str(host or "").strip()
    if not h or h.lower() in {"local", "localhost", "127.0.0.1"}:
        return True
    raw_host = socket.gethostname()
    short_host = raw_host.split(".", 1)[0]
    if h.lower() in {raw_host.lower(), short_host.lower()}:
        return True
    lm = local_machine or detect_local_machine()
    return h.lower() == lm.lower()


def detect_local_machine(config: dict[str, Any] | None = None, beats_by_name: dict[str, dict[str, Any]] | None = None) -> str:
    """Resolve the pool machine name for the host running this daemon."""
    env_name = (os.environ.get("CF_MACHINE_NAME") or os.environ.get("CF_LOCAL_MACHINE") or "").strip()
    if env_name:
        return env_name
    cfg_file = Path.home() / ".config/curryflow/machine"
    if cfg_file.is_file():
        try:
            text = cfg_file.read_text(encoding="utf-8").strip()
            if text:
                return text
        except OSError:
            pass
    raw_host = socket.gethostname()
    short_host = raw_host.split(".", 1)[0]
    if beats_by_name:
        for mname, beat in beats_by_name.items():
            bhost = str(beat.get("host") or "").strip()
            if bhost and (bhost == raw_host or bhost.split(".", 1)[0].lower() == short_host.lower()):
                return mname
    if config:
        machines = config.get("machines") or {}
        for mname in machines:
            if mname.lower() == short_host.lower():
                return mname
        # Fallback: match macOS native machines if only one non-caution/non-closed native machine exists
        if os.uname().sysname == "Darwin":
            natives = [
                mname for mname, mdata in machines.items()
                if isinstance(mdata, dict) and mdata.get("runtime") == "native" and not mdata.get("closed")
            ]
            if len(natives) == 1:
                return natives[0]
            clean_natives = [m for m in natives if not (machines.get(m) or {}).get("caution")]
            if len(clean_natives) == 1:
                return clean_natives[0]
    return short_host


def parse_cpu_count(spec: Any) -> int:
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


def parse_mem_gib(spec: Any) -> float:
    if isinstance(spec, (int, float)):
        return float(spec)
    if not spec:
        return 0.0
    m = re.fullmatch(r"\s*([\d.]+)\s*([KMGT])i?B?\s*", str(spec), re.IGNORECASE)
    if not m:
        return 0.0
    val = float(m.group(1))
    unit = m.group(2).upper()
    factor = {"K": 1 / (1024 * 1024), "M": 1 / 1024, "G": 1.0, "T": 1024.0}[unit]
    return round(val * factor, 2)


def _parse_iso_age(ts_str: str | None) -> int | None:
    if not ts_str:
        return None
    try:
        # Handle "+0800" timezone format on Python 3.9
        norm = re.sub(r"([+-]\d{2})(\d{2})$", r"\1:\2", str(ts_str).strip())
        dt = datetime.datetime.fromisoformat(norm)
        return max(0, int(time.time() - dt.timestamp()))
    except (ValueError, TypeError):
        return None


def _short_gpu_name(name: str) -> str:
    s = re.sub(r"^NVIDIA\s+(?:GeForce\s+)?", "", str(name or "").strip())
    return s or "GPU"


class MachineInventory:
    def __init__(self) -> None:
        self._lock = threading.RLock()
        self._cache: tuple[float, dict[str, Any]] | None = None
        self._refreshing = False
        self._beat_cache: tuple[float, dict[str, Any]] | None = None
        self._beat_refreshing = False

    def _paths(self) -> list[Path]:
        paths: list[Path] = []
        if os.environ.get("CF_MACHINES_JSON"):
            paths.append(Path(os.environ["CF_MACHINES_JSON"]))
        paths.append(Path.home() / "curryflow/machines/machines.json")
        return paths

    def config(self) -> dict[str, Any]:
        for path in self._paths():
            if path.is_file():
                try:
                    return json.loads(path.read_text())
                except (OSError, ValueError):
                    continue
        return {}

    def projects(self) -> list[str]:
        return sorted((self.config().get("projects") or {}).keys())

    def project_homes(self, local_name: str | None = None) -> dict[str, dict[str, str]]:
        cfg = self.config()
        local = local_name or detect_local_machine(cfg)
        out: dict[str, dict[str, str]] = {}
        for proj, pinfo in (cfg.get("projects") or {}).items():
            if not isinstance(pinfo, dict):
                continue
            home = pinfo.get("home")
            if isinstance(home, dict):
                cleaned = {str(k): str(v) for k, v in home.items() if isinstance(v, str) and v.strip()}
                if cleaned:
                    out[proj] = cleaned
            elif isinstance(home, str) and home.strip():
                out[proj] = {local: home.strip()}
        return out

    def list(self) -> list[dict[str, Any]]:
        config = self.config()
        result = []
        for name, data in (config.get("machines") or {}).items():
            pool = data.get("pool") or {}
            result.append(
                {
                    "name": name,
                    "about": data.get("about") or "",
                    "runtime": data.get("runtime") or ("page" if data.get("page") else "colab" if data.get("colab") else "other"),
                    "auto": bool(data.get("auto")),
                    "shared": bool(data.get("shared")),
                    "closed": data.get("closed") or False,
                    "caution": data.get("caution") or False,
                    "ephemeral": bool(data.get("ephemeral")),
                    "pool": {
                        "cpus": pool.get("cpus"),
                        "cpu_count": parse_cpu_count(pool.get("cpus")),
                        "mem": pool.get("mem"),
                        "mem_gib": parse_mem_gib(pool.get("mem")),
                        "gpus": pool.get("gpus") or [],
                        "jobs": pool.get("jobs"),
                        "overbook": pool.get("overbook"),
                        "default_threads": pool.get("default_threads"),
                        "default_mem": pool.get("default_mem"),
                    },
                    "slots": {
                        sname: {
                            "threads": sdata.get("threads"),
                            "mem": sdata.get("mem"),
                            "gpu": sdata.get("gpu") or sdata.get("gpus"),
                            "note": sdata.get("note") or "",
                            "owner": sdata.get("owner") or "",
                        }
                        for sname, sdata in (data.get("slots") or {}).items()
                        if isinstance(sdata, dict)
                    },
                }
            )
        return result

    def _fetch_flow_ls(self) -> dict[str, Any]:
        flow = os.environ.get("CF_FLOW_BIN") or str(Path.home() / "curryflow/machines/flow")
        if not Path(flow).exists():
            return {"available": False, "running": [], "done": [], "queue": [], "alerts": [], "unreachable": []}
        try:
            p = subprocess.run([flow, "ls", "--json"], capture_output=True, text=True, timeout=30)
            if p.returncode:
                return {"available": False, "error": (p.stderr or p.stdout)[-500:], "running": [], "queue": [], "alerts": [], "unreachable": []}
            return {"available": True, **json.loads(p.stdout)}
        except (OSError, subprocess.SubprocessError, ValueError) as exc:
            return {"available": False, "error": str(exc), "running": [], "queue": [], "alerts": [], "unreachable": []}

    def _bg_refresh(self) -> None:
        try:
            data = self._fetch_flow_ls()
            with self._lock:
                self._cache = (time.time(), data)
        finally:
            with self._lock:
                self._refreshing = False

    def flow_ls(self, *, ttl: float = 15.0) -> dict[str, Any]:
        now_ts = time.time()
        with self._lock:
            cached = self._cache
            if cached is not None:
                if now_ts - cached[0] >= ttl and not self._refreshing:
                    self._refreshing = True
                    threading.Thread(target=self._bg_refresh, name="cf-flow-ls", daemon=True).start()
                return cached[1]
        data = self._fetch_flow_ls()
        with self._lock:
            self._cache = (time.time(), data)
        return data

    def _fetch_beat_status(self) -> dict[str, Any]:
        local_path = os.environ.get("CF_STATUS_JSON")
        if local_path:
            p = Path(local_path)
            if p.is_file():
                try:
                    return json.loads(p.read_text(encoding="utf-8"))
                except (OSError, ValueError):
                    return {}
            return {}
        page_host = str(self.config().get("page") or "").strip()
        if not page_host:
            return {}
        status_path = os.environ.get("CF_REMOTE_STATUS_PATH", "/var/www/plan/curryplan/machines/status.json")
        try:
            p = subprocess.run(
                ["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=8", page_host, f"cat {status_path}"],
                capture_output=True,
                text=True,
                timeout=15,
            )
            if p.returncode == 0 and p.stdout.strip():
                return json.loads(p.stdout)
        except (OSError, subprocess.SubprocessError, ValueError):
            pass
        return {}

    def _bg_beat_refresh(self) -> None:
        try:
            data = self._fetch_beat_status()
            if data:
                with self._lock:
                    self._beat_cache = (time.time(), data)
        finally:
            with self._lock:
                self._beat_refreshing = False

    def beat_status(self, *, ttl: float = 20.0) -> dict[str, Any]:
        now_ts = time.time()
        with self._lock:
            cached = self._beat_cache
            if cached is not None:
                if now_ts - cached[0] >= ttl and not self._beat_refreshing:
                    self._beat_refreshing = True
                    threading.Thread(target=self._bg_beat_refresh, name="cf-beat-status", daemon=True).start()
                return cached[1]
        data = self._fetch_beat_status()
        with self._lock:
            self._beat_cache = (time.time(), data)
        return data

    def summary(self) -> dict[str, Any]:
        configured = self.list()
        runtime = self.flow_ls()
        beat_doc = self.beat_status()
        beats_by_name: dict[str, dict[str, Any]] = {}
        for entry in list(beat_doc.get("machines") or []):
            if isinstance(entry, dict) and entry.get("name") and isinstance(entry.get("beat"), dict):
                beats_by_name[str(entry["name"])] = entry["beat"]

        running_jobs = list(runtime.get("running") or [])
        queue_jobs = list(runtime.get("queue") or [])
        alerts = list(runtime.get("alerts") or [])
        unreachable = set(runtime.get("unreachable") or [])

        now_ts = time.time()
        by_machine: dict[str, list[dict[str, Any]]] = {}
        for job in running_jobs:
            mname = str(job.get("machine") or "")
            start_ts = job.get("start")
            elapsed = job.get("secs")
            if not elapsed and isinstance(start_ts, (int, float)) and start_ts > 0:
                elapsed = max(0, int(now_ts - float(start_ts)))
            by_machine.setdefault(mname, []).append(
                {
                    "id": job.get("id"),
                    "run_id": f"FLOW-{mname}-{job.get('id')}",
                    "project": job.get("project") or "",
                    "slot": job.get("slot") or "",
                    "cpus": parse_cpu_count(job.get("cpus")),
                    "mem": job.get("mem") or "",
                    "mem_gib": parse_mem_gib(job.get("mem")),
                    "cmd": FlowReconciler.clean_command(job),
                    "last": job.get("last") or "",
                    "start": start_ts or 0,
                    "secs": int(elapsed or 0),
                }
            )

        cards: list[dict[str, Any]] = []
        total_cpus = 0
        used_cpus = 0
        total_mem = 0.0
        used_mem = 0.0
        host_total_cpus = 0
        host_busy_cpus = 0.0
        host_mem_total = 0.0
        host_mem_used = 0.0
        online_count = 0

        for m in configured:
            name = m["name"]
            pool = m["pool"]
            jobs = by_machine.get(name, [])
            beat = beats_by_name.get(name) or {}

            m_used_cpus = sum(j["cpus"] for j in jobs)
            m_used_mem = round(sum(j["mem_gib"] for j in jobs), 2)
            m_total_cpus = pool["cpu_count"]
            m_total_mem = pool["mem_gib"]
            closed = m["closed"]
            is_unreach = name in unreachable

            beat_age = _parse_iso_age(beat.get("at"))
            stale = beat_age is not None and beat_age > 300

            b_threads = int(beat.get("threads") or 0)
            b_busy = round(float(beat.get("busy") or 0.0), 1) if beat else None
            b_load = round(float(beat.get("load") or 0.0), 2) if beat and beat.get("load") is not None else None
            b_mem = beat.get("mem") or {}
            b_mem_total_b = float(b_mem.get("total") or 0)
            b_mem_avail_b = float(b_mem.get("avail") or 0)
            b_mem_total_gib = round(b_mem_total_b / (1024 ** 3), 1) if b_mem_total_b > 0 else 0.0
            b_mem_used_gib = round(max(0.0, b_mem_total_b - b_mem_avail_b) / (1024 ** 3), 1) if b_mem_total_b > 0 else 0.0

            gpu_stats = []
            for g in list(beat.get("gpus") or []):
                if not isinstance(g, dict):
                    continue
                mt = float(g.get("mem_total") or 0)
                mu = float(g.get("mem_used") or 0)
                gpu_stats.append(
                    {
                        "index": g.get("index", 0),
                        "name": _short_gpu_name(str(g.get("name") or "")),
                        "util": int(g.get("util") or 0),
                        "mem_used_gib": round(mu / (1024 ** 3), 1) if mt > 0 else 0.0,
                        "mem_total_gib": round(mt / (1024 ** 3), 1) if mt > 0 else 0.0,
                    }
                )

            disk_stats = []
            for d in list(beat.get("disks") or []):
                if not isinstance(d, dict):
                    continue
                dt = float(d.get("total") or 0)
                df = float(d.get("free") or 0)
                if dt <= 0:
                    continue
                disk_stats.append(
                    {
                        "mount": d.get("mount") or "/",
                        "used_pct": round(max(0.0, (dt - df) / dt * 100.0), 1),
                        "free_gib": round(df / (1024 ** 3), 1),
                        "total_gib": round(dt / (1024 ** 3), 1),
                    }
                )

            beat_alerts = list(beat.get("alerts") or [])
            for al in beat_alerts:
                alerts.append(f"{name}: {al}" if isinstance(al, str) else f"{name}: {al}")

            if closed:
                state = "closed"
            elif is_unreach or stale:
                state = "unreachable"
            elif m["caution"]:
                state = "caution"
            else:
                state = "online"

            if state in {"online", "caution"} and (m_total_cpus > 0 or b_threads > 0):
                if m_total_cpus > 0:
                    online_count += 1
                    total_cpus += m_total_cpus
                    used_cpus += m_used_cpus
                    total_mem += m_total_mem
                    used_mem += m_used_mem
                if b_threads > 0 and m_total_cpus > 0:
                    host_total_cpus += b_threads
                    host_busy_cpus += float(b_busy or 0.0)
                if b_mem_total_gib > 0 and m_total_cpus > 0:
                    host_mem_total += b_mem_total_gib
                    host_mem_used += b_mem_used_gib

            beat_slots = {str(s.get("name")): s for s in list(beat.get("slots") or []) if isinstance(s, dict) and s.get("name")}
            jobs_by_slot = {j["slot"]: j for j in jobs if j["slot"]}
            slot_items = []
            for sname, sinfo in m["slots"].items():
                active = jobs_by_slot.get(sname)
                bs = beat_slots.get(sname) or {}
                note = sinfo.get("note") or bs.get("note") or ""
                owner = sinfo.get("owner") or ""
                is_reserved = bool(owner) or note.startswith("专供")
                s_busy = round(float(bs.get("busy") or 0.0), 1) if bs else 0.0
                slot_items.append(
                    {
                        "name": sname,
                        "threads": sinfo.get("threads"),
                        "busy": s_busy,
                        "mem": sinfo.get("mem"),
                        "gpu": sinfo.get("gpu"),
                        "note": note,
                        "owner": owner,
                        "reserved": is_reserved,
                        "state": "busy" if active else ("closed" if closed else ("reserved" if is_reserved else "idle")),
                        "job": active,
                    }
                )

            cards.append(
                {
                    "name": name,
                    "about": m["about"],
                    "runtime": m["runtime"],
                    "state": state,
                    "closed_reason": closed if isinstance(closed, str) else "",
                    "caution_reason": m["caution"] if isinstance(m["caution"], str) else "",
                    "auto": m["auto"],
                    "shared": m["shared"],
                    "ephemeral": m["ephemeral"],
                    "total_cpus": m_total_cpus,
                    "used_cpus": m_used_cpus,
                    "total_mem_gib": m_total_mem,
                    "used_mem_gib": m_used_mem,
                    "has_beat": bool(beat),
                    "beat_at": beat.get("at"),
                    "beat_age_sec": beat_age,
                    "stale": stale,
                    "host_cpus": b_threads,
                    "host_busy_cpus": b_busy,
                    "host_load": b_load,
                    "host_mem_total_gib": b_mem_total_gib,
                    "host_mem_used_gib": b_mem_used_gib,
                    "swap_rate": round(float(beat.get("swap_rate") or 0.0), 2) if beat else 0.0,
                    "gpus": pool["gpus"],
                    "gpu_stats": gpu_stats,
                    "disks": disk_stats,
                    "beat_alerts": beat_alerts,
                    "overbook": pool["overbook"],
                    "default_threads": pool["default_threads"],
                    "default_mem": pool["default_mem"],
                    "slots": slot_items,
                    "running_jobs": jobs,
                }
            )

        local_machine = detect_local_machine(self.config(), beats_by_name)
        return {
            "available": bool(runtime.get("available")) or bool(beats_by_name),
            "telemetry_available": bool(beats_by_name),
            "telemetry_at": beat_doc.get("at"),
            "error": runtime.get("error"),
            "local_machine": local_machine,
            "projects": self.projects(),
            "project_homes": self.project_homes(local_machine),
            "machines": cards,
            "alerts": alerts,
            "queue": queue_jobs,
            "unreachable": sorted(unreachable),
            "totals": {
                "online": online_count,
                "total": len(cards),
                "total_cpus": total_cpus,
                "used_cpus": used_cpus,
                "total_mem_gib": round(total_mem, 1),
                "used_mem_gib": round(used_mem, 1),
                "host_total_cpus": host_total_cpus,
                "host_busy_cpus": round(host_busy_cpus, 1),
                "host_mem_total_gib": round(host_mem_total, 1),
                "host_mem_used_gib": round(host_mem_used, 1),
                "running_jobs": len(running_jobs),
                "queued_jobs": len(queue_jobs),
                "alerts": len(alerts),
            },
        }
