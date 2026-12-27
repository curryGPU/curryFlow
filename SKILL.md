---
name: curryflow
description: >-
  多机开发流程的唯一入口。给一个项目引导出流程：探测机器、和人定验收阶段与判据、定存储规矩，生成项目的 ci/accept、
  docs/pages.json、tools/publish-docs、AGENTS.md 和 .gitignore，接入机器池；写清协调器的通用规矩
  （按授权使用机器和槽位、本地 subagent 只写代码不建多工作树、合并后主会话统一跑重活、发布件按版本号发、不跟提交走）；
  管机器池（machines 仓库、每分钟心跳 beat 与内存/换页告警、在指定槽位上跑作业的 flow run、curryPlan 上的"机器"页）；
  管 curryPlan 页面（仓库 docs/*.html 与 curryPlan 同源自动发布、图表与表格优先、禁大段文字）。触发于："用 curryFlow
  引导 X"、"给项目搭多机流程"、"加一台机器"、"看机器负载 / 槽位"、"在机器池上跑个作业"、"发到 curryPlan"、
  "写个方案页 / 学习页 / 论文页"、"给项目开个 curryPlan"。
---

# curryFlow

curryFlow 是多机开发、机器池和 curryPlan 文档的统一入口。对人的一切叙述用中文。

```
GitHub（唯一的代码仓库）
  ├─ 各项目仓库             main 和 wip/* 分支；合入只推 GitHub main
  └─ curryflow-machines     机器池配置仓库：machines.json 和下面这些脚本
机器池（每台机器一份 ~/curryflow/machines）
  ├─ beat                   每分钟采集负载、内存、换页、磁盘、GPU、在跑作业，算告警，写到 curryPlan 机
  ├─ flow                   经 ssh + flock 分核和内存，起作业：Linux 上是独立 Docker 容器，Mac 上直接跑（run / ls / wait / log / cancel，无远端 executor）
  └─ pool-container/        标准容器镜像 curry-pool-24.04 与共享工具链构建脚本
curryPlan 机                收心跳、出"机器"页，每分钟自动同步各项目 docs/*.html
项目仓库（~/code/<项目>）
  ├─ ci/accept              分阶段验收入口（配合 ci/stage.sh），按改动分级（--plan）
  ├─ docs/                  docs/*/index.html（设计）与 todo.html（待办），由 tools/publish-docs 同步到 curryPlan
  └─ AGENTS.md              项目专属规矩
```

机器之间不挂共享盘。GitHub token 在每台机器的 `~/.config/curryflow/github-token`（权限 600），不进仓库、不打印。

## 引导新项目

沿用用户已为当前任务确认的验收判据、机器和槽位。缺少决定时一次问清，先做不依赖答复的工作。

1. **探测机器并配进机器池。** 对新机器跑 `ssh <别名> python3 - --probe < templates/pool/beat`，读输出的 JSON（NUMA 节点、L3 域、内存、GPU、磁盘、Docker 容器）：
   - Linux 机器构建 `curry-pool-24.04` 镜像；Mac 不装 Docker 和虚拟机，标 `"runtime": "native"`（见"Mac：直接跑，没有容器"）。都在 `machines.json` 中登记授权池 `pool`（`cpus`、`mem`、`gpus`）与可选 `slots` 预设；共享机标 `"shared": true`，只占获准的核集与内存份额。
   - 在 machines 仓库的 `machines.json` 里登记机器与项目（`projects.<项目>.repo` 是 GitHub 地址），推 GitHub。
2. **定验收。** 列出阶段名称、命令和判据，按改动文件的风险分级（`TIERS`）填进 `ci/accept`。
   - **共享机资源铁律**：验收和构建脚本取 CPU 和内存时，用槽位注入的 `$CF_CPUS`、`$CF_THREADS`、`$CF_MEM_GB`，或读进程自己的 `os.sched_getaffinity(0)` 与当前 cgroup 的 `memory.max`；**严禁读整机的 `/proc/meminfo` 或全局 cpuset**。
3. **定存储。** 派生物只准在 `.build/`（`ci/accept` 每阶段前后扫描工作区，写到 `.build/` 以外直接判失败）；`.gitignore` 写 `.build/`。外部工具链与测试数据写进项目的 `deps.json`，由 `tools/provision` 按版本和 sha256 拉进机器的依赖缓存 `$CF_DEPS_CACHE`，再链到 `.build/third_party`。
4. **生成项目文件。**
   - `cp templates/ci/accept <项目>/ci/accept`
   - `cp templates/project/publish-docs <项目>/tools/publish-docs`
   - 从 `templates/project/AGENTS.md` 和 `templates/project/gitignore` 生成 `AGENTS.md`、`.gitignore`
   - 建 `docs/pages.json`、设计文档 `docs/<模块>/index.html` 和待办 `docs/<模块>/todo.html`（格式见 `curryplan.md`），把 `tools/publish-docs --check` 放进 `style` 验收阶段。
5. **开 curryPlan 自动同步。** 按 `curryplan.md` 注册项目；在 curryPlan 机上建项目的稀疏 clone（只检出 `docs/` 和 `tools/publish-docs`，远端是 GitHub），cron 每分钟拉 `main` 跑 `tools/publish-docs`。

## 协调：怎么分活与跑完一个任务

1. **按授权派作业。** 用 `flow run --project <项目> --threads <N> --mem <大小>` 不点名机器：第一台有空的就跑，都没空就排队，先来先跑；不要自己写重试循环。要点名用 `--machine <机器> --slot <槽位>`，没空会报错，加 `--queue` 就排队等它。授权范围内的重试无需再问。别人声明在用的机器不派，不占用槽位以外的宿主机 CPU。
2. **本地 subagent 只写代码，重活归主会话。**
   - 除非人明确指定某个 subagent 去跑测试/综合，否则本地 subagent **只做代码阅读、静态分析和修改代码**。
   - **禁止建一堆 git worktree**：多个按文件切开的机械修改任务共用同一个工作树；用完的工作树及时清理。
   - **禁止 subagent 起无限阻塞的后台进程**（`tail -F`、`watch`、没超时的轮询循环）。
   - 编译、综合、RTL 仿真、分阶段验收这些耗 CPU/内存的重活，等代码合好后，由主会话通过 `flow run` 放到定好的槽位执行。
3. **按目标切任务，自己做定位和审查。** 读 diff、二分定位、对比输出、解决合并冲突、几行小修，协调器自己做；subagent 交回改动后，协调器自己读 diff 审核、修正并合入。
4. **验收。** 用 `ci/accept --plan <改动文件...>` 算出涉及的阶段，放到定好的槽位跑：
   ```sh
   ~/curryflow/machines/flow run --machine <机器> --slot <槽位> --project <项目> --here -- ci/accept --stage <阶段>
   ```
   合并前核对提交、机器池槽位和各阶段结果。`accept: PASS` 汇总可能包含 `SKIP`。单阶段退出码 0 表示通过，77 表示跳过。记录跳过原因，必需阶段缺失或未通过时补测。
5. **合并。** 验收全绿后快进推 GitHub main（`git push origin main`）。
   **发版不跟提交走。** 版本是仓库根的 `VERSION` 文件（`X.Y.Z`）。要发版时：
   ```
   (1) 在 main 上提交一个把 VERSION 升上去的提交，全部验收阶段在它上面通过
   (2) 在机器池跑 make release，校验 sha256
   (3) gh release create v<版本>，传 <名字>-<版本>-<平台>.tar.gz、.sha256、.manifest.json
   ```
   下游仓库在 `deps.json` 里钉版本和 sha256；发布件不替换，改了就升版本。各机器上给人看的主目录（`~/code/<项目>`）登记在
   `machines.json` 的 `projects.<项目>.home` 里，beat 每 10 分钟把它的 main 快进到 GitHub 的 main。

通用规矩：

- 及时报告关键发现、方向变化和阻碍，不重复发送相同的轮询结果。结束时给出结论、关键数字和未验证项。
- 进展停滞时，根据日志和实验结果重查假设，在授权范围内换方法。需要用户决定或额外权限时说明具体问题，只暂停受影响的步骤。
- 按计划跑完必需的验收阶段。额外检查应能区分可能的失败原因或验证修复。
- **只动自己起的进程。** 结束进程只按自己记下的 PID，不用 `pkill -f` / `pgrep -f` 盲杀。
- token、密码、机器 IP 不打印、不写日志、不进仓库。

### 别的镜像（`flow run --image`）

作业可以换用机器在 `machines.json` 的 `images` 里登记的镜像，核、内存、槽位、提交和排队照旧：

```sh
flow run --machine <机器> --image <镜像名> --threads 8 --mem 32GiB --project <项目> --here -- './build.sh'
```

- 登记项：`image`、`env`（作业只有这些变量，没有机器的 `env` 和代理）、`network`（本机的 docker 网络）、`hosts`（主机名 → 本机在跑的容器，
  如许可证服务器）、`commands`（要包一层才能跑的命令）、`mask`（作业里要变成空文件的镜像文件）。
- 工作树是镜像自己的一份（`<槽位目录>-<镜像名>`），容器里没有 SSH 钥匙和 GitHub token；没登记的镜像和 `--isolated` 会被拒绝。

## 持续集成（`ci`）

`templates/pool/ci`（和旁边的 `train.py`、`merge-lines` 一起拷）每分钟看各仓库的 main（个别仓库可以在 `ci.json` 的 `branches` 里换一条分支），一个作业测的仓库里有新提交就排一次，没变的不重跑。
两条队：每次推送的快检查先排，标 `long` 的长作业用剩下的空位在后台一直跑最新的 main。发版取长作业已经全绿的提交，不再跑什么。

- `ci.json`：作业名 → 测哪些仓库、脚本（`ci-jobs/`）、可以放哪（`机器/槽位[:线程:内存]`）。`keep_free` 是每台机器给手工作业留的槽位数；专用槽位只给它的 `owner`。
- 每个作业在槽位里跑两步：`fetch` 带钥匙，检出仓库、填依赖缓存；然后不带钥匙跑测试（`flow run --isolated`，工作树是 `<槽位目录>-ci`）。
- 脚本用 `stage [-r] 仓库 名字 命令…` 报结果：没过的测试逐个报名字；`-r` 是失败重跑一次，第二次过的算时好时坏。页面先列上次没有的失败。
- 只测自己团队的 main：`fetch` 带着钥匙跑仓库的 `tools/provision`，作业写的是手工作业也用的缓存。不要把它指到外人的分支或 PR。

它在一台常开的 Linux 机器上作为 systemd 用户服务运行：那台机器要能 ssh 到其他场地和 curryPlan 机，有 docker。推 machines 仓库就是部署，
`beat` 拉下来后服务自己换成新的。

```sh
ci status [仓库]     # 每个仓库一行；给出仓库名时列各阶段和日志末尾
ci run 作业          # 没有新提交也再跑一次
ci log 作业 -n 400
```

### 合并列车（`train.py`）

很多人同时往一个仓库推、main 每几分钟就动一次时，"各自测完各自推"追不上。`ci.json` 里写 `train`，main 就只由列车推进：

- 作者把提交推到 `train/<名字>` 就完了，不为 main 前进而 rebase 重测。列车把等着的分支叠在 main 上，完整测一次，绿了把 main 快进到测过的那个提交。
- 冲突的退回作者；红了对半分，找出单独也红的那一个退回去，其余照常合入。没有结论的（取消、机器出事）不算绿，重跑。
- 测它的作业在 `ci.json` 里写 `"of": "train"`，几个作业并排跑；整趟的时间就是最慢的那个。`before`、`review`、`held`、`lists` 见 `train.py` 开头。
- GitHub 的免费私有仓库没有分支保护，用 `pre-push` 钩子挡住直接推 main；绕过去的，列车会发现并报告。
- 大家共用的编好的东西放 `$CF_DEPS_CACHE/ci/build`，对作业只读，编它的作业加 `flow run --builds`。编好时记下每个文件的 sha256，发出去时核对：有作业顺着链接把共用的编译器换成过自己的。
- 贵的测量不进列车：作业写 `"at": ["07:00", "19:00"]`，在最近的绿提交上跑。

```sh
ci train [N]         # 现在这趟，和第 N 号以后的事件
```

### 别的镜像（`flow run --image`）

作业可以换用机器在 `machines.json` 的 `images` 里登记的镜像，核、内存、槽位、提交和排队照旧：

```sh
flow run --machine <机器> --image <镜像名> --threads 8 --mem 32GiB --project <项目> --here -- './build.sh'
```

- 登记项：`image`、`env`（作业只有这些变量，没有机器的 `env` 和代理）、`network`（本机的 docker 网络）、`hosts`（主机名 → 本机在跑的容器，
  如许可证服务器）、`commands`（要包一层才能跑的命令）、`mask`（作业里要变成空文件的镜像文件）。
- 工作树是镜像自己的一份（`<槽位目录>-<镜像名>`），容器里没有 SSH 钥匙和 GitHub token；没登记的镜像和 `--isolated` 会被拒绝。

## 持续集成（`ci`）

`templates/pool/ci` 每分钟看配置里各仓库分支的新提交，按提交自己的 `ci/accept --list/--plan` 拆成作业，经 `flow run --isolated --no-wait`
放到配置准许的槽位；再把几个仓库的 main 互相用候选跑一遍（`combined`），夜里跑全部阶段。配置是 machines 仓库里的 `ci.json`，
在机器池里一台常开的 Linux 机器上作为 systemd 用户服务运行：那台机器要能 ssh 到其他场地和 curryPlan 机，有 docker 和
`~/.config/curryflow/github-token`。推 machines 仓库就是部署：`beat` 拉下来后服务自己换成新的。

```sh
ci plan [--empty] [--needs]     # 现在的提交会跑什么、放在哪、多久出结果；什么也不启动
ci service install              # 装成当前用户的 systemd 服务；remove、status 同理
ci status                       # 最近的提交和各阶段；同样的内容在"机器"页的"持续集成"一节
ci release                      # 停掉它自己开的、没有作业的 Colab 节点（先停掉服务）
```

- 每台机器留 `keep_free` 个槽位给手工作业；带 `owner` 或备注以"专供"开头的槽位、别人开的 Colab 会话不碰。
- 第一次失败自动重跑一次，过了记作"时好时坏"并保留第一次的日志；机器或 Colab 节点丢了不算失败，换地方重跑。
- `--isolated`：容器里没有 SSH 钥匙和 GitHub token，工作树（`<槽位目录>-ci`）和依赖缓存（`<deps_cache>-ci`）与手工作业分开。
  私有依赖由发起机按 `ci.json` 的 `carry` 清单取来、核对哈希后放进那份缓存，Colab 也走这条路。
  机器用本机回环上的代理（`proxy: 127.0.0.1:…`）时，手工作业共用宿主网络，隔离作业只拿到 `proxy_socket` 这个套接字文件；
  套接字后面的入口要拒绝内网地址，只放行要用的站点。
- 场地带 `carry_mb` 的机器只接文件已经在它缓存里的作业（缺的由它自己后台下载），免得大文件从发起机中转。
- 阶段要能切片（`shards`），`ci/stage.sh` 得认环境变量 `CI_SHARD=i/n`：`ctest ... ${CI_SHARD:+-I ${CI_SHARD%/*},,${CI_SHARD#*/}}`。

## 机器池（授权池调度，无远端 executor）

Linux 机器上，整机只做 Docker 容器级资源隔离与调度，执行归各软件自身管理；远端机器不需要部署 `executor` 脚本，宿主机 `dockerd` 本身就是唯一执行底座。flow 在 `~/curryflow/machines` 里运行：

```sh
# 按预设槽位（或直接 --threads 16 --mem 64GiB 从授权核池动态切分 NUMA/CCD 核集）起独立容器跑作业
flow run --machine gpu-ws --slot s0 --project sim --here -- ci/accept --stage build
flow run --machine epyc-01 --threads 32 --mem 128GiB --project sim --here -- ci/accept --stage build
flow run ... --no-wait -- <命令>      # 只打印 机器:作业号，容器由远端 dockerd 托管，不依赖本地 ssh
flow wait gpu-ws:<作业号>             # 接着等（ssh 断了、Ctrl-C 了都不影响容器运行）
flow log gpu-ws:<作业号> -n 200
flow cancel gpu-ws:<作业号>           # docker stop/kill 直接按内核 cgroup 回收整棵进程树
flow ls [--machine gpu-ws]            # 各机器在跑容器、排队的、最近结束作业和告警
flow run --project sim --threads 16 --mem 32GiB -- <命令>   # 不点名：第一台有空的，都没空就排队，号是 q:...
```

- **排队。** 不写 `--machine`（或加 `--queue`）的作业是发起机上 `~/curryflow/queue/` 里的一张票，由一个自己起、没事就退的派发进程放到
  机器上：`--first <原因>` 的在前，其余按先后；小作业可以插到放不下的大作业前面，但大作业等满 15 分钟（`--first` 的立刻）就给它留住最接近
  放得下的那台。发起的进程被杀不丢位置，`flow wait q:<号>` 接着等。`machines.json` 里 `"auto": true` 的机器才参加；另有 `"caution"` 的机器
  硬件不可靠：那里失败或丢了的作业自动换一台再跑，`--trusted` 的作业不去。`--needs <prefix 列的目录名>` 先把编好的东西拷过去。
- **内存。** 每台机器有一个看守进程（随第一个作业起，没作业就退），每两秒看一次各作业真正占着的内存，记下峰值；`flow ls` 和作业结束时都写
  “用/要”，只用了三分之一不到会提示下次写多少。`pool` 里写 `"overbook": 1.5` 的机器按 1.5 倍放作业，条件是除了新作业要的还有 25 GiB 真正空闲；
  不到 10 GiB 时结束最晚超额进来的那个，说明原因并自动再排。`--certain` 的作业不超额放，也不会让出内存。

- `--commit` 是提交或 GitHub 上的分支、tag（默认 main）；`--here` 用当前仓库的 HEAD，经 ssh 直接推进目标机器的裸镜像
  `~/curryflow/mirror/<项目>.git`，GitHub 上不需要有这个提交。命令只有一个词时用 `bash -c` 跑。默认超时 4 小时，最长 24 小时。
  退出码：作业自己的；124 超时，143 取消，99 没起来（取不到提交、核/内存不足或镜像缺失），255 连接中断。
- flow 经 `ssh <机器名>` 在目标机器的 `~/curryflow/docker.lock` 下原子查询在跑 `curryflow=1` 容器已占用的 `CpusetCpus` / `Memory` / `GPU`，
  结合 `/sys/devices/system/cpu` 的 NUMA → L3（CCD/CCX）→ 物理核（连带超线程兄弟核一起分配，杜绝不同作业共享同一物理核）拓扑，
  从机器的 `pool`（授权核池与内存池）切出干净的 `--cpuset-cpus`、`--cpuset-mems` 与 `--memory`，通过 `docker run -d --init` 启动每次作业独立的一次性容器。
- 容器内软件通过标准的 `sched_getaffinity` / `available_parallelism` 看到的只有分配给本容器的核集，软件自行决定线程池并发度，无需任何跨进程 IPC 或 Manager 守护进程。
- 作业的环境：工作目录从机器 `work_root`（默认 `~/curryflow/slots/<槽位或 w0..wN>/<项目>`）选取当前未被在跑容器挂载的空闲工作树，checkout 到指定提交并保留 `.build/` 供增量构建；
  挂入共享依赖缓存 `$CF_DEPS_CACHE`、只读 `/opt/tools`、只读 `/opt/cf-ssh`（宿主机 `~/.ssh`）以及映射宿主机 `uid:gid` 的只读 `/etc/passwd`；
  容器以 `timeout` 包裹作业命令，超时或 `flow cancel` 时由 Docker cgroup 彻底销毁整棵进程树。作业结束后，心跳把结论和日志写成 `~/curryflow/ended/<作业号>.json`、`.log.gz`，留 7 天，`flow ls` / `flow log` 读它们；容器半小时后删掉，docker 里不积容器（积到几百个时它答得很慢）。
- `.build/` 里的东西归项目自己清：`ci/accept` 每个阶段开跑前清掉自己的 `.build/accept/<阶段>`，其余产物由项目的
  脚本和 `make clean` 负责，产物只许写在 `.build/` 里。`deps.json` 或镜像环境变了（记在 `.build/.cf-env.json`）或带 `--clean` 时整个清空；
  单个工作槽目录不超过 50 GiB，超了按 `.cf-env.json` 时间从旧到新删其他项目工作树的 `.build/`。
- **告警**：beat 每分钟看在跑容器内存是否超过上限 90%、机器可用内存是否不到 5%、最近一分钟每秒换页是否超过 4 MiB。告警写进
  心跳（机器页标红）和本机 `~/curryflow/exec/<机器>/alerts.json`；`flow run` / `flow wait` 等作业时这台机器出告警会立刻打印。
  只上报，不结束作业。

### Mac：直接跑，没有容器

标了 `"runtime": "native"` 的机器上，`flow run` 起一个脱离 ssh 的看管进程，由它在槽位的工作树里跑命令；`ls`、`log`、`wait`、`cancel`、
分核和内存、超时、机器页都照旧。

```sh
flow run --machine <mac> --threads 7 --mem 16GiB --project <项目> --here -- ci/accept --stage build
prefix toolkit main --machine <mac>       # macOS arm64 的前缀（键里有 darwin），不和 Linux 的混
```

| | Mac 上 |
|---|---|
| 要发布或测 macOS 版 | 在这里编、在这里测 |
| 跑不了 | NVIDIA 的 nvcc（没有 macOS 版）、NCCL、`deps.json` 里 `"on": "linux"` 的一切、Linux 的构建和发布件、`--image`、`--gpu`、`--platform`、`--isolated` |
| 核 | macOS 不能钉核：线程数只记账，作业自己按 `$CF_THREADS` 开。flow 按它设好 `CARGO_BUILD_JOBS`、`RAYON_NUM_THREADS`、`OMP_NUM_THREADS`、`CURRYGPU_FUNCTIONAL_THREADS`；`make`、`ctest` 缺省一次一个，`ci/accept` 的阶段会给 `-j $CF_THREADS`；toolkit 的 `ptxas` 从 `f20ede0e2` 起也不超过 `RAYON_NUM_THREADS`（更早的每个进程最多开 8 个线程）；限的是每个进程，`make -j` 并行起几个 `ptxas` 时合起来仍会超出。优先级调低（`taskpolicy -c utility`、`nice 10`），坐在机器前的人优先 |
| 内存 | 每秒看一次认得的进程，每 5 秒认一次新进程（机器内存快用完时立刻认），超过上限就结束，退出码 137；内存涨得极快时会先超出一些 |
| 结束 | 作业起的进程一起结束，自己另开会话的也算（ctest 的每个测试都是）；只有另开会话、又立刻脱离父进程的系统自带命令认不出来 |
| 环境 | `machines.json` 的 `env`、`CF_*`、真实的 `HOME`；不给 GitHub token，要 token 才能下的依赖（`gh:` 来源）从已有的机器拷进 `~/deps/cache`，文件名就是 sha256。没有隔离：作业能读这个用户的文件，外人的代码不要放上来 |
| 编译器 | 项目用 `tools/provision` 自带钉住版本的 Rust；机器上要有 Xcode 的 clang、Homebrew 的 cmake 和 python3 |
| 记录 | `~/curryflow/exec/<机器>/jobs/<作业号>/`：`meta.json`、`log`（最多 256 MiB）、`now.json`（现在用多少）、`exit.json`；留 7 天 |

`pool.job_threads` 是一个作业最多要几个线程；机器标了 `"closed": "原因"` 时 `flow run` 一律拒绝，并给出原因。
给人用的 Mac 只登记一部分：`pool` 写最多给作业的线程和内存，`default_threads`、`default_mem` 写一半，不带参数时两个作业能同时跑。

machines 仓库（GitHub `curryflow-machines`，每台机器 clone 到 `~/curryflow/machines`）：

- `machines.json`：`page`（收心跳的 curryPlan 机，`user@host`）；每台机器的 `runtime`（`docker` 或 `native`）、 `host`、`pool`（授权 `cpus`、`mem`、`gpus`、`image`、`work_root`）、可选预设 `slots`、要报告的挂载点 `disks`、依赖缓存 `deps_cache`、环境变量 `env`、`ssh`；`projects` 是项目名到 `repo`（GitHub 地址）和 `home`（主目录）的表。
- `beat`、`status`、`flow`、`mac-agents`、`pool-container/` 从本仓库 `templates/pool/` 同步。
- Linux 每台机器一行 cron：
  ```
  * * * * * cd ~/curryflow/machines && flock -n .git/beat.lock timeout 55 python3 beat --machine <名> >/dev/null 2>&1  # curryFlow 机器心跳
  ```
  Mac 上是 `./mac-agents install <名>`（仅安装 `com.curryflow.beat` LaunchDaemon 上报心跳）。
- beat 每 10 分钟 `git pull` 这个 clone，并把本机登记了 `home` 的项目从 GitHub 取 main、快进本地 main（有本地改动挡着、main
  上有自己的提交就不动）；结果在心跳的 `pull`、`homes` 里，机器页上落后或失败标红。
- 心跳是 ssh 写到 curryPlan 机 `~/curryflow/hb/<机器>.json` 的 JSON（curryPlan 机自己也登记为一台不设槽位的机器 `curryplan`，
  `"page": true`，beat 直接写本地）；curryPlan 机 cron 每分钟在 machines 仓库的 clone
  里跑 `python3 status --history hist.json` 写出 `/var/www/plan/curryplan/machines/status.json`；页面是
  `templates/curryplan/machines/index.html`（告警表、各机器的槽位和作业）。重发页面只 scp `index.html` 和 `meta.json`。
- 改槽位、加项目：改 `machines.json` 推 GitHub，各机器十分钟内自己拉到。加机器：`beat --probe` → 在 `machines.json` 加一项 →
  在那台机器上 clone machines 仓库、装 cron 或 mac-agents、放 GitHub token → 在发起机的 `~/.ssh/config` 里加它。
- 每台机器上的数据只分四类，各放一处：

  | 类别 | 位置 | 对容器 | 规矩 |
  |---|---|---|---|
  | 代码 | `~/code/<项目>`（git 仓库） | 不挂 | 只放源码和输入数据 |
  | 调度 | `~/curryflow`，只许 `machines`、`mirror`、`exec`、`slots`、`hb`（curryPlan 机） | 不挂载 | 不放大文件 |
  | 依赖 | `~/deps`：`cache`（`$CF_DEPS_CACHE`）和 `tools`（第三方工具） | `cache` 读写同路径挂入，`tools` 只读挂到 `/opt/tools` | 只留各项目 main 的 `deps.json` 引用的条目，下载包装完即删 |
  | 产物 | 槽位目录 | 读写 | 每个槽位目录不超过 50 GiB |

  依赖缓存只由槽位里的作业填（容器里装的就是容器的用户态），不在宿主机上编译条目；各机器登录 shell 的 `CF_DEPS_CACHE`
  只用于手工查看。
- curryFlow 本身也是登记的项目（`projects.curryFlow`，仓库 `git@github.com:curryGPU/curryFlow.git`），每台机器的 `home` 是 `~/code/curryFlow`。改 curryFlow：提交推 GitHub main，`templates/pool/` 里的脚本同时同步进 machines 仓库（提交说明写 curryFlow 的提交号）。

标准构建镜像（`templates/pool/container/`）：同一台 Linux 机器用 `make-image.sh` 构建出 `curry-pool-24.04`，用 `make-tools.sh` 在 `~/deps/tools` 准备好共享的 Rust 与 Verilator；宿主机平时不跑常驻槽位容器，每次 `flow run` 按切出的核集动态起独立容器，结束自动保留退出状态并在 7 天后清理。

## curryPlan

项目的架构文档（`docs/*/index.html`）和待办（`docs/*/todo.html`）直接存在项目仓库里，由 `docs/pages.json` 和 `tools/publish-docs`
与 curryPlan 自动保持同源。页面排版规范（图表与表格优先、禁止大段文字、`<details>` 折叠历史排查明细）、发布与通知做法见 `curryplan.md`。

## 统一控制面（新增）

复杂运行由 `cf daemon` 持有，Web、CLI 和 Chat 是同一控制面的前端。不要让网页直接修改 JSON 或直接执行任意 shell。

- `cf web` 提供 Runs、Start、Queue、Machines、Agents、Audit 和 Settings 控制页。
- `cf run` 负责创建带 revision source 的运行，自动记录 revision set、attempt、step 和事件。
- `cf ci plan` 读取项目自己的 `ci/accept --list --json` 与 `--plan`，不在 CurryFlow 重新维护阶段分级。
- `cf ci run --executor flow` 通过机器池执行器跑 CI 阶段，`fetch` 与 `run` 的凭据隔离由 lease 适配器维护。
- 控制写操作进入 durable command queue，带 idempotency key、expected version、CSRF 和审计记录。
- `run.json` 与 `steps.jsonl` 是可读导出层，SQLite 是控制面状态和 reconciliation 索引。
- Web 默认只监听本机。token、SSH 密钥、完整环境和未脱敏脚本不发送到浏览器。
