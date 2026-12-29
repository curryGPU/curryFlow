---
name: curryflow
description: >-
  多机开发、统一控制面与长任务 Agent 编排（RLCR / Relay）的唯一入口。给一个项目引导出流程（探测机器、定验收阶段与判据、
  生成 ci/accept / docs/pages.json / tools/publish-docs / AGENTS.md / .gitignore 接入机器池）；
  管理机器池（machines 仓库、每分钟心跳 beat、flow run 拓扑切核调度、curryPlan 机器页与文档同源发布）；
  驱动与监控统一控制面（cf daemon / Web 控制面），并以零代码库污染的仓库外 spec.md 机制运行 RLCR（固定计划：每轮全新 Builder + 每轮全新只读 Reviewer）
  和 Relay（开放优化/重构：2–3 个模型轮换接力、自动验收与存档回滚）。
  触发于："用 curryFlow 引导 X"、"给项目搭多机流程"、"加一台机器"、"看机器负载 / 槽位"、"在机器池上跑个作业"、
  "发到 curryPlan"、"写个方案页"、"用 rlcr"、"按计划推进"、"照这个 plan 做完"、"builder 加 reviewer"、
  "用 relay 跑"、"接力"、"几个 agent 轮流做"、"换着模型做这个任务"。
---

# curryFlow

curryFlow 是多机开发、机器池调度、curryPlan 文档和长任务 Agent 编排（**RLCR** / **Relay**）的唯一统一入口。对人的一切叙述用中文。

```
GitHub（唯一的代码仓库，零 TASK.md / plan.md 污染）
  ├─ 各项目仓库             main 和 wip/* 分支；合入只推 GitHub main
  └─ curryflow-machines     机器池配置仓库：machines.json、beat、flow、status
本机控制面（cf daemon · SQLite · SSE · Web 控制面）
  ├─ ~/.local/state/curryflow/control.db       运行、轮次、命令队列、审计与同步水位
  └─ ~/.local/state/curryflow/runs/<run-id>/   仓库外运行目录（spec.md / tracker.md / rounds/）
机器池（每台机器一份 ~/curryflow/machines）
  ├─ beat                   每分钟采集负载、内存、换页、磁盘、GPU、在跑作业，写到 curryPlan 机
  ├─ flow                   经 ssh + flock 分核和内存，起作业：Linux Docker 容器 / Mac 原生
  └─ pool-container/        标准容器镜像 curry-pool-24.04 与共享工具链构建脚本
curryPlan 机                收心跳、托管控制面前端、每分钟自动同步各项目 docs/*.html
```

机器之间不挂共享盘。GitHub token 在每台机器的 `~/.config/curryflow/github-token`（权限 600），不进仓库、不打印。

---

## 一、统一控制面（`cf daemon` + Web）

所有运行态由 `cf daemon` 持有，Web、CLI、curryPlan 和聊天会话共享同一套状态。

```sh
./bin/cf web                                              # 启动控制面并打开浏览器
./bin/cf daemon --host 127.0.0.1 --port 43123             # 后台常驻 daemon
./bin/cf run --executor flow --project <项目> -- ci/accept --stage syntax
./bin/cf status                                           # 查看运行列表
./bin/cf inspect <RUN-ID>                                 # 查看详情与轮次
./bin/cf reset                                            # 清空旧历史并重置新起点同步水位
```

### 铁律：任务文档永远不进目标 Git 仓库
- 无论是 **RLCR** 的 `plan.md` / `tracker.md`，还是 **Relay** 的 `TASK.md`，**严禁**写入目标代码仓库（更不许被 `git add -A` 提交进 Git）。
- 任务定义统一存放在控制面仓库外目录：`~/.local/state/curryflow/runs/<run-id>/spec.md`（首次定稿锁存 `spec.orig.md`，每次修改留档 `spec.history/`）。
- 每轮启动 Agent 时，把最新 `spec.md` 与精简进度表**内联注入 Prompt** 投递给沙箱内的 Agent；提交前走防污染闸门（自动剥离任何误建的 `TASK.md`、`plan.md`、`tracker.md`、`.relay/`、`.rlcr/`）。

---

## 二、RLCR：按计划推进（每轮全新 Builder + 每轮全新只读 Reviewer）

适合**目标与验收标准已明确**的长任务：**每轮都换一个全新干净上下文的 Builder**（防止单会话滚到 500K 满窗腐烂上下文），只靠仓库外 `spec.md`、`tracker.md`、上轮 `feedback.md` 与真实 Git 代码交接；每轮聚焦 1 个小里程碑并在单轮预算内收口，验收后由**全新只读 Reviewer** 独立挑刺并给出收敛判决，直到全部 AC 达成。

### 启动方式（两条路径同源上屏）
1. **Web 控制面 / CLI 直接驱动**（由 `cf daemon` 自动循环调度、每轮新开 Builder & Reviewer、验收、暂停/恢复/Steer）：
   ```sh
   cf rlcr start --name <任务名> --project <项目> --host <macmini2|aimax> --cwd <仓库路径> \
     --builder orca:antigravity:gemini-4-neon@high --reviewer orca:codex \
     --accept "./ci/accept" --accept-executor flow --spec-file /tmp/plan.md
   ```
2. **聊天主会话编排（用 Orca worker 跑，同步进控制面）**：
   - 先一次问清：Builder（agent/模型）、Reviewer（默认不同家或不同模型）、验收命令与位置（本机或机器池）、分支/工作区（默认 `rlcr/<名字>`）、最多轮数（默认 12）与全面对齐间隔（默认 5）。
   - 用 `cf rlcr start --external-only --name <名字> --project <项目> --cwd <目录> --builder ... --reviewer ... --spec "<plan内容>"` 在控制面注册任务，拿到 `<RUN-ID>` 与仓库外运行目录 `~/.local/state/curryflow/runs/<RUN-ID>/`。
   - **每一轮 Builder 都新开干净会话**：每轮从零起一个全新 Builder（严禁跨轮复用 `--keep-open` 滚雪球），把仓库外最新 `spec.md`、`tracker.md`、上轮 `feedback.md` 和最近 `git log` 喂给它；每轮只做实 1 个小里程碑 / 1~2 条 AC，先批量定位再并行读文件。
   - **每轮收尾**：
     1. 核对提交与仓库洁净（绝无 `plan.md` / `tracker.md` 混入）；
     2. 主会话跑验收（本机或机器池 `flow run`），结果写入仓库外 `rounds/round-NN/accept.md`；
     3. 起一个**全新只读 Reviewer** 对照 `spec.md`、diff 和验收结果给出 `AC 已覆盖 X/Y` 与 `Mainline Progress Verdict: ADVANCED / STALLED / REGRESSED`（全部达成且验收全过才在末行写 `COMPLETE`）；
     4. 立即向控制面同步本轮状态：
        ```sh
        ./bin/cf rlcr record <RUN-ID> --round <N> --agent "<builder> → <reviewer>" \
          --verdict <ADVANCED|STALLED|REGRESSED|COMPLETE> --commit <SHA> \
          --ac-done <X> --ac-total <Y> --summary "<一句话结论>" --feedback "<评审摘要>"
        ```
   - **收敛与停止**：
     - 连续 2 轮 `STALLED`/`REGRESSED` → 下一轮切为漂移修复（先写恢复合同）；
     - 连续 3 轮停滞或评审输出 `STOP` → 标记 `--run-status needs_human --needs-human-reason "..."`，停下等人拍板或从 Web 注入 Steer；
     - `COMPLETE` 且验收全过 → 做一次整体代码评审（`[P0]`–`[P9]`）和收尾简化后报告人，不擅自合并或推送。

---

## 三、Relay：多模型接力（每轮全新会话 + 仓库外 TASK.md）

适合**开放式优化、性能攻坚或持续重构**：2–3 个不同 Agent（如 `claude`、`codex`、`agy`）按顺序轮流，每轮都是全新会话，只看仓库外内联注入的 `TASK.md`、精简「已测事实」表和真实代码库，自己判断下一步最该做什么。

### 启动方式（两条路径同源上屏）
1. **Web 控制面 / CLI 直接驱动**（推荐：daemon 自动轮换、到点硬切、防污染提交、跑验收、不通过则建存档分支回滚）：
   ```sh
   ./bin/cf relay start --name <任务名> --project <项目> --cwd <仓库路径> \
     --agents codex,agy --turn-minutes 20 --max-rounds 10 --accept "./ci/accept" --spec-file /tmp/task.md
   ```
   运行中可随时在 Web 控制面或 CLI（`cf relay spec <ID> --set-file ...` / `cf relay steer <ID> "<指令>"`）修改目标约束，下一轮自动生效。
2. **聊天主会话编排（同步进控制面）**：
   - 先一次问清：轮换的 2–3 个 Agent 与顺序、单轮时长（分钟）、总轮数、验收命令与位置、分支（默认 `relay/<名字>`）、连续几轮无进展停下（默认 3）。
   - 用 `./bin/cf relay start --external-only --name <名字> --project <项目> --cwd <目录> --agents ... --spec "<TASK内容>"` 注册，拿到 `<RUN-ID>`。
   - **每轮步骤**：
     1. 记下当前 `BASE` 提交，把仓库外 `spec.md` 与「已测事实」表内联渲染进本轮 Prompt（绝不在仓库里建 `TASK.md`）；
     2. 派全新会话执行（单轮到点强制切断）；
     3. 防污染检查确认仓库里没有误建 `TASK.md` 后读 `git diff`；有改动则提交 `relay turn NN (<agent>): <一句话>` 并跑验收；
     4. 验收通过且符合目标 → **留下（`KEPT`）**；否则建存档分支 `relay-<名字>-turn-NN` 并 `git reset --hard BASE` 退回 → **退回（`REVERTED`）**；
     5. 用 `./bin/cf relay record <RUN-ID> --round <N> --agent <agent> --verdict <KEPT|REVERTED|NO_CHANGES> --commit <SHA> [--archive-branch ...] --summary "<改动与关键数字>"` 上报控制面；
     6. 达到总轮数或连续停滞上限 → 标记 `needs_human` 或结束，将分支与「已测事实」交给人决定，不擅自合并推送。

---

## 四、引导新项目接入多机流程

1. **探测机器并配进机器池**：`ssh <别名> python3 - --probe < templates/pool/beat`，写入私有 `machines` 仓库的 `machines.json` 并登记项目。Linux 机建 `curry-pool-24.04` 镜像；Mac 标 `"runtime": "native"`。
2. **定验收（`ci/accept`）**：列出阶段与风险分级（`TIERS`）。共享机资源铁律：只读 `$CF_CPUS`、`$CF_THREADS`、`$CF_MEM_GB`、`os.sched_getaffinity(0)` 与当前 cgroup `memory.max`，严禁读整机 `/proc/meminfo`。
3. **定存储**：全部构建/测试派生物只允许落在 `.build/`（`ci/accept` 每阶段前后审计工作区）；外部工具链通过 `deps.json` 拉进 `$CF_DEPS_CACHE`。
4. **生成项目文件**：拷 `templates/ci/accept` → `ci/accept`、`templates/project/publish-docs` → `tools/publish-docs`，按模板建 `AGENTS.md`、`.gitignore`、`docs/pages.json` 与设计页。

---

## 五、协调与机器池（`flow` / `beat` / `status`）

### 协调原则
1. **按授权派作业**：不点名机器用 `flow run --project <项目> --threads <N> --mem <大小> -- <命令>`（自动选空闲机或排队，号是 `q:...`，**避免无故 `--machine` 锁死单台机干等排队**）；确实需要某台机硬件特性时再点名 `--machine <机器>`（加 `--queue` 排队）。在工作分支正常 `git commit` 后用 `--here` 推送代码，不要在缓存里堆一堆 `patch_all_vN.diff`。不写重试死循环，不占用他人专用槽位。
2. **长脚本必带 `--title`**：派发多行 `bash -c` / 实验补丁脚本时，务必在 `flow run` 上附带一句中文 `--title "<做什么/测什么>"`（例如 `--title "148-SM v9补丁：timing-record 基准"`），控制面卡片直接显示意图，避免只看到 `bash -c`。
3. **本地 subagent 只写代码，重活归主会话**：除非明确指定，本地 subagent 只做代码阅读、分析与编辑，不建一堆 git worktree，不起无限阻塞后台进程；编译/仿真/验收由主会话经 `flow run` 放到机器池执行。
4. **验收与合并**：用 `ci/accept --plan <改动文件...>` 筛阶段并上机器池验收；全绿后快进推 `main`。发版按 `VERSION` 升版本、打 release、校验 sha256，不跟提交走。
5. **安全与进程铁律**：只按自己记下的 PID 停进程，禁用 `pkill -f`；token、密码、非回环 IP 不进仓库、不打印。

### 机器池常用命令（`~/curryflow/machines/flow`）
```sh
~/curryflow/machines/flow run --machine <机器> --slot <槽位> --project <项目> --threads 4 --mem 8GiB --here --title "<一句中文说明>" -- ci/accept --stage syntax
~/curryflow/machines/flow run --project <项目> --threads 16 --mem 32GiB -- <命令>   # 自动选机或排队
~/curryflow/machines/flow run ... --no-wait -- <命令>                               # 脱离 ssh 后台运行
~/curryflow/machines/flow wait <机器>:<作业号>
~/curryflow/machines/flow log <机器>:<作业号> -n 200
~/curryflow/machines/flow cancel <机器>:<作业号>
~/curryflow/machines/flow ls [--machine <机器>]
```

- **容器与拓扑**：Linux 节点无常驻远端 executor；`flow` 经 `ssh` + `flock` 结合 NUMA/L3/物理核拓扑切出 `--cpuset-cpus` 与 `--memory`，起一次性 Docker 容器（支持 `--image <镜像名>` 切换已登记镜像），退出或取消时由 cgroup 彻底回收进程树。
- **Mac 原生（`"runtime": "native"`）**：低优先级看管进程直接运行，按 `$CF_THREADS` 与内存上限监控进程树；Linux 专属工具（nvcc/NCCL/GPU/`--image`）不可用。
- **心跳与看板**：Linux 用每分钟 cron、Mac 用 `./mac-agents install <名>` 跑 `beat` 上报负载/换页/磁盘/容器告警至 curryPlan 机，由 `status` 汇总成机器页。

---

## 六、curryPlan 文档同源

仓库内 `docs/*/index.html` 与 `docs/*/todo.html` 通过 `docs/pages.json` 和 `tools/publish-docs --check` 校验后与 curryPlan 自动同源（图表与表格优先、禁大段文字、历史细节用 `<details>` 折叠），排版细则见 `curryplan.md`。
