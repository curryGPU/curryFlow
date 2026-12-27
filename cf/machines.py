from __future__ import annotations

import json
import os
import subprocess
from pathlib import Path
from typing import Any


class MachineInventory:
    def __init__(self):
        self.paths = [
            Path(os.environ.get("CF_MACHINES_JSON", "")) if os.environ.get("CF_MACHINES_JSON") else None,
            Path.home() / "curryflow/machines/machines.json",
            Path.home() / "curryflow/machines/machines.json",
        ]

    def config(self) -> dict[str, Any]:
        for path in self.paths:
            if path and path.is_file():
                try:
                    return json.loads(path.read_text())
                except (OSError, ValueError):
                    continue
        return {}

    def list(self) -> list[dict[str, Any]]:
        config = self.config()
        result = []
        for name, data in (config.get("machines") or {}).items():
            result.append({"name": name, **data})
        return result

    def flow_ls(self) -> dict[str, Any]:
        flow = os.environ.get("CF_FLOW_BIN") or str(Path.home() / "curryflow/machines/flow")
        if not Path(flow).exists():
            return {"available": False, "machines": []}
        try:
            p = subprocess.run([flow, "ls", "--json"], capture_output=True, text=True, timeout=30)
            if p.returncode:
                return {"available": False, "error": (p.stderr or p.stdout)[-500:], "machines": []}
            return {"available": True, **json.loads(p.stdout)}
        except (OSError, subprocess.SubprocessError, ValueError) as exc:
            return {"available": False, "error": str(exc), "machines": []}
