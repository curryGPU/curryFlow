from __future__ import annotations

import json
import os
import re
import shlex
import shutil
import signal
import subprocess
import threading
import time
from pathlib import Path
from typing import Any

from .machines import detect_local_machine, is_local_host, remote_cd_expr, ssh_base
from .store import Store, now


FORBIDDEN_REPO_NAMES = {
    "TASK.md",
    "task.md",
    "plan.md",
    "PLAN.md",
    "plan.orig.md",
    "tracker.md",
    "TRACKER.md",
    ".relay",
    ".rlcr",
}

RELAY_SPEC_TEMPLATE = """# 任务定义（存放在控制面仓库外，不会进入 Git）

## 目标
用一两句话描述完成后应该达到的效果或指标。

## 验收与判据
描述如何验证改动有效（例如测试通过 + 关键性能/指标变化）。

## 硬约束
- 不允许修改的模块或边界
- 必须遵守的仓库规范（AGENTS.md）
"""

RLCR_SPEC_TEMPLATE = """# 计划定义（存放在控制面仓库外，不会进入 Git）

## 目标
用一两句话说明本次交付的最终形态。

## 验收标准
- AC-1：<标准描述>。判据：<命令或可测指标>
- AC-2：<标准描述>。判据：<命令或可测指标>
- AC-3：<标准描述>。判据：<命令或可测指标>

## 约束
- 遵守项目 AGENTS.md 与目录规范

## 不做什么
- 明确排除本次范围外的工作

## 里程碑草图
1. 核心骨架与数据模型
2. 完整实现与边界处理
3. 测试与验收
"""

RLCR_TRACKER_TEMPLATE = """# Tracker

## 验收标准状态
| AC | 状态（未开始 / 部分 / 达成） | 证据 |
|----|------|------|

## 任务
| 任务 | 对应 AC | 状态（进行中 / 完成 / 推迟） | 说明 |
|------|---------|------|------|

## 推迟的事

## 计划变更记录
| 轮次 | 变了什么 | 为什么 | 对 AC 的影响 |
|------|----------|--------|--------------|

## 发现的问题
### 阻塞主线的
### 排队的（不许占用当前轮）
"""


def templates_payload() -> dict[str, str]:
    return {
        "relay": RELAY_SPEC_TEMPLATE,
        "rlcr": RLCR_SPEC_TEMPLATE,
        "tracker": RLCR_TRACKER_TEMPLATE,
    }


class RunWorkspace:
    """Out-of-tree workspace for a run's spec, tracker, steers, and round artifacts."""

    def __init__(self, root: Path, run_id: str):
        self.dir = root / "runs" / run_id
        self.dir.mkdir(parents=True, exist_ok=True)
        self.spec_path = self.dir / "spec.md"
        self.spec_orig_path = self.dir / "spec.orig.md"
        self.history_dir = self.dir / "spec.history"
        self.tracker_path = self.dir / "tracker.md"
        self.steer_path = self.dir / "steer.jsonl"
        self.rounds_dir = self.dir / "rounds"
        self.quarantine_dir = self.dir / "quarantine"
        self.log_path = self.dir / "stdout.log"

    def init_spec(self, content: str, *, tracker: str | None = None) -> None:
        text = content.strip() + "\n" if content.strip() else ""
        self.spec_path.write_text(text, encoding="utf-8")
        if not self.spec_orig_path.exists():
            self.spec_orig_path.write_text(text, encoding="utf-8")
        if tracker is not None and not self.tracker_path.exists():
            self.tracker_path.write_text(tracker.strip() + "\n", encoding="utf-8")

    def read_spec(self) -> str:
        return self.spec_path.read_text(encoding="utf-8", errors="replace") if self.spec_path.is_file() else ""

    def read_spec_orig(self) -> str:
        return self.spec_orig_path.read_text(encoding="utf-8", errors="replace") if self.spec_orig_path.is_file() else ""

    def update_spec(self, content: str, actor: str = "web") -> dict[str, Any]:
        prev = self.read_spec()
        if prev:
            self.history_dir.mkdir(parents=True, exist_ok=True)
            stamp = time.strftime("%Y%m%d-%H%M%S", time.gmtime())
            (self.history_dir / f"{stamp}-{actor}.md").write_text(prev, encoding="utf-8")
        text = content.strip() + "\n" if content.strip() else ""
        self.spec_path.write_text(text, encoding="utf-8")
        return {"path": str(self.spec_path), "bytes": len(text.encode("utf-8")), "updated_at": now()}

    def read_tracker(self) -> str:
        return self.tracker_path.read_text(encoding="utf-8", errors="replace") if self.tracker_path.is_file() else ""

    def write_tracker(self, content: str) -> None:
        self.tracker_path.write_text(content.strip() + "\n", encoding="utf-8")

    def append_steer(self, message: str, actor: str = "web") -> dict[str, Any]:
        entry = {"at": now(), "actor": actor, "message": message.strip(), "consumed": False}
        with self.steer_path.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(entry, ensure_ascii=False) + "\n")
        return entry

    def list_steers(self) -> list[dict[str, Any]]:
        if not self.steer_path.is_file():
            return []
        items = []
        for line in self.steer_path.read_text(encoding="utf-8", errors="replace").splitlines():
            line = line.strip()
            if not line:
                continue
            try:
                items.append(json.loads(line))
            except ValueError:
                continue
        return items

    def consume_pending_steers(self) -> list[str]:
        items = self.list_steers()
        pending = [x["message"] for x in items if not x.get("consumed") and x.get("message")]
        if pending:
            for x in items:
                x["consumed"] = True
            with self.steer_path.open("w", encoding="utf-8") as fh:
                for x in items:
                    fh.write(json.dumps(x, ensure_ascii=False) + "\n")
        return pending

    def round_dir(self, round_no: int) -> Path:
        d = self.rounds_dir / f"round-{round_no:02d}"
        d.mkdir(parents=True, exist_ok=True)
        return d

    def append_log(self, line: str) -> None:
        with self.log_path.open("a", encoding="utf-8") as fh:
            fh.write(line if line.endswith("\n") else line + "\n")

    def read_artifact(self, rel_path: str, max_bytes: int = 400_000) -> str | None:
        base = self.dir.resolve()
        target = (base / rel_path).resolve()
        try:
            target.relative_to(base)
        except ValueError:
            return None
        if not target.is_file():
            return None
        raw = target.read_bytes()
        if len(raw) > max_bytes:
            return raw[-max_bytes:].decode("utf-8", errors="replace")
        return raw.decode("utf-8", errors="replace")

    def list_files(self) -> list[str]:
        if not self.dir.is_dir():
            return []
        return sorted(str(p.relative_to(self.dir)) for p in self.dir.rglob("*") if p.is_file())


def _git(cwd: str, *args: str, host: str | None = None, timeout: int = 30) -> subprocess.CompletedProcess[str]:
    if host and not is_local_host(host):
        remote_cmd = f"cd {remote_cd_expr(cwd)} && git " + " ".join(shlex.quote(a) for a in args)
        return subprocess.run([*ssh_base(host), remote_cmd], capture_output=True, text=True, timeout=timeout)
    return subprocess.run(["git", "-C", cwd, *args], capture_output=True, text=True, timeout=timeout)


def _resolve_remote_abs_cwd(host: str, cwd: str) -> str:
    try:
        p = subprocess.run([*ssh_base(host), f"cd {remote_cd_expr(cwd)} && pwd"], capture_output=True, text=True, timeout=15)
        if p.returncode == 0 and p.stdout.strip():
            return p.stdout.strip().splitlines()[-1]
    except (OSError, subprocess.SubprocessError):
        pass
    return cwd


def sanitize_git_worktree(cwd: str, quarantine_dir: Path, *, host: str | None = None) -> list[str]:
    """Ensure no untracked TASK.md/plan.md/tracker.md/.relay/.rlcr leaks into git commits."""
    p = _git(cwd, "status", "--porcelain", "-uall", host=host)
    if p.returncode != 0:
        return []
    removed: list[str] = []
    remote = bool(host and not is_local_host(host))
    root = None if remote else Path(cwd).resolve()
    for line in p.stdout.splitlines():
        if not line.startswith("?? "):
            continue
        rel = line[3:].strip().strip('"')
        parts = Path(rel).parts
        if not parts:
            continue
        if parts[0] in FORBIDDEN_REPO_NAMES or Path(rel).name in FORBIDDEN_REPO_NAMES:
            if remote and host:
                safe = f"{int(time.time())}-{rel.replace('/', '_')}"
                mv_cmd = (
                    f"cd {remote_cd_expr(cwd)} && mkdir -p /tmp/cf-quarantine && "
                    f"mv -- {shlex.quote(rel)} {shlex.quote('/tmp/cf-quarantine/' + safe)}"
                )
                try:
                    mp = subprocess.run([*ssh_base(host), mv_cmd], capture_output=True, text=True, timeout=15)
                    if mp.returncode == 0:
                        removed.append(rel)
                except (OSError, subprocess.SubprocessError):
                    pass
            elif root is not None:
                src = root / rel
                if src.exists():
                    quarantine_dir.mkdir(parents=True, exist_ok=True)
                    dst = quarantine_dir / f"{int(time.time())}-{rel.replace('/', '_')}"
                    try:
                        shutil.move(str(src), str(dst))
                        removed.append(rel)
                    except OSError:
                        pass
    return removed


def render_facts_table(rounds: list[dict[str, Any]]) -> str:
    header = "| 轮次 | Agent | 提交 | 改动与验收结果 | 结论 | 超时 |\n|------|-------|------|----------------|------|------|"
    if not rounds:
        return header + "\n| - | - | - | 尚无历史轮次 | - | - |"
    lines = [header]
    for r in rounds:
        sha = (r.get("commit_sha") or "-")[:9]
        if r.get("archive_branch"):
            sha = f"{sha} (存档:{r['archive_branch']})"
        summary = (r.get("summary") or "-").replace("\n", " ").replace("|", "/")[:140]
        verdict = r.get("verdict") or r.get("status") or "-"
        to = "是" if r.get("timed_out") else "否"
        lines.append(f"| {r['round_no']} | {r.get('agent', '-')} | {sha} | {summary} | {verdict} | {to} |")
    return "\n".join(lines)


def build_relay_prompt(
    *,
    round_no: int,
    cwd: str,
    branch: str,
    minutes: int,
    spec_text: str,
    rounds: list[dict[str, Any]],
    steers: list[str],
) -> str:
    steer_block = ""
    if steers:
        steer_block = "\n## 人工补充指令（本轮优先遵守）\n" + "\n".join(f"- {s}" for s in steers) + "\n"
    facts_table = render_facts_table(rounds)
    return f"""你是接力开发（Relay）第 {round_no} 轮的 Agent。这是一个全新会话，请以真实代码库和下面内联的任务定义为准。
工作目录：{cwd}，分支：{branch}。

> 重要：任务定义由控制面保存在代码库外部，已直接内联在下方。**严禁在代码仓库里创建 TASK.md / plan.md / tracker.md**。

---
{spec_text.strip()}
---

## 已测事实（前序轮次）
{facts_table}
{steer_block}
## 本轮要求
1. 先读真实代码和 git log，自己判断任务定义与代码库现状是否一致。
2. 选一件最值得推进的事做小做实，保证本轮结束时改动完整可编译/可测。
3. 遵守任务硬约束与仓库 AGENTS.md / CLAUDE.md；不要 git commit，不要新建 TASK.md，不要跑耗时验收（验收由控制面执行）。
4. 你有约 {minutes} 分钟，超时将被直接切断。

最后用中文回答，只写四段：
做了什么：
为什么选这件：
期望验收看到什么：
任务定义与代码库不一致的地方（无则写“无”）：
"""


def build_rlcr_builder_prompt(
    *,
    round_no: int,
    cwd: str,
    branch: str,
    spec_text: str,
    tracker_text: str,
    prev_feedback: str,
    drift: bool,
    stalled_streak: int,
    steers: list[str],
    summary_path: Path,
    tracker_path: Path,
    turn_minutes: int = 30,
    recent_commits: str = "",
) -> str:
    steer_block = ""
    if steers:
        steer_block = "\n## 人工补充指令（本轮优先遵守）\n" + "\n".join(f"- {s}" for s in steers) + "\n"
    mode_note = (
        f"这是第 {round_no} 轮（**漂移修复轮**：已连续 {stalled_streak} 轮停滞）。动代码前先在总结开头写恢复合同（根因 + 唯一主线目标 + 1~2 条 AC）。"
        if drift
        else (
            f"这是第 {round_no} 轮（起始轮）：选定计划中最核心的 1 个起始里程碑推进落地，做小做实，不要试图一轮做完所有事。"
            if round_no == 0
            else f"这是第 {round_no} 轮：聚焦上一轮反馈里的「主线缺口」和「阻塞问题」推进 1~2 条 AC；「排队问题」只记录不做。"
        )
    )
    feedback_block = f"\n## 上一轮评审反馈\n{prev_feedback.strip()}\n" if prev_feedback.strip() else ""
    commits_block = f"\n## 最近提交记录（以真实代码库为准）\n```\n{recent_commits.strip()}\n```\n" if recent_commits.strip() else ""
    return f"""你是 RLCR 第 {round_no} 轮的**全新 Builder 会话**（每轮清空上下文，防止长会话滚雪球），在 {cwd} 的分支 {branch} 上按计划推进交付。
{mode_note}

> 重要：计划与跟踪文档由控制面存放在代码库外部。**严禁在目标代码仓库里创建 plan.md / TASK.md / tracker.md**。

---
## 计划（只读，不可修改）
{spec_text.strip()}
---

## 当前 Tracker（如需更新可写回外部路径：{tracker_path}）
{tracker_text.strip()}
{commits_block}{feedback_block}{steer_block}
## 本轮执行与收尾要求
- **预算与节奏**：本轮预算约 {turn_minutes} 分钟，只做实本轮聚焦的 1 个里程碑 / 1~2 条 AC 并保证可编译可测；先用 `rg -n` 定位后**批量并行读文件**，避免单次挤牙膏读文件浪费轮次。
- 改动只针对源码；不要把计划/总结文件写进代码库。
- 完成后把本轮总结输出在最终回答中（同时控制面会自动保存到 `{summary_path}`），包含：本轮合同、做了什么、改了哪些文件、自测结果、剩余项、想问评审的问题。
"""


def build_rlcr_reviewer_prompt(
    *,
    round_no: int,
    cwd: str,
    base_sha: str,
    prev_sha: str,
    spec_text: str,
    tracker_text: str,
    summary_text: str,
    accept_text: str,
    diff_stat: str,
    full_review: bool,
) -> str:
    extra = (
        "\n这是全面对齐轮：额外检查是否陷入兜圈子/无效震荡，如是请在最后一行输出 `STOP`。"
        if full_review
        else ""
    )
    return f"""你是 RLCR 第 {round_no} 轮的全新只读评审（未参与编码）。**严禁修改任何仓库文件或执行 git commit**。
工作目录：{cwd}（基线 {base_sha[:9]}，上轮 {prev_sha[:9]}）。{extra}

---
## 计划（验收基准）
{spec_text.strip()}
---

## Tracker
{tracker_text.strip()}

## Builder 本轮自述（以真实代码与 diff 为准）
{summary_text.strip()[:6000]}

## 验收结果
{accept_text.strip()[:4000]}

## 本轮 Diff 概览
{diff_stat.strip()[:4000]}

## 评审输出要求
1. 核对自述与代码/验收是否一致，找出未完成、偷工、弱化测试或违背约束之处。
2. 逐条核对 AC，输出一行：`AC 已覆盖 X/Y | 被忘掉的 N | 不成立的推迟 N`
3. 按三类列出发现：**主线缺口**、**阻塞问题**、**排队问题**。
4. 必须输出一行判决：`Mainline Progress Verdict: ADVANCED` 或 `STALLED` 或 `REGRESSED`
5. 仅当所有 AC 达成且验收全过且无阻塞时，最后一行单独写 `COMPLETE`。
"""


def parse_review_verdict(text: str) -> dict[str, Any]:
    verdict = "ADVANCED"
    m = re.search(r"Mainline Progress Verdict:\s*(ADVANCED|STALLED|REGRESSED)", text, re.IGNORECASE)
    if m:
        verdict = m.group(1).upper()
    lines = [ln.strip() for ln in text.splitlines() if ln.strip()]
    tail = lines[-1] if lines else ""
    complete = tail == "COMPLETE" or bool(re.search(r"(?m)^COMPLETE\s*$", text))
    stop = tail == "STOP" or bool(re.search(r"(?m)^STOP\s*$", text))
    ac_done, ac_total = None, None
    acm = re.search(r"AC\s*已覆盖\s*(\d+)\s*/\s*(\d+)", text)
    if acm:
        ac_done, ac_total = int(acm.group(1)), int(acm.group(2))
    return {
        "verdict": "COMPLETE" if complete else ("STOP" if stop else verdict),
        "raw_verdict": verdict,
        "complete": complete,
        "stop": stop,
        "ac_done": ac_done,
        "ac_total": ac_total,
    }


def parse_first_line_summary(text: str) -> str:
    m = re.search(r"做了什么[：:]\s*(.+)", text)
    if m:
        return m.group(1).strip()[:160]
    for line in text.splitlines():
        line = line.strip().lstrip("#-* ")
        if line:
            return line[:160]
    return "completed turn"


def _extra_path() -> str:
    dirs = [
        str(Path.home() / ".local/bin"),
        "/Applications/Orca.app/Contents/Resources/bin",
        "/opt/homebrew/bin",
        "/usr/local/bin",
    ]
    cur = os.environ.get("PATH", "")
    parts = [d for d in dirs if os.path.isdir(d) and d not in cur.split(":")]
    return ":".join(parts + ([cur] if cur else []))


def resolve_bin(name: str) -> str:
    if name == "orca" and os.environ.get("ORCA_CLI_COMMAND"):
        return os.environ["ORCA_CLI_COMMAND"]
    found = shutil.which(name, path=_extra_path())
    if found:
        return found
    return name


ORCA_DEFAULT_AGENTS = {"codex", "agy", "antigravity", "claude", "pi", "opencode", "opencode2", "dsh"}


def parse_role_spec(role: str) -> dict[str, str]:
    """Parse Humanize-2-style role spec into harness, agent, model, effort.

    All Orca-managed agents (codex, agy/antigravity, claude, pi, etc.) route through Orca's
    native Chat Session API by default so scheduling, auth, and transcripts stay unified.
    Use explicit `<agent>-cli` (e.g. `codex-cli`, `agy-cli`, `claude-cli`) to bypass Orca.
    """
    raw = str(role or "").strip()
    head, _sep, rest = raw.partition(":")
    h = head.strip().lower()
    if h == "shell":
        return {"harness": "shell", "agent": "shell", "model": rest.strip(), "effort": ""}
    if h == "orca":
        agent, _, m_rest = rest.partition(":")
        model, _, effort = m_rest.partition("@")
        a = agent.strip().lower() or "antigravity"
        if a == "agy":
            a = "antigravity"
        return {"harness": "orca", "agent": a, "model": model.strip(), "effort": effort.strip()}
    if h in ORCA_DEFAULT_AGENTS:
        model, _, effort = rest.partition("@")
        agent = "antigravity" if h == "agy" else h
        return {"harness": "orca", "agent": agent, "model": model.strip(), "effort": effort.strip()}
    if h in {"codex-cli", "agy-cli", "claude-cli"}:
        model, _, effort = rest.partition("@")
        return {"harness": h, "agent": h[:-4], "model": model.strip(), "effort": effort.strip()}
    model, _, effort = rest.partition("@")
    return {"harness": h, "agent": h, "model": model.strip(), "effort": effort.strip()}


_HARNESS_CACHE: tuple[float, dict[str, Any]] | None = None


def discover_harnesses(*, ttl: float = 30.0) -> dict[str, Any]:
    """Discover usable agent harnesses (Codex CLI + Orca-managed local & paired remote environments)."""
    global _HARNESS_CACHE
    if _HARNESS_CACHE and now() - _HARNESS_CACHE[0] < ttl:
        return _HARNESS_CACHE[1]

    env = {**os.environ, "PATH": _extra_path()}
    codex_bin = shutil.which("codex", path=env["PATH"])
    orca_bin = resolve_bin("orca")
    orca_found = bool(shutil.which(orca_bin, path=env["PATH"]) or Path(orca_bin).is_file())

    orca_models: dict[str, list[dict[str, str]]] = {}
    orca_environments: list[dict[str, str]] = []
    orca_ready = False
    if orca_found:
        try:
            st = subprocess.run([orca_bin, "status", "--json"], capture_output=True, text=True, timeout=6, env=env)
            if st.returncode == 0:
                sd = json.loads(st.stdout or "{}")
                orca_ready = bool((sd.get("result") or {}).get("runtime", {}).get("reachable"))
        except (OSError, subprocess.SubprocessError, ValueError):
            pass
        try:
            mp = subprocess.run([orca_bin, "agent", "models"], capture_output=True, text=True, timeout=8, env=env)
            if mp.returncode == 0:
                cur_agent = None
                for line in mp.stdout.splitlines():
                    if not line.strip():
                        continue
                    if not line.startswith(" "):
                        cur_agent = line.strip()
                        orca_models.setdefault(cur_agent, [])
                    elif cur_agent:
                        parts = line.strip().split("\t", 1)
                        orca_models[cur_agent].append({"id": parts[0].strip(), "label": parts[1].strip() if len(parts) > 1 else parts[0].strip()})
        except (OSError, subprocess.SubprocessError):
            pass
        try:
            hp = subprocess.run([orca_bin, "host", "list", "--json"], capture_output=True, text=True, timeout=6, env=env)
            if hp.returncode == 0 and hp.stdout.strip():
                hd = json.loads(hp.stdout)
                for h in (hd.get("result") or {}).get("hosts") or []:
                    if h.get("kind") == "environment" and h.get("name"):
                        orca_environments.append(
                            {
                                "name": str(h["name"]),
                                "id": str(h.get("id") or ""),
                                "platform": str(h.get("platform") or ""),
                            }
                        )
        except (OSError, subprocess.SubprocessError, ValueError):
            pass

    local_machine = detect_local_machine()
    agent_hosts: list[dict[str, Any]] = [
        {
            "name": local_machine,
            "is_local": True,
            "orca_paired": orca_ready,
            "codex": bool(codex_bin),
            "label": f"{local_machine}（控制面宿主机 · Orca + Codex）" if orca_ready else f"{local_machine}（控制面宿主机）",
        }
    ]
    seen_hosts = {local_machine.lower()}
    for oe in orca_environments:
        n = oe["name"]
        if n.lower() not in seen_hosts:
            seen_hosts.add(n.lower())
            agent_hosts.append(
                {
                    "name": n,
                    "is_local": False,
                    "orca_paired": True,
                    "codex": True,
                    "platform": oe.get("platform") or "",
                    "label": f"{n}（Orca 已配对 + SSH · 可直接跑 Agent）",
                }
            )

    presets: list[dict[str, str]] = []
    if orca_ready:
        for m in orca_models.get("antigravity", []):
            mid = m["id"]
            if mid.startswith("gemini-"):
                presets.append({"role": f"orca:antigravity:{mid}@high", "label": f"Orca Antigravity · {m['label']} (High)"})
        presets.append({"role": "orca:codex", "label": "Orca Codex（默认模型）"})
        for m in orca_models.get("codex", [])[:3]:
            presets.append({"role": f"orca:codex:{m['id']}@high", "label": f"Orca Codex · {m['label']} (High)"})
        for m in orca_models.get("pi", [])[:2]:
            presets.append({"role": f"orca:pi:{m['id']}", "label": f"Orca Pi · {m['label']}"})
    if codex_bin:
        presets.append({"role": "codex-cli", "label": "Codex 独立 CLI（绕过 Orca）"})

    result = {
        "local_machine": local_machine,
        "orca_ready": orca_ready,
        "codex_ready": bool(codex_bin),
        "orca_environments": orca_environments,
        "agent_hosts": agent_hosts,
        "default_builder": "orca:antigravity:gemini-4-neon@high" if orca_ready else "codex-cli",
        "default_reviewer": "orca:codex" if orca_ready else "codex-cli",
        "default_relay_agents": "orca:codex,orca:antigravity:gemini-4-neon@high" if orca_ready else "codex-cli",
        "orca_models": orca_models,
        "presets": presets,
    }
    _HARNESS_CACHE = (now(), result)
    return result


def _extract_orca_reply(read_payload: dict[str, Any]) -> str:
    """Extract the latest assistant response text from `orca agent read --json`."""
    res = read_payload.get("result") or read_payload
    entries = list(res.get("entries") or [])
    if not entries:
        return ""
    last_user_idx = -1
    for i, e in enumerate(entries):
        if isinstance(e, dict) and str(e.get("role") or "").lower() == "user":
            last_user_idx = i
    tail = entries[last_user_idx + 1 :] if last_user_idx >= 0 else entries
    chunks = [
        str(e.get("text") or "").strip()
        for e in tail
        if isinstance(e, dict) and str(e.get("role") or "").lower() == "assistant" and str(e.get("text") or "").strip()
    ]
    if chunks:
        return "\n\n".join(chunks)
    for e in reversed(entries):
        if isinstance(e, dict) and str(e.get("role") or "").lower() == "assistant" and str(e.get("text") or "").strip():
            return str(e["text"]).strip()
    return ""


def _orca_err_msg(proc: subprocess.CompletedProcess[str]) -> str:
    raw = (proc.stdout or "").strip() or (proc.stderr or "").strip()
    try:
        doc = json.loads(raw)
        err = doc.get("error")
        if isinstance(err, dict):
            code = err.get("code") or ""
            msg = err.get("message") or ""
            return f"{code}: {msg}".strip(": ")
        if err:
            return str(err)
    except ValueError:
        pass
    return (raw or f"orca exit {proc.returncode}")[-500:]


def _run_orca_role(
    spec: dict[str, str],
    prompt_text: str,
    *,
    cwd: str,
    out_dir: Path,
    timeout_sec: int,
    stop_event: threading.Event,
    host: str | None = None,
    task_title: str = "curryflow agent turn",
    keep_open: bool = False,
    reuse_dispatch: str | None = None,
    on_log: Any = None,
) -> dict[str, Any]:
    """Run one turn through Orca's native Chat Session API (`agent launch` / `send` / `wait` / `read`).

    Works headlessly from background daemons without requiring ORCA_TERMINAL_HANDLE, and supports
    both local and paired remote Orca hosts (`--environment local` or `--environment <host>`).
    """
    orca_bin = resolve_bin("orca")
    env = {**os.environ, "PATH": _extra_path()}
    env.pop("ORCA_TERMINAL_HANDLE", None)
    out_dir.mkdir(parents=True, exist_ok=True)
    answer_file = out_dir / "answer.md"
    stream_file = out_dir / "stream.log"
    prompt_file = out_dir / "prompt.md"
    prompt_file.write_text(prompt_text, encoding="utf-8")

    remote = bool(host and not is_local_host(host))
    orca_env = host if (remote and host) else "local"
    target_cwd = _resolve_remote_abs_cwd(host, cwd) if (remote and host) else str(Path(cwd).expanduser().resolve())

    logs: list[str] = []

    def _rec(line: str) -> None:
        logs.append(line)
        stream_file.write_text("\n".join(logs) + "\n", encoding="utf-8")
        if on_log:
            on_log(line)

    started = now()
    session_id = str(reuse_dispatch or "").strip() or None
    if session_id and session_id.startswith("orca_session_id:"):
        session_id = session_id[len("orca_session_id:") :]

    try:
        if not session_id:
            launch_cmd = [
                orca_bin,
                "agent",
                "launch",
                "--environment",
                orca_env,
                "--agent",
                spec["agent"],
                "--surface",
                "chat",
                "--worktree",
                f"path:{target_cwd}",
                "--json",
            ]
            if spec["model"]:
                launch_cmd += ["--model", spec["model"]]
                if spec["effort"]:
                    launch_cmd += ["--effort", spec["effort"]]

            _rec(f"$ {' '.join(shlex.quote(x) for x in launch_cmd)}")
            lp = subprocess.run(launch_cmd, env=env, capture_output=True, text=True, timeout=90)
            if lp.returncode != 0:
                err_first = _orca_err_msg(lp)
                # Auto-register the repository/folder in Orca if not yet imported, then retry once.
                if any(tok in err_first.lower() for tok in ("worktree", "not found", "no matching", "unknown", "workspace")):
                    add_cmd = [orca_bin, "repo", "add", "--environment", orca_env, "--path", target_cwd, "--json"]
                    _rec(f"[orca] workspace not registered; importing via: {' '.join(shlex.quote(x) for x in add_cmd)}")
                    subprocess.run(add_cmd, env=env, capture_output=True, text=True, timeout=60)
                    lp = subprocess.run(launch_cmd, env=env, capture_output=True, text=True, timeout=90)
            if lp.stdout:
                _rec(lp.stdout.strip())
            if lp.stderr:
                _rec(lp.stderr.strip())
            if lp.returncode != 0:
                err = _orca_err_msg(lp)
                answer_file.write_text(f"Orca 启动失败：{err}\n", encoding="utf-8")
                return {
                    "exit_code": lp.returncode,
                    "timed_out": False,
                    "cancelled": False,
                    "answer": "",
                    "error": err,
                    "seconds": round(now() - started, 1),
                }
            ldoc = json.loads(lp.stdout or "{}")
            lres = ldoc.get("result") or ldoc
            outcome = lres.get("outcome") or {}
            session_id = str(outcome.get("sessionId") or lres.get("sessionId") or "").strip()
            if not session_id:
                err = f"orca agent launch did not return a chat sessionId (outcome={outcome})"
                answer_file.write_text(f"Orca 启动失败：{err}\n", encoding="utf-8")
                return {"exit_code": 1, "timed_out": False, "cancelled": False, "answer": "", "error": err, "seconds": round(now() - started, 1)}
            _rec(f"[orca] launched {spec['agent']} ({spec['model'] or 'default'}) on {orca_env} session={session_id}")
            if task_title:
                subprocess.run(
                    [orca_bin, "chat", "rename", "--environment", orca_env, "--session", session_id, "--name", task_title[:80], "--json"],
                    env=env,
                    capture_output=True,
                    text=True,
                    timeout=15,
                )

        send_cmd = [
            orca_bin,
            "agent",
            "send",
            "--environment",
            orca_env,
            f"orca_session_id:{session_id}",
            prompt_text,
            "--json",
        ]
        sp = subprocess.run(send_cmd, env=env, capture_output=True, text=True, timeout=60)
        if sp.returncode != 0:
            err = _orca_err_msg(sp)
            _rec(f"[orca] send failed: {err}")
            answer_file.write_text(f"Orca 发送消息失败：{err}\n", encoding="utf-8")
            return {
                "exit_code": sp.returncode,
                "timed_out": False,
                "cancelled": False,
                "answer": "",
                "dispatch_id": session_id,
                "error": err,
                "seconds": round(now() - started, 1),
            }
        sdoc = json.loads(sp.stdout or "{}")
        sres = sdoc.get("result") or sdoc
        req_id = str(
            (sres.get("receipt") or {}).get("requestId")
            or (sres.get("mutation") or {}).get("requestId")
            or sres.get("requestId")
            or ""
        ).strip()
        if not req_id:
            err = "orca agent send did not return requestId"
            _rec(f"[orca] {err}")
            return {"exit_code": 1, "timed_out": False, "cancelled": False, "answer": "", "dispatch_id": session_id, "error": err, "seconds": round(now() - started, 1)}
        _rec(f"[orca] sent turn request={req_id} session={session_id}")
    except (OSError, subprocess.SubprocessError, ValueError) as exc:
        err = f"orca launch/send failed: {exc}"
        _rec(f"[orca] {err}")
        answer_file.write_text(err + "\n", encoding="utf-8")
        return {"exit_code": 127, "timed_out": False, "cancelled": False, "answer": "", "error": err, "seconds": round(now() - started, 1)}

    deadline = started + max(30, int(timeout_sec))
    timed_out = False
    cancelled = False
    turn_ok = False
    wait_err = ""

    while True:
        if stop_event.is_set():
            cancelled = True
            _rec("[orca] stop requested; aborting wait")
            break
        remaining = deadline - now()
        if remaining <= 0:
            timed_out = True
            _rec("[orca] turn budget reached; stopping wait")
            break
        chunk = max(5, min(30, int(remaining)))
        try:
            wp = subprocess.run(
                [orca_bin, "agent", "wait", "--environment", orca_env, req_id, "--timeout", str(chunk), "--json"],
                env=env,
                capture_output=True,
                text=True,
                timeout=chunk + 25,
            )
            wdoc = json.loads(wp.stdout or "{}") if (wp.stdout or "").strip().startswith("{") else {}
            wres = wdoc.get("result") or wdoc
            wstatus = str(wres.get("status") or "").lower()
            woutcome = str(wres.get("outcome") or "").lower()
            if wstatus == "done":
                turn_ok = (woutcome in {"", "success"})
                if not turn_ok:
                    wait_err = f"orca turn finished with outcome={woutcome}"
                _rec(f"[orca] turn done outcome={woutcome or 'success'}")
                break
            if wstatus == "timed_out" or wp.returncode == 2:
                continue
            if wstatus in {"refused", "fenced", "unproven"}:
                wait_err = f"orca wait returned status={wstatus}"
                _rec(f"[orca] {wait_err}")
                break
            if wp.returncode != 0:
                wait_err = _orca_err_msg(wp)
                _rec(f"[orca] wait error: {wait_err}")
                break
        except (OSError, subprocess.SubprocessError, ValueError) as exc:
            wait_err = f"orca wait exception: {exc}"
            _rec(f"[orca] {wait_err}")
            time.sleep(2.0)

    answer = ""
    try:
        rp = subprocess.run(
            [orca_bin, "agent", "read", "--environment", orca_env, f"orca_session_id:{session_id}", "--limit", "30", "--json"],
            env=env,
            capture_output=True,
            text=True,
            timeout=25,
        )
        if rp.returncode == 0 and rp.stdout.strip():
            rdoc = json.loads(rp.stdout)
            answer = _extract_orca_reply(rdoc)
            if answer:
                answer_file.write_text(answer, encoding="utf-8")
    except (OSError, subprocess.SubprocessError, ValueError) as exc:
        _rec(f"[orca] read failed: {exc}")

    exit_code = 124 if timed_out else (143 if cancelled else (0 if turn_ok else 1))
    out: dict[str, Any] = {
        "exit_code": exit_code,
        "timed_out": timed_out,
        "cancelled": cancelled,
        "answer": answer,
        "dispatch_id": session_id,
        "seconds": round(now() - started, 1),
    }
    if wait_err:
        out["error"] = wait_err
    return out


def run_agent_role(
    role: str,
    prompt_text: str,
    *,
    cwd: str,
    out_dir: Path,
    timeout_sec: int,
    stop_event: threading.Event,
    host: str | None = None,
    task_title: str = "curryflow agent turn",
    keep_open: bool = False,
    reuse_dispatch: str | None = None,
    on_log: Any = None,
) -> dict[str, Any]:
    """Execute one agent turn using a Humanize-2-style harness role spec (local or remote SSH/Orca host)."""
    spec = parse_role_spec(role)
    if spec["harness"] == "orca":
        return _run_orca_role(
            spec,
            prompt_text,
            cwd=cwd,
            out_dir=out_dir,
            timeout_sec=timeout_sec,
            stop_event=stop_event,
            host=host,
            task_title=task_title,
            keep_open=keep_open,
            reuse_dispatch=reuse_dispatch,
            on_log=on_log,
        )

    out_dir.mkdir(parents=True, exist_ok=True)
    prompt_file = out_dir / "prompt.md"
    answer_file = out_dir / "answer.md"
    stream_file = out_dir / "stream.log"
    prompt_file.write_text(prompt_text, encoding="utf-8")

    harness = spec["harness"]
    model = spec["model"]
    remote = bool(host and not is_local_host(host))
    remote_ans = f"/tmp/cf-ans-{os.getpid()}-{int(time.time() * 1000)}.md" if remote else None

    env = dict(os.environ)
    env["PATH"] = _extra_path()
    env["CF_PROMPT_FILE"] = str(prompt_file)
    env["CF_OUT_DIR"] = str(out_dir)

    stdin_data: str | None = None
    if remote and host:
        if harness in {"codex", "codex-cli"}:
            mflag = f" --model {shlex.quote(model)}" if model else ""
            rcmd = f"cd {remote_cd_expr(cwd)} && codex exec -s workspace-write -C . -o {shlex.quote(remote_ans or '')}{mflag} -"
            cmd = [*ssh_base(host), rcmd]
            stdin_data = prompt_text
        elif harness == "agy-cli":
            mflag = f" --model {shlex.quote(model)}" if model else ""
            rcmd = f"cd {remote_cd_expr(cwd)} && agy -p {shlex.quote(prompt_text)} --sandbox --dangerously-skip-permissions --output-format text{mflag}"
            cmd = [*ssh_base(host), rcmd]
        elif harness in {"claude", "claude-cli"}:
            mflag = f" --model {shlex.quote(model)}" if model else ""
            rcmd = f"cd {remote_cd_expr(cwd)} && claude -p {shlex.quote(prompt_text)} --output-format text{mflag}"
            cmd = [*ssh_base(host), rcmd]
        elif harness == "shell":
            if not model:
                raise ValueError("shell harness requires shell:<command>")
            rcmd = f"cd {remote_cd_expr(cwd)} && {model}"
            cmd = [*ssh_base(host), rcmd]
        else:
            raise ValueError(f"unsupported agent harness: {role}")
    else:
        if harness in {"codex", "codex-cli"}:
            cmd = [resolve_bin("codex"), "exec", "-s", "workspace-write", "-C", cwd, "-o", str(answer_file)]
            if model:
                cmd += ["--model", model]
            cmd.append("-")
            stdin_data = prompt_text
        elif harness == "agy-cli":
            cmd = [resolve_bin("agy"), "-p", prompt_text, "--sandbox", "--dangerously-skip-permissions", "--output-format", "text"]
            if model:
                cmd += ["--model", model]
        elif harness in {"claude", "claude-cli"}:
            cmd = [resolve_bin("claude"), "-p", prompt_text, "--output-format", "text"]
            if model:
                cmd += ["--model", model]
        elif harness == "shell":
            if not model:
                raise ValueError("shell harness requires shell:<command>")
            cmd = ["/bin/sh", "-lc", model]
        else:
            raise ValueError(f"unsupported agent harness: {role}")

    started = now()
    timed_out = False
    cancelled = False
    try:
        proc = subprocess.Popen(
            cmd,
            cwd=None if remote else cwd,
            env=env,
            stdin=subprocess.PIPE if stdin_data is not None else subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            bufsize=1,
            start_new_session=True,
        )
    except OSError as exc:
        return {"exit_code": 127, "timed_out": False, "cancelled": False, "answer": "", "error": str(exc), "seconds": 0}

    if stdin_data is not None and proc.stdin:
        try:
            proc.stdin.write(stdin_data)
            proc.stdin.close()
        except OSError:
            pass

    captured: list[str] = []

    def _kill_group() -> None:
        try:
            os.killpg(os.getpgid(proc.pid), signal.SIGTERM)
        except OSError:
            try:
                proc.terminate()
            except OSError:
                pass
        time.sleep(1.5)
        if proc.poll() is None:
            try:
                os.killpg(os.getpgid(proc.pid), signal.SIGKILL)
            except OSError:
                pass

    def _watch_limits() -> None:
        nonlocal timed_out, cancelled
        deadline = started + max(10, int(timeout_sec))
        while proc.poll() is None:
            if stop_event.is_set():
                cancelled = True
                _kill_group()
                return
            if now() >= deadline:
                timed_out = True
                _kill_group()
                return
            time.sleep(0.3)

    watcher = threading.Thread(target=_watch_limits, daemon=True)
    watcher.start()

    with stream_file.open("w", encoding="utf-8") as log_fh:
        if proc.stdout:
            for line in proc.stdout:
                log_fh.write(line)
                log_fh.flush()
                captured.append(line)
                if on_log:
                    on_log(line)
            proc.stdout.close()
    code = proc.wait()
    watcher.join(timeout=2)

    if remote and host and remote_ans:
        try:
            rf = subprocess.run(
                [*ssh_base(host), f"if [ -s {shlex.quote(remote_ans)} ]; then cat {shlex.quote(remote_ans)}; rm -f {shlex.quote(remote_ans)}; fi"],
                capture_output=True,
                text=True,
                timeout=20,
            )
            if rf.returncode == 0 and rf.stdout.strip():
                answer_file.write_text(rf.stdout, encoding="utf-8")
        except (OSError, subprocess.SubprocessError):
            pass

    if answer_file.is_file() and answer_file.stat().st_size > 0:
        answer = answer_file.read_text(encoding="utf-8", errors="replace")
    else:
        answer = "".join(captured)
        answer_file.write_text(answer, encoding="utf-8")

    return {
        "exit_code": 124 if timed_out else code,
        "timed_out": timed_out,
        "cancelled": cancelled,
        "answer": answer,
        "seconds": round(now() - started, 1),
    }


class AgentFlowRunner:
    """Orchestrates built-in RLCR and Relay flows with out-of-tree spec management."""

    def __init__(self, store: Store):
        self.store = store
        self._lock = threading.RLock()
        self._stop_events: dict[str, threading.Event] = {}
        self._pause_flags: set[str] = set()
        self._threads: dict[str, threading.Thread] = {}

    def workspace(self, run_id: str) -> RunWorkspace:
        return RunWorkspace(self.store.root, run_id)

    def create_agent_run(self, payload: dict[str, Any]) -> dict[str, Any]:
        mode = str(payload.get("kind") or payload.get("flow") or "").strip().lower()
        if mode not in {"rlcr", "relay"}:
            raise ValueError("kind/flow must be rlcr or relay")
        host = str(payload.get("host") or payload.get("agent_host") or "").strip()
        remote = bool(host and not is_local_host(host))
        raw_cwd = str(payload.get("cwd") or ("." if not remote else "")).strip()
        if remote and not raw_cwd:
            raise ValueError("remote host requires an explicit repository path (--cwd)")
        cwd = raw_cwd if remote else str(Path(raw_cwd or os.getcwd()).expanduser().resolve())
        host_label = host or detect_local_machine()
        project = str(payload.get("project") or Path(cwd.rstrip("/")).name)
        name = str(payload.get("name") or payload.get("task") or f"{mode}-{project}").strip()
        branch = str(payload.get("branch") or f"{mode}/{re.sub(r'[^a-zA-Z0-9._-]+', '-', name).strip('-') or 'task'}")
        spec_text = str(payload.get("spec") or (RLCR_SPEC_TEMPLATE if mode == "rlcr" else RELAY_SPEC_TEMPLATE))
        external_only = bool(payload.get("external_only", False))
        accept_threads = int(payload["accept_threads"]) if payload.get("accept_threads") not in (None, "") else None
        accept_mem = str(payload.get("accept_mem") or "").strip()

        if mode == "relay":
            raw_agents = payload.get("agents") or ["codex", "orca:antigravity:gemini-4-neon@high"]
            if isinstance(raw_agents, str):
                agents = [x.strip() for x in raw_agents.split(",") if x.strip()]
            else:
                agents = [str(x).strip() for x in raw_agents if str(x).strip()]
            config = {
                "mode": "relay",
                "name": name,
                "host": host_label,
                "branch": branch,
                "agents": agents or ["codex", "orca:antigravity:gemini-4-neon@high"],
                "turn_minutes": int(payload.get("turn_minutes") or 20),
                "max_rounds": int(payload.get("max_rounds") or 10),
                "stall_limit": int(payload.get("stall_limit") or 3),
                "accept_cmd": str(payload.get("accept_cmd") or "").strip(),
                "accept_executor": str(payload.get("accept_executor") or "local"),
                "accept_machine": str(payload.get("accept_machine") or "").strip(),
                "accept_slot": str(payload.get("accept_slot") or "").strip(),
                "accept_threads": accept_threads,
                "accept_mem": accept_mem,
                "external_only": external_only,
            }
            summary = {
                "name": name,
                "host": host_label,
                "branch": branch,
                "accept_executor": config["accept_executor"],
                "accept_machine": config["accept_machine"] or None,
                "accept_slot": config["accept_slot"] or None,
                "phase": "queued" if not external_only else "active",
                "current_round": 0,
                "max_rounds": config["max_rounds"],
                "agents": config["agents"],
                "active_agent": config["agents"][0],
                "kept_count": 0,
                "reverted_count": 0,
                "stalled_streak": 0,
                "stall_limit": config["stall_limit"],
                "headline": f"准备就绪（Agent@{host_label} · 任务定义保存在仓库外）",
            }
        else:
            config = {
                "mode": "rlcr",
                "name": name,
                "host": host_label,
                "branch": branch,
                "builder": str(payload.get("builder") or "orca:antigravity:gemini-4-neon@high").strip(),
                "reviewer": str(payload.get("reviewer") or "codex").strip(),
                "turn_minutes": int(payload.get("turn_minutes") or 30),
                "max_rounds": int(payload.get("max_rounds") or 12),
                "full_review_every": int(payload.get("full_review_every") or 5),
                "stall_limit": int(payload.get("stall_limit") or 3),
                "accept_cmd": str(payload.get("accept_cmd") or "").strip(),
                "accept_executor": str(payload.get("accept_executor") or "local"),
                "accept_machine": str(payload.get("accept_machine") or "").strip(),
                "accept_slot": str(payload.get("accept_slot") or "").strip(),
                "accept_threads": accept_threads,
                "accept_mem": accept_mem,
                "external_only": external_only,
            }
            summary = {
                "name": name,
                "host": host_label,
                "branch": branch,
                "accept_executor": config["accept_executor"],
                "accept_machine": config["accept_machine"] or None,
                "accept_slot": config["accept_slot"] or None,
                "phase": "queued" if not external_only else "active",
                "current_round": 0,
                "max_rounds": config["max_rounds"],
                "builder": config["builder"],
                "reviewer": config["reviewer"],
                "active_agent": config["builder"],
                "last_verdict": None,
                "stalled_streak": 0,
                "stall_limit": config["stall_limit"],
                "ac_done": None,
                "ac_total": None,
                "headline": f"准备就绪（Agent@{host_label} · 计划保存在仓库外）",
            }

        run_id = self.store.create_run(
            kind=mode,
            flow=mode,
            task=name,
            source_ref=branch,
            revision_set_id=None,
            cwd=cwd,
            command=[f"cf {mode}", name],
            budget={"max_rounds": config["max_rounds"], "turn_minutes": config["turn_minutes"]},
            config=config,
            summary=summary,
            status="running" if external_only else "queued",
            executor="external" if external_only else "daemon",
            project=project,
        )
        ws = self.workspace(run_id)
        ws.init_spec(spec_text, tracker=RLCR_TRACKER_TEMPLATE if mode == "rlcr" else None)
        self.store.add_audit("control", f"create_{mode}", run_id, {"project": project, "branch": branch, "out_of_tree": True})

        if payload.get("start", True) and not external_only:
            self.start(run_id)
        return self.store.get_run(run_id) or {}

    def start(self, run_id: str) -> dict[str, Any]:
        run = self.store.get_run(run_id)
        if not run:
            raise KeyError(run_id)
        with self._lock:
            existing = self._threads.get(run_id)
            if existing and existing.is_alive():
                return run
            stop_event = threading.Event()
            self._stop_events[run_id] = stop_event
            self._pause_flags.discard(run_id)
            target = self._run_relay if run["kind"] == "relay" else self._run_rlcr
            thread = threading.Thread(target=target, args=(run_id, stop_event), name=f"cf-{run['kind']}-{run_id}", daemon=True)
            self._threads[run_id] = thread
        self.store.update_run(run_id, status="running", clear_error=True, merge_summary={"phase": "starting", "needs_human_reason": None})
        thread.start()
        return self.store.get_run(run_id) or {}

    def pause(self, run_id: str) -> dict[str, Any]:
        with self._lock:
            self._pause_flags.add(run_id)
            ev = self._stop_events.get(run_id)
            if ev:
                ev.set()
        return self.store.update_run(run_id, status="paused", merge_summary={"phase": "paused"})

    def stop(self, run_id: str) -> dict[str, Any]:
        with self._lock:
            self._pause_flags.discard(run_id)
            ev = self._stop_events.get(run_id)
            if ev:
                ev.set()
        return self.store.update_run(run_id, status="cancelled", merge_summary={"phase": "cancelled"})

    def resume(self, run_id: str) -> dict[str, Any]:
        run = self.store.get_run(run_id)
        if not run:
            raise KeyError(run_id)
        if (run.get("config") or {}).get("external_only"):
            return self.store.update_run(run_id, status="running", clear_error=True, merge_summary={"phase": "active", "needs_human_reason": None})
        return self.start(run_id)

    def steer(self, run_id: str, message: str, *, actor: str = "web", auto_resume: bool = False) -> dict[str, Any]:
        run = self.store.get_run(run_id)
        if not run:
            raise KeyError(run_id)
        ws = self.workspace(run_id)
        entry = ws.append_steer(message, actor=actor)
        self.store.append_event("run_steered", run_id=run_id, data=entry)
        self.store.add_audit(actor, "steer", run_id, {"message": message[:200]})
        if auto_resume and run.get("status") in {"paused", "needs_human"}:
            self.resume(run_id)
        return entry

    def update_spec(self, run_id: str, content: str, *, actor: str = "web") -> dict[str, Any]:
        run = self.store.get_run(run_id)
        if not run:
            raise KeyError(run_id)
        ws = self.workspace(run_id)
        info = ws.update_spec(content, actor=actor)
        self.store.append_event("spec_updated", run_id=run_id, data=info)
        self.store.add_audit(actor, "update_spec", run_id, {"bytes": info["bytes"]})
        return info

    def record_round(self, run_id: str, payload: dict[str, Any]) -> dict[str, Any]:
        """Used by CLI / CurryFlow skill sessions to push live round updates into the control plane."""
        run = self.store.get_run(run_id)
        if not run:
            raise KeyError(run_id)
        ws = self.workspace(run_id)
        round_no = int(payload["round_no"])
        rdir = ws.round_dir(round_no)
        artifacts = dict(payload.get("artifacts") or {})
        for field_name, fname in (
            ("answer_text", "answer.md"),
            ("summary_text", "summary.md"),
            ("review_text", "review.md"),
            ("accept_text", "accept.md"),
            ("feedback_text", "feedback.md"),
        ):
            if payload.get(field_name):
                (rdir / fname).write_text(str(payload[field_name]), encoding="utf-8")
                artifacts[fname[:-3]] = f"rounds/round-{round_no:02d}/{fname}"
        row = self.store.upsert_round(
            run_id,
            round_no,
            role=str(payload.get("role") or run["kind"]),
            agent=str(payload.get("agent") or "agent"),
            status=str(payload.get("status") or "done"),
            verdict=payload.get("verdict"),
            commit_sha=payload.get("commit_sha"),
            archive_branch=payload.get("archive_branch"),
            summary=payload.get("summary"),
            metrics=payload.get("metrics") or {},
            feedback=payload.get("feedback"),
            timed_out=bool(payload.get("timed_out", False)),
            artifacts=artifacts,
            started_at=payload.get("started_at"),
            ended_at=payload.get("ended_at") or (now() if payload.get("status") in {"done", "kept", "reverted", "failed", "timeout"} else None),
        )
        rounds = self.store.list_rounds(run_id)
        merge_summary: dict[str, Any] = {
            "current_round": max((int(x["round_no"]) for x in rounds), default=round_no),
            "active_agent": row.get("agent"),
            "last_verdict": row.get("verdict") or (run.get("summary") or {}).get("last_verdict"),
            "headline": row.get("summary") or (run.get("summary") or {}).get("headline"),
        }
        if run["kind"] == "relay":
            merge_summary["kept_count"] = sum(1 for x in rounds if x.get("verdict") == "KEPT")
            merge_summary["reverted_count"] = sum(1 for x in rounds if x.get("verdict") == "REVERTED")
        if payload.get("phase"):
            merge_summary["phase"] = payload["phase"]
        if payload.get("ac_done") is not None:
            merge_summary["ac_done"] = payload["ac_done"]
        if payload.get("ac_total") is not None:
            merge_summary["ac_total"] = payload["ac_total"]
        if payload.get("needs_human_reason"):
            merge_summary["needs_human_reason"] = payload["needs_human_reason"]
        new_status = payload.get("run_status")
        self.store.update_run(run_id, status=new_status, merge_summary=merge_summary)
        return row

    def _run_acceptance(self, run: dict[str, Any], out_file: Path, ws: RunWorkspace) -> tuple[bool, str]:
        cfg = run.get("config") or {}
        cmd = str(cfg.get("accept_cmd") or "").strip()
        if not cmd:
            text = "未配置自动验收命令（默认通过）。\n"
            out_file.write_text(text, encoding="utf-8")
            return True, text
        executor = cfg.get("accept_executor") or "local"
        host = str(cfg.get("host") or "").strip()
        remote = bool(host and not is_local_host(host))
        cwd = run["cwd"]
        target_note = cfg.get("accept_machine") or ("auto-pool" if executor == "flow" else (host or "local"))
        ws.append_log(f"[accept] agent_host={host or 'local'} executor={executor} target={target_note} cmd={cmd}")
        if executor == "flow":
            flow_args = ["run", "--project", run.get("project") or Path(cwd.rstrip("/")).name, "--here"]
            if cfg.get("accept_machine"):
                flow_args += ["--machine", str(cfg["accept_machine"])]
            if cfg.get("accept_slot"):
                flow_args += ["--slot", str(cfg["accept_slot"])]
            if cfg.get("accept_threads"):
                flow_args += ["--threads", str(cfg["accept_threads"])]
            if cfg.get("accept_mem"):
                flow_args += ["--mem", str(cfg["accept_mem"])]
            flow_args += ["--", *shlex.split(cmd)]
            if remote:
                remote_cmd = f'cd {remote_cd_expr(cwd)} && "$HOME/curryflow/machines/flow" ' + " ".join(shlex.quote(a) for a in flow_args)
                argv = [*ssh_base(host), remote_cmd]
                run_cwd = None
            else:
                flow = os.environ.get("CF_FLOW_BIN") or str(Path.home() / "curryflow/machines/flow")
                argv = [flow, *flow_args]
                run_cwd = cwd
        else:
            if remote:
                argv = [*ssh_base(host), f"cd {remote_cd_expr(cwd)} && {cmd}"]
                run_cwd = None
            else:
                argv = ["/bin/sh", "-lc", cmd]
                run_cwd = cwd
        try:
            p = subprocess.run(argv, cwd=run_cwd, capture_output=True, text=True, timeout=3600)
            output = (p.stdout or "") + (("\n" + p.stderr) if p.stderr else "")
            ok = p.returncode == 0
        except (OSError, subprocess.SubprocessError) as exc:
            output = f"acceptance error: {exc}\n"
            ok = False
        header = f"command: {cmd}\ntarget: {executor} ({target_note})\nstatus: {'PASS' if ok else 'FAIL'}\n\n"
        out_file.write_text(header + output, encoding="utf-8")
        ws.append_log(f"[accept] {'PASS' if ok else 'FAIL'}")
        return ok, output

    def _ensure_branch(self, cwd: str, branch: str, ws: RunWorkspace, *, host: str | None = None) -> str | None:
        head = _git(cwd, "rev-parse", "HEAD", host=host)
        if head.returncode != 0:
            return None
        cur = _git(cwd, "symbolic-ref", "--short", "-q", "HEAD", host=host).stdout.strip()
        if branch and cur != branch:
            chk = _git(cwd, "rev-parse", "--verify", branch, host=host)
            if chk.returncode == 0:
                _git(cwd, "checkout", branch, host=host)
            else:
                _git(cwd, "checkout", "-b", branch, host=host)
            ws.append_log(f"[git] switched to branch {branch}")
        return _git(cwd, "rev-parse", "HEAD", host=host).stdout.strip()

    def _run_relay(self, run_id: str, stop_event: threading.Event) -> None:
        try:
            run = self.store.get_run(run_id) or {}
            cfg = run.get("config") or {}
            ws = self.workspace(run_id)
            cwd = run["cwd"]
            host = str(cfg.get("host") or "").strip()
            agents: list[str] = cfg.get("agents") or ["codex", "agy"]
            max_rounds = int(cfg.get("max_rounds") or 10)
            turn_minutes = int(cfg.get("turn_minutes") or 20)
            stall_limit = int(cfg.get("stall_limit") or 3)
            branch = str(cfg.get("branch") or "relay/task")
            slug = branch.replace("/", "-")
            existing_rounds = self.store.list_rounds(run_id)
            start_round = max((int(r["round_no"]) for r in existing_rounds), default=0) + 1
            stalled = int((run.get("summary") or {}).get("stalled_streak") or 0)
            kept = int((run.get("summary") or {}).get("kept_count") or 0)
            reverted = int((run.get("summary") or {}).get("reverted_count") or 0)

            self._ensure_branch(cwd, branch, ws, host=host)

            for round_no in range(start_round, max_rounds + 1):
                if stop_event.is_set():
                    break
                agent = agents[(round_no - 1) % len(agents)]
                rdir = ws.round_dir(round_no)
                base_sha = _git(cwd, "rev-parse", "HEAD", host=host).stdout.strip() or "HEAD"
                self.store.upsert_round(run_id, round_no, role="relay", agent=agent, status="running", started_at=now())
                self.store.update_run(
                    run_id,
                    status="running",
                    merge_summary={
                        "phase": "running_turn",
                        "current_round": round_no,
                        "active_agent": agent,
                        "headline": f"第 {round_no} 轮 · {agent} 执行中",
                    },
                )
                ws.append_log(f"\n=== Relay Turn {round_no} ({agent} @ {host or 'local'}) ===")
                steers = ws.consume_pending_steers()
                prompt = build_relay_prompt(
                    round_no=round_no,
                    cwd=cwd,
                    branch=branch,
                    minutes=turn_minutes,
                    spec_text=ws.read_spec(),
                    rounds=self.store.list_rounds(run_id)[:-1],
                    steers=steers,
                )
                res = run_agent_role(
                    agent,
                    prompt,
                    cwd=cwd,
                    out_dir=rdir,
                    timeout_sec=turn_minutes * 60,
                    stop_event=stop_event,
                    host=host,
                    task_title=f"relay {cfg.get('name') or run_id} 第 {round_no} 轮",
                    keep_open=False,
                    on_log=ws.append_log,
                )
                if res["cancelled"]:
                    break

                quarantined = sanitize_git_worktree(cwd, ws.quarantine_dir, host=host)
                if quarantined:
                    ws.append_log(f"[hygiene] quarantined stray files out of git: {', '.join(quarantined)}")

                dirty = _git(cwd, "status", "--porcelain", host=host).stdout.strip()
                one_line = parse_first_line_summary(res["answer"])
                artifacts = {
                    "prompt": f"rounds/round-{round_no:02d}/prompt.md",
                    "answer": f"rounds/round-{round_no:02d}/answer.md",
                    "stream": f"rounds/round-{round_no:02d}/stream.log",
                }
                if not dirty:
                    stalled += 1
                    failed_launch = bool(res.get("error") or (res["exit_code"] != 0 and not res["timed_out"]))
                    err_summary = f"Agent 启动/执行失败：{str(res.get('error') or ('exit ' + str(res['exit_code'])))[:180]}"
                    if failed_launch:
                        ws.append_log(f"[error] {err_summary}")
                    self.store.upsert_round(
                        run_id,
                        round_no,
                        role="relay",
                        agent=agent,
                        status="failed" if failed_launch else "done",
                        verdict="ERROR" if failed_launch else "NO_CHANGES",
                        commit_sha=base_sha,
                        summary=err_summary if failed_launch else f"无代码改动 · {one_line}",
                        timed_out=res["timed_out"],
                        artifacts=artifacts,
                        ended_at=now(),
                    )
                else:
                    _git(cwd, "add", "-A", host=host)
                    _git(cwd, "commit", "-m", f"relay turn {round_no:02d} ({agent}): {one_line[:72]}", host=host)
                    new_sha = _git(cwd, "rev-parse", "HEAD", host=host).stdout.strip()
                    diff_stat = _git(cwd, "diff", "--stat", f"{base_sha}..{new_sha}", host=host).stdout
                    (rdir / "diff.stat").write_text(diff_stat, encoding="utf-8")
                    artifacts["diff"] = f"rounds/round-{round_no:02d}/diff.stat"
                    self.store.upsert_round(run_id, round_no, role="relay", agent=agent, status="accepting", commit_sha=new_sha, artifacts=artifacts)
                    self.store.update_run(run_id, merge_summary={"phase": "accepting", "headline": f"第 {round_no} 轮 · 正在验收"})
                    ok, _acc_out = self._run_acceptance(run, rdir / "accept.md", ws)
                    artifacts["accept"] = f"rounds/round-{round_no:02d}/accept.md"
                    if ok:
                        kept += 1
                        stalled = 0
                        self.store.upsert_round(
                            run_id,
                            round_no,
                            role="relay",
                            agent=agent,
                            status="kept",
                            verdict="KEPT",
                            commit_sha=new_sha,
                            summary=one_line,
                            timed_out=res["timed_out"],
                            artifacts=artifacts,
                            ended_at=now(),
                        )
                    else:
                        reverted += 1
                        stalled += 1
                        archive = f"{slug}-turn-{round_no:02d}"
                        _git(cwd, "branch", "-f", archive, new_sha, host=host)
                        _git(cwd, "reset", "--hard", base_sha, host=host)
                        self.store.upsert_round(
                            run_id,
                            round_no,
                            role="relay",
                            agent=agent,
                            status="reverted",
                            verdict="REVERTED",
                            commit_sha=new_sha,
                            archive_branch=archive,
                            summary=f"验收未通过（已归档退回）· {one_line}",
                            timed_out=res["timed_out"],
                            artifacts=artifacts,
                            ended_at=now(),
                        )

                self.store.update_run(
                    run_id,
                    merge_summary={
                        "current_round": round_no,
                        "kept_count": kept,
                        "reverted_count": reverted,
                        "stalled_streak": stalled,
                        "last_verdict": self.store.get_round(run_id, round_no).get("verdict") if self.store.get_round(run_id, round_no) else None,
                        "headline": f"完成第 {round_no}/{max_rounds} 轮 · 留下 {kept} / 退回 {reverted}",
                    },
                )
                if stalled >= stall_limit:
                    reason = f"连续 {stalled} 轮未产生有效进展，等待人工检查或修改任务约束后继续"
                    self.store.update_run(run_id, status="needs_human", merge_summary={"phase": "needs_human", "needs_human_reason": reason, "headline": reason})
                    return

            if stop_event.is_set():
                status = "paused" if run_id in self._pause_flags else "cancelled"
                self.store.update_run(run_id, status=status, merge_summary={"phase": status})
            else:
                self.store.update_run(run_id, status="passed", merge_summary={"phase": "done", "headline": f"已完成全部 {max_rounds} 轮接力（留下 {kept} / 退回 {reverted}）"})
        except Exception as exc:
            self.store.update_run(run_id, status="infra_failed", error=str(exc), merge_summary={"phase": "error", "headline": str(exc)})
        finally:
            with self._lock:
                self._threads.pop(run_id, None)
                self._stop_events.pop(run_id, None)

    def _run_rlcr(self, run_id: str, stop_event: threading.Event) -> None:
        try:
            run = self.store.get_run(run_id) or {}
            cfg = run.get("config") or {}
            ws = self.workspace(run_id)
            cwd = run["cwd"]
            host = str(cfg.get("host") or "").strip()
            builder = str(cfg.get("builder") or "claude")
            reviewer = str(cfg.get("reviewer") or "codex")
            max_rounds = int(cfg.get("max_rounds") or 12)
            turn_minutes = int(cfg.get("turn_minutes") or 30)
            full_every = int(cfg.get("full_review_every") or 5)
            stall_limit = int(cfg.get("stall_limit") or 3)
            branch = str(cfg.get("branch") or "rlcr/task")

            base_sha = (run.get("summary") or {}).get("base_sha") or self._ensure_branch(cwd, branch, ws, host=host) or "HEAD"
            self.store.update_run(run_id, merge_summary={"base_sha": base_sha})

            existing_rounds = self.store.list_rounds(run_id)
            start_round = max((int(r["round_no"]) for r in existing_rounds), default=-1) + 1
            stalled = int((run.get("summary") or {}).get("stalled_streak") or 0)

            for round_no in range(start_round, max_rounds):
                if stop_event.is_set():
                    break
                rdir = ws.round_dir(round_no)
                prev_sha = _git(cwd, "rev-parse", "HEAD", host=host).stdout.strip() or base_sha
                recent_commits = _git(cwd, "log", "--oneline", "-10", host=host).stdout.strip()
                prev_feedback = ""
                if round_no > 0:
                    pf = ws.round_dir(round_no - 1) / "feedback.md"
                    if pf.is_file():
                        prev_feedback = pf.read_text(encoding="utf-8", errors="replace")

                drift = stalled >= 2
                self.store.upsert_round(run_id, round_no, role="builder", agent=builder, status="running", started_at=now())
                self.store.update_run(
                    run_id,
                    status="running",
                    merge_summary={
                        "phase": "drift_fix" if drift else "building",
                        "current_round": round_no,
                        "active_agent": builder,
                        "headline": f"第 {round_no} 轮 · 全新 Builder ({builder}) {'漂移修复中' if drift else '开发中'}",
                    },
                )
                ws.append_log(f"\n=== RLCR Round {round_no} Fresh Builder ({builder} @ {host or 'local'}) ===")
                steers = ws.consume_pending_steers()
                b_prompt = build_rlcr_builder_prompt(
                    round_no=round_no,
                    cwd=cwd,
                    branch=branch,
                    spec_text=ws.read_spec(),
                    tracker_text=ws.read_tracker(),
                    prev_feedback=prev_feedback,
                    drift=drift,
                    stalled_streak=stalled,
                    steers=steers,
                    summary_path=rdir / "summary.md",
                    tracker_path=ws.tracker_path,
                    turn_minutes=turn_minutes,
                    recent_commits=recent_commits,
                )
                # Every RLCR round starts a brand-new Builder session (no context snowballing).
                b_res = run_agent_role(
                    builder,
                    b_prompt,
                    cwd=cwd,
                    out_dir=rdir,
                    timeout_sec=turn_minutes * 60,
                    stop_event=stop_event,
                    host=host,
                    task_title=f"rlcr {cfg.get('name') or run_id} 第 {round_no} 轮",
                    keep_open=False,
                    reuse_dispatch=None,
                    on_log=ws.append_log,
                )
                if b_res["cancelled"]:
                    break

                (rdir / "summary.md").write_text(b_res["answer"], encoding="utf-8")
                quarantined = sanitize_git_worktree(cwd, ws.quarantine_dir, host=host)
                if quarantined:
                    ws.append_log(f"[hygiene] quarantined stray files out of git: {', '.join(quarantined)}")

                dirty = _git(cwd, "status", "--porcelain", host=host).stdout.strip()
                one_line = parse_first_line_summary(b_res["answer"])
                if dirty:
                    _git(cwd, "add", "-A", host=host)
                    _git(cwd, "commit", "-m", f"rlcr round {round_no}: {one_line[:72]}", host=host)
                head_sha = _git(cwd, "rev-parse", "HEAD", host=host).stdout.strip() or prev_sha
                diff_stat = _git(cwd, "diff", "--stat", f"{prev_sha}..{head_sha}", host=host).stdout
                (rdir / "diff.stat").write_text(diff_stat, encoding="utf-8")

                artifacts = {
                    "prompt": f"rounds/round-{round_no:02d}/prompt.md",
                    "summary": f"rounds/round-{round_no:02d}/summary.md",
                    "stream": f"rounds/round-{round_no:02d}/stream.log",
                    "diff": f"rounds/round-{round_no:02d}/diff.stat",
                }
                self.store.upsert_round(run_id, round_no, role="builder", agent=builder, status="accepting", commit_sha=head_sha, summary=one_line, artifacts=artifacts)
                self.store.update_run(run_id, merge_summary={"phase": "accepting", "headline": f"第 {round_no} 轮 · 正在验收"})
                accept_ok, accept_text = self._run_acceptance(run, rdir / "accept.md", ws)
                artifacts["accept"] = f"rounds/round-{round_no:02d}/accept.md"

                if stop_event.is_set():
                    break

                # Fresh read-only reviewer
                self.store.upsert_round(run_id, round_no, role="review", agent=reviewer, status="reviewing", artifacts=artifacts)
                self.store.update_run(run_id, merge_summary={"phase": "reviewing", "active_agent": reviewer, "headline": f"第 {round_no} 轮 · 新评审 ({reviewer}) 审查中"})
                ws.append_log(f"\n=== RLCR Round {round_no} Reviewer ({reviewer} @ {host or 'local'}) ===")
                rev_dir = rdir / "review"
                is_full = full_every > 0 and round_no > 0 and round_no % full_every == 0
                r_prompt = build_rlcr_reviewer_prompt(
                    round_no=round_no,
                    cwd=cwd,
                    base_sha=base_sha,
                    prev_sha=prev_sha,
                    spec_text=ws.read_spec(),
                    tracker_text=ws.read_tracker(),
                    summary_text=b_res["answer"],
                    accept_text=accept_text,
                    diff_stat=diff_stat,
                    full_review=is_full,
                )
                r_res = run_agent_role(
                    reviewer,
                    r_prompt,
                    cwd=cwd,
                    out_dir=rev_dir,
                    timeout_sec=min(turn_minutes * 60, 1200),
                    stop_event=stop_event,
                    host=host,
                    task_title=f"rlcr {cfg.get('name') or run_id} 第 {round_no} 轮评审",
                    keep_open=False,
                    on_log=ws.append_log,
                )
                if r_res["cancelled"]:
                    break

                # Guard: reviewer must be strictly read-only.
                rev_dirty = _git(cwd, "status", "--porcelain", host=host).stdout.strip()
                if rev_dirty:
                    ws.append_log("[guard] reviewer modified worktree; reverting reviewer edits")
                    _git(cwd, "checkout", "--", ".", host=host)
                    sanitize_git_worktree(cwd, ws.quarantine_dir, host=host)

                review_text = r_res["answer"]
                (rdir / "review.md").write_text(review_text, encoding="utf-8")
                (rdir / "feedback.md").write_text(review_text, encoding="utf-8")
                artifacts["review"] = f"rounds/round-{round_no:02d}/review.md"
                artifacts["feedback"] = f"rounds/round-{round_no:02d}/feedback.md"

                parsed = parse_review_verdict(review_text)
                verdict = parsed["verdict"]
                if verdict == "COMPLETE" and not accept_ok:
                    verdict = "STALLED"
                if verdict in {"STALLED", "REGRESSED"}:
                    stalled += 1
                elif verdict in {"ADVANCED", "COMPLETE"}:
                    stalled = 0

                self.store.upsert_round(
                    run_id,
                    round_no,
                    role="builder",
                    agent=f"{builder} → {reviewer}",
                    status="done",
                    verdict=verdict,
                    commit_sha=head_sha,
                    summary=one_line,
                    metrics={"accept_ok": accept_ok, "ac_done": parsed["ac_done"], "ac_total": parsed["ac_total"]},
                    feedback=review_text[:4000],
                    timed_out=b_res["timed_out"],
                    artifacts=artifacts,
                    ended_at=now(),
                )
                self.store.update_run(
                    run_id,
                    merge_summary={
                        "current_round": round_no,
                        "last_verdict": verdict,
                        "stalled_streak": stalled,
                        "ac_done": parsed["ac_done"],
                        "ac_total": parsed["ac_total"],
                        "headline": f"第 {round_no} 轮完成 · 判决 {verdict}",
                    },
                )

                if verdict == "COMPLETE" and accept_ok:
                    self.store.update_run(run_id, status="passed", merge_summary={"phase": "complete", "headline": f"计划达成（第 {round_no} 轮 COMPLETE，验收通过）"})
                    return
                if verdict == "STOP" or stalled >= stall_limit:
                    reason = "评审建议停止（STOP）" if verdict == "STOP" else f"连续 {stalled} 轮停滞/倒退，需人工介入"
                    self.store.update_run(run_id, status="needs_human", merge_summary={"phase": "needs_human", "needs_human_reason": reason, "headline": reason})
                    return

            if stop_event.is_set():
                status = "paused" if run_id in self._pause_flags else "cancelled"
                self.store.update_run(run_id, status=status, merge_summary={"phase": status})
            else:
                reason = f"达到最大轮数上限（{max_rounds} 轮），等待人工决定是否继续"
                self.store.update_run(run_id, status="needs_human", merge_summary={"phase": "needs_human", "needs_human_reason": reason, "headline": reason})
        except Exception as exc:
            self.store.update_run(run_id, status="infra_failed", error=str(exc), merge_summary={"phase": "error", "headline": str(exc)})
        finally:
            with self._lock:
                self._threads.pop(run_id, None)
                self._stop_events.pop(run_id, None)

    def shutdown(self) -> None:
        with self._lock:
            for ev in self._stop_events.values():
                ev.set()
