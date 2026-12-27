from __future__ import annotations

import json
import os
import re
import subprocess
import threading
import time
from pathlib import Path
from typing import Any

from .reconcile import FlowReconciler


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


class MachineInventory:
    def __init__(self) -> None:
        self._lock = threading.RLock()
        self._cache: tuple[float, dict[str, Any]] | None = None
        self._refreshing = False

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

    def list(self) -> list[dict[str, Any]]:
        config = self.config()
        result = []
        for name, data in (config.get("machines") or {}).items():
            # Sanitize sensitive fields (env, ssh, proxy, host) before exposing over HTTP.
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

    def summary(self) -> dict[str, Any]:
        configured = self.list()
        runtime = self.flow_ls()
        running_jobs = list(runtime.get("running") or [])
        queue_jobs = list(runtime.get("queue") or [])
        alerts = list(runtime.get("alerts") or [])
        unreachable = set(runtime.get("unreachable") or [])

        by_machine: dict[str, list[dict[str, Any]]] = {}
        for job in running_jobs:
            mname = str(job.get("machine") or "")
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
                    "secs": job.get("secs") or 0,
                }
            )

        cards: list[dict[str, Any]] = []
        total_cpus = 0
        used_cpus = 0
        total_mem = 0.0
        used_mem = 0.0
        online_count = 0

        for m in configured:
            name = m["name"]
            pool = m["pool"]
            jobs = by_machine.get(name, [])
            m_used_cpus = sum(j["cpus"] for j in jobs)
            m_used_mem = round(sum(j["mem_gib"] for j in jobs), 2)
            m_total_cpus = pool["cpu_count"]
            m_total_mem = pool["mem_gib"]
            closed = m["closed"]
            is_unreach = name in unreachable

            if closed:
                state = "closed"
            elif is_unreach:
                state = "unreachable"
            elif m["caution"]:
                state = "caution"
            else:
                state = "online"

            if state in {"online", "caution"} and m_total_cpus > 0:
                online_count += 1
                total_cpus += m_total_cpus
                used_cpus += m_used_cpus
                total_mem += m_total_mem
                used_mem += m_used_mem

            jobs_by_slot = {j["slot"]: j for j in jobs if j["slot"]}
            slot_items = []
            for sname, sinfo in m["slots"].items():
                active = jobs_by_slot.get(sname)
                note = sinfo.get("note") or ""
                owner = sinfo.get("owner") or ""
                is_reserved = bool(owner) or note.startswith("专供")
                slot_items.append(
                    {
                        "name": sname,
                        "threads": sinfo.get("threads"),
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
                    "gpus": pool["gpus"],
                    "overbook": pool["overbook"],
                    "default_threads": pool["default_threads"],
                    "default_mem": pool["default_mem"],
                    "slots": slot_items,
                    "running_jobs": jobs,
                }
            )

        return {
            "available": bool(runtime.get("available")),
            "error": runtime.get("error"),
            "projects": self.projects(),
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
                "running_jobs": len(running_jobs),
                "queued_jobs": len(queue_jobs),
                "alerts": len(alerts),
            },
        }
