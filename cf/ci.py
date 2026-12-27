from __future__ import annotations

import json
import subprocess
from pathlib import Path
from typing import Any

from .runtime import LocalRunner, RevisionResolver
from .store import Store


class CIAdapter:
    """Project-facing adapter. Project ci/accept remains the source of stage semantics."""

    def __init__(self, store: Store):
        self.store = store
        self.resolver = RevisionResolver(store)

    def _accept(self, cwd: str) -> Path:
        path = Path(cwd) / "ci/accept"
        if not path.is_file():
            raise FileNotFoundError(f"{path} does not exist")
        return path

    def list_stages(self, cwd: str) -> list[dict[str, Any]]:
        accept = self._accept(cwd)
        p = subprocess.run([str(accept), "--list", "--json"], cwd=cwd, capture_output=True, text=True, timeout=60)
        if p.returncode:
            raise RuntimeError((p.stderr or p.stdout).strip()[-1000:])
        try:
            data = json.loads(p.stdout)
        except json.JSONDecodeError:
            data = [{"name": line.strip(), "cmd": f"ci/accept --stage {line.strip()}"} for line in p.stdout.splitlines() if line.strip()]
        if not isinstance(data, list):
            raise ValueError("ci/accept --list --json must return an array")
        return [dict(x) for x in data]

    def plan(self, cwd: str, changed: list[str] | None = None) -> list[dict[str, Any]]:
        stages = self.list_stages(cwd)
        if not changed:
            return stages
        accept = self._accept(cwd)
        p = subprocess.run([str(accept), "--plan", *changed], cwd=cwd, capture_output=True, text=True, timeout=60)
        if p.returncode:
            raise RuntimeError((p.stderr or p.stdout).strip()[-1000:])
        names = {line.strip() for line in p.stdout.splitlines() if line.strip()}
        return [stage for stage in stages if stage.get("name") in names]

    def run(self, *, cwd: str, source_ref: str, project: str, changed: list[str] | None = None,
            executor: str = "flow", selected: list[str] | None = None, wait: bool = True) -> dict[str, Any]:
        cwd = str(Path(cwd).resolve())
        stages = self.plan(cwd, changed)
        if selected:
            selected_set = set(selected)
            stages = [stage for stage in stages if stage.get("name") in selected_set]
        revision_id, _ = self.resolver.resolve(source_ref, cwd)
        parent = self.store.create_run(kind="ci", flow="ci", task=f"{project} stages", source_ref=source_ref,
                                       revision_set_id=revision_id, cwd=cwd, command=["ci", project], executor=executor, project=project, status="running")
        runner = LocalRunner(self.store)
        children = []
        try:
            for stage in stages:
                name = str(stage["name"])
                stage_command = ["ci/accept", "--stage", name] if executor == "flow" else [str(self._accept(cwd)), "--stage", name]
                child = self.store.create_run(kind="ci-stage", flow="ci", task=name, source_ref=source_ref,
                                              revision_set_id=revision_id, cwd=cwd, command=stage_command,
                                              parent_run_id=parent, executor=executor, project=project, status="queued")
                children.append(child)
                runner.start(child)
                if wait:
                    while (run := self.store.get_run(child)) and run["status"] in {"queued", "running"}:
                        import time
                        time.sleep(0.25)
                    if not run or run["status"] != "passed":
                        self.store.update_run(parent, status="code_failed", error=f"stage {name} failed")
                        return {"parent": self.store.get_run(parent), "children": children, "stages": stages}
            self.store.update_run(parent, status="passed")
            return {"parent": self.store.get_run(parent), "children": children, "stages": stages}
        finally:
            runner.shutdown()
