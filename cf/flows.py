from __future__ import annotations

import asyncio
import importlib.util
import inspect
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable

from .store import Store


@dataclass(frozen=True)
class FlowSpec:
    name: str
    description: str
    function: Callable[..., Any] | None = None
    source: str = "builtin"
    kind: str = "flow"


@dataclass
class FlowContext:
    run_id: str
    store: Store
    state: dict[str, Any] = field(default_factory=dict)

    def save(self, **changes: Any) -> None:
        self.state.update(changes)
        self.store.append_event("flow_state", run_id=self.run_id, data={"state": self.state})


def flow(name: str, description: str = ""):
    def decorator(function: Callable[..., Any]) -> Callable[..., Any]:
        setattr(function, "__cf_flow__", FlowSpec(name=name, description=description or (inspect.getdoc(function) or ""), function=function))
        return function
    return decorator


class FlowRegistry:
    def __init__(self, roots: list[Path] | None = None):
        self.roots = roots or [Path.cwd() / ".cf/flows", Path.home() / ".config/curryflow/flows"]

    def list(self) -> list[FlowSpec]:
        specs = [
            FlowSpec("flow-job", "在机器池容器/槽位运行干净的编译或验收命令", source="builtin", kind="flow-job"),
            FlowSpec("rlcr", "固定计划长任务：单一 Builder 持续推进 + 每轮全新只读 Reviewer", source="builtin", kind="rlcr"),
            FlowSpec("relay", "多模型接力开发：每轮全新会话、仓库外 TASK.md、自动验收与存档回滚", source="builtin", kind="relay"),
            FlowSpec("research", "并行生成候选，串行测量并用留出集复核", source="builtin", kind="research"),
            FlowSpec("shell", "在本机运行受控命令并留档日志", source="builtin", kind="manual"),
            FlowSpec("ci", "按项目 ci/accept --plan 分阶段执行验收", source="builtin", kind="ci"),
        ]
        for root in self.roots:
            if not root.is_dir():
                continue
            for path in sorted(root.glob("*.py")):
                module_name = f"cf_user_flow_{path.stem}_{abs(hash(path))}"
                spec = importlib.util.spec_from_file_location(module_name, path)
                if not spec or not spec.loader:
                    continue
                module = importlib.util.module_from_spec(spec)
                try:
                    spec.loader.exec_module(module)
                except Exception:
                    continue
                for value in vars(module).values():
                    flow_spec = getattr(value, "__cf_flow__", None)
                    if isinstance(flow_spec, FlowSpec):
                        specs.append(FlowSpec(flow_spec.name, flow_spec.description, flow_spec.function, str(path), flow_spec.kind))
        return specs

    def get(self, name: str) -> FlowSpec | None:
        return next((spec for spec in self.list() if spec.name == name), None)


async def invoke(spec: FlowSpec, *, task: str, ctx: FlowContext, params: dict[str, Any] | None = None) -> Any:
    if spec.function is None:
        ctx.save(task=task, params=params or {}, note="builtin flow is represented by a control-plane run")
        return {"status": "recorded", "flow": spec.name}
    result = spec.function(task=task, ctx=ctx, params=params or {})
    if inspect.isawaitable(result):
        return await result
    return result


def invoke_sync(spec: FlowSpec, *, task: str, ctx: FlowContext, params: dict[str, Any] | None = None) -> Any:
    return asyncio.run(invoke(spec, task=task, ctx=ctx, params=params))
