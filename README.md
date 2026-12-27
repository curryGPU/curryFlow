# curryFlow：多机执行、Flow 控制面与同源工程文档基础设施

底层机器执行继续使用 `SSH + flock + Docker cgroup`，上层新增 `cf daemon` 控制面、SQLite 运行记录、Web/CLI/Control 多前端、Flow 编排、分阶段验收和同源 curryPlan 文档与机器监控。

**中文** | [English](README_EN.md) | [官网 currygpu.com](https://currygpu.com) | [知乎专栏](https://www.zhihu.com/column/c_2045062272595318728)

[![License: MIT](https://img.shields.io/badge/License-MIT-blue.svg)](LICENSE)
[![Version: v0.3.0](https://img.shields.io/badge/Version-v0.3.0-008080.svg)](VERSION)
[![Runtime: Pure Docker](https://img.shields.io/badge/Runtime-Pure%20Docker%20(Zero%20Daemon)-2496ED.svg)](templates/pool/flow)
[![Topology: NUMA & L3](https://img.shields.io/badge/Topology-NUMA%20%7C%20L3%20CCD%20%7C%20Cores-orange.svg)](templates/pool/beat)
[![Website: currygpu.com](https://img.shields.io/badge/Website-currygpu.com-1D428A.svg)](https://currygpu.com)
[![Zhihu: Column](https://img.shields.io/badge/Zhihu-%E7%9F%A5%E4%B9%8E%E4%B8%93%E6%A0%8F-0066FF.svg)](https://www.zhihu.com/column/c_2045062272595318728)

---

## 控制面快速入口

当前仓库提供统一的控制面与 Agent 编排运行器，将机器池作业（`flow`）、按计划长任务（`rlcr`）与多模型接力（`relay`）接入同一个 `cf daemon`，并采用仓库外 `spec.md` 与提交前防污染闸门保证代码库洁净。

```sh
./bin/cf web
./bin/cf run --executor flow --project curryFlow --source here -- ci/accept --stage syntax
./bin/cf rlcr start --name my-plan --project curryFlow --cwd . --builder claude --reviewer codex --accept "./ci/accept"
./bin/cf relay start --name my-opt --project curryFlow --cwd . --agents codex,agy --accept "./ci/accept"
./bin/cf status
./bin/cf reset
```

Web 控制面默认只监听本机地址。`site/control/server.py` 是同一 daemon 的 Control 前端，适合 Orca Agent 监控运行和问答。所有写操作通过命令队列执行，并带 CSRF、幂等键、版本检查和审计事件。

## 项目简介

在多台异构物理服务器（例如多路 EPYC / Xeon 计算节点、多卡 GPU 工作站与共享实验室主机）上开展高频编译、硬件仿真、大规模回归测试与多 Agent 协作开发时，团队通常面临四类典型工程痛点：

1. **共享机“踩核 / 爆内存”**：裸机直接起编译或仿真进程极易撑爆宿主机内存触发 OOM Kill，或跨 NUMA / L3 缓存域乱抢核心导致邻居任务严重抖动。
2. **重型调度器运维负担重**：Slurm / Kubernetes 对中小规模研发机群与跨网段实验室主机过于沉重，往往还需要 root 权限维护远端常驻调度守护进程。
3. **测试产物污染工作树**：不同工具把临时构建文件散落在源码目录，导致跨机器同步、增量编译与验收结果不可复现。
4. **文档与代码脱节**：设计文档、待办清单与机器状态页散落在外部 Wiki，代码一改文档立刻过期。

`curryFlow`（`v0.3.0`）提供一套轻量、自包含、无需远端 executor 守护进程的多机开发与调度基础设施：

- **无常驻守护进程的纯 Docker 拓扑调度（`flow`）**：在发起端经 SSH 与目标机单文件 `flock` 完成互斥账本分配，结合目标机真实拓扑（Socket / NUMA / L3 CCD / 物理核与超线程兄弟核）动态切出缓存亲和的 `cpuset`，起一次性 Docker 容器执行作业；容器退出自动归还资源，取消作业（`flow cancel`）经 cgroup 一键回收整棵进程树，零孤儿进程。
- **严守共享机授权边界**：每台机器在私有 `machines` 清单中声明允许调度的授权核池（`pool.cpus`）、总内存上限（`pool.mem`）与独占 GPU 列表（`pool.gpus`）；`flow` 严格保证所有在跑容器的核集互不重叠、内存配额总和不越界，并兼容命名槽位预设（`--slot s0`）与动态按需申核（`--threads N --mem X`）混用。
- **每分钟心跳与换页/磁盘告警（`beat` / `status`）**：每台节点以轻量 cron / macOS LaunchDaemon 每分钟上报 CPU、内存、Swap 换页、磁盘与在跑容器快照，`status` 汇总生成静态监控视图；`beat --probe` 一键采集目标机物理拓扑写入清单。
- **工作区洁净度门禁与分阶段验收（`ci/accept`）**：所有项目采用统一的阶段化验收脚本，每阶段执行前后自动审计工作区，强制要求全部构建与测试派生文件落入 `.build/`，任何目录外写入直接判失败；支持 `--plan <files>` 按改动风险自动筛选必跑阶段。
- **同源工程文档与静态看板（`curryPlan`）**：仓库内 `docs/*.html` 经 `tools/publish-docs --check` 静态校验排版、元数据与断链后，支持同源发布至轻量静态看板站点（`site/`），支持页面级评审评论、讨论记录、Web Push 推送告警与只读源码问答桥接。
- **开箱即用的多 Agent 协作技能规范（`SKILL.md`）**：内置面向 Coding Agent 的标准流程引导与协作约束（本地只读代码与单工作树修改，重活统一派往远端容器池），软链至技能目录即可直接驱动项目接入。
- **Mac 直接跑作业（`"runtime": "native"`）**：Mac 上不装 Docker 和虚拟机。`flow` 用同一套命令、同一本核与内存的账，在槽位工作树里低优先级直接跑命令；看管进程不依赖 SSH，超时或内存超限时结束作业自己起的全部进程。只有 Linux 才有的东西（NVIDIA 的 nvcc、别的镜像、GPU、`--isolated`）在 Mac 上不可用。

---

## 架构全景

```text
  本地开发机 / Coding Agent 协调器（只做代码阅读与单工作树编辑）
       │
       ├── 1. flow run --machine <node> --threads 32 --mem 128GiB -- <cmd>
       │        │   (SSH + 远端 flock 互斥账本 · 零远端常驻 executor)
       │        ▼
       │   ┌──────────────────────────────────────────────────────────┐
       │   │  目标计算节点（共享机 / 专用服务器 / GPU 工作站）        │
       │   │  • 授权边界：pool.cpus / pool.mem / pool.gpus            │
       │   │  • 拓扑感知切核：优先同 NUMA + 同 L3 CCD + 物理核对齐    │
       │   │  • 一次性 Docker 容器：--cpuset-cpus / --memory / --gpus │
       │   │    ├─ 挂载工作树 + 只读 /opt/tools + 共享依赖缓存        │
       │   │    └─ 退出自动回收 cgroup 整棵进程树，零孤儿残留         │
       │   └──────────────────────────────────────────────────────────┘
       │
       ├── 2. beat (每分钟 cron / LaunchDaemon) ──▶ status ──▶ 机器负载看板
       │        • 上报核/内存/Swap/磁盘/在跑容器与异常告警
       │
       └── 3. 仓库内 docs/*.html ──▶ tools/publish-docs --check ──▶ curryPlan 站点
                • 代码与设计文档同源 · 自动校验元数据/链接 · 支持评论与推送通知
```

---

## 核心组件一览

| 组件 | 路径 | 职责与核心特性 |
| :--- | :--- | :--- |
| **拓扑调度器** | [`templates/pool/flow`](templates/pool/flow) | 远程作业调度，Linux 上每个作业一个 Docker 容器，Mac 上直接跑（`run` / `wait` / `log` / `cancel` / `ls`）；支持 `--here` 同步本地修改、`--no-wait` 脱离 SSH 后台运行、`--slot` 命名槽位与动态 `--threads`/`--mem`/`--gpu` 混用 |
| **心跳与拓扑探测** | [`templates/pool/beat`](templates/pool/beat) | 每分钟采集机器负载、内存/Swap/磁盘告警与容器列表；`beat --probe` 探测 Socket/NUMA/L3/SMT 拓扑并生成配置 |
| **看板状态汇总** | [`templates/pool/status`](templates/pool/status) | 汇总多机心跳 JSON，输出机器池监控页消费的 `status.json` |
| **macOS 心跳代理** | [`templates/pool/mac-agents`](templates/pool/mac-agents) | 在 Mac 上安装、查看或卸载 `com.curryflow.beat` LaunchDaemon |
| **标准构建容器** | [`templates/pool/container/`](templates/pool/container/) | 统一 Ubuntu 24.04 构建/仿真镜像（`Dockerfile`、`make-image.sh`、`make-tools.sh`、`bootstrap-colab.sh`），支持离线固定工具链挂载至 `/opt/tools` |
| **分阶段验收骨架** | [`templates/ci/accept`](templates/ci/accept) | 项目级 `ci/accept` 模板，内置阶段执行、工作区 `.build/` 越界审计与 `--plan` 风险分级筛选 |
| **文档校验与发布** | [`templates/project/publish-docs`](templates/project/publish-docs) & [`bin/planpub`](bin/planpub) | 校验仓库 `docs/pages.json` 与 HTML 元数据/相对链接，支持同源同步与独立页面发布 |
| **工程文档看板** | [`site/`](site/) & [`templates/curryplan/`](templates/curryplan/) | 轻量级静态看板外壳（`shell/`）、评论/讨论/Web Push 后端（`server/`）、控制前端（`control/`）与只读源码问答桥接（`dsh/`） |
| **Agent 协作指南** | [`SKILL.md`](SKILL.md) & [`curryplan.md`](curryplan.md) | 面向 AI Coding Agent 的多机开发流程引导、协调规则与文档排版规范 |

---

## 快速上手

### 1. 克隆并安装技能链接

```bash
git clone https://github.com/curryGPU/curryFlow.git ~/code/curryFlow

# 可选：链接为 Coding Agent 技能入口
mkdir -p ~/.agents/skills
ln -s ~/code/curryFlow ~/.agents/skills/curryflow
```

### 2. 初始化私有机器池仓库（`machines`）

敏感的机器主机名、SSH 别名、授权核池与项目路径**不进入公开仓库**，而是存放在你自己的私有 `machines` 仓库（例如 `~/curryflow/machines`）中：

```bash
mkdir -p ~/curryflow/machines
cp ~/code/curryFlow/templates/pool/{flow,beat,status,mac-agents} ~/curryflow/machines/
chmod +x ~/curryflow/machines/{flow,beat,status,mac-agents}
```

在 Linux 目标节点构建统一容器镜像（以及可选的只读工具目录 `/opt/tools`）：

```bash
cd ~/code/curryFlow/templates/pool/container
./make-image.sh
# 可选：构建离线固定版本工具链至 ~/deps/tools
./make-tools.sh --deps-dir ~/deps
```

在私有 `machines/machines.json` 中登记节点拓扑与授权池（可用 `beat --probe` 自动采集核拓扑）：

```json
{
  "machines": {
    "epyc-01": {
      "ssh": "epyc-01",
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

### 3. 在机器池上调度容器作业

```bash
cd ~/curryflow/machines

# 按授权核池动态切分 NUMA/L3 对齐核集并同步当前本地改动运行验收
./flow run --machine epyc-01 --threads 32 --mem 128GiB --project demo --here -- ci/accept --stage build

# 使用命名槽位预设，并以非阻塞方式脱离本地会话后台运行
./flow run --machine epyc-01 --slot s0 --project demo --here --no-wait -- ci/accept

# 查看日志、等待完成、查看所有在跑容器或一键终止回收 cgroup 进程树
./flow ls
./flow log epyc-01:<job-id> -n 200
./flow wait epyc-01:<job-id>
./flow cancel epyc-01:<job-id>
```

### 4. 为项目接入分阶段验收与同源文档

```bash
# 在你的目标项目根目录复制模板骨架
cp ~/code/curryFlow/templates/ci/accept ./ci/accept
cp ~/code/curryFlow/templates/project/publish-docs ./tools/publish-docs
cp ~/code/curryFlow/templates/project/AGENTS.md ./AGENTS.md
chmod +x ./ci/accept ./tools/publish-docs

# 静态校验项目文档
./tools/publish-docs --check
```

---

## 安全与隐私隔离原则

`curryFlow` 在设计上严格分离**公开基础设施代码**与**私有运维配置**：

- **零凭据入库**：GitHub Token 仅存放在本机 `~/.config/curryflow/github-token`（权限 `600`），启动容器时以只读文件挂入 `/run/cf-gh-token` 并在容器内按需读取，不写入命令行参数或日志。
- **零主机/地址入库**：SSH 目标别名与站点发布地址统一放在本地未追踪文件 `~/.config/curryflow/local.env`（`CURRYPLAN_SSH`、`CURRYPLAN_URL`）与私有 `machines` 仓库中。
- **站点扩展配置外置**：`site/server/` 的认证口令（`auth.env`）、VAPID 密钥（`vapid.pem`）、推送密钥（`notify.key`）、源码名称映射（`code-names.json`），以及 `site/dsh/` 的代码目录映射（`DSH_CODE_MAP` / `DSH_CODE_DIRS`）全部从环境变量或运行期数据目录加载，不硬编码在仓库中。

---

## 自检与验收

在仓库根目录运行自检脚本，验证文档结构、Shell/Python 语法及仓库隐私洁净度：

```bash
./ci/accept
```

---

## 目录结构

```text
.
├── LICENSE                     # MIT 开源许可协议
├── VERSION                     # 语义化版本号（0.3.0）
├── README.md                   # 中文说明文档
├── README_EN.md                # 英文说明文档
├── SKILL.md                    # 多机开发流程与 Agent 协作完整规范
├── curryplan.md                # curryPlan 同源文档排版、发布与通知规范
├── bin/
│   └── planpub                 # 独立页面目录发布脚本
├── ci/
│   └── accept                  # curryFlow 自身分阶段验收与隐私静态门禁
├── docs/
│   ├── pages.json              # curryFlow 自身架构页映射
│   └── flow/index.html         # curryFlow 架构概览页
├── tools/
│   └── publish-docs            # 本仓库文档校验与同步脚本
├── templates/
│   ├── ci/accept               # 项目级分阶段验收模板
│   ├── project/                # AGENTS.md / .gitignore / publish-docs 项目模板
│   ├── curryplan/              # 通用页 / 方案页 / 机器监控页 / 控制前端骨架
│   └── pool/                   # flow / beat / status / mac-agents 与标准构建容器
└── site/
    ├── shell/                  # 静态看板前端外壳、主题样式与 Service Worker
    ├── server/                 # 评论、讨论、Web Push（RFC 8291/8292）后端
    ├── control/                 # CurryFlow daemon 控制前端
    ├── dsh/                    # bwrap 只读沙箱源码问答桥接
    └── test/                   # Web Push 与控制面端到端测试套件
```

---

## 参与贡献

欢迎通过 Issue 或 Pull Request 参与改进：

1. 提交前请在仓库根目录运行 `./ci/accept`，确保文档校验、脚本语法与隐私扫描全部通过。
2. 请勿在提交、示例配置或测试数据中包含任何真实服务器 IP、私有域名、SSH 主机名、本地用户名路径、内部项目代号或访问令牌。

---

## 相关链接

- **项目官网**：[https://currygpu.com](https://currygpu.com)
- **知乎技术专栏**：[https://www.zhihu.com/column/c_2045062272595318728](https://www.zhihu.com/column/c_2045062272595318728)

---

## 开源协议

本项目基于 **[MIT License](LICENSE)** 开源。
