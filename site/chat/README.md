# CurryFlow Chat 前端

`site/chat/server.py` 是 CurryFlow daemon 的前端。它不再启动 pi、模型节点或自己的 Agent 工具执行器。

启动 daemon：

```sh
CF_HOME=~/.local/state/curryflow ./bin/cf daemon --host 127.0.0.1 --port 43123
```

启动 Chat：

```sh
CF_DAEMON_URL=http://127.0.0.1:43123 \
CF_HOME=~/.local/state/curryflow \
CF_CHAT_HOME=~/curry-chat \
python3 site/chat/server.py
```

Chat 提供运行、队列、机器、Agent、审计和事件接口。Chat 会话发送消息时会读取 daemon 的精简状态上下文。Agent provider 默认关闭，后续需要时再通过 `CF_CHAT_ENABLE_AGY=1` 接入 `agy`。

Chat 侧的写操作统一转发到 daemon，daemon 负责权限、幂等键、版本检查和审计。
