# AstrBot Context State Engine

`astrbot_plugin_context_state` 的 Phase 0 最小验证 Demo。

当前 Demo 用于验证 AstrBot `4.30.5` 中的两条关键链路：

1. 单聊用户说"我睡了"或"我醒了"时，观察写入插件数据目录下 SQLite；
2. 原生 `astrbot` Runtime 调用 LLM 前，将最新状态作为临时上下文注入，不修改用户输入、
   system prompt、历史对话、工具或其他插件内容。

## 运行

依赖已由 AstrBot 仓库提供。启动 AstrBot 后加载本插件，在单聊中依次发送：

```text
我睡了
现在方便聊天吗
我醒了
```

验收时应同时确认：

- "我睡了"和"我醒了"均已写入数据库；
- 原有 system prompt、历史上下文和其他插件临时内容保持正常；
- 模型返回正常回复，没有 Provider 错误；
- 临时状态卡不会出现在下一轮恢复的对话历史中。

数据库位置：

```text
data/plugin_data/astrbot_plugin_context_state/phase0_demo.sqlite3
```

## 离线验证

在 AstrBot 仓库根目录执行：

```bash
uv run pytest data/plugins/astrbot_plugin_context_state/tests -q
```

该测试使用本地 `FakeDemoProvider`，不需要真实 API Key。它会经过真实 AstrBot
`call_event_hook` 和 `AgentRunner` 请求组装路径，并断言状态落盘、请求非目标字段不变、
Provider 收到完整上下文以及 assistant 回复正常；同时验证插件数据目录和插件服务的
初始化失败、卸载失效与重载恢复行为。
