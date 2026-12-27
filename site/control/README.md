# CurryFlow Control 前端

`site/control/server.py` 是 CurryFlow daemon 的前端。它不再启动 pi、模型节点或自己的 Agent 工具执行器。

启动 daemon：

```sh
CF_HOME=~/.local/state/curryflow ./bin/cf daemon --host 127.0.0.1 --port 43123
```

启动 Control：

```sh
CF_DAEMON_URL=http://127.0.0.1:43123 \
CF_HOME=~/.local/state/curryflow \
CF_CONTROL_HOME=~/curry-control \
python3 site/control/server.py
```

Control 提供运行、队列、机器、Agent、审计和事件接口。发送监控问题时会读取 daemon 的精简状态上下文。Agent provider 当前关闭。

Control 侧的写操作统一转发到 daemon，daemon 负责权限、幂等键、版本检查和审计。
