# Research 候选比较

Research 用同一个项目的 Git 提交做基线，并行生成候选，再串行运行正确性检查与性能测量。原工作树保留原状。一次实验的输出是可核对的判定和补丁，是否合入由维护者决定。

## 准备一轮实验

复制 [JSON 模板](templates/research.json)，按项目替换验收命令、测量命令、允许修改的路径和候选假设。示例中的脚本名只用于说明接口。通过网页的“发起新任务 → Research”粘贴配置，或在 curryFlow 仓库运行下面的命令。CLI 会在前台等待。

```sh
./bin/cf research start --cwd /path/to/project --config /path/to/research.json
./bin/cf inspect <RUN-ID>
```

- `spec` 写明目标、输入分布、资源限制和保持不变的行为。`candidates` 中的每一项都需要唯一的 `name`、`hypothesis` 和 `agent`。可以使用已有的 codex、claude、agy 或 `shell:命令` 适配器。Shell 命令能从 `CF_PROMPT_FILE` 读取任务和上一轮的实验结果。
- `workers` 控制生成时的并发数，默认 2。`max_rounds` 默认 1。`timeout_sec` 限制每次生成和每条命令的运行时间，默认 1200 秒。未提交的文件、忽略的构建产物和父目录里的依赖不会进入临时副本。用固定的绝对路径提供外部依赖。
- 每个候选从同一轮的基线起步。测量时将补丁重新应用到干净副本，丢弃生成过程的缓存。`allowed_paths` 用仓库相对路径限制补丁修改的文件或目录，省略或空列表表示不限制。应把评估器和留出数据保存在候选不可改写的位置。临时 Git 副本只隔离日常文件修改，命令继承本机用户权限和环境。仅运行可信的配置和项目。
- `accept_cmd` 必须先成功。基线或候选在独立副本中接受同一检查。测量命令最后一行输出一个 JSON 对象，例如 `{"cycles":850,"p95":975,"peak_bytes":4096}`。标准错误也会写入同一日志。记录每次样本，按指标分别取中位数。`repeats` 默认 3，每个样本必须有全部指定指标，且为非负有限数。基线主指标必须大于零。
- `metric` 是主指标，`direction` 支持 `min` 和 `max`。候选必须严格改善且达到 `min_gain_pct`，默认 0。次要成本指标一律越小越好，`limits` 的值是相对基线允许上涨的百分比。相同收益按候选声明顺序处理。每轮使用同一个输入集和运行环境，把当前选择带到下一轮。
- 只在全部开发轮结束后，才对原始基线和唯一入围者执行 `holdout_cmd`。开发阶段 `CF_SPLIT=dev`，留出阶段 `CF_SPLIT=holdout`。调用方要提供真正独立的输入。候选阶段不会收到留出测量结果。重新使用已经看过的样本时，请把它们归入开发集并补充新的留出样本。

## 读取判定

| 结果 | 含义 |
|---|---|
| `WINNER` | 留出集复核也达标。`summary.patch` 指向相对最初 Git 提交的完整补丁 |
| `KEEP_BASELINE` | 有效测量中没有方案达到开发集要求 |
| `HOLDOUT_REJECTED` | 开发集达标，留出集未通过收益或次要指标约束 |
| `unverified` | 缺少留出命令或没有可比较的候选。不会选出赢家 |
| `skipped`、`code_failed`、`infra_failed` | 跳过、执行失败或基础设施异常。检查对应日志 |

`cf research start` 的退出码 0 表示完成了比较，包括保留基线和留出集淘汰。自动采用前应检查 `summary.decision == "WINNER"`、`summary.base_sha` 以及 `git apply --check` 的结果。跳过为 77，未验证或失败为非零。用 Ctrl+C 或 `cf stop <RUN-ID>` 取消运行。再次研究请新建任务。

`cf inspect` 的 `trials` 包含假设、原始样本、中位数、改进幅度、拒绝原因和产物位置。每轮选择见 `rounds`。产物在 `$CF_HOME/runs/<RUN-ID>/`，默认根目录为 `~/.local/state/curryflow`。在网页详情中也能查看测量和原始日志。每次运行会在本机 SQLite 留档。

内置 Relay 和 RLCR 未配置验收命令或验收返回 77 时保留当前改动并停止，状态为 `unverified`。
