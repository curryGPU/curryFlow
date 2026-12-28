from __future__ import annotations

import json
import re
import subprocess
import time
from pathlib import Path
from typing import Any

from .runtime import LocalRunner, RevisionResolver
from .store import Store


class CIAdapter:
    """Project-facing adapter. Project ci/accept remains the source of stage semantics."""

    def __init__(self, store: Store):
        self.store = store
        self.resolver = RevisionResolver(store)

    @staticmethod
    def _query(cwd: str, *args: str) -> str:
        p = subprocess.run(["ci/accept", *args], cwd=cwd, capture_output=True, text=True, timeout=60)
        if p.returncode:
            raise RuntimeError((p.stderr or p.stdout).strip()[-1000:] or f"ci/accept exited {p.returncode}")
        return p.stdout

    def list_stages(self, cwd: str) -> list[dict[str, Any]]:
        option = "--stage"
        try:
            raw = self._query(cwd, "--list", "--json")
        except RuntimeError as exc:
            # Older projects such as rtlsim publish a text list and use --stages.
            if "--json" not in str(exc):
                raise
            raw = self._query(cwd, "--list")
            if "--stages" in self._query(cwd, "--help").split():
                option = "--stages"
        try:
            data = json.loads(raw)
        except json.JSONDecodeError:
            data = [{"name": line.split()[0], "why": line.partition(" ")[2].strip(),
                     "cmd": f"ci/accept {option} {line.split()[0]}", "stage_option": option}
                    for line in raw.splitlines() if line.strip()]
        if not isinstance(data, list) or not data:
            raise ValueError("ci/accept must declare at least one stage")
        seen = set()
        for item in data:
            name = item.get("name") if isinstance(item, dict) else None
            if not isinstance(name, str) or not re.fullmatch(r"[A-Za-z0-9_][A-Za-z0-9_.-]*", name) or name in seen:
                raise ValueError(f"invalid or duplicate stage: {name!r}")
            seen.add(name)
        return data

    def plan(self, cwd: str, changed: list[str] | None = None) -> list[dict[str, Any]]:
        stages = self.list_stages(cwd)
        if not changed:
            return stages
        raw = self._query(cwd, "--plan", *changed)
        names = set(re.split(r"[\s,]+", raw.strip())) if raw.strip() else set()
        unknown = names.difference(stage["name"] for stage in stages)
        if unknown:
            raise ValueError(f"undeclared stage in plan: {sorted(unknown)}")
        return [stage for stage in stages if stage["name"] in names]

    def run(self, *, cwd: str, source_ref: str, project: str, changed: list[str] | None = None,
            executor: str = "flow", selected: list[str] | None = None, wait: bool = True) -> dict[str, Any]:
        if not wait:
            raise ValueError("ci run requires waiting for stage verdicts")
        cwd = str(Path(cwd).resolve())
        stages = self.plan(cwd, changed)
        if selected:
            missing = set(selected).difference(stage["name"] for stage in stages)
            if missing:
                raise ValueError(f"requested stage outside plan: {sorted(missing)}")
            stages = [stage for stage in stages if stage["name"] in selected]
        revision_id, _ = self.resolver.resolve(source_ref, cwd)
        parent = self.store.create_run(kind="ci", flow="ci", task=f"{project} stages", source_ref=source_ref,
                                       revision_set_id=revision_id, cwd=cwd, command=["ci", project],
                                       executor=executor, project=project, status="running",
                                       config={"stages": [s["name"] for s in stages]})
        runner = LocalRunner(self.store)
        children = []
        skipped = []
        try:
            for stage in stages:
                name = stage["name"]
                path = "ci/accept" if executor == "flow" else str(Path(cwd) / "ci/accept")
                option = "--stages" if stage.get("stage_option") == "--stages" else "--stage"
                child = self.store.create_run(kind="ci-stage", flow="ci", task=name, source_ref=source_ref,
                                              revision_set_id=revision_id, cwd=cwd, command=[path, option, name],
                                              parent_run_id=parent, executor=executor, project=project, status="queued")
                children.append(child)
                runner.start(child)
                while (run := self.store.get_run(child)) and run["status"] in {"queued", "running"}:
                    time.sleep(0.05)
                if run and run["status"] == "skipped":
                    skipped.append(name)
                elif not run or run["status"] != "passed":
                    self.store.update_run(parent, status=run["status"] if run else "infra_failed",
                                          error=f"stage {name} failed", merge_summary={"skipped": skipped})
                    break
            else:
                self.store.update_run(parent, status="skipped" if skipped or not stages else "passed",
                                      merge_summary={"skipped": skipped, "empty_plan": not stages})
        except BaseException as exc:
            self.store.update_run(parent, status="infra_failed", error=str(exc))
            raise
        finally:
            runner.shutdown()
        return {"parent": self.store.get_run(parent), "children": children, "stages": stages}
