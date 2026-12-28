# curryFlow：多机算力池、统一控制面与零污染 Agent 编排基础设施

将 **纯 Docker 拓扑调度机器池（`flow` / `beat` / `status`）**、**统一控制面（`cf daemon` + 移动端自适应 Web 控制台）**、**长任务 Agent 编排（`RLCR` / `Relay`）** 与 **同源工程文档（`curryPlan`）** 整合进同一套轻量、无远端守护进程的基础设施。

**中文** | [English](README_EN.md) | [官网 currygpu.com](https://currygpu.com) | [知乎专栏](https://www.zhihu.com/column/c_2045062272595318728)

[![License: MIT](https://img.shields.io/badge/License-MIT-blue.svg)](LICENSE)
[![Version: v0.3.1](https://img.shields.io/badge/Version-v0.3.1-008080.svg)](VERSION)
[![Runtime: Pure Docker](https://img.shields.io/badge/Runtime-Pure%20Docker%20(Zero%20Daemon)-2496ED.svg)](templates/pool/flow)
[![Topology: NUMA & L3](https://img.shields.io/badge/Topology-NUMA%20%7C%20L3%20CCD%20%7C%20Cores-orange.svg)](templates/pool/beat)
[![Website: currygpu.com](https://img.shields.io/badge/Website-currygpu.com-1D428A.svg)](https://currygpu.com)
[![Zhihu: Column](https://img.shields.io/badge/Zhihu-%E7%9F%A5%E4%B9%8E%E4%B8%93%E6%A0%8F-0066FF.svg)](https://www.zhihu.com/column/c_2045062272595318728)

---

## 核心能力全景

`curryFlow`（`v0.3.1`）面向多机异构算力环境下的高频编译、硬件仿真、大规模回归与多 Agent 协作开发，提供四层紧密咬合的能力：

1. **统一控制面（`cf daemon` + 桌面/移动端 Web 控制台）**
   - **实时机器遥测**：对接每分钟 `beat` 心跳（`status.json`），实时展示每台机器的**实测 CPU 忙核 / Load、宿主机真实内存占用、GPU 利用率与显存、磁盘余量、心跳新鲜度与异常告警**；专用槽位直接标注用途（如 `专供 rtlsim`），敏感配置（SSH/环境变量/代理）后端脱敏，绝不泄漏到浏览器。
   - **单作业资源透视与命令解读**：每条作业直接展示**申请线程/核集、槽位配置上限、运行期实时 CPU/内存/进程数、结束后 cgroup 峰值内存与配额占比**；复杂 shell / `cargo test` / `ci/accept` 命令自动提炼为中文标题与参数拆解标签，并支持一键复制原始命令与快速日志查看。
   - **按状态清晰分组 + 新起点水位**：作业自动按 `运行中/排队中 → 失败/异常 → 已完成 → 已取消` 分区呈现；支持 `cf reset` 设置 `reconcile_since` 同步基线，杜绝历史噪音回流。
   - **桌面与手机/平板一致体验**：采用 `currygpu.com` 配色体系（深海蓝 `#0A1428`、皇家蓝 `#1D428A`、冠军金 `#FFC72C`，浅色/深色双主题），移动端自动切换底部 5 键导航栏；增量 SSE 推送 + 防抖 + 代理透传（`site/control/server.py`）。

2. **零仓库污染的长任务 Agent 编排（`RLCR` & `Relay`）**
   - **仓库外任务定义（Out-of-Tree `spec.md`）**：无论是 `RLCR` 的 `plan.md` / `tracker.md`，还是 `Relay` 的 `TASK.md`，统一保存在 `~/.local/state/curryflow/runs/<run-id>/spec.md`（带不可变基线 `spec.orig.md` 与 `spec.history/`），**永远不进入目标 Git 仓库**；每轮通过内联 Prompt 投递给沙箱内 Agent，并在自动提交前经防污染闸门（`sanitize_git_worktree`）拦截任何误建文档。
   - **`RLCR`（固定计划推进）**：单一 Builder 持续推进 + 每轮验收 + 全新只读 Reviewer 独立评判（`ADVANCED` / `STALLED` / `REGRESSED` / `COMPLETE` 与 AC 覆盖率）；连续 2 轮停滞自动触发漂移修复，连续 3 轮进入 `needs_human` 等待人工拍板或 Steer 注入。
   - **`Relay`（多模型接力优化）**：2–3 个模型（`claude` / `codex` / `agy` 等）轮流全新会话推进，单轮超时硬切，自动运行验收——通过则留下（`KEPT`），失败则打存档分支并回滚基线（`REVERTED`），自动维护精简「已测事实」表。
   - **Web / CLI / 聊天双向打通**：既可从 Web 控制台或 `cf rlcr` / `cf relay` 直接驱动执行、暂停/恢复、在线改 `spec.md`（下轮生效）和 Steer 人工干预，也可在聊天会话用 `--external-only` + `record` 实时上屏监控。

3. **无远端守护进程的纯 Docker 拓扑调度器（`flow` / `beat` / `status`）**
   - **SSH + `flock` 互斥账本**：无需在算力机部署常驻 executor；结合目标机真实 Socket / NUMA / L3 CCD / 物理核与超线程拓扑动态切出互不重叠的 `cpuset` 和内存配额，起一次性 Docker 容器执行作业；退出或 `flow cancel` 时由内核 cgroup 彻底回收整棵进程树，零孤儿残留。
   - **共享机授权边界 & Mac 原生执行**：每台机器在私有 `machines.json` 中声明 `pool.cpus` / `pool.mem` / `pool.gpus` 与预设 `slots`；支持自动排队（`q:...`）与内存峰值统计；Mac 节点标 `"runtime": "native"`，低优先级原生运行，保持同一套命令与账本。

4. **分阶段洁净验收（`ci/accept`）、同源文档（`curryPlan`）与统一 Skill（`SKILL.md`）**
   - 项目级 `ci/accept` 强制所有构建与测试派生物落入 `.build/`，支持 `--plan <files>` 按改动风险筛阶段；
   - 仓库 `docs/*.html` 经 `tools/publish-docs --check` 静态校验后同源发布到 `curryPlan`；
   - `SKILL.md` 作为多机调度、控制面、RLCR 与 Relay 的唯一统一 Coding Agent 技能入口。

---

## 架构全景

```text
  Web 控制台（桌面 / 手机 PWA） · CLI（bin/cf） · Coding Agent（SKILL.md）
         │
         ▼
  ┌─────────────────────────────────────────────────────────────────────┐
  │  本机控制面 cf daemon（SQLite · Durable Commands · 增量 SSE）        │
  │  ├─ 仓库外运行目录 ~/.local/state/curryflow/runs/<run-id>/          │
  │  │    spec.md / spec.orig.md / tracker.md / steer.jsonl / rounds/   │
  │  ├─ 内置 Flow Runtime：RLCR（Builder+新Reviewer） / Relay（多模型接力）│
  │  ├─ FlowReconciler：同步机器池作业 + 峰值内存（受 reconcile_since 保护）│
  │  └─ MachineInventory：聚合 beat 实时心跳（CPU/RAM/GPU/盘）与槽位上限  │
  └───────────────────────────────┬─────────────────────────────────────┘
                                  │
       ┌──────────────────────────┴──────────────────────────┐
       ▼                                                     ▼
  机器池（flow · SSH + flock · 零远端 executor）         curryPlan 站点
  ├─ Linux：NUMA/L3 切核一次性 Docker 容器               ├─ 汇聚 beat 每分钟心跳 status.json
  ├─ Mac：native 低优先级看管进程                        ├─ 托管公网控制面 proxy（site/control）
  └─ 退出/取消由 cgroup 彻底回收进程树                   └─ 自动同步各仓库 docs/*.html 与推送通知
```

---

## 快速上手

### 1. 克隆并链接统一 Skill

```bash
git clone https://github.com/curryGPU/curryFlow.git ~/code/curryFlow

# 注册为唯一的 curryflow 技能入口（含机器池、控制面、RLCR 与 Relay）
mkdir -p ~/.agents/skills
ln -s ~/code/curryFlow ~/.agents/skills/curryflow
```

### 2. 启动控制面与常用 CLI

```bash
cd ~/code/curryFlow

# 启动本地 Web 控制面并打开浏览器（默认仅监听 127.0.0.1）
./bin/cf web

# 或作为后台 daemon 启动（供 site/control/server.py 或本机常驻使用）
CF_HOME=~/.local/state/curryflow ./bin/cf daemon --host 127.0.0.1 --port 43123

# 派发一条机器池作业
./bin/cf run --executor flow --project demo --source here -- ci/accept --stage syntax

# 启动一条仓库外 spec.md 的 RLCR 或 Relay 编排
./bin/cf rlcr start --name feat-x --project demo --cwd /path/to/repo \
  --builder claude --reviewer codex --accept "./ci/accept" --spec-file /tmp/plan.md
./bin/cf relay start --name perf-opt --project demo --cwd /path/to/repo \
  --agents codex,agy --turn-minutes 20 --max-rounds 10 --accept "./ci/accept" --spec-file /tmp/task.md

# 查看运行状态 / 详情 / 重置新起点同步基线
./bin/cf status
./bin/cf inspect <RUN-ID>
./bin/cf reset
```

如需在远程 `curryPlan`（支持手机/平板 PWA）访问控制面，可启动透明代理前端 `site/control/server.py` 并通过 SSH 反向隧道连接：

```bash
CF_DAEMON_URL=http://127.0.0.1:43123 \
CF_HOME=~/.local/state/curryflow \
CF_CONTROL_HOME=~/.local/state/curryflow/control \
CF_CONTROL_PORT=8767 \
python3 site/control/server.py
```

### Research 候选比较

用 [Research](RESEARCH.md) 从相同 Git 提交并行生成候选，串行比较实测指标。最后用独立输入验证入围者，保留每轮假设、淘汰原因和可应用补丁。先按项目调整[配置模板](templates/research.json)，再从网页发起或使用 CLI。

```sh
./bin/cf research start --cwd /path/to/project --config /path/to/research.json
./bin/cf inspect <RUN-ID>
```

### 3. 初始化私有机器池仓库（`machines`）

敏感的机器主机名、SSH 别名、授权核池与项目路径**不进入公开仓库**，存放在你自己的私有 `machines` 仓库（例如 `~/curryflow/machines`）中：

```bash
mkdir -p ~/curryflow/machines
cp ~/code/curryFlow/templates/pool/{flow,beat,status,mac-agents} ~/curryflow/machines/
chmod +x ~/curryflow/machines/{flow,beat,status,mac-agents}
```

在 Linux 算力节点构建标准容器镜像与可选的只读工具目录 `/opt/tools`：

```bash
cd ~/code/curryFlow/templates/pool/container
./make-image.sh
./make-tools.sh --deps-dir ~/deps
```

使用 `beat --probe` 采集物理拓扑后写入 `machines/machines.json`：

```json
{
  "machines": {
    "epyc-01": {
      "ssh": "epyc-01",
      "runtime": "docker",
      "auto": true,
      "pool": {
        "cpus": "0-63",
        "mem": "256GiB",
        "gpus": [],
        "image": "curry-pool-24.04"
      },
      "slots": {
        "s0": { "threads": 32, "mem": "128GiB" }
      }
    }
  },
  "projects": {
    "demo": {
      "repo": "git@github.com:your-org/demo.git",
      "home": "~/code/demo"
    }
  }
}
```

直接使用 `flow` 在机器池调度容器作业（所有作业自动同步进 `cf` 控制面）：

```bash
cd ~/curryflow/machines

# 按授权核池动态切核，或指定命名槽位运行
./flow run --machine epyc-01 --slot s0 --project demo --threads 32 --mem 128GiB --here -- ci/accept --stage build
./flow run --project demo --threads 16 --mem 32GiB --here -- ci/accept   # 不点名：自动选机或排队

# 查看作业、实时日志、等待或一键回收 cgroup 进程树
./flow ls
./flow log epyc-01:<job-id> -n 200
./flow wait epyc-01:<job-id>
./flow cancel epyc-01:<job-id>
```

### 4. 为项目接入分阶段验收与同源文档

```bash
cp ~/code/curryFlow/templates/ci/accept ./ci/accept
cp ~/code/curryFlow/templates/project/publish-docs ./tools/publish-docs
cp ~/code/curryFlow/templates/project/AGENTS.md ./AGENTS.md
chmod +x ./ci/accept ./tools/publish-docs

./tools/publish-docs --check
```

---

## 核心组件一览

| 组件 | 路径 | 职责与核心特性 |
| :--- | :--- | :--- |
| **控制面核心** | [`cf/`](cf/) | `store.py`（SQLite 状态/轮次/命令队列）、`agents.py`（仓库外 `spec.md` + 防污染闸门 + RLCR/Relay 编排器）、`machines.py`（脱敏拓扑 + 实时 `beat` 遥测）、`reconcile.py`（带基线水位的作业与峰值内存同步）、`runtime.py`、`server.py`、`cli.py` |
| **Web 控制面** | [`web/control/index.html`](web/control/index.html) & [`site/control/`](site/control/) | `currygpu.com` 配色、浅/深双主题、移动端 5 键底部导航、命令中文解读、作业资源开销与槽位上限、RLCR/Relay 面板与在线 `spec.md`/Steer 编辑；`site/control/server.py` 提供透明代理 |
| **拓扑调度器** | [`templates/pool/flow`](templates/pool/flow) | SSH + `flock` 拓扑切核调度，Linux 一次性 Docker 容器 / Mac 原生进程，支持排队、超额内存保护与峰值采样 |
| **心跳与状态汇总** | [`templates/pool/beat`](templates/pool/beat) & [`status`](templates/pool/status) | 每分钟采集 CPU 忙核、Load、内存、Swap、磁盘、GPU 与容器快照；`beat --probe` 自动探测物理拓扑 |
| **标准构建容器** | [`templates/pool/container/`](templates/pool/container/) | 统一 Ubuntu 24.04 构建/仿真镜像与离线工具链脚本 |
| **分阶段验收骨架** | [`templates/ci/accept`](templates/ci/accept) | 强制 `.build/` 产物隔离与 `--plan` 风险分级筛选 |
| **工程文档与站点** | [`site/`](site/) & [`bin/planpub`](bin/planpub) | `curryPlan` PWA 外壳与 Service Worker（`shell/`）、评论/Web Push（`server/`）、只读源码问答桥（`dsh/`） |
| **统一 Agent Skill** | [`SKILL.md`](SKILL.md) & [`curryplan.md`](curryplan.md) | 多机开发、统一控制面、RLCR、Relay 与同源文档的唯一技能规范 |

---

## 安全与隐私隔离原则

`curryFlow` 严格隔离**公开基础设施代码**与**私有运维配置**：

- **零凭据入库**：GitHub Token 仅存本机 `~/.config/curryflow/github-token`（权限 `600`）；`cf daemon` 写操作通过 durable command queue 执行，强制校验会话/服务密钥、CSRF、幂等键和乐观锁版本号。
- **零敏感拓扑外泄**：`cf/machines.py` 仅向浏览器输出脱敏后的算力容量、槽位与遥测指标，不发送 `env`、`ssh`、`proxy` 或内部 IP；`web.key` 仅本机可见。
- **零任务文档污染代码库**：`rlcr` / `relay` 的 `spec.md`、`tracker.md`、`steer.jsonl` 与轮次产物全部存放在 `~/.local/state/curryflow/runs/`，提交前由 `sanitize_git_worktree` 兜底拦截。

---

## 自检与测试

```bash
# 运行全部控制面、RLCR/Relay 防污染与遥测合并单元测试
python3 -m unittest discover -s tests -v

# 运行文档校验、Shell/Python 语法与隐私静态门禁
./ci/accept
```

---

## 目录结构

```text
.
├── LICENSE                     # MIT 开源许可协议
├── VERSION                     # 语义化版本号（0.3.1）
├── README.md                   # 中文说明文档
├── README_EN.md                # 英文说明文档
├── SKILL.md                    # 统一 curryFlow 技能规范（多机 + 控制面 + RLCR + Relay）
├── curryplan.md                # curryPlan 同源文档排版、发布与通知规范
├── bin/
│   ├── cf                      # CurryFlow 控制面 CLI 入口
│   └── planpub                 # 独立页面目录发布脚本
├── cf/
│   ├── agents.py               # 仓库外 spec.md、防污染闸门、RLCR / Relay 运行器
│   ├── ci.py                   # 项目 ci/accept --plan 适配器
│   ├── cli.py                  # cf 命令行接口（web/daemon/run/rlcr/relay/reset/...）
│   ├── flows.py                # @flow 装饰器与 FlowRegistry
│   ├── machines.py             # 机器拓扑脱敏与 beat 实时心跳遥测聚合
│   ├── reconcile.py            # 机器池作业与峰值内存同步（带 reconcile_since 基线）
│   ├── runtime.py              # 本机与机器池作业执行器、日志缓存
│   ├── server.py               # REST API、增量 SSE 与 durable command 处理
│   └── store.py                # SQLite 持久化层（runs/rounds/steps/commands/audit/meta）
├── web/
│   └── control/index.html      # 单源桌面/移动端控制面前端
├── tests/                      # 单元测试套件（control plane / agents / reconcile / server）
├── ci/
│   └── accept                  # curryFlow 自身分阶段验收与隐私静态门禁
├── docs/
│   ├── pages.json              # curryFlow 自身架构页映射
│   ├── control/index.html      # 控制面架构文档页
│   └── flow/index.html         # 机器池调度架构页
├── tools/
│   └── publish-docs            # 文档校验与同步脚本
├── templates/
│   ├── ci/accept               # 项目级分阶段验收模板
│   ├── project/                # AGENTS.md / .gitignore / publish-docs 项目模板
│   ├── curryplan/              # 页面 / 方案 / 机器监控页模板
│   └── pool/                   # flow / beat / status / mac-agents 与标准构建容器
└── site/
    ├── control/                # 公网控制面透明代理（server.py）与发布页（public.html）
    ├── shell/                  # curryPlan PWA 外壳、主题与 Service Worker（sw.js）
    ├── server/                 # 评论、讨论与 Web Push（RFC 8291/8292）后端
    ├── dsh/                    # bwrap 只读沙箱源码问答桥接
    └── test/                   # Web Push 端到端测试套件
```

---

## 参与贡献

欢迎通过 Issue 或 Pull Request 参与改进：

1. 提交前请在仓库根目录运行 `python3 -m unittest discover -s tests -v` 与 `./ci/accept`，确保全部测试、文档校验与隐私扫描通过。
2. 请勿在提交、示例配置或测试数据中包含任何真实服务器 IP、私有域名、SSH 主机名、本地用户名路径、内部项目代号或访问令牌。

---

## 相关链接

- **项目官网**：[https://currygpu.com](https://currygpu.com)
- **知乎技术专栏**：[https://www.zhihu.com/column/c_2045062272595318728](https://www.zhihu.com/column/c_2045062272595318728)

---

## 开源协议

本项目基于 **[MIT License](LICENSE)** 开源。
